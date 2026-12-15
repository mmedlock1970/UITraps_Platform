"""The rule of 10 (src/credits.py): screens by size, always rounded in the customer's favour."""
import io

from src import credits as c


def test_screen_examples_from_the_rule():
    assert c.screens_for_size(1920, 1080) == 1
    assert c.screens_for_size(1440, 6000) == 2
    assert c.screens_for_size(612, 792) == 1          # a normal PDF page
    assert c.screens_for_size(0, 0) == 1              # unknown size: minimum 1
    assert c.screens_for_size(None, 500) == 1


def test_uploaded_images_assume_2x():
    assert c.screens_for_size(1170, 2532, c.PIXELS_PER_SCREEN_UPLOAD) == 1   # phone screenshot
    assert c.screens_for_size(2880, 12000, c.PIXELS_PER_SCREEN_UPLOAD) == 2  # long Mac capture
    assert c.screens_for_size(1440, 6000, c.PIXELS_PER_SCREEN_UPLOAD) == 1   # same page at 1x


def test_image_bytes_are_measured_without_ai():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (2880, 12000)).save(buf, format="PNG")
    assert c.screens_for_image_bytes(buf.getvalue()) == 2
    assert c.screens_for_image_bytes(b"not an image") == 1


def test_pdf_pages_counted_at_1x():
    import pytest
    fitz = pytest.importorskip("fitz")  # PyMuPDF; installed on the server
    doc = fitz.open()
    doc.new_page(width=612, height=792)
    doc.new_page(width=1440, height=6000)
    data = doc.tobytes()
    assert c.screens_for_pdf_bytes(data) == 3
    assert c.screens_for_pdf_bytes(data, max_pages=1) == 1


def test_figma_frames():
    frames = [{"width": 1920, "height": 1080}, {"width": 1440, "height": 6000}, {"width": 0, "height": 0}]
    assert c.screens_for_figma_frames(frames) == 4


def test_credits_round_up_per_20_screens():
    # 1 credit per 1–20 screens (Steve, 2026-12-14): a full upload of 20 related image files = 1 credit.
    assert [c.credits_for_screens(n) for n in (1, 10, 20, 21, 40, 41)] == [1, 1, 1, 2, 2, 3]


def test_chat_1_credit_per_1_to_20_turns_no_free_turns():
    due = [c.chat_turn_credit(n) for n in range(1, 62)]
    assert due[0] == 1 and sum(due[:20]) == 1         # turns 1-20: one credit, at turn 1
    assert due[20] == 1 and sum(due[20:40]) == 1      # turns 21-40: one credit, at turn 21
    assert due[40] == 1 and sum(due[40:60]) == 1      # turns 41-60: one credit, at turn 41


def test_image_files_1_credit_per_1_to_20_files_whatever_they_show():
    assert [c.credits_for_image_files(n) for n in (0, 1, 20, 21, 40)] == [1, 1, 1, 2, 2]
    assert c.is_image_upload("flow.PNG") and c.is_image_upload("x", "image/jpeg")
    assert not c.is_image_upload("deck.pdf", "application/pdf") and not c.is_image_upload("clip.mp4", "video/mp4")
    assert c.count_user_turns([{"role": "user"}, {"role": "assistant"}, {"role": "user"}]) == 2
