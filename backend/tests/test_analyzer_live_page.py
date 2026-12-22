"""
The Trap Analyzer's link box takes a live web page (POST /api/ask with website_url).

  * The crawler service takes the screenshot; it's analyzed exactly like an uploaded screenshot
    (analyze_design → the current report).
  * A page that can't be opened (blocked, sign-in, down, busy) comes back as a plain message
    and nothing is charged; private addresses are refused before anything runs.
"""
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import app as app_module
from src import site_capture, url_safety
from src.auth.dependencies import get_current_user

import socket as _socket
_REAL_GETADDRINFO = _socket.getaddrinfo   # before any test fakes it

FORM = {"users": "Shoppers in Seattle", "tasks": "Find a used couch", "format": "Desktop web browser",
        "design_name": "Craigslist home"}


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("DEV_MODE", "true")              # no billing here (see test_shared_billing)
    monkeypatch.setattr(url_safety.socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))])
    monkeypatch.setattr(app_module, "save_analysis_report", lambda **k: None)
    monkeypatch.setattr(app_module, "_save_report_db", lambda *a, **k: None)
    app_module.app.dependency_overrides[get_current_user] = lambda: {"id": "106"}
    yield TestClient(app_module.app)
    app_module.app.dependency_overrides.pop(get_current_user, None)


def _fake_capture(tmp_path):
    shot = tmp_path / "page_1.png"
    shot.write_bytes(b"png")
    return lambda url, n, d: ([{"url": url, "title": "Home", "screenshot_path": str(shot)}], None)


def test_live_page_is_analyzed_like_a_screenshot(client, monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(site_capture, "capture_site", _fake_capture(tmp_path))

    class _Analyzer:
        def analyze_design(self, **k):
            seen.update(k)
            return {"html": "<p>current report</p>", "markdown": "# r", "statistics": {"total_issues": 3}}

    monkeypatch.setattr(app_module, "get_analyzer", lambda: _Analyzer())
    r = client.post("/api/ask", data={**FORM, "website_url": "https://www.craigslist.org"})
    assert r.status_code == 200, r.text
    assert r.json()["report_html"] == "<p>current report</p>"
    assert seen["design_file"].endswith("page_1.png")
    assert "Live web page: https://www.craigslist.org" in seen["user_context"]["extra_context"]
    assert seen["user_context"]["input_type"] == "screenshot"


def test_blocked_site_gives_a_plain_message(client, monkeypatch):
    def blocked(url, n, d):
        raise site_capture.CaptureProblem(site_capture.BLOCKED_MESSAGE.format(url=url))

    monkeypatch.setattr(site_capture, "capture_site", blocked)
    monkeypatch.setattr(app_module, "get_analyzer", lambda: pytest.fail("must not analyze"))
    r = client.post("/api/ask", data={**FORM, "website_url": "https://www.zillow.com"})
    assert r.status_code == 422
    assert "Nothing was charged" in r.json()["error"]
    assert "Upload screenshots" in r.json()["error"]


@pytest.mark.parametrize("url", ["http://localhost:8000", "http://postgres.railway.internal"])
def test_private_addresses_refused_before_anything_runs(client, monkeypatch, url):
    monkeypatch.setattr(site_capture, "capture_site", lambda *a: pytest.fail("must not crawl"))
    r = client.post("/api/ask", data={**FORM, "website_url": url})
    assert r.status_code == 400
    assert "public web pages" in r.json()["error"]


def test_website_url_is_a_new_optional_field():
    route = next(r for r in app_module.app.routes if getattr(r, "path", "") == "/api/ask")
    names = {p.name for p in route.dependant.body_params}
    assert {"website_url", "figma_url", "files", "message"} <= names


def test_charged_once_per_page_not_per_screen_found(monkeypatch):
    """A tall page may show several screens: it's still 1 page = 1 credit."""
    import asyncio
    from src import billing
    extra = []
    monkeypatch.setattr(app_module, "Session", lambda *a, **k: __import__("contextlib").nullcontext())
    monkeypatch.setattr(billing, "charge", lambda s, uid, n: extra.append(n) or (n, 7))
    monkeypatch.setattr(billing, "remaining_analyses", lambda s, uid: 7)

    @app_module._refund_ask_on_failure
    async def ok():
        state = app_module._ask_billing.get()
        state.update(user_id="106", screens=1, credits=1)
        state["allocations"].append({"monthly": 1})
        app_module._note_ask_screens(1)          # one page captured
        state["per_file"] = True
        app_module._note_ask_screens(14)         # the analysis found 14 screens on the long page
        return {"success": True}

    out = asyncio.run(ok())
    assert extra == [] and out["credits_used"] == 1


@pytest.mark.parametrize("url", ["https://example.com:abc", "https://example.com:99999",
                                 "https://ex..com", "https://" + "a" * 64 + ".com"])
def test_malformed_addresses_get_a_plain_message(client, monkeypatch, url):
    monkeypatch.setattr(site_capture, "capture_site", lambda *a: pytest.fail("must not crawl"))
    monkeypatch.setattr(url_safety.socket, "getaddrinfo", _REAL_GETADDRINFO)
    r = client.post("/api/ask", data={**FORM, "website_url": url})
    assert r.status_code == 400
    assert "Check the address" in r.json()["error"]


def test_address_without_https_is_completed(client, monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(site_capture, "capture_site",
                        lambda url, n, d: seen.update(url=url) or _fake_capture(tmp_path)(url, n, d))

    class _Analyzer:
        def analyze_design(self, **k):
            return {"html": "ok"}

    monkeypatch.setattr(app_module, "get_analyzer", lambda: _Analyzer())
    r = client.post("/api/ask", data={**FORM, "website_url": "www.craigslist.org"})
    assert r.status_code == 200, r.text
    assert seen["url"] == "https://www.craigslist.org"


@pytest.mark.parametrize("extra", [{"message": "what do you think?"},
                                   {"figma_url": "https://www.figma.com/design/a/b?node-id=1-2"}])
def test_web_page_with_something_else_is_refused_not_ignored(client, extra):
    r = client.post("/api/ask", data={**FORM, "website_url": "https://example.com", **extra})
    assert r.status_code == 400
    assert "not more than one" in r.json()["error"]


def test_web_page_with_files_is_refused(client):
    r = client.post("/api/ask", data={**FORM, "website_url": "https://example.com"},
                    files={"files": ("a.png", b"png", "image/png")})
    assert r.status_code == 400
    assert "not more than one" in r.json()["error"]


def test_only_a_few_may_wait_for_the_crawler(client, monkeypatch):
    monkeypatch.setattr(app_module, "_website_waiting", app_module._WEBSITE_MAX_WAITING)
    monkeypatch.setattr(site_capture, "capture_site", lambda *a: pytest.fail("must not crawl"))
    r = client.post("/api/ask", data={**FORM, "website_url": "https://example.com"})
    assert r.status_code == 503
    assert "try again in a few minutes" in r.json()["error"]


def test_long_page_is_analyzed_in_readable_sections(client, monkeypatch, tmp_path):
    from PIL import Image
    tall = tmp_path / "page_1.png"
    Image.new("RGB", (1440, 9000), "white").save(tall)
    seen = {}

    def capture(url, n, d):
        page = {"url": url, "title": "Home", "screenshot_path": str(tall)}
        page["section_paths"], page["cut_short"] = site_capture.cut_into_sections(str(tall))
        return [page], None

    monkeypatch.setattr(site_capture, "capture_site", capture)

    class _Analyzer:
        def analyze_design(self, **k):
            seen.update(k)
            return {"html": "ok"}

    monkeypatch.setattr(app_module, "get_analyzer", lambda: _Analyzer())
    r = client.post("/api/ask", data={**FORM, "website_url": "https://example.com"})
    assert r.status_code == 200, r.text
    files = [seen["design_file"]] + list(seen["additional_design_files"] or [])
    assert len(files) == 6                     # 9000 px → 6 sections of ≤1800 px (80 px overlap)
    assert all(Image.open(f).size[1] <= 1800 for f in files)
    assert "consecutive sections of ONE long web page" in seen["user_context"]["extra_context"]


def test_sections_cap_and_short_pages(tmp_path):
    from PIL import Image
    short = tmp_path / "s.png"
    Image.new("RGB", (1440, 1900), "white").save(short)
    assert site_capture.cut_into_sections(str(short)) == ([str(short)], False)
    huge = tmp_path / "h.png"
    Image.new("RGB", (1440, 20000), "white").save(huge)
    paths, cut_short = site_capture.cut_into_sections(str(huge))
    assert len(paths) == site_capture.MAX_SECTIONS and cut_short
