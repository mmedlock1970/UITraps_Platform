"""The chat assistant's knowledge-base prefix is cached for 1 hour (Steve, 2026-12-14)."""
from src.chat import ai_service


def test_chat_cache_defaults_to_one_hour(monkeypatch):
    monkeypatch.delenv("CHAT_CACHE_TTL", raising=False)
    assert ai_service._cache_control() == {"type": "ephemeral", "ttl": "1h"}


def test_chat_cache_can_revert_to_five_minutes(monkeypatch):
    monkeypatch.setenv("CHAT_CACHE_TTL", "5m")
    assert ai_service._cache_control() == {"type": "ephemeral"}
