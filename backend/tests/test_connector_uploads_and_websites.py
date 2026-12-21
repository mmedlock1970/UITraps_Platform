"""Connector: screenshots pasted in a chat go through an upload link; live pages via analyze_website."""

import io
import socket

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import app as app_module
from src import mcp_server, upload_links, url_safety
from src.mcp_context import mcp_api_key


@pytest.fixture(autouse=True)
def _fresh():
    upload_links._reset_for_tests()
    yield
    upload_links._reset_for_tests()


def _as(cred, fn, *a, **k):
    tok = mcp_api_key.set(cred)
    try:
        return fn(*a, **k)
    finally:
        mcp_api_key.reset(tok)


def _png_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (30, 20), "white").save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def no_charge(monkeypatch):
    """Pretend the caller is a plain credential and billing always allows (nothing touches the DB)."""
    monkeypatch.setattr(mcp_server, "_subscriber_id", lambda: None)
    monkeypatch.setattr(mcp_server, "_precheck", lambda *a, **k: (True, ""))
    monkeypatch.setattr(mcp_server, "_commit", lambda *a, **k: {"credits_used": 1, "credits_remaining": 4})


# ── Upload links ──────────────────────────────────────────────────────────────

def test_upload_link_round_trip(no_charge, monkeypatch):
    seen = {}

    class _Multi:
        def analyze_images(self, paths, ctx):
            seen["paths"] = list(paths)
            return {"markdown": "# report", "html": "<p>r</p>", "statistics": {}, "frame_count": len(paths)}

    monkeypatch.setattr(mcp_server, "_get_multi_analyzer", lambda: _Multi())
    import src.credits as credits
    monkeypatch.setattr(credits, "screens_for_image_path", lambda p: 1)

    link = _as("key-A", mcp_server.get_upload_link)
    assert link["upload_url"].endswith("/upload/" + link["upload_id"])

    client = TestClient(app_module.app)
    assert client.get(f"/upload/{link['upload_id']}").status_code == 200
    r = client.post(f"/upload/{link['upload_id']}",
                    files=[("files", ("a.png", _png_bytes(), "image/png")),
                           ("files", ("b.png", _png_bytes(), "image/png"))])
    assert r.status_code == 200 and r.json()["count"] == 2

    # Someone else can't use it; the owner can, once.
    assert "error" in _as("key-B", mcp_server.analyze_uploaded, link["upload_id"], "u", "t")
    out = _as("key-A", mcp_server.analyze_uploaded, link["upload_id"], "u", "t")
    assert out["report_markdown"] == "# report" and len(seen["paths"]) == 2
    assert "error" in _as("key-A", mcp_server.analyze_uploaded, link["upload_id"], "u", "t")


def test_nothing_uploaded_yet_says_so(no_charge):
    link = _as("key-A", mcp_server.get_upload_link)
    out = _as("key-A", mcp_server.analyze_uploaded, link["upload_id"], "u", "t")
    assert "Nothing has been uploaded" in out["error"]


def test_upload_page_rejects_unknown_links_and_bad_files(no_charge):
    client = TestClient(app_module.app)
    assert client.get("/upload/not-a-real-link").status_code == 404
    link = _as("key-A", mcp_server.get_upload_link)
    r = client.post(f"/upload/{link['upload_id']}", files=[("files", ("notes.txt", b"hi", "text/plain"))])
    assert r.status_code == 400
    r = client.post(f"/upload/{link['upload_id']}",
                    files=[("files", ("a.pdf", b"%PDF-1.4", "application/pdf")),
                           ("files", ("b.png", _png_bytes(), "image/png"))])
    assert r.status_code == 400   # screenshots or one PDF, not both


def test_links_expire(monkeypatch):
    link_id = upload_links.create("key-A")
    import time
    real = time.time
    monkeypatch.setattr(upload_links.time, "time", lambda: real() + upload_links.UPLOAD_LINK_MINUTES * 60 + 1)
    assert not upload_links.exists(link_id)


# ── Live web pages ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("url", [
    "http://localhost:8000/", "http://127.0.0.1/", "http://10.0.0.5/", "http://169.254.169.254/latest",
    "http://postgres.railway.internal:5432/", "ftp://example.com/", "not a url",
])
def test_private_or_odd_addresses_refused(url):
    assert url_safety.problem_with(url)


def test_public_address_allowed(monkeypatch):
    monkeypatch.setattr(url_safety.socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, 0, 0, "", ("93.184.216.34", 443))])
    assert url_safety.problem_with("https://example.com/page") is None


def test_analyze_website_refuses_internal_address_before_anything_runs(no_charge):
    out = _as("key-A", mcp_server.analyze_website, "http://postgres.railway.internal/", "u", "t")
    assert "public" in out["error"].lower()
