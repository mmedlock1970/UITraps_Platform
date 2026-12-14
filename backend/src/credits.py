"""
How many credits an analysis or chat costs: the "rule of 10".

  1 credit = an analysis of up to 10 screens, or a chat's turns 11-20 (and each 10 after);
  a chat's first 10 turns are free.

Screens are counted by SIZE, not by file (a tall Figma frame or a PDF page can hold a whole flow),
read from the file itself with no AI involved, and always rounded in the customer's favour:

  - Figma frames and PDF pages (sizes are at 1x):  width x height / 4,000,000, rounded down, min 1.
    1920 x 1080 -> 1 screen; 1440 x 6000 -> 2 screens; a normal PDF page -> 1 screen.
  - Uploaded images (screenshots): width x height / 16,000,000, rounded down, min 1.
    We can't tell whether a screenshot was taken at 1x or 2x, so we assume 2x (4x the pixels),
    which can only make it count as FEWER screens.

Screens are added up across everything in the request; credits = total / 10, rounded up.
The guiding rule: never charge more credits than a customer would reasonably expect.
"""

import io
import math
from typing import Iterable, Optional

SCREENS_PER_CREDIT = 10
PIXELS_PER_SCREEN_1X = 4_000_000          # Figma frames, PDF pages
PIXELS_PER_SCREEN_UPLOAD = 16_000_000     # uploaded images, assumed 2x
FREE_CHAT_TURNS = 10
CHAT_TURNS_PER_CREDIT = 10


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
    """1 credit per 10 screens, rounded up; at least 1."""
    return max(1, math.ceil(max(1, int(screens)) / SCREENS_PER_CREDIT))


def chat_turn_credit(turn_number: int) -> int:
    """Credits due for this chat turn (1-based). Turns 1-10 are free; turn 11 opens the first paid
    block of 10 (covering 11-20), turn 21 the next, and so on. Charged once per block."""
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
