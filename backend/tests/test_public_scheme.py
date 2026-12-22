"""Redirects keep https, and /mcp is answered without a redirect (Ahmed's Go agent, 2026-12-21)."""
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route

from src.public_scheme import PublicSchemeMiddleware

HOST = "uitrapsplatform-production.up.railway.app"


def _app():
    async def sub(request):
        return PlainTextResponse(f"sub {request.url.path}")
    from starlette.applications import Starlette
    mcp = Starlette(routes=[Route("/", sub, methods=["GET", "POST"])])
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"ok": True}
    app.mount("/mcp", mcp)
    app.add_middleware(PublicSchemeMiddleware, public_base_url=f"https://{HOST}")
    return app


def test_mcp_without_slash_is_served_without_redirect():
    c = TestClient(_app(), base_url=f"http://{HOST}")
    r = c.post("/mcp", follow_redirects=False)
    assert r.status_code == 200 and r.text.startswith("sub")


def test_other_redirects_keep_https_on_public_host():
    c = TestClient(_app(), base_url=f"http://{HOST}")
    r = c.get("/health/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"].startswith(f"https://{HOST}/health")


def test_other_hosts_untouched():
    c = TestClient(_app(), base_url="http://localhost:8000")
    r = c.get("/health/", follow_redirects=False)
    assert r.headers["location"].startswith("http://localhost:8000/health")


def test_real_app_mcp_no_redirect():
    import app as main
    c = TestClient(main.app, base_url=f"http://{HOST}")
    r = c.post("/mcp", follow_redirects=False)
    assert r.status_code != 307  # 401 without a key, but never a redirect
    r = c.get("/health/", follow_redirects=False)
    assert r.headers["location"].startswith("https://")
