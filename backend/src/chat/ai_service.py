"""
AI response generation service for RAG chat.

Port of: Traps Chat/backend-api/src/services/ai.js
Uses Anthropic Claude to generate responses grounded in retrieved context.
"""

import os
import re
import logging
from anthropic import Anthropic

logger = logging.getLogger(__name__)


def _rejects_sampling_params(model: str) -> bool:
    """Current reasoning models reject temperature/top_p/top_k with a 400 — Opus 5/5.5,
    Sonnet 5/5.5, Opus 4.7/4.8, and Fable 5. (Haiku still accepts sampling params.)"""
    m = (model or "").lower()
    return any(tag in m for tag in ("opus-5", "opus-4-8", "opus-4-7", "sonnet-5", "fable-5"))


def _cache_control() -> dict:
    """Cache marker for the chat system prompt: 1-hour TTL unless CHAT_CACHE_TTL=5m."""
    if os.environ.get("CHAT_CACHE_TTL", "1h").strip().lower() in ("5m", "5min", "default"):
        return {"type": "ephemeral"}
    return {"type": "ephemeral", "ttl": "1h"}


class ChatAIService:
    """Generates AI responses using Claude with RAG context."""

    def __init__(
        self,
        anthropic_api_key: str,
        model: str = "claude-sonnet-5-5",
        max_tokens: int = 16000,
        temperature: float = 0.7,
    ):
        # max_retries=5 enables automatic exponential backoff on 429 rate limit errors.
        # The full knowledge base system prompt is large (~tokens), so TPM limits can be hit
        # on rapid follow-up messages. 5 retries gives ~31 seconds of total backoff time.
        self._client = Anthropic(api_key=anthropic_api_key, max_retries=5)
        self._model = model
        self._max_tokens = max_tokens
        self._temperature = temperature

    def generate_response(
        self,
        user_message: str,
        system_prompt: str,
        conversation_history: list[dict] | None = None,
        images: list[dict] | None = None,
    ) -> dict:
        """
        Generate a Claude response with RAG system prompt and conversation history.

        Port of: ai.js generateAnthropicResponse() (lines 36-69)

        Args:
            user_message: The user's current question.
            system_prompt: System prompt with RAG context injected.
            conversation_history: Previous messages [{role, content}, ...].
            images: Optional image content blocks ({"type": "image", "source": {...}}) the user
                attached; sent before the question in the same user turn.

        Returns:
            Dict with: text, sources (list of URLs), usage (dict with input/output tokens)
        """
        messages = []
        if conversation_history:
            # Skip empty turns (e.g. a past reply that came back blank): the API rejects empty
            # content, and one bad turn would otherwise break every later message in the chat.
            messages.extend(
                {"role": msg["role"], "content": msg["content"]}
                for msg in conversation_history
                if (msg.get("content") or "").strip()
            )
        if images:
            messages.append({"role": "user", "content": [*images, {"type": "text", "text": user_message}]})
        else:
            messages.append({"role": "user", "content": user_message})

        # Opus 4.7/4.8, Sonnet 5, and Fable 5 reject sampling params (temperature → 400); only send
        # temperature to models that accept it (e.g. Haiku), so this service stays correct whichever
        # model CHAT_AI_MODEL selects.
        create_kwargs = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            # Cache the large, stable KB system prefix (~132k tokens) so it isn't re-processed (and
            # re-billed) on every message. The prefix is identical across users, so one cached copy
            # serves everyone. 1-hour TTL (Steve, 2026-12-14): a 5-minute entry expired whenever a
            # customer paused, re-writing the KB (~$0.66 on Opus) per question; 1 hour costs 2x to
            # write once, then every question that hour reads it cheaply. CHAT_CACHE_TTL=5m reverts.
            "system": [{"type": "text", "text": system_prompt, "cache_control": _cache_control()}],
            "messages": messages,
        }
        if self._temperature is not None and not _rejects_sampling_params(self._model):
            create_kwargs["temperature"] = self._temperature

        response = self._client.messages.create(**create_kwargs)

        # Robust to a leading thinking block (a thinking-on model would put it at content[0]).
        text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), "")

        # Thinking tokens count against max_tokens (Sonnet 5.5 thinks by default), so a long
        # think can exhaust the budget before any answer text. Never return a silent blank.
        stop = getattr(response, "stop_reason", None)
        if stop != "end_turn":
            logger.warning(
                "Chat response stop_reason=%s output_tokens=%s text_chars=%d",
                stop, response.usage.output_tokens, len(text),
            )
        # No real answer (nothing usable came back): callers don't charge for these.
        degraded = not text.strip()
        if stop == "max_tokens":
            if text.strip():
                text += "\n\n*(This answer hit the length limit and was cut off. Ask me to continue, or narrow the question.)*"
            else:
                text = ("That question needed more room than I have for a single reply. "
                        "Try narrowing it, for example one Tenet or a few Traps at a time.")
        elif stop == "refusal" and not text.strip():
            text = "I can't help with that request. Try rephrasing it as a question about UI Tenets & Traps."
        elif not text.strip():
            text = "Sorry, I wasn't able to produce an answer to that. Please try again."

        return {
            "text": text,
            "degraded": degraded,
            "sources": self._extract_sources(text),
            "usage": {
                "inputTokens": response.usage.input_tokens,
                "outputTokens": response.usage.output_tokens,
            },
        }

    @staticmethod
    def _extract_sources(text: str) -> list[str]:
        """
        Extract source URLs mentioned in the AI response.

        Port of: ai.js extractSourcesFromResponse() (lines 108-112)
        """
        urls = re.findall(r"https?://[^\s)]+", text)
        return list(set(urls))
