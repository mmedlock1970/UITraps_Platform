"""
Upload links for the connector (MCP).

A screenshot pasted into a Claude chat can be seen by Claude but cannot be passed to a connector
tool. So the connector hands the user a private link: they drop their screenshots (or one PDF) on
that page, go back to Claude and say "done", and the connector analyzes what they uploaded.

  get_upload_link (MCP tool)  -> create(owner) -> link https://<backend>/upload/<id>
  GET  /upload/<id>           -> the drop page (app.py)
  POST /upload/<id>           -> add(id, files) (app.py; no sign-in: the id is the secret)
  analyze_uploaded (MCP tool) -> take(id, owner) -> the files, then forgotten

Kept in memory only (one server process), for UPLOAD_LINK_MINUTES. The id is a long random
secret, and only the connector user who made the link can analyze what was dropped on it.
Nothing is stored after the analysis: take() removes the files.
"""

import secrets
import threading
import time
from typing import Optional

UPLOAD_LINK_MINUTES = 30
MAX_IMAGES = 20
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PDF_BYTES = 50 * 1024 * 1024
MAX_LINKS_PER_OWNER = 10          # open links per connector user at once

_lock = threading.Lock()
_links: dict = {}   # id -> {"owner", "expires", "files": [(name, kind, bytes)]}


def _purge(now: float) -> None:
    for k in [k for k, v in _links.items() if v["expires"] < now]:
        del _links[k]


def create(owner: str) -> str:
    """A new, empty upload link for this connector user. Returns its id."""
    now = time.time()
    with _lock:
        _purge(now)
        mine = sorted((v["expires"], k) for k, v in _links.items() if v["owner"] == owner)
        while len(mine) >= MAX_LINKS_PER_OWNER:          # drop the oldest
            del _links[mine.pop(0)[1]]
        link_id = secrets.token_urlsafe(24)
        _links[link_id] = {"owner": owner, "expires": now + UPLOAD_LINK_MINUTES * 60, "files": []}
        return link_id


def exists(link_id: str) -> bool:
    with _lock:
        _purge(time.time())
        return link_id in _links


def add(link_id: str, files: list) -> tuple[bool, str]:
    """Replace what's on the link with these files: [(name, kind, bytes)], kind 'image' or 'pdf'.
    Either up to MAX_IMAGES images, or one PDF. Returns (ok, message)."""
    images = [f for f in files if f[1] == "image"]
    pdfs = [f for f in files if f[1] == "pdf"]
    if not files:
        return False, "Choose at least one screenshot or PDF."
    if pdfs and (len(pdfs) > 1 or images):
        return False, "Upload either screenshots or one PDF, not both."
    if len(images) > MAX_IMAGES:
        return False, f"Upload at most {MAX_IMAGES} screenshots."
    for name, kind, data in files:
        limit = MAX_PDF_BYTES if kind == "pdf" else MAX_IMAGE_BYTES
        if len(data) > limit:
            return False, f"{name} is too large (max {limit // (1024 * 1024)}MB)."
    with _lock:
        _purge(time.time())
        link = _links.get(link_id)
        if link is None:
            return False, "This upload link has expired. Ask Claude for a new one."
        link["files"] = list(files)
    return True, "ok"


def take(link_id: str, owner: str) -> tuple[Optional[list], str]:
    """The files on this link, for its owner, removed from memory. (None, reason) otherwise."""
    with _lock:
        _purge(time.time())
        link = _links.get(link_id)
        if link is None or link["owner"] != owner:
            return None, "That upload link has expired or isn't yours. Ask for a new upload link."
        if not link["files"]:
            return None, ("Nothing has been uploaded to that link yet. Open the link, drop the "
                          "screenshots or PDF there, then try again.")
        files = link["files"]
        del _links[link_id]
        return files, "ok"


def _reset_for_tests() -> None:
    with _lock:
        _links.clear()
