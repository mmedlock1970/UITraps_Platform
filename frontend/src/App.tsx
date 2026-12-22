/**
 * UITraps Unified Platform - Main Application
 *
 * Single-page app with a conversation panel and unified input.
 * Routes to chat (RAG) or analysis based on user input.
 * Supports centered welcome layout, analysis progress, and full-page reports.
 */

import React, { useState, useCallback, useEffect, useRef } from 'react';
import { useAuth } from './hooks/useAuth';
import { useUnifiedInput } from './hooks/useUnifiedInput';
import { useElapsedTime } from './hooks/useElapsedTime';
import { useLiveFindings } from './hooks/useLiveFindings';
import { AnalyzerForm, FormSubmitPayload } from './components/AnalyzerForm';
import { ConversationPanel } from './components/ConversationPanel';
import { UnifiedInput } from './components/UnifiedInput';
import { EstimatePreview } from './components/EstimatePreview';
import { AnalysisProgress } from './components/AnalysisProgress';
import { ReportViewer } from './components/ReportViewer';
import { PastAnalyses } from './components/PastAnalyses';
import { PastChats } from './components/PastChats';
import { saveChat, getChat } from './api/chatApi';
import { getUserUsage } from './api/usageApi';
import { CreditTracker } from './components/CreditTracker';
import { PURCHASE_CREDITS_URL } from './links';
import { TaskCaptureScreen, CapturedStep } from './components/TaskCaptureScreen';
import { saveAnalysis, StoredAnalysis, FormSnapshot } from './services/analysisHistory';
import { ChatMessage, ReportStatistics, UsageInfo, UnifiedAskResponse, TimeEstimate, UserContext, isFigmaEstimate, isUrlEstimate, isFileEstimate, UnifiedEstimate } from './api/types';
import { unifiedAsk } from './api/client';
import { ChatPanel } from './components/ChatPanel';
import './styles/variables.css';
import styles from './App.module.css';

/** Estimate running cost based on screenshot count (rough calculation) */
function estimateRunningCost(count: number): string {
  if (count === 0) return '';
  const cost = (count * 0.03).toFixed(2);
  const mins = count <= 5 ? '~1 min' : count <= 10 ? '~2 min' : '~3-4 min';
  return `${count} screenshot${count > 1 ? 's' : ''} — est. $${cost}, ${mins}`;
}

// Default API endpoint — reads from env var in production, falls back to localhost for dev
const DEFAULT_API_ENDPOINT = import.meta.env.VITE_API_ENDPOINT || 'http://localhost:8000';

/** Helper to normalize time estimates from different sources */
function normalizeTimeEstimate(estimate: UnifiedEstimate | null): TimeEstimate | undefined {
  if (!estimate) return undefined;

  if (isFileEstimate(estimate)) {
    return estimate.time_estimate;
  }

  if (isFigmaEstimate(estimate) || isUrlEstimate(estimate)) {
    const { min_seconds, max_seconds, description } = estimate.time_estimate;
    return {
      min_seconds,
      max_seconds,
      min_formatted: description.split('-')[0]?.trim() || `${Math.round(min_seconds / 60)} min`,
      max_formatted: description.split('-')[1]?.trim() || `${Math.round(max_seconds / 60)} min`,
    };
  }

  return undefined;
}

// User group terms we can detect and extract from correction messages
const USER_GROUP_TERMS = [
  'adults', 'adult', 'kids', 'children', 'child', 'seniors', 'elderly',
  'teens', 'teenagers', 'professionals', 'employees', 'students', 'customers',
  'users', 'beginners', 'experts', 'parents', 'patients', 'developers',
  'designers', 'managers', 'executives', 'shoppers', 'subscribers',
];

const CORRECTION_SIGNALS = [
  'meant', 'should have', 'actually', 'oops', 'wrong', 'mistake',
  'correction', 'not ', 'instead', 'scratch that', 'sorry', 'my bad',
];

/**
 * Scans user chat messages for context corrections (e.g. "meant adults not kids")
 * and returns an updated context with the corrected values.
 */
function extractContextCorrections(
  messages: Array<{ role: string; content: string }>,
  original: UserContext
): UserContext {
  const corrected = { ...original };

  for (const msg of messages) {
    if (msg.role !== 'user') continue;
    const lower = msg.content.toLowerCase();

    const isCorrection = CORRECTION_SIGNALS.some(s => lower.includes(s));
    if (!isCorrection) continue;

    // Find all user-group terms mentioned in this message
    const found = USER_GROUP_TERMS.filter(t => lower.includes(t));
    if (found.length === 0) continue;

    const originalLower = corrected.users.toLowerCase();

    // Any term NOT matching the original is a candidate correction.
    // Pick the one that appears earliest (before the "not X" part).
    let bestTerm: string | null = null;
    let bestPos = Infinity;

    for (const term of found) {
      if (originalLower.includes(term)) continue; // this is the old value, skip
      const pos = lower.indexOf(term);
      if (pos !== -1 && pos < bestPos) {
        bestTerm = term;
        bestPos = pos;
      }
    }

    if (bestTerm) {
      corrected.users = bestTerm.charAt(0).toUpperCase() + bestTerm.slice(1);
    }
  }

  return corrected;
}

type AppView = 'form' | 'chat' | 'report' | 'history' | 'task-capture' | 'pastchats';

// Which tabs a given ?mode= shows. Multi-tab modes (>1 tab) render a restricted tab row;
// any other ?mode= value (chat / history / analyze / …) locks to one view with no tabs.
// No ?mode= at all → the full three-tab default.
//   analyzer → "Trap Analyzer"    : Analyze a design + See past analyses
//   ask      → "Ask me anything"  : Ask a question   + See past chats
const TAB_MODES: Record<string, AppView[]> = {
  // "Trap Analyzer" page — accept the natural spellings so the WordPress iframe / shortcut
  // URL just works whether it says analyzer, analyze, or analysis.
  analyzer: ['form', 'history'],
  analyze: ['form', 'history'],
  analysis: ['form', 'history'],
  // "Ask me anything" page
  ask: ['chat', 'pastchats'],
};
// Starter questions under the Chat Assistant's question box (Steve, 2026-12-19). A click asks it.
const CHAT_SUGGESTIONS = [
  'Users keep missing a button. Which Trap is that?',
  'How do I run a Trap Analysis?',
  'Which Traps apply to AI chat interfaces?',
  'Invisible vs. Effectively Invisible Element?',
];

const TAB_LABELS: Record<string, string> = {
  form: 'Analyze a design',
  history: 'See past analyses',
  chat: 'Ask a question',
  pastchats: 'Past chats',
};

interface ActiveReport {
  html: string;
  markdown?: string;
  statistics?: ReportStatistics;
  usage?: UsageInfo;
  originalFiles?: File[];
  originalContext?: UserContext;
}

export const App: React.FC = () => {
  // Read URL params once — no flash, works inside an iframe
  // ?mode=analyze|chat  → locks view, hides tabs
  // ?theme=light|dark   → sets initial theme, hides toggle
  // postMessage { type: 'uitraps-theme', theme: 'light'|'dark' } → live theme updates
  const _params = new URLSearchParams(window.location.search);
  const [requestedTheme, setTheme] = useState<'light' | 'dark'>(() => {
    const p = _params.get('theme');
    if (p === 'dark') return 'dark';
    if (p === 'light') return 'light';
    // Default to light on open when no explicit theme is provided. A ?theme= URL param or a
    // postMessage({type:'uitraps-theme'}) still overrides (e.g. the WordPress host forcing dark).
    return 'light';
  });
  // Phones and tablets always get the light theme, whatever the page asks for (Steve, 2026-12-20):
  // the site's dark mode follows the phone's setting, and the tools should not. Judged by the
  // device (touch screen, or a small screen), not by the iframe's width.
  const [onMobile] = useState(() => {
    try {
      return window.matchMedia('(hover: none) and (pointer: coarse)').matches || window.screen.width <= 820;
    } catch { return false; }
  });
  const theme: 'light' | 'dark' = onMobile ? 'light' : requestedTheme;
  // Tell the browser too, so a phone's own "darken web pages" setting leaves the tools alone.
  useEffect(() => {
    document.documentElement.style.colorScheme = theme === 'dark' ? 'dark' : 'only light';
  }, [theme]);
  const _mode = _params.get('mode');
  // The tabs to show for this mode: a multi-tab mode from TAB_MODES; the full three tabs when
  // no mode is given; or none (single locked view) for any other explicit mode value.
  const [tabs] = useState<AppView[]>(() => {
    if (_mode && TAB_MODES[_mode]) return TAB_MODES[_mode];
    if (!_mode) return ['form', 'history', 'chat'];
    return [];
  });
  const showTabs = tabs.length > 1;
  // Analyses remaining, shown in the analyzer's upper-right as two counters: this month's
  // subscription allowance (monthly_limit - monthly_used, resets monthly) and purchased analyses
  // (bonus_tokens, never expire), from GET /api/user/usage — the same figures as the WordPress My
  // Account page. null until loaded (panel hidden). ?monthly=<n>&purchased=<n> override the fetched
  // values for previewing the look (e.g. ?monthly=0&purchased=0 for the all-used-up state).
  const [monthlyRemaining, setMonthlyRemaining] = useState<number | null>(null);
  const [purchasedRemaining, setPurchasedRemaining] = useState<number | null>(null);
  const monthlyLeft: number | null = _params.has('monthly')
    ? Math.max(0, Number(_params.get('monthly')) || 0)
    : monthlyRemaining;
  const purchasedLeft: number | null = _params.has('purchased')
    ? Math.max(0, Number(_params.get('purchased')) || 0)
    : purchasedRemaining;
  const purchaseUrl = PURCHASE_CREDITS_URL;
  const [apiEndpoint] = useState(DEFAULT_API_ENDPOINT);
  const [view, setView] = useState<AppView>(() => {
    if (_mode && TAB_MODES[_mode]) return TAB_MODES[_mode][0];
    if (_mode === 'chat') return 'chat';
    if (_mode === 'history') return 'history';
    if (_mode === 'pastchats') return 'pastchats';
    return 'form';
  });
  const [activeReport, setActiveReport] = useState<ActiveReport | null>(null);
  // Whether the shown report was opened from See past analyses (vs. a fresh analysis) — drives
  // which tab stays active and the back button (Back to all vs Back to analyzer).
  const [reportFromHistory, setReportFromHistory] = useState(false);
  const [chatOpen, setChatOpen] = useState(false);
  const [isRerunning, setIsRerunning] = useState(false);
  const rerunElapsed = useElapsedTime();

  // Form pre-fill — incremented key forces AnalyzerForm to remount with new initialValues
  const [prefillValues, setPrefillValues] = useState<FormSnapshot | undefined>(undefined);
  const [formKey, setFormKey] = useState(0);

  // Form-specific analysis state
  const [formAnalysisPhase, setFormAnalysisPhase] = useState<'idle' | 'analyzing'>('idle');
  const [formFileCount, setFormFileCount] = useState(0);
  const [formError, setFormError] = useState<string | null>(null);
  const formElapsed = useElapsedTime();

  // Task capture state
  const [taskName, setTaskName] = useState('');
  const [capturedSteps, setCapturedSteps] = useState<CapturedStep[]>([]);

  const auth = useAuth({ mode: 'standalone' });

  // Dev mode: allow entering a token manually
  const [tokenInput, setTokenInput] = useState('');

  const handleConnect = useCallback(() => {
    if (tokenInput.trim()) {
      auth.setToken(tokenInput.trim());
    }
  }, [tokenInput, auth]);

  // Direct access (not in iframe, not localhost) — access code flow
  const isLocalhost = window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1';
  const isDirectAccess = window.self === window.top && !isLocalhost;
  const [accessCode, setAccessCode] = useState('');
  const [accessCodeError, setAccessCodeError] = useState('');
  const [accessCodeLoading, setAccessCodeLoading] = useState(false);

  const handleAccessCodeSubmit = useCallback(async () => {
    if (!accessCode.trim()) return;
    setAccessCodeLoading(true);
    setAccessCodeError('');
    try {
      const res = await fetch(`${DEFAULT_API_ENDPOINT}/auth/access-code`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ code: accessCode.trim() }),
      });
      const data = await res.json();
      if (data.success) {
        localStorage.setItem('uitraps-access-granted', 'true');
        setDevMode(true);
      } else if (!res.ok) {
        setAccessCodeError(`Server error (${res.status}): ${data.detail || data.error || 'Unknown error'}`);
      } else {
        setAccessCodeError('Incorrect access code. Please try again.');
      }
    } catch {
      setAccessCodeError('Could not reach the server. Please try again.');
    } finally {
      setAccessCodeLoading(false);
    }
  }, [accessCode]);

  // Listen for messages posted from the parent WordPress page:
  //   { type: 'uitraps-theme', theme: 'dark'|'light' }  → live theme update
  //   { type: 'uitraps-token', token: '<jwt>' }          → JWT auth on iframe load
  useEffect(() => {
    const handleMessage = (event: MessageEvent) => {
      if (event.data?.type === 'uitraps-theme') {
        const val = event.data.theme;
        if (val === 'dark' || val === 'light') { setTheme(val); }
      } else if (event.data?.type === 'uitraps-token') {
        const token = event.data.token;
        // ?dev=true only means anything on a developer's own computer (localhost).
        const _h = window.location.hostname;
        const isDevParam = (_h === 'localhost' || _h === '127.0.0.1')
          && new URLSearchParams(window.location.search).get('dev') === 'true';
        if (!isDevParam && typeof token === 'string' && token.trim()) { auth.setToken(token.trim()); }
      }
    };
    window.addEventListener('message', handleMessage);
    return () => window.removeEventListener('message', handleMessage);
  }, [auth.setToken]);

  // Signal to the parent WordPress page that the iframe is mounted and listening.
  // WordPress should respond with { type: 'uitraps-theme', theme: 'dark'|'light' }
  // to set the theme reliably (avoids the race where the message arrives before this listener).
  useEffect(() => {
    if (window.self !== window.top) {
      window.parent.postMessage({ type: 'uitraps-ready' }, '*');
    }
  }, []);

  // When embedded in an iframe, the global CSS (html[data-embed]) sets height:auto /
  // overflow:visible on the wrappers, so document.documentElement.scrollHeight correctly
  // measures the full content height rather than just the current iframe height.
  const isEmbedded = window.self !== window.top;
  const lastSentHeightRef = useRef(0);
  const formScrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (isEmbedded) document.documentElement.setAttribute('data-embed', 'true');
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // Chat fills its iframe and scrolls the conversation internally (input pinned) instead of growing
  // to content — so an embedded chat uses the whole frame and the input stays visible. The Analyzer
  // keeps its grow-and-report behavior. Requires the host to give the chat iframe a fixed tall height.
  const fillMode = isEmbedded && (view === 'chat' || view === 'pastchats');
  useEffect(() => {
    if (!isEmbedded) return;
    if (fillMode) document.documentElement.setAttribute('data-embed-fill', 'true');
    else document.documentElement.removeAttribute('data-embed-fill');
  }, [fillMode]); // eslint-disable-line react-hooks/exhaustive-deps

  const sendHeightToParent = useCallback(() => {
    if (!isEmbedded) return;
    // getBoundingClientRect().height gives the true rendered height of the element
    // regardless of overflow settings — unlike scrollHeight which is clamped when
    // overflow:visible removes scroll contexts.
    const platform = document.querySelector('.uitraps-platform');
    const height = platform
      ? Math.ceil(platform.getBoundingClientRect().height)
      : document.documentElement.scrollHeight;
    if (height > 100 && height !== lastSentHeightRef.current) {
      lastSentHeightRef.current = height;
      window.parent.postMessage({ type: 'uitraps-height', height }, '*');
    }
  }, []); // isEmbedded is a stable constant — never changes after mount

  // Re-run when view changes; poll every 500ms for 20s to catch lazy-loading content
  useEffect(() => {
    // Fill mode: the chat iframe is a fixed height and scrolls internally — don't auto-resize it.
    if (window.self === window.top || fillMode) return;
    lastSentHeightRef.current = 0; // reset so the new view always sends
    sendHeightToParent();
    let ticks = 0;
    const interval = setInterval(() => {
      sendHeightToParent();
      if (++ticks >= 40) clearInterval(interval);
    }, 500);
    return () => clearInterval(interval);
  }, [view, sendHeightToParent, fillMode]);

  // Precise trigger: inner report iframe just finished loading and was resized
  const handleReportContentLoaded = useCallback(() => {
    requestAnimationFrame(() => requestAnimationFrame(sendHeightToParent));
  }, [sendHeightToParent]);

  // Auto-authenticate from ?token= URL param (for WordPress iframe src embedding)
  useEffect(() => {
    const urlToken = new URLSearchParams(window.location.search).get('token');
    if (urlToken) {
      auth.setToken(urlToken);
      window.history.replaceState({}, '', window.location.pathname);
    }
  }, [auth.setToken]);

  // Developer mode (skip sign-in, send the 'dev-mode' token) exists only on a developer's own
  // computer. On the live site everyone signs in through WordPress: the old ?dev=true shortcut and
  // the shared access code no longer bypass sign-in there (the server stopped honouring them too).
  const [devMode, setDevMode] = useState(() => {
    const host = window.location.hostname;
    const params = new URLSearchParams(window.location.search);
    if (host === 'localhost' || host === '127.0.0.1') return true;
    if (params.get('token')) return true;
    return false;
  });
  const effectiveToken = auth.token || (devMode ? 'dev-mode' : '');
  const liveFindings = useLiveFindings(apiEndpoint, effectiveToken);

  // Load the analyses-remaining counters for the upper-right panel. Skipped for the
  // ?monthly=/?purchased= preview overrides and in dev-mode; re-fetched after each completed analysis.
  const refreshUsage = useCallback(() => {
    if (_params.has('monthly') || _params.has('purchased') || !effectiveToken || effectiveToken === 'dev-mode') return;
    void getUserUsage({ apiEndpoint, token: effectiveToken }).then(u => {
      if (u) {
        setMonthlyRemaining(Math.max(0, u.monthly_remaining ?? 0));
        setPurchasedRemaining(Math.max(0, u.bonus_tokens ?? 0));
      }
    });
  }, [apiEndpoint, effectiveToken]);
  useEffect(() => { refreshUsage(); }, [refreshUsage]);

  const handleAnalysisComplete = useCallback((result: UnifiedAskResponse, fileNames: string[], files?: File[], context?: UserContext, formSnapshot?: FormSnapshot) => {
    if (result.report_html) {
      const report: ActiveReport = {
        html: result.report_html,
        markdown: result.report_markdown,
        statistics: result.statistics,
        usage: result.usage,
        originalFiles: files,
        originalContext: context,
      };
      setActiveReport(report);
      setReportFromHistory(false);
      setView('report');
      setChatOpen(false);
      refreshUsage();  // an analysis consumed one — refresh the remaining count

      // Save to history
      saveAnalysis({
        timestamp: new Date().toISOString(),
        fileNames,
        statistics: result.statistics,
        html: result.report_html,
        markdown: result.report_markdown,
        formSnapshot,
      });
    }
  }, [refreshUsage]);

  const handleRerunAnalysis = useCallback(async (chatMessages: Array<{ role: string; content: string }>) => {
    if (!activeReport?.originalFiles?.length || !activeReport?.originalContext) return;

    const chatContext = chatMessages
      .map(m => `${m.role === 'user' ? 'User' : 'Assistant'}: ${m.content}`)
      .join('\n\n');

    setIsRerunning(true);
    rerunElapsed.start();

    try {
      const correctedContext = extractContextCorrections(chatMessages, activeReport.originalContext);
      const imageTimeout = Math.min(360000 + activeReport.originalFiles.length * 120000, 1800000);

      const result = await unifiedAsk({
        apiEndpoint,
        token: effectiveToken,
        files: activeReport.originalFiles,
        context: {
          ...activeReport.originalContext,
          ...correctedContext,
        },
        chatContext,
        timeout: imageTimeout,
      });

      rerunElapsed.stop();

      if (result.report_html) {
        setActiveReport(prev => prev ? {
          ...prev,
          html: result.report_html!,
          markdown: result.report_markdown,
          statistics: result.statistics,
          originalContext: { ...prev.originalContext, ...correctedContext },
        } : prev);
        setChatOpen(false);

        saveAnalysis({
          timestamp: new Date().toISOString(),
          fileNames: activeReport.originalFiles.map(f => f.name),
          statistics: result.statistics,
          html: result.report_html,
          markdown: result.report_markdown,
        });
      }
    } catch (err) {
      rerunElapsed.stop();
      console.error('Re-run analysis failed:', err);
    } finally {
      setIsRerunning(false);
      rerunElapsed.reset();
    }
  }, [activeReport, apiEndpoint, effectiveToken, rerunElapsed]);

  const handleFormSubmit = useCallback(async (payload: FormSubmitPayload) => {
    const { files, context, formSnapshot, screenCountId } = payload;

    setFormError(null);
    setFormAnalysisPhase('analyzing');
    // Tell the parent page to scroll the iframe into view after the height message has
    // been sent and applied — delay ensures the reflow from iframe shrinking is done first.
    if (isEmbedded) setTimeout(() => window.parent.postMessage({ type: 'uitraps-scroll-top' }, '*'), 800);
    setFormFileCount(files.length || 1);
    formElapsed.start();

    try {
      const inputFiles = files.length > 0 ? files : [];
      // A live web page also waits for the crawler (it may be busy with another page).
      const imageTimeout = Math.min(360000 + (files.length || 1) * 120000 + (context?.website_url ? 360000 : 0), 1800000);
      const progressId = liveFindings.begin();

      const result = await unifiedAsk({
        apiEndpoint,
        token: effectiveToken,
        files: inputFiles,
        context,
        kbVersion: context?.kb_version,
        timeout: imageTimeout,
        progressId,
        screenCountId,
      });

      formElapsed.stop();

      if (result.report_html) {
        handleAnalysisComplete(
          result,
          // A live web page has no files: show its address in History.
          files.length ? files.map(f => f.name) : (context?.website_url ? [context.website_url] : []),
          files,
          context,
          formSnapshot
        );
      } else if (result.error) {
        setFormError(result.error);
      } else {
        setFormError('Analysis did not return a report. Please try again.');
      }
    } catch (err) {
      formElapsed.stop();
      setFormError(err instanceof Error ? err.message : 'An unexpected error occurred.');
    } finally {
      liveFindings.end();
      setFormAnalysisPhase('idle');
      formElapsed.reset();
    }
  }, [apiEndpoint, effectiveToken, formElapsed, handleAnalysisComplete, liveFindings]);

  const handleStartTaskCapture = useCallback((initialTaskName: string) => {
    setTaskName(initialTaskName);
    setCapturedSteps([]);
    setView('task-capture');
  }, []);

  const unified = useUnifiedInput({
    apiEndpoint,
    token: effectiveToken,
    onAnalysisComplete: handleAnalysisComplete,
    onStartTaskCapture: handleStartTaskCapture,
    chatOnly: true,  // chat is Q&A only — analysis happens in the Trap Analyser tool
  });
  // A starter question was clicked: send it once it's in the box.
  const [pendingSuggestion, setPendingSuggestion] = useState<string | null>(null);
  useEffect(() => {
    if (pendingSuggestion && unified.inputText === pendingSuggestion) {
      setPendingSuggestion(null);
      void unified.submit();
    }
  }, [pendingSuggestion, unified.inputText]);  // eslint-disable-line react-hooks/exhaustive-deps

  // Questions use credits too: refresh the tracker when an answer finishes.
  useEffect(() => {
    if (!unified.isLoading && unified.messages.length > 0) refreshUsage();
  }, [unified.isLoading]);  // eslint-disable-line react-hooks/exhaustive-deps

  // Persist the current conversation after each completed exchange, so it shows under
  // "See past chats". Fire-and-forget. Runs in dev mode too — the backend maps the
  // 'dev-mode' token to the 'dev-user' account, so saved chats round-trip on localhost.
  useEffect(() => {
    const msgs = unified.messages;
    if (!effectiveToken) return;
    if (unified.isLoading || msgs.length === 0) return;
    if (msgs[msgs.length - 1].role !== 'assistant') return;
    void saveChat({ apiEndpoint, token: effectiveToken, sessionId: unified.sessionId, messages: msgs });
  }, [unified.messages, unified.isLoading, unified.sessionId, effectiveToken, apiEndpoint]);

  // Re-open a saved chat and continue it (under its original session id).
  const handleOpenChat = useCallback(async (sessionId: string) => {
    if (!effectiveToken) return;
    const data = await getChat({ apiEndpoint, token: effectiveToken, sessionId });
    if (!data) return;
    const raw = (data.messages || []) as unknown as ChatMessage[];
    const msgs = raw.map((m) => ({ ...m, timestamp: new Date(m.timestamp as unknown as string) }));
    unified.loadConversation(msgs, data.session_id);
    setView('chat');
  }, [apiEndpoint, effectiveToken, unified]);

  const handleViewHistoryReport = useCallback((analysis: StoredAnalysis) => {
    setActiveReport({
      html: analysis.html,
      markdown: analysis.markdown,
      statistics: analysis.statistics,
    });
    setReportFromHistory(true);
    setChatOpen(false);
    setView('report');
  }, []);

  const handleReuseSettings = useCallback((analysis: StoredAnalysis) => {
    if (!analysis.formSnapshot) return;
    setPrefillValues(analysis.formSnapshot);
    setFormKey(k => k + 1);
    setView('form');
  }, []);

  // Task capture handlers
  const handleAddStep = useCallback((step: CapturedStep) => {
    setCapturedSteps(prev => [...prev, step]);
  }, []);

  const handleDeleteStep = useCallback((id: string) => {
    setCapturedSteps(prev => {
      const filtered = prev.filter(s => s.id !== id);
      return filtered.map((s, i) => ({ ...s, stepNumber: i + 1 }));
    });
  }, []);

  const handleReorderSteps = useCallback((steps: CapturedStep[]) => {
    setCapturedSteps(steps);
  }, []);

  const handleFinishTask = useCallback(async () => {
    if (capturedSteps.length === 0) return;

    // Convert base64 data URLs back to File objects for the analysis pipeline
    const files = await Promise.all(capturedSteps.map(async (step, i) => {
      const res = await fetch(step.imageData);
      const blob = await res.blob();
      return new File([blob], `step-${i + 1}.jpg`, { type: 'image/jpeg' });
    }));

    // Pre-fill the task as context, inject files into unified input, then return to chat
    unified.setTasks(taskName);
    unified.setFiles(files);
    setView('chat');
    unified.notifyTaskCaptureComplete(capturedSteps.length);
  }, [capturedSteps, taskName, unified]);

  const handleCancelTaskCapture = useCallback(() => {
    setCapturedSteps([]);
    setTaskName('');
    setView('chat');
  }, []);

  // Auth gate
  if (!auth.isAuthenticated && !devMode) {
    return (
      <div className={`uitraps-viewport-wrapper ${styles.viewportWrapper}`} data-theme={theme}>
        <div className={`uitraps-platform ${styles.platform}`} data-theme={theme}>
          <div className={styles.authPrompt}>
            <div className={styles.authTitle}>
              UI Traps <span className={styles.logoAccent}>Helper</span>
            </div>
            {isDirectAccess ? (
              <>
                <div className={styles.authSubtitle}>Enter your access code to continue.</div>
                <input
                  className={styles.tokenInput}
                  type="password"
                  placeholder="Access code"
                  value={accessCode}
                  onChange={e => setAccessCode(e.target.value)}
                  onKeyDown={e => e.key === 'Enter' && handleAccessCodeSubmit()}
                  autoFocus
                />
                {accessCodeError && (
                  <div className={styles.devNote} style={{ color: '#e05c1a' }}>{accessCodeError}</div>
                )}
                <button
                  className={styles.connectButton}
                  onClick={handleAccessCodeSubmit}
                  disabled={accessCodeLoading || !accessCode.trim()}
                >
                  {accessCodeLoading ? 'Verifying...' : 'Continue'}
                </button>
              </>
            ) : (
              <>
                <div className={styles.authSubtitle}>
                  Enter your JWT token to connect.
                </div>
                <input
                  className={styles.tokenInput}
                  type="text"
                  placeholder="Paste JWT token here..."
                  value={tokenInput}
                  onChange={e => setTokenInput(e.target.value)}
                  onKeyDown={e => e.key === 'Enter' && handleConnect()}
                />
                <button className={styles.connectButton} onClick={handleConnect}>
                  Connect
                </button>
              </>
            )}
          </div>
        </div>
      </div>
    );
  }

  // ── Task capture view ──
  if (view === 'task-capture') {
    return (
      <div className={`uitraps-viewport-wrapper ${styles.viewportWrapper}`} data-theme={theme}>
        <div className={`uitraps-platform ${styles.platform}`} data-theme={theme}>
          <TaskCaptureScreen
            taskName={taskName}
            onTaskNameChange={setTaskName}
            steps={capturedSteps}
            onAddStep={handleAddStep}
            onDeleteStep={handleDeleteStep}
            onReorderSteps={handleReorderSteps}
            onFinish={handleFinishTask}
            onCancel={handleCancelTaskCapture}
            runningCostEstimate={estimateRunningCost(capturedSteps.length)}
          />
        </div>
      </div>
    );
  }

  // ── Report view ──
  // Re-run in progress overlays the whole view. The finished report itself now renders
  // inside the tabbed layout below (under the "Analyze a design" tab).
  if (view === 'report' && activeReport && isRerunning) {
    return (
      <div className={`uitraps-viewport-wrapper ${styles.viewportWrapper}`} data-theme={theme}>
        <div className={`uitraps-platform ${styles.platform}`} data-theme={theme}>
          <div className={styles.overlayContainer} style={isEmbedded ? { minHeight: '500px' } : undefined}>
            <AnalysisProgress
              elapsedTime={rerunElapsed.elapsedTime}
              onCancel={() => { setIsRerunning(false); rerunElapsed.reset(); }}
              inputType="multi_image"
              fileCount={activeReport.originalFiles?.length ?? 1}
            />
          </div>
        </div>
      </div>
    );
  }

  // ── History view ──
  // ── Estimate preview overlay ──
  if (view === 'chat' && unified.analysisPhase === 'previewing' && unified.estimate) {
    return (
      <div className={`uitraps-viewport-wrapper ${styles.viewportWrapper}`} data-theme={theme}>
        <div className={`uitraps-platform ${styles.platform}`} data-theme={theme}>
          <div className={styles.topBorderLine} />
          <div className={styles.subTabActions}>
            <button className={styles.headerButton} onClick={unified.cancelAnalysis}>
              Cancel
            </button>
          </div>
          <div className={styles.overlayContainer} style={isEmbedded ? { minHeight: '500px' } : undefined}>
            <EstimatePreview
              estimate={unified.estimate}
              onConfirm={unified.confirmAnalysis}
              onBack={unified.cancelAnalysis}
            />
          </div>
        </div>
      </div>
    );
  }

  // ── Analysis in progress ──
  if (view === 'chat' && unified.analysisPhase === 'analyzing') {
    return (
      <div className={`uitraps-viewport-wrapper ${styles.viewportWrapper}`} data-theme={theme}>
        <div className={`uitraps-platform ${styles.platform}`} data-theme={theme}>
          <div className={styles.overlayContainer} style={isEmbedded ? { minHeight: '500px' } : undefined}>
            <AnalysisProgress
              elapsedTime={unified.elapsedTime}
              onCancel={unified.cancelAnalysis}
              inputType={unified.detectedUrl ? (unified.detectedMode === 'figma' ? 'figma' : 'url') : (unified.files.length > 1 ? 'multi_image' : 'single_image')}
              fileCount={unified.files.length}
              estimatedTime={normalizeTimeEstimate(unified.estimate)}
            />
          </div>
        </div>
      </div>
    );
  }

  // ── Form + Chat views — single tree so header/tabs never unmount ──
  const isFormAnalyzing = view === 'form' && formAnalysisPhase === 'analyzing';
  const isEmpty = unified.messages.length === 0 && !unified.isLoading;
  // The Chat Assistant page (?mode=ask): its own top bar instead of tabs.
  const chatPage = tabs.length === 2 && tabs[0] === 'chat' && tabs[1] === 'pastchats';
  // Chat page: remaining credits, small, just above the right corner of the question box.
  const chatCredits = chatPage && monthlyLeft != null && purchasedLeft != null
    ? <CreditTracker monthlyLeft={monthlyLeft} purchasedLeft={purchasedLeft} purchaseUrl={purchaseUrl} subtle />
    : undefined;
  // The Trap Analyzer page (?mode=analyzer): a "History" button instead of tabs.
  const analyzerPage = tabs.length === 2 && tabs[0] === 'form' && tabs[1] === 'history';

  // A viewed report belongs to the "Analyze a design" tab, so it stays highlighted while the
  // report shows. Clicking that tab returns to the current report (or the form if none).
  const activeTab: AppView = view === 'report' ? (reportFromHistory ? 'history' : 'form') : view;

  // Remaining credits: right end of the tab row on the Analyzer and Chat pages. Hidden until loaded.
  const creditTracker = monthlyLeft != null && purchasedLeft != null
    ? <CreditTracker monthlyLeft={monthlyLeft} purchasedLeft={purchasedLeft} purchaseUrl={purchaseUrl} />
    : null;

  // ?mode=credits: the tracker alone, for the WordPress Connector page to embed in a small iframe.
  if (_mode === 'credits') {
    return (
      <div className={`uitraps-viewport-wrapper ${styles.creditsOnly}`} data-theme={theme}>
        {monthlyLeft != null && purchasedLeft != null && (
          <CreditTracker monthlyLeft={monthlyLeft} purchasedLeft={purchasedLeft} purchaseUrl={purchaseUrl} standalone />
        )}
      </div>
    );
  }

  return (
    <div className={`uitraps-viewport-wrapper ${styles.viewportWrapper}`} data-theme={theme}>
      <div className={`uitraps-platform ${styles.platform}`} data-theme={theme}>
        {/* Tab row — always visible (even while an analysis is running) so the mode's two tabs
            stay present. A single-view mode (or none) renders no tabs, just a separator line. */}
        {/* Chat page: no tabs or line, just two buttons at the right. "+ New Chat" appears once a
            chat has begun (or from Recent chats, to start one); "Recent chats" opens past chats. On the
            start screen the buttons line up with the chat box's right edge (Steve, 2026-12-21). */}
        {chatPage && (
          <div className={`${styles.chatTopBar} ${view === 'chat' && isEmpty ? styles.chatTopBarStart : ''}`}>
            {(view === 'pastchats' || !isEmpty) && (
              <button type="button" className={styles.chatTopBtn}
                onClick={() => { unified.clearHistory(); setView('chat'); }}>
                + New Chat
              </button>
            )}
            <button type="button"
              className={`${styles.chatTopBtn} ${view === 'pastchats' ? styles.chatTopBtnActive : ''}`}
              aria-pressed={view === 'pastchats'}
              onClick={() => setView('pastchats')}>
              Recent Chats
            </button>
          </div>
        )}
        {/* Analyzer page: no tabs or line. "History" opens past analyses; from there,
            "Back to Analyzer" returns to the form (its fields are kept). */}
        {analyzerPage && view !== 'report' && (
          <div className={`${styles.chatTopBar} ${styles.analyzerTopBar}`}>
            {view === 'history' && (
              <button type="button" className={styles.chatTopBtn} onClick={() => setView('form')}>
                Back to Analyzer
              </button>
            )}
            <button type="button"
              className={`${styles.chatTopBtn} ${view === 'history' ? styles.chatTopBtnActive : ''}`}
              aria-pressed={view === 'history'}
              onClick={() => setView('history')}>
              Recent Analyses
            </button>
          </div>
        )}
        {showTabs && !chatPage && !analyzerPage && (
          <div className={styles.tabRow}>
            {tabs.map((t) => (
              <button
                key={t}
                type="button"
                className={`${styles.tab} ${activeTab === t ? styles.tabActive : ''}`}
                onClick={() => { if (view === 'report' && t === activeTab) return; setView(t); }}
              >
                {TAB_LABELS[t]}
              </button>
            ))}
            {/* Analyzer: remaining credits, right-justified in the tab row. (Hidden on Chat for now.) */}
            {creditTracker && view !== 'chat' && view !== 'pastchats' && (
              <div className={styles.compactTracker}>{creditTracker}</div>
            )}
            {/* Chat: "+ New chat", right-justified in the tab row. */}
            {(view === 'chat' || view === 'pastchats') && (
              <button type="button" className={styles.newChatBtn}
                onClick={() => { unified.clearHistory(); setView('chat'); }}>
                + New chat
              </button>
            )}
          </div>
        )}
        {/* Separator line when there is no tab row */}
        {!showTabs && !chatPage && !analyzerPage && <div className={styles.topBorderLine} />}
        {/* Sub-action rows — hidden while an analysis is running */}
        {!isFormAnalyzing && (
          <>
            {view === 'report' && (
              <div className={`${styles.reportActions} ${analyzerPage ? styles.reportActionsWide : ''}`}>
                {reportFromHistory ? (
                  <button className={styles.reportBtn} onClick={() => setView('history')}>
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                      <path d="M12 19V5M5 12l7-7 7 7" />
                    </svg>
                    Back to all
                  </button>
                ) : (
                  <button className={styles.reportBtn} onClick={() => { setActiveReport(null); setView('form'); requestAnimationFrame(() => formScrollRef.current?.scrollTo(0, 0)); }}>
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                      <path d="M12 19V5M5 12l7-7 7 7" />
                    </svg>
                    Back to analyzer
                  </button>
                )}
                <button
                  className={chatOpen ? styles.reportBtnActive : styles.reportBtn}
                  onClick={() => setChatOpen(o => !o)}
                >
                  Chat about results
                </button>
                {/* Analyzer page: "Recent Analyses" joins this row on a report (Steve, 2026-12-21). */}
                {analyzerPage && (
                  <button type="button" className={styles.reportBtn} onClick={() => setView('history')}>
                    Recent Analyses
                  </button>
                )}
              </div>
            )}
          </>
        )}

        {/* Form view — always mounted so field values survive navigation to other views */}
        <div style={{ display: view === 'form' ? 'contents' : 'none' }}>
          <>
            {isFormAnalyzing && (
              <div className={styles.overlayContainer} style={{
                ...(isEmbedded ? { minHeight: '500px' } : {}),
                // A growing list of live findings: start at the top (centering would push the
                // top out of reach) and scroll when it outgrows the window.
                ...(liveFindings.live ? { alignItems: 'flex-start', ...(isEmbedded ? {} : { overflowY: 'auto' as const }) } : {}),
              }}>
                <AnalysisProgress
                  elapsedTime={formElapsed.elapsedTime}
                  onCancel={() => { liveFindings.end(); setFormAnalysisPhase('idle'); formElapsed.reset(); }}
                  inputType={formFileCount > 1 ? 'multi_image' : 'single_image'}
                  fileCount={formFileCount}
                  live={liveFindings.live}
                />
              </div>
            )}
            <div ref={formScrollRef} style={{ display: isFormAnalyzing ? 'none' : 'flex', flexDirection: 'column', ...(isEmbedded ? { overflow: 'visible' } : { overflowY: 'auto', flex: 1 }), paddingTop: '24px' }}>
              {formError && (
                <div style={{ maxWidth: 900, margin: '0 auto 0', padding: '0 24px', width: '100%', boxSizing: 'border-box' }}>
                  <div style={{ background: '#fdecea', border: '1px solid #f5c6c6', color: '#c0392b', borderRadius: 8, padding: '12px 16px', fontSize: 13, marginBottom: 16 }}>
                    {formError}
                  </div>
                </div>
              )}
              <AnalyzerForm key={formKey} initialValues={prefillValues} onSubmit={handleFormSubmit} disabled={isFormAnalyzing} apiEndpoint={apiEndpoint} token={effectiveToken}
                aside={analyzerPage && monthlyLeft != null && purchasedLeft != null
                  ? <CreditTracker monthlyLeft={monthlyLeft} purchasedLeft={purchasedLeft} purchaseUrl={purchaseUrl} subtle />
                  : undefined} />
            </div>
          </>
        </div>

        {view === 'chat' && (
          isEmpty ? (
            <div className={styles.centeredLayout}>
              <div className={styles.chatHero}>
                <UnifiedInput
                centered
                variant="hero"
                placeholder="Describe an issue or ask a question..."
                inputText={unified.inputText}
                onInputTextChange={unified.setInputText}
                files={unified.files}
                onFilesChange={unified.setFiles}
                users={unified.users}
                onUsersChange={unified.setUsers}
                tasks={unified.tasks}
                onTasksChange={unified.setTasks}
                format={unified.format}
                onFormatChange={unified.setFormat}
                contentType={unified.contentType}
                onContentTypeChange={unified.setContentType}
                contextExpanded={unified.contextExpanded}
                onContextExpandedChange={unified.setContextExpanded}
                detectedMode={unified.detectedMode}
                isLoading={unified.isLoading}
                onSubmit={unified.submit}
                aboveRight={chatCredits}
              />
                <div className={styles.chatChips}>
                  {CHAT_SUGGESTIONS.map(q => (
                    <button key={q} type="button" className={styles.chatChip}
                      disabled={unified.isLoading}
                      onClick={() => { unified.setInputText(q); setPendingSuggestion(q); }}>
                      {q}
                    </button>
                  ))}
                </div>
                <p className={styles.chatDisclaimer}>The Chat Assistant is in beta and can make mistakes. Check important answers against the Trap Cards.</p>
              </div>
            </div>
          ) : (
            <>
              <ConversationPanel
                messages={unified.messages}
                isLoading={unified.isLoading}
                onWidgetChoice={unified.handleWidgetChoice}
              />
              <UnifiedInput
                inputText={unified.inputText}
                onInputTextChange={unified.setInputText}
                files={unified.files}
                onFilesChange={unified.setFiles}
                users={unified.users}
                onUsersChange={unified.setUsers}
                tasks={unified.tasks}
                onTasksChange={unified.setTasks}
                format={unified.format}
                onFormatChange={unified.setFormat}
                contentType={unified.contentType}
                onContentTypeChange={unified.setContentType}
                contextExpanded={unified.contextExpanded}
                onContextExpandedChange={unified.setContextExpanded}
                detectedMode={unified.detectedMode}
                isLoading={unified.isLoading}
                onSubmit={unified.submit}
                aboveRight={chatCredits}
              />
            </>
          )
        )}
        {view === 'history' && (
          <div style={{ display: 'flex', flexDirection: 'column', ...(isEmbedded ? { overflow: 'visible' } : { overflowY: 'auto', flex: 1 }) }}>
            <PastAnalyses
              onViewReport={handleViewHistoryReport}
              onReuseSettings={handleReuseSettings}
              onClose={() => setView('form')}
              token={effectiveToken || undefined}
              apiEndpoint={apiEndpoint}
            />
          </div>
        )}
        {view === 'pastchats' && (
          <div style={{ display: 'flex', flexDirection: 'column', ...(isEmbedded ? { overflow: 'visible' } : { overflowY: 'auto', flex: 1 }) }}>
            <PastChats
              token={effectiveToken || undefined}
              apiEndpoint={apiEndpoint}
              onOpenChat={handleOpenChat}
            />
          </div>
        )}
        {view === 'report' && activeReport && (
          <div className={styles.reportWithChat} style={isEmbedded ? { overflow: 'visible', height: 'auto' } : undefined}>
            <div className={styles.reportArea} style={isEmbedded ? { overflowY: 'visible' } : undefined}>
              <ReportViewer
                html={activeReport.html}
                markdown={activeReport.markdown}
                statistics={activeReport.statistics}
                showStatistics={true}
                showUsageInfo={false}
                isDark={theme === 'dark'}
                onContentLoaded={handleReportContentLoaded}
                fillWidth={analyzerPage}
              />
            </div>
            <div style={{ display: chatOpen ? undefined : 'none' }}>
              <ChatPanel
                apiEndpoint={apiEndpoint}
                apiKey={effectiveToken}
                reportMarkdown={activeReport.markdown || null}
                canRerun={!!activeReport.originalFiles?.length && !!activeReport.originalContext}
                onRerunAnalysis={handleRerunAnalysis}
              />
            </div>
          </div>
        )}
      </div>
    </div>
  );
};

export default App;
