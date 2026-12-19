"""
Screen counts shown before an analysis runs — and the price they set.

When a signed-in user adds a PDF or a Figma frame link, the page asks POST /api/count-screens. We
find the screens (the same finder the analysis uses, src/screen_groups.py, whose answers are cached
so the analysis doesn't ask again), show "11 screens · 2 credits", and keep a record here. If the
analysis then arrives with that record's id, for the same user and the same design, it is charged
exactly the credits shown (Steve, 2026-12-19: the price you see is the price you pay).

Records live in memory for an hour (one Railway replica). An unknown or expired id simply falls back
to the normal rule: charge by the screens the analysis finds.
"""

import hashlib
import threading
import time
import uuid
from typing import Dict, Optional

RECORD_SECONDS = 3600
MAX_RECORDS = 2000
COUNTS_PER_USER_PER_HOUR = 30   # each count costs us about 1 cent per page; stops a loop

_records: Dict[str, dict] = {}
_recent: Dict[str, list] = {}
_lock = threading.Lock()


def pdf_key(data: bytes) -> str:
    return "pdf:" + hashlib.sha256(data or b"").hexdigest()


def figma_key(url: str) -> str:
    return "figma:" + (url or "").strip()


def allow(user_id: str) -> bool:
    """True if this user may run another count now (at most COUNTS_PER_USER_PER_HOUR an hour)."""
    now = time.time()
    with _lock:
        times = [t for t in _recent.get(str(user_id), []) if now - t < 3600]
        if len(times) >= COUNTS_PER_USER_PER_HOUR:
            _recent[str(user_id)] = times
            return False
        times.append(now)
        _recent[str(user_id)] = times
        return True


def record(user_id: str, key: str, screens: int) -> str:
    """Keep a count; returns its id."""
    count_id = uuid.uuid4().hex
    now = time.time()
    with _lock:
        for k in [k for k, r in _records.items() if now - r["at"] >= RECORD_SECONDS]:
            del _records[k]
        if len(_records) >= MAX_RECORDS:
            del _records[min(_records, key=lambda k: _records[k]["at"])]
        _records[count_id] = {"user_id": str(user_id), "key": key, "screens": int(screens), "at": now}
    return count_id


def screens_for(count_id: Optional[str], user_id: str, key: str) -> Optional[int]:
    """The screens counted for this user and this design under `count_id`, or None."""
    if not count_id:
        return None
    with _lock:
        r = _records.get(count_id)
        if not r or time.time() - r["at"] >= RECORD_SECONDS:
            return None
        if r["user_id"] != str(user_id) or r["key"] != key:
            return None
        return r["screens"]


def _reset_for_tests() -> None:
    with _lock:
        _records.clear()
        _recent.clear()
