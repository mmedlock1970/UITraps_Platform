"""
The separate crawler service (crawler_app.py) and the main tool's side of it (src/site_capture.py).

  * The service answers only the main tool (shared secret), refuses private addresses, and runs one
    crawl at a time — others wait, then get "busy".
  * The main tool turns block screens / error pages into "nothing charged" messages, and rebuilds
    the site map the service sends.
  * The browser's request guard refuses private addresses.
"""

import asyncio
import base64
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient

import crawler_app
from src import site_capture, url_safety
from src.navigation_graph import NavigationGraph, NavigationElement

PNG = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()


@pytest.fixture
def public_dns(monkeypatch):
    """Every name resolves to a public address (no real DNS in tests)."""
    monkeypatch.setattr(url_safety.socket, "getaddrinfo",
                        lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 0))])
    url_safety.host_is_public.cache_clear()
    yield
    url_safety.host_is_public.cache_clear()


@pytest.fixture
def service(monkeypatch, public_dns):
    monkeypatch.setenv("CRAWLER_SECRET", "s3cret")
    crawler_app._one_at_a_time = asyncio.Semaphore(1)
    monkeypatch.setattr(crawler_app, "_run_crawl", lambda req: {
        "pages": [{"url": req.url, "title": "Home", "http_status": 200, "had_errors": False,
                   "screenshot_base64": PNG}],
        "navigation_graph": None})
    return TestClient(crawler_app.app)


# ── The service ──────────────────────────────────────────────────────────────

def test_service_refuses_callers_without_the_secret(service):
    assert service.post("/crawl", json={"url": "https://example.com"}).status_code == 401
    assert service.post("/crawl", json={"url": "https://example.com"},
                        headers={"X-Crawler-Key": "wrong"}).status_code == 401


def test_service_refuses_everyone_when_no_secret_is_set(service, monkeypatch):
    monkeypatch.delenv("CRAWLER_SECRET")
    assert service.post("/crawl", json={"url": "https://example.com"},
                        headers={"X-Crawler-Key": ""}).status_code == 401


def test_service_crawls_a_public_page(service):
    r = service.post("/crawl", json={"url": "https://example.com"}, headers={"X-Crawler-Key": "s3cret"})
    assert r.status_code == 200
    assert r.json()["pages"][0]["screenshot_base64"] == PNG


@pytest.mark.parametrize("url", ["http://localhost:8000", "http://postgres.railway.internal",
                                 "file:///etc/passwd"])
def test_service_refuses_private_addresses(service, url):
    r = service.post("/crawl", json={"url": url}, headers={"X-Crawler-Key": "s3cret"})
    assert r.status_code == 400


def test_service_limits_pages(service):
    r = service.post("/crawl", json={"url": "https://example.com", "max_pages": 50},
                     headers={"X-Crawler-Key": "s3cret"})
    assert r.status_code == 422


def test_second_crawl_waits_then_gets_busy(service, monkeypatch):
    monkeypatch.setenv("CRAWL_QUEUE_WAIT", "1")
    release = threading.Event()

    def slow(req):
        release.wait(5)
        return {"pages": [], "navigation_graph": None}

    monkeypatch.setattr(crawler_app, "_run_crawl", slow)
    first = {}
    t = threading.Thread(target=lambda: first.update(r=service.post(
        "/crawl", json={"url": "https://example.com"}, headers={"X-Crawler-Key": "s3cret"})))
    t.start()
    time.sleep(0.3)
    second = service.post("/crawl", json={"url": "https://example.com"},
                          headers={"X-Crawler-Key": "s3cret"})
    release.set()
    t.join(5)
    assert second.status_code == 503
    assert first["r"].status_code == 200


# ── The main tool's side ─────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def _fake_post(monkeypatch, status, body, seen=None):
    import requests

    def post(url, json=None, headers=None, timeout=None):
        if seen is not None:
            seen.update(url=url, json=json, headers=headers)
        return _Resp(status, body)

    monkeypatch.setattr(requests, "post", post)


@pytest.fixture
def remote(monkeypatch):
    monkeypatch.setenv("CRAWLER_URL", "https://crawler.example/")
    monkeypatch.setenv("CRAWLER_SECRET", "s3cret")


def test_capture_uses_the_crawler_service_and_saves_screenshots(remote, monkeypatch, tmp_path):
    seen = {}
    graph = NavigationGraph(homepage_url="https://example.com")
    graph.add_page("https://example.com", "Home", "homepage")
    _fake_post(monkeypatch, 200, {
        "pages": [{"url": "https://example.com", "title": "Home", "http_status": 200,
                   "had_errors": False, "screenshot_base64": PNG}],
        "navigation_graph": graph.to_dict()}, seen)
    pages, nav = site_capture.capture_site("https://example.com", 1, str(tmp_path))
    assert seen["url"] == "https://crawler.example/crawl"
    assert seen["headers"]["X-Crawler-Key"] == "s3cret"
    assert len(pages) == 1 and os.path.exists(pages[0]["screenshot_path"])
    assert nav.homepage_url == "https://example.com" and "https://example.com" in nav.pages


@pytest.mark.parametrize("page", [
    {"title": "Just a moment...", "http_status": 200},
    {"title": "Attention Required! | Cloudflare", "http_status": 403, "had_errors": True},
    {"title": "Access Denied", "http_status": 200},
    {"title": "Home", "http_status": 404},
])
def test_block_screens_are_not_analyzed(remote, monkeypatch, tmp_path, page):
    _fake_post(monkeypatch, 200, {"pages": [{**page, "url": "https://x.com",
                                             "screenshot_base64": PNG}]})
    with pytest.raises(site_capture.CaptureProblem) as e:
        site_capture.capture_site("https://x.com", 1, str(tmp_path))
    assert "Nothing was charged" in str(e.value)


@pytest.mark.parametrize("text", [
    "Click the button below to continue shopping\nContinue shopping",       # Amazon
    "Quick verification\nPress & hold to confirm you are a human",          # Target
    "Checking if the site connection is secure",                             # Cloudflare
    "Our systems have detected unusual traffic from your computer network",  # Google
])
def test_robot_checks_with_a_normal_title_are_not_analyzed(text):
    assert site_capture.looks_blocked({"title": "Amazon.com", "http_status": 200,
                                       "visible_text": text})


@pytest.mark.parametrize("text", [
    "Your cart\nContinue shopping\nCheckout\nHuman-made ceramics",
    "Contact us\nName\nEmail\nI'm not a robot\nreCAPTCHA\nSend",         # form checkbox
    "Sign in\nVerify you are human\nPassword",                             # Turnstile widget
])
def test_ordinary_pages_are_fine(text):
    assert not site_capture.looks_blocked({"title": "Shop", "http_status": 200,
                                           "visible_text": text})


def test_ordinary_titles_are_not_mistaken_for_blocks():
    for title in ("Forbidden Planet – Comics", "Lost & Found", "Checkout", "Sign up"):
        assert not site_capture.looks_blocked({"title": title, "http_status": 200})


@pytest.mark.parametrize("status,expect", [(503, "Another website analysis"),
                                           (502, "didn't let us in"),
                                           (500, "isn't available right now"),
                                           (401, "isn't available right now")])
def test_service_trouble_becomes_a_plain_message(remote, monkeypatch, tmp_path, status, expect):
    _fake_post(monkeypatch, status, {"detail": "x"})
    with pytest.raises(site_capture.CaptureProblem) as e:
        site_capture.capture_site("https://example.com", 1, str(tmp_path))
    assert expect in str(e.value)


def test_service_unreachable(remote, monkeypatch, tmp_path):
    import requests

    def boom(*a, **k):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(requests, "post", boom)
    with pytest.raises(site_capture.CaptureProblem) as e:
        site_capture.capture_site("https://example.com", 1, str(tmp_path))
    assert "isn't available right now" in str(e.value)


def test_connector_tool_reports_blocked_site_without_charging(monkeypatch, public_dns):
    from src import mcp_server
    committed = []
    monkeypatch.setattr(mcp_server, "_subscriber_id", lambda: None)
    monkeypatch.setattr(mcp_server, "_precheck", lambda *a, **k: (True, ""))
    monkeypatch.setattr(mcp_server, "_commit", lambda *a, **k: committed.append(1) or {})
    monkeypatch.setattr(site_capture, "capture_site", lambda *a, **k: (_ for _ in ()).throw(
        site_capture.CaptureProblem("blocked; Nothing was charged.")))
    fn = getattr(mcp_server.analyze_website, "fn", mcp_server.analyze_website)
    out = fn(url="https://example.com", users="shoppers", tasks="buy")
    assert out == {"error": "blocked; Nothing was charged."}
    assert committed == []


# ── Request guard and site map ───────────────────────────────────────────────

def test_request_guard(monkeypatch):
    def fake_dns(host, port, *a, **k):
        ip = {"example.com": "93.184.216.34", "sneaky.example": "10.0.0.5"}.get(host)
        if ip is None:
            raise url_safety.socket.gaierror()
        return [(2, 1, 6, "", (ip, 0))]

    monkeypatch.setattr(url_safety.socket, "getaddrinfo", fake_dns)
    url_safety.host_is_public.cache_clear()
    try:
        assert url_safety.request_allowed("https://example.com/a.png")
        assert url_safety.request_allowed("data:image/png;base64,AAAA")
        assert not url_safety.request_allowed("https://sneaky.example/")   # name → private address
        assert not url_safety.request_allowed("http://169.254.169.254/latest/meta-data")
        assert not url_safety.request_allowed("http://localhost:8000/")
        assert not url_safety.request_allowed("http://postgres.railway.internal:5432/")
        assert not url_safety.request_allowed("file:///etc/passwd")
        assert not url_safety.request_allowed("https://no-such-host.example/")
    finally:
        url_safety.host_is_public.cache_clear()


def test_navigation_graph_round_trip():
    g = NavigationGraph(homepage_url="https://a.com", verified_flows=[{"from": "a", "to": "b"}])
    g.add_page("https://a.com", "Home", "homepage")
    g.add_page("https://a.com/buy", "Buy", "checkout")
    g.add_link("https://a.com", "https://a.com/buy",
               NavigationElement("cta", "Buy now", "https://a.com/buy", is_primary_cta=True))
    g.calculate_depths()
    again = NavigationGraph.from_dict(g.to_dict())
    assert again.to_dict() == g.to_dict()
    assert again.get_page_context("https://a.com/buy") == g.get_page_context("https://a.com/buy")


def test_plain_identity_drops_the_disguise():
    from src.web_crawler import WebCrawler
    opts = {"viewport": {"width": 1}, "user_agent": "Chrome/131", "extra_http_headers": {"a": "b"}}
    plain = WebCrawler(plain_identity=True, request_guard=True)._guarded_options(opts)
    assert "user_agent" not in plain and "extra_http_headers" not in plain
    assert plain["service_workers"] == "block"
    assert WebCrawler()._guarded_options(opts) == opts          # default behaviour unchanged


def test_website_tool_uses_the_current_analyzer_report(monkeypatch, public_dns, tmp_path):
    """Live pages get the same report as uploaded screenshots (severity, matrix, Trap cards…)."""
    from src import mcp_server
    shot = tmp_path / "page_1.png"
    shot.write_bytes(b"png")
    monkeypatch.setattr(mcp_server, "_subscriber_id", lambda: None)
    monkeypatch.setattr(mcp_server, "_precheck", lambda *a, **k: (True, ""))
    monkeypatch.setattr(site_capture, "capture_site", lambda *a, **k: (
        [{"url": "https://example.com/", "title": "Home", "screenshot_path": str(shot)}], None))
    seen = {}

    def fake_report(paths, ctx, bill_as=None):
        seen.update(paths=paths, ctx=ctx, bill_as=bill_as)
        return {"report_html": "<html>current report</html>", "credits_used": 1}

    monkeypatch.setattr(mcp_server, "_screenshots_report", fake_report)
    fn = getattr(mcp_server.analyze_website, "fn", mcp_server.analyze_website)
    out = fn(url="https://example.com", users="shoppers", tasks="buy")
    assert seen["paths"] == [str(shot)] and seen["bill_as"] == 1
    assert seen["ctx"]["users"] == "shoppers"
    assert out["report_html"] == "<html>current report</html>"
    assert out["pages_analyzed"] == 1 and out["pages"][0]["url"] == "https://example.com/"
