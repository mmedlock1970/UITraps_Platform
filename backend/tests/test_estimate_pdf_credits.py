"""The PDF estimate shown next to Run uses the credit rule: 1 credit per 1-10 screens (one per page)."""
import pytest
from fastapi.testclient import TestClient

fitz = pytest.importorskip("fitz")
import app as app_module


def _pdf(pages: int) -> bytes:
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page()
    data = doc.tobytes()
    doc.close()
    return data


@pytest.mark.parametrize("pages,credits", [(1, 1), (10, 1), (15, 2)])
def test_estimate_pdf_credits(pages, credits):
    r = TestClient(app_module.app).post("/estimate-pdf", files={"file": ("d.pdf", _pdf(pages), "application/pdf")})
    assert r.status_code == 200
    est = r.json()["cost_estimate"]
    assert est["credits"] == credits
    assert "1 credit per 1–10 screens" in est["description"]
