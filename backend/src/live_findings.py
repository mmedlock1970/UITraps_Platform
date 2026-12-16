"""
Live findings: show an analysis's findings while it runs (Steve, 2026-12-16).

How it works
  - The browser makes up a random progress id, sends it with /api/ask, and polls
    GET /api/live/{id} while the analysis runs. The /api/ask response itself is unchanged, so a
    browser that can't poll still gets the report exactly as before.
  - The analyzer already streams every model call. While a screen-checking pass streams, the
    structured answer arrives as JSON text; FindingsStreamParser pulls out each finding the
    moment its object is complete and records it here.
  - Only the close-look passes (and the single pass of a one-call analysis) feed live findings.
    The whole-flow pass looks at the same screens, so feeding it too would show duplicates; its
    findings appear in the final, merged report.
  - Kept in memory for 30 minutes. Live findings are a preview: the final report is the record.

Switch: LIVE_FINDINGS = off | test (default) | on. "test": only browsers that ask (?live=1);
"on": everyone; "off": ignored entirely (the kill switch, no redeploy needed).
"""
from __future__ import annotations

import contextvars
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

TTL_SECONDS = 30 * 60
MAX_ENTRIES = 500
MAX_FINDINGS = 200
_ID_RE = re.compile(r"^[A-Za-z0-9-]{20,64}$")
BUCKETS = {"critical_issues": "critical", "moderate_issues": "moderate", "minor_issues": "minor"}

# (progress id, screen offset) for the model call now running, or None when this call's findings
# should not be shown live. Set per pass (close-look group or single pass), never per request.
LIVE_TARGET: contextvars.ContextVar = contextvars.ContextVar("uitraps_live_target", default=None)
# The progress id of the analysis this request is running (set by /api/ask).
CURRENT_ID: contextvars.ContextVar = contextvars.ContextVar("uitraps_live_id", default=None)

_lock = threading.Lock()
_store: Dict[str, Dict[str, Any]] = {}


def mode() -> str:
    m = os.environ.get("LIVE_FINDINGS", "test").strip().lower()
    return m if m in ("off", "test", "on") else "test"


def valid_id(pid: Optional[str]) -> bool:
    return bool(pid) and bool(_ID_RE.match(pid))


def _prune(now: float) -> None:
    for k in [k for k, v in _store.items() if now - v["created"] > TTL_SECONDS]:
        _store.pop(k, None)
    if len(_store) > MAX_ENTRIES:
        for k, _ in sorted(_store.items(), key=lambda kv: kv[1]["created"])[: len(_store) - MAX_ENTRIES]:
            _store.pop(k, None)


def start(pid: str, user_id: Optional[str]) -> bool:
    """Begin recording for this progress id. False (and nothing recorded) when switched off,
    the id is malformed, or the id is already in use."""
    if mode() == "off" or not valid_id(pid):
        return False
    now = time.time()
    with _lock:
        _prune(now)
        if pid in _store:
            return False
        _store[pid] = {"created": now, "user_id": str(user_id) if user_id else None,
                       "phase": "analyzing", "screens_total": None, "findings": [], "seen": set()}
    return True


def _update(pid: Optional[str], fn) -> None:
    if not pid:
        return
    with _lock:
        e = _store.get(pid)
        if e is not None:
            fn(e)


def set_screens(pid: Optional[str], n: int) -> None:
    _update(pid, lambda e: e.__setitem__("screens_total", int(n)))


def set_phase(pid: Optional[str], phase: str) -> None:
    _update(pid, lambda e: e.__setitem__("phase", phase))


def add_finding(pid: Optional[str], bucket: str, item: Dict[str, Any], screen_offset: int = 0) -> None:
    if not isinstance(item, dict):
        return
    trap = str(item.get("trap_name") or "").strip()
    headline = str(item.get("headline") or item.get("problem") or "").strip()
    if not trap or not headline:
        return
    screen = None
    regions = item.get("regions")
    if isinstance(regions, list) and regions and isinstance(regions[0], dict):
        try:
            screen = max(0, int(regions[0].get("screen_index", 0) or 0)) + int(screen_offset)
        except (TypeError, ValueError):
            screen = None
    f = {"severity": BUCKETS.get(bucket, "minor"), "trap_name": trap,
         "headline": headline[:400], "screen_index": screen}

    def _add(e):
        key = (trap.lower(), headline.lower()[:120])
        if key in e["seen"] or len(e["findings"]) >= MAX_FINDINGS:
            return
        e["seen"].add(key)
        e["findings"].append(f)
    _update(pid, _add)


def snapshot(pid: str) -> Optional[Dict[str, Any]]:
    with _lock:
        e = _store.get(pid)
        if e is None:
            return None
        return {"user_id": e["user_id"], "phase": e["phase"], "screens_total": e["screens_total"],
                "findings": [dict(f) for f in e["findings"]]}


def _reset_for_tests() -> None:
    with _lock:
        _store.clear()


class FindingsStreamParser:
    """Incrementally scans the JSON text of the structured answer and returns each finding
    object of critical_issues / moderate_issues / minor_issues once it is complete."""

    def __init__(self) -> None:
        self.buf = ""
        self.pos = 0
        self.stack: List[str] = []     # 'o' / 'a'
        self.keys: List[Optional[str]] = []
        self.in_str = False
        self.esc = False
        self.str_start = 0
        self.last_str: Optional[str] = None
        self.pending_key: Optional[str] = None
        self.item_start: Optional[int] = None
        self.failed = False

    def feed(self, text: str) -> List[Tuple[str, Dict[str, Any]]]:
        out: List[Tuple[str, Dict[str, Any]]] = []
        if self.failed or not text:
            return out
        self.buf += text
        try:
            self._scan(out)
        except Exception:
            self.failed = True      # never let a parsing surprise touch the analysis itself
        return out

    def _in_bucket_array(self) -> bool:
        return len(self.stack) == 2 and self.stack[1] == "a" and self.keys[1] in BUCKETS

    def _scan(self, out) -> None:
        b = self.buf
        i = self.pos
        n = len(b)
        while i < n:
            c = b[i]
            if self.in_str:
                if self.esc:
                    self.esc = False
                elif c == "\\":
                    self.esc = True
                elif c == '"':
                    self.in_str = False
                    self.last_str = b[self.str_start:i]
            elif c == '"':
                self.in_str = True
                self.str_start = i + 1
            elif c == ":":
                if self.stack and self.stack[-1] == "o":
                    self.pending_key = self.last_str
            elif c == ",":
                self.pending_key = None
            elif c in "{[":
                if c == "{" and self._in_bucket_array():
                    self.item_start = i
                key = self.pending_key if (self.stack and self.stack[-1] == "o") else None
                self.stack.append("o" if c == "{" else "a")
                self.keys.append(key)
                self.pending_key = None
            elif c in "}]":
                if self.stack:
                    self.stack.pop()
                    self.keys.pop()
                if c == "}" and self.item_start is not None and self._in_bucket_array():
                    try:
                        obj = json.loads(b[self.item_start:i + 1])
                        out.append((self.keys[1], obj))
                    except ValueError:
                        pass
                    self.item_start = None
            i += 1
        self.pos = n
