"""
How many credits an analysis or chat costs.

  Customer rule (Steve, 2026-12-14, cut from 20 to 10 to reduce costs) — one credit =
    - an analysis of up to 10 screenshots (uploads of up to 20 are allowed; 11-20 = 2 credits), or
    - an analysis of one PDF or one Figma frame showing up to 10 screens (more screens, more
      credits: 1 per 1-10 screens found), or
    - 10 questions (chat or connector), from the first — no free turns.
  Screenshots are billed per FILE, however many screens each shows.

Screens are found by the analyzer (src/screen_groups.py); the bill settles to that count. Before an
analysis runs, a provisional count comes from SIZE, read from the file with no AI involved, always
rounded in the customer's favour:

  - Figma frames and PDF pages (sizes are at 1x):  width x height / 4,000,000, rounded down, min 1.
  - Uploaded images: width x height / 16,000,000, rounded down, min 1 (assumes a 2x screenshot).

The guiding rule: never charge more credits than a customer would reasonably expect.
"""

import io
import math
from typing import Iterable, Optional

SCREENS_PER_CREDIT = 10   # Steve 2026-12-14: 1 credit per 1-10 screens found in a PDF or Figma frame
PIXELS_PER_SCREEN_1X = 4_000_000          # Figma frames, PDF pages
PIXELS_PER_SCREEN_UPLOAD = 16_000_000     # uploaded images, assumed 2x
FREE_CHAT_TURNS = 0   # no free turns (Steve, 2026-12-14); kept for anything importing it
CHAT_TURNS_PER_CREDIT = 10   # Steve 2026-12-14: 10 questions = 1 credit
IMAGE_FILES_PER_CREDIT = 10  # Steve 2026-12-14: up to 10 screenshots = 1 credit


def screens_for_size(width: float, height: float, pixels_per_screen: int = PIXELS_PER_SCREEN_1X) -> int:
    """Screens in one frame/page/image of this size: area / pixels_per_screen, rounded down, min 1."""
    try:
        area = float(width) * float(height)
    except (TypeError, ValueError):
        return 1
    if area <= 0:
        return 1
    return max(1, int(area // pixels_per_screen))


def screens_for_image_bytes(data: bytes) -> int:
    """Screens in an uploaded image (assumed 2x). Unreadable -> 1."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as img:
            w, h = img.size
    except Exception:
        return 1
    return screens_for_size(w, h, PIXELS_PER_SCREEN_UPLOAD)


def screens_for_image_path(path: str) -> int:
    try:
        with open(path, "rb") as f:
            return screens_for_image_bytes(f.read())
    except OSError:
        return 1


def screens_for_pdf_bytes(data: bytes, max_pages: Optional[int] = None) -> int:
    """Screens across a PDF's pages (page sizes in points = 1x). Only the pages that will be
    analyzed count (max_pages). Unreadable -> 1 per page we can't measure, min 1."""
    try:
        import fitz  # PyMuPDF
        with fitz.open(stream=data, filetype="pdf") as doc:
            n = doc.page_count if max_pages is None else min(doc.page_count, max_pages)
            total = sum(screens_for_size(doc[i].rect.width, doc[i].rect.height) for i in range(n))
            return max(1, total)
    except Exception:
        return 1


def screens_for_pdf_path(path: str, max_pages: Optional[int] = None) -> int:
    try:
        with open(path, "rb") as f:
            return screens_for_pdf_bytes(f.read(), max_pages)
    except OSError:
        return 1


def screens_for_figma_frames(frames: Iterable[dict]) -> int:
    """Screens across exported Figma frames, from the frame sizes Figma reports (1x)."""
    total = 0
    for fr in frames or []:
        w = fr.get("width")
        h = fr.get("height")
        box = fr.get("absoluteBoundingBox") or fr.get("bounds") or {}
        w = w if w is not None else box.get("width")
        h = h if h is not None else box.get("height")
        total += screens_for_size(w, h) if w and h else 1
    return max(1, total)


def credits_for_screens(screens: int) -> int:
    """1 credit per 1–10 screens, rounded up; at least 1."""
    return max(1, math.ceil(max(1, int(screens)) / SCREENS_PER_CREDIT))


def credits_for_image_files(files: int) -> int:
    """Uploaded screenshots: 1 credit per 1-10 files, however many screens they show. Min 1."""
    try:
        n = int(files)
    except (TypeError, ValueError):
        n = 1
    return max(1, math.ceil(max(1, n) / IMAGE_FILES_PER_CREDIT))


def is_image_upload(filename: str, content_type: str = "") -> bool:
    """True for an uploaded still image (PNG, JPG, WebP, GIF, ...), not a PDF or video."""
    ct = (content_type or "").lower()
    if ct == "application/pdf" or (filename or "").lower().endswith(".pdf"):
        return False   # a PDF is billed by the screens found, whatever its label says
    if ct.startswith("image/"):
        return True
    return (filename or "").lower().rsplit(".", 1)[-1] in ("png", "jpg", "jpeg", "webp", "gif", "bmp", "tif", "tiff")


def chat_turn_credit(turn_number: int) -> int:
    """Credits due for this chat turn (1-based). Turn 1 opens the first block of 10 (covering
    turns 1-10), turn 11 the next, and so on. Charged once per block, when it opens."""
    if turn_number <= FREE_CHAT_TURNS:
        return 0
    return 1 if (turn_number - FREE_CHAT_TURNS - 1) % CHAT_TURNS_PER_CREDIT == 0 else 0


def count_user_turns(history) -> int:
    """How many user messages a client-sent conversation history already contains."""
    n = 0
    for m in history or []:
        if isinstance(m, dict) and str(m.get("role", "")).lower() == "user":
            n += 1
    return n
