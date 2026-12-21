"""
End-to-end test of the MCP subscriber sign-in (src/mcp_oauth.py), with WordPress and email faked:
discovery -> client registration -> authorize -> email code -> subscription check -> token (PKCE)
-> /mcp accepted and metered under "wp-user:<id>" -> refresh -> lapsed subscription turned away.
Also checks that plain API keys still work and that "wp-user:" keys are refused.
"""
import base64
import hashlib
import os
import re
import secrets
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

_DB = Path(tempfile.mkdtemp()) / "oauth_test.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_DB}"
os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ["MCP_PUBLIC_BASE_URL"] = "http://localhost"
os.environ.pop("MCP_AUTH_DISABLED", None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

import app as app_module  # noqa: E402
from src import mcp_oauth  # noqa: E402
from src.database import APIKey, McpSubscriber, engine  # noqa: E402

REDIRECT = "http://localhost:6274/callback"
MCP_INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}}}
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def _billing_on(monkeypatch):
    """These tests check charging; a developer-mode server never charges (billing.is_exempt)."""
    monkeypatch.setenv("DEV_MODE", "false")


@pytest.fixture(autouse=True)
def _fresh_code_limit():
    """The local test database persists between runs, so sign-in codes from earlier runs counted
    toward the 5-codes-per-email-per-hour limit and failed these tests after a few runs in an hour.
    Start each test with no recent codes for the test addresses."""
    from src.database import McpSignInRequest
    with Session(engine) as s:
        for r in s.exec(select(McpSignInRequest).where(McpSignInRequest.email.like("%@example.com"))).all():
            s.delete(r)
        s.commit()
    yield


@pytest.fixture()
def wp(monkeypatch):
    """Fake WordPress subscription-check + capture emailed codes."""
    state = {"active": True, "limit": 100, "calls": 0, "codes": []}

    async def fake_check(email):
        state["calls"] += 1
        return mcp_oauth.SubscriptionInfo("123", email, state["active"],
                                          "active" if state["active"] else "expired",
                                          state["limit"] if state["active"] else 0, None)

    async def fake_send(email, code, client_name):
        state["codes"].append((email, code))

    monkeypatch.setattr(mcp_oauth, "check_subscription", fake_check)
    monkeypatch.setattr(mcp_oauth, "send_code_email", fake_send)
    return state


@pytest.fixture()
def client():
    with TestClient(app_module.app, base_url="http://localhost", follow_redirects=False) as c:
        yield c


def _sign_in(client, wp, email="Sub@Example.com", code_override=None, auth_method="none", reg_out=None):
    meta = {"redirect_uris": [REDIRECT], "client_name": "Claude"}
    if auth_method is not None:
        meta["token_endpoint_auth_method"] = auth_method
    reg = client.post("/register", json=meta)
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    if reg_out is not None:
        reg_out.update(reg.json())

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = client.get("/authorize", params={"response_type": "code", "client_id": client_id,
                                         "redirect_uri": REDIRECT, "code_challenge": challenge,
                                         "code_challenge_method": "S256", "state": "xyz",
                                         "scope": "uitraps"})
    assert r.status_code == 302, r.text
    signin = urlparse(r.headers["location"])
    assert signin.path == "/oauth/signin"
    req = parse_qs(signin.query)["req"][0]

    page = client.get(f"/oauth/signin?req={req}")
    assert page.status_code == 200 and "Claude" in page.text

    page = client.post("/oauth/send-code", data={"req": req, "email": email})
    assert page.status_code == 200 and "Check your email" in page.text
    sent_email, code = wp["codes"][-1]
    assert sent_email == email.lower()

    resp = client.post("/oauth/verify", data={"req": req, "code": code_override or code})
    return client_id, verifier, resp


def _exchange(client, client_id, verifier, resp):
    assert resp.status_code == 302, resp.text
    q = parse_qs(urlparse(resp.headers["location"]).query)
    assert q["state"] == ["xyz"]
    tok = client.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                                      "redirect_uri": REDIRECT, "client_id": client_id,
                                      "code_verifier": verifier})
    assert tok.status_code == 200, tok.text
    return tok.json()


def test_discovery_and_401_points_to_oauth(client):
    r = client.post("/mcp/", json=MCP_INIT, headers=MCP_HEADERS)
    assert r.status_code == 401
    assert "resource_metadata=" in r.headers["www-authenticate"]
    prm = client.get("/.well-known/oauth-protected-resource/mcp").json()
    # Compare with the configured address (set by whichever test module imported the app first).
    assert prm["resource"] == mcp_oauth.RESOURCE_URL and prm["resource"].endswith("/mcp")
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["authorization_endpoint"].endswith("/authorize")
    assert "S256" in meta["code_challenge_methods_supported"]


def test_full_signin_flow_and_metering(client, wp):
    client_id, verifier, resp = _sign_in(client, wp)
    tokens = _exchange(client, client_id, verifier, resp)
    assert tokens["access_token"].startswith("uitr_at_")

    r = client.post("/mcp/", json=MCP_INIT,
                    headers={**MCP_HEADERS, "Authorization": f"Bearer {tokens['access_token']}"})
    assert r.status_code == 200, r.text

    with Session(engine) as s:
        key = s.exec(select(APIKey).where(APIKey.key == "wp-user:123")).first()
        assert key is not None and key.monthly_limit == 100 and key.is_active

    # Refresh rotates tokens.
    ref = client.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                      "refresh_token": tokens["refresh_token"]})
    assert ref.status_code == 200, ref.text
    new = ref.json()
    assert new["access_token"] != tokens["access_token"]
    again = client.post("/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                        "refresh_token": tokens["refresh_token"]})
    assert again.status_code in (400, 401) and again.json()["error"] in ("invalid_grant", "invalid_client")  # old refresh token cannot be reused

    # Subscription lapses; after the re-check interval the token is turned away.
    wp["active"] = False
    with Session(engine) as s:
        sub = s.exec(select(McpSubscriber).where(McpSubscriber.user_id == "123")).first()
        sub.last_checked_at = datetime.utcnow() - timedelta(hours=2)
        s.add(sub)
        s.commit()
    r = client.post("/mcp/", json=MCP_INIT,
                    headers={**MCP_HEADERS, "Authorization": f"Bearer {new['access_token']}"})
    assert r.status_code == 403 and "isn't active" in r.json()["error"]
    wp["active"] = True


def test_not_subscribed_gets_no_token(client, wp):
    wp["active"] = False
    _, _, resp = _sign_in(client, wp, email="nosub@example.com")
    assert resp.status_code == 403 and "No active subscription" in resp.text
    wp["active"] = True


def test_wrong_code_rejected(client, wp):
    _, _, resp = _sign_in(client, wp, email="typo@example.com", code_override="000000x")
    assert resp.status_code == 200 and "code isn" in resp.text and "Please check it" in resp.text


def test_garbage_oauth_token_is_401_not_api_key(client):
    r = client.post("/mcp/", json=MCP_INIT,
                    headers={**MCP_HEADERS, "Authorization": "Bearer uitr_at_nope"})
    assert r.status_code == 401 and "invalid_token" in r.headers["www-authenticate"]


def test_reserved_credit_key_refused(client):
    r = client.post("/mcp/", json=MCP_INIT,
                    headers={**MCP_HEADERS, "Authorization": "Bearer wp-user:123"})
    assert r.status_code == 403


def test_plain_api_key_still_works(client, monkeypatch):
    # Keys listed in VALID_API_KEYS keep working (unlisted ones are refused: auth fails closed).
    monkeypatch.setattr(app_module, "VALID_API_KEYS", {"some-existing-key"})
    r = client.post("/mcp/", json=MCP_INIT,
                    headers={**MCP_HEADERS, "Authorization": "Bearer some-existing-key"})
    assert r.status_code == 200, r.text


def test_wordpress_sends_code_by_default_on_railway(monkeypatch):
    """On Railway the code is emailed by WordPress (Ahmed's send-code endpoint)."""
    import asyncio
    import httpx

    sent = {}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            sent.update(url=url, json=json, headers=headers)
            return httpx.Response(200, json={"sent": True})

    for v in ("MCP_EMAIL_PROVIDER", "MCP_WP_SEND_CODE_URL", "RESEND_API_KEY", "MCP_SMTP_HOST"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    monkeypatch.setenv("WEBHOOK_SECRET", "s3cret")
    monkeypatch.setattr(mcp_oauth.httpx, "AsyncClient", FakeClient)
    real_send = mcp_oauth.__dict__["send_code_email"]
    asyncio.run(real_send("a@b.com", "123456", "Claude"))
    assert sent["url"] == "https://staging12.uitraps.com/wp-json/aita/v1/mcp/send-code"
    assert sent["headers"]["X-Webhook-Secret"] == "s3cret"
    assert sent["json"] == {"email": "a@b.com", "code": "123456", "expires_minutes": 10, "client_name": "Claude"}


def test_parses_real_staging_response(monkeypatch):
    """Ahmed's real staging answer: integer user_id, subscription_end null."""
    import asyncio
    import httpx

    real = {"user_id": 4, "email": "sub@example.com", "active_subscription": True,
            "subscription_status": "active", "billing_period": "month", "monthly_limit": 5,
            "subscription_start": "2026-10-02T22:52:17Z", "subscription_end": None,
            "next_renewal": "2026-12-13T17:51:57Z", "checked_at": "2026-12-09T01:34:15Z"}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            return httpx.Response(200, json=real)

    monkeypatch.setattr(mcp_oauth.httpx, "AsyncClient", FakeClient)
    info = asyncio.run(mcp_oauth.__dict__["check_subscription"]("Sub@Example.com"))
    assert info.user_id == "4" and info.active and info.monthly_limit == 5
    assert info.subscription_end is None
    with Session(engine) as s:
        mcp_oauth._save_subscriber(s, info)
        sub = s.exec(select(McpSubscriber).where(McpSubscriber.user_id == "4")).first()
        assert sub.active and sub.subscription_end is None


def test_shared_allowance_draws_from_website_pool(client, wp):
    """By default a signed-in subscriber uses the website's allowance: 1 per analysis."""
    from src import mcp_server
    from src.database import UserSubscription
    from src.mcp_context import mcp_api_key

    wp["limit"] = 2
    client_id, verifier, resp = _sign_in(client, wp, email="shared@example.com")
    _exchange(client, client_id, verifier, resp)
    with Session(engine) as s:
        row = s.exec(select(UserSubscription).where(UserSubscription.user_id == "123")).first()
        if row is None:
            pytest.fail("allowance row should be created at sign-in")
        row.monthly_limit, row.monthly_used, row.bonus_tokens = 2, 0, 0
        s.add(row)
        s.commit()

    tok = mcp_api_key.set("wp-user:123")
    try:
        # Checking the balance costs nothing; only a successful analysis is charged.
        assert mcp_server._precheck(5) == (True, "")
        assert mcp_server._commit(5) == {"credits_used": 1, "credits_remaining": 1}  # 5 screens = 1 credit (rule of 10)
        assert mcp_server._precheck(1) == (True, "")
        assert mcp_server._commit(1) == {"credits_used": 1, "credits_remaining": 0}
        ok, reason = mcp_server._precheck(1)
        assert not ok and "out of credits" in reason
    finally:
        mcp_api_key.reset(tok)
    wp["limit"] = 100


# ── Apps that send their id/secret in a Basic header (Figma) ──────────────────

@pytest.mark.parametrize("auth_method", ["client_secret_basic", None])
def test_code_swap_with_basic_header_only(client, wp, auth_method):
    """Figma-style: the client id and secret only in 'Authorization: Basic', not in the form.
    Works whether the app registered as client_secret_basic or didn't say (library default: post)."""
    reg = {}
    client_id, verifier, resp = _sign_in(client, wp, email=f"basic-{auth_method}@example.com",
                                         auth_method=auth_method, reg_out=reg)
    assert resp.status_code == 302, resp.text
    code = parse_qs(urlparse(resp.headers["location"]).query)["code"][0]
    basic = base64.b64encode(f"{client_id}:{reg['client_secret']}".encode()).decode()
    tok = client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                      "redirect_uri": REDIRECT, "code_verifier": verifier},
                      headers={"Authorization": f"Basic {basic}"})
    assert tok.status_code == 200, tok.text
    assert tok.json()["access_token"].startswith("uitr_at_")


def test_basic_header_with_wrong_secret_still_refused(client, wp):
    reg = {}
    client_id, verifier, resp = _sign_in(client, wp, email="wrongsecret@example.com",
                                         auth_method="client_secret_basic", reg_out=reg)
    code = parse_qs(urlparse(resp.headers["location"]).query)["code"][0]
    basic = base64.b64encode(f"{client_id}:not-the-secret".encode()).decode()
    tok = client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                      "redirect_uri": REDIRECT, "code_verifier": verifier},
                      headers={"Authorization": f"Basic {basic}"})
    assert tok.status_code == 401
