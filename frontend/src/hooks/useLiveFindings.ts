import { useCallback, useEffect, useRef, useState } from 'react';
import { getCapabilities, getLiveFindings } from '../api/client';
import { LiveSnapshot } from '../api/types';

const POLL_MS = 2000;

/** Whether this page shows live findings: ?live=1 / ?live=0 override; otherwise the server's
 *  LIVE_FINDINGS switch decides ("on" = everyone). "off" on the server always wins. */
export function liveFindingsWanted(serverMode?: string): boolean {
  if (serverMode === 'off') return false;
  const p = new URLSearchParams(window.location.search).get('live');
  if (p === '0') return false;
  if (p === '1') return true;
  return serverMode === 'on';
}

function newProgressId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  const b = new Uint8Array(16);
  crypto.getRandomValues(b);
  return Array.from(b, x => x.toString(16).padStart(2, '0')).join('').replace(
    /^(.{8})(.{4})(.{4})(.{4})(.{12})$/, '$1-$2-$3-$4-$5');
}

/** Polls the findings an analysis has produced so far. begin() returns the progress id to send
 *  with the analysis (undefined when live findings are off); end() stops polling. If polling
 *  fails, the analysis is unaffected: the report still arrives as before. */
export function useLiveFindings(apiEndpoint: string, token: string) {
  const [live, setLive] = useState<LiveSnapshot | null>(null);
  const [serverMode, setServerMode] = useState<string | undefined>(undefined);
  const timer = useRef<number | null>(null);
  const inFlight = useRef(false);

  useEffect(() => {
    let cancelled = false;
    getCapabilities(apiEndpoint)
      .then(c => { if (!cancelled) setServerMode(c.live_findings); })
      .catch(() => { /* no capabilities: only ?live=1 turns it on */ });
    return () => { cancelled = true; };
  }, [apiEndpoint]);

  const end = useCallback(() => {
    if (timer.current !== null) window.clearInterval(timer.current);
    timer.current = null;
    inFlight.current = false;
    setLive(null);
  }, []);

  const begin = useCallback((): string | undefined => {
    end();
    if (!liveFindingsWanted(serverMode)) return undefined;
    const id = newProgressId();
    setLive({ phase: 'analyzing', screens_total: null, findings: [] });
    timer.current = window.setInterval(() => {
      if (inFlight.current) return;
      inFlight.current = true;
      getLiveFindings(apiEndpoint, token, id)
        .then(s => { if (s && timer.current !== null) setLive(s); })
        .catch(() => { /* try again next tick */ })
        .finally(() => { inFlight.current = false; });
    }, POLL_MS);
    return id;
  }, [apiEndpoint, token, serverMode, end]);

  useEffect(() => end, [end]);

  return { live, begin, end };
}
