/**
 * Chat hook for RAG conversation management.
 *
 * Manages conversation history, sends messages via API,
 * and maintains the message list state.
 */

import { useState, useCallback, useRef } from 'react';
import { ChatMessage, MessageMode, OptionsWidgetChoice } from '../api/types';
import { sendChatMessage, sendChatWithFiles } from '../api/client';
import { PURCHASE_CREDITS_URL, LOW_CREDITS_AT } from '../links';

interface UseChatOptions {
  apiEndpoint: string;
  token: string;
  /** Max messages to keep in conversation history sent to API (default: 10) */
  maxHistory?: number;
}

interface UseChatReturn {
  messages: ChatMessage[];
  isLoading: boolean;
  error: string | null;
  /** Stable id for the current conversation; changes on clearHistory, set by loadConversation. */
  sessionId: string;
  /** Send a question; with files, the assistant looks at them (billed by screens found). */
  sendMessage: (message: string, files?: File[]) => Promise<void>;
  addUserMessage: (content: string, mode?: MessageMode) => void;
  addSystemPrompt: (content: string) => void;
  addOptionsWidget: (content: string, choices: OptionsWidgetChoice[]) => void;
  markWidgetUsed: (messageId: string) => void;
  addAnalysisMessage: (reportHtml: string, statistics?: Record<string, unknown>) => void;
  clearHistory: () => void;
  /** Replace the conversation (re-open a saved chat and continue it under its session id). */
  loadConversation: (messages: ChatMessage[], sessionId: string) => void;
}

let messageIdCounter = 0;
function generateId(): string {
  return `msg-${Date.now()}-${++messageIdCounter}`;
}

function newSessionId(): string {
  try {
    return crypto.randomUUID();
  } catch {
    return `sess-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  }
}

export function useChat(options: UseChatOptions): UseChatReturn {
  const { apiEndpoint, token, maxHistory = 10 } = options;
  // Credits left when the chat last warned about them (once when low, once more at zero).
  const warnedAtRef = useRef<number | null>(null);

  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sessionId, setSessionId] = useState<string>(() => newSessionId());
  const abortRef = useRef<AbortController | null>(null);

  const sendMessage = useCallback(async (message: string, files: File[] = []) => {
    if ((!message.trim() && files.length === 0) || !token) return;

    // Add user message immediately (naming any attachments)
    const attached = files.length ? `Attached: ${files.map(f => f.name).join(', ')}` : '';
    const userMessage: ChatMessage = {
      id: generateId(),
      role: 'user',
      content: [message.trim(), attached].filter(Boolean).join('\n\n'),
      mode: 'chat',
      timestamp: new Date(),
    };

    setMessages(prev => [...prev, userMessage]);
    setIsLoading(true);
    setError(null);

    // Build conversation history for API (last N messages)
    const history = messages
      .filter(m => !m.notice && (m.role === 'user' || (m.role === 'assistant' && !m.reportHtml)))
      .slice(-maxHistory)
      .map(m => ({ role: m.role, content: m.content }));

    // Abort any in-flight request
    abortRef.current?.abort();
    abortRef.current = new AbortController();

    try {
      const request = {
        apiEndpoint,
        token,
        message,
        conversationHistory: history,
        signal: abortRef.current.signal,
      };
      const response = files.length
        ? await sendChatWithFiles({ ...request, files })
        : await sendChatMessage(request);

      // With attachments, say what was looked at and what it cost (billed like an analysis).
      let note = '';
      if (files.length && response.screens_found) {
        const n = response.screens_found;
        const used = response.credits_used;
        note = `\n\n*Looked at ${n} screen${n === 1 ? '' : 's'}` +
          (used ? ` · used ${used} credit${used === 1 ? '' : 's'}` : '') + '.*';
      }

      const assistantMessage: ChatMessage = {
        id: generateId(),
        role: 'assistant',
        content: response.response + note,
        mode: (response.mode as MessageMode) || 'chat',
        sources: response.sources,
        timestamp: new Date(),
      };

      // Running low: say so in the chat, with a link to buy more (no counter on the chat page).
      const left = response.credits_remaining;
      const warned = warnedAtRef.current;
      let lowNotice: ChatMessage | null = null;
      if (typeof left === 'number' && left <= LOW_CREDITS_AT && (warned === null || (left === 0 && warned !== 0))) {
        warnedAtRef.current = left;
        lowNotice = {
          id: generateId(),
          role: 'assistant',
          content: left === 0
            ? `You've used all your AI credits. [Get more credits](${PURCHASE_CREDITS_URL}) to keep going.`
            : `Heads up: you have ${left} AI credit${left === 1 ? '' : 's'} left. [Get more credits](${PURCHASE_CREDITS_URL})`,
          mode: 'chat',
          timestamp: new Date(),
          notice: true,
        };
      }

      setMessages(prev => (lowNotice ? [...prev, assistantMessage, lowNotice] : [...prev, assistantMessage]));
    } catch (err) {
      const errorMessage = err instanceof Error ? err.message : 'Failed to get response';
      setError(errorMessage);
      const outOfCredits = (err as { status?: number })?.status === 402;
      if (outOfCredits) warnedAtRef.current = 0;

      // Add error as assistant message so it's visible in chat
      const errorMsg: ChatMessage = {
        id: generateId(),
        role: 'assistant',
        content: outOfCredits
          ? `${errorMessage} [Get more credits](${PURCHASE_CREDITS_URL})`
          : `Sorry, I encountered an error: ${errorMessage}`,
        mode: 'chat',
        timestamp: new Date(),
      };
      setMessages(prev => [...prev, errorMsg]);
    } finally {
      setIsLoading(false);
    }
  }, [apiEndpoint, token, messages, maxHistory]);

  const addUserMessage = useCallback((content: string, mode: MessageMode = 'chat') => {
    const userMsg: ChatMessage = {
      id: generateId(),
      role: 'user',
      content,
      mode,
      timestamp: new Date(),
    };
    setMessages(prev => [...prev, userMsg]);
  }, []);

  const addSystemPrompt = useCallback((content: string) => {
    const msg: ChatMessage = {
      id: generateId(),
      role: 'assistant',
      content,
      mode: 'chat',
      timestamp: new Date(),
    };
    setMessages(prev => [...prev, msg]);
  }, []);

  const addOptionsWidget = useCallback((content: string, choices: OptionsWidgetChoice[]) => {
    const msg: ChatMessage = {
      id: generateId(),
      role: 'assistant',
      content,
      mode: 'chat',
      timestamp: new Date(),
      widgetType: 'options',
      widgetChoices: choices,
      widgetUsed: false,
    };
    setMessages(prev => [...prev, msg]);
  }, []);

  const markWidgetUsed = useCallback((messageId: string) => {
    setMessages(prev =>
      prev.map(m => m.id === messageId ? { ...m, widgetUsed: true } : m)
    );
  }, []);

  const addAnalysisMessage = useCallback((
    reportHtml: string,
    statistics?: Record<string, unknown>,
  ) => {
    const analysisMsg: ChatMessage = {
      id: generateId(),
      role: 'assistant',
      content: reportHtml ? 'Analysis complete. Here are the results:' : '',
      mode: 'analysis',
      reportHtml: reportHtml || undefined,
      statistics: statistics as ChatMessage['statistics'],
      timestamp: new Date(),
    };

    setMessages(prev => [...prev, analysisMsg]);
  }, []);

  const clearHistory = useCallback(() => {
    warnedAtRef.current = null;
    setMessages([]);
    setError(null);
    setSessionId(newSessionId());
  }, []);

  const loadConversation = useCallback((msgs: ChatMessage[], sid: string) => {
    setMessages(msgs);
    setSessionId(sid);
    setError(null);
    setIsLoading(false);
  }, []);

  return {
    messages,
    isLoading,
    error,
    sessionId,
    sendMessage,
    addUserMessage,
    addSystemPrompt,
    addOptionsWidget,
    markWidgetUsed,
    addAnalysisMessage,
    clearHistory,
    loadConversation,
  };
}
