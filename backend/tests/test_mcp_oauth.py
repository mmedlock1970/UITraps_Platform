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


def _sign_in(client, wp, email="Sub@Example.com", code_override=None):
    reg = client.post("/register", json={"redirect_uris": [REDIRECT], "client_name": "Claude",
                                         "token_endpoint_auth_method": "none"})
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]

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
    assert prm["resource"] == "http://localhost/mcp"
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


def test_plain_api_key_still_works(client):
    r = client.post("/mcp/", json=MCP_INIT,
                    headers={**MCP_HEADERS, "Authorization": "Bearer some-existing-key"})
    assert r.status_code == 200, r.text
