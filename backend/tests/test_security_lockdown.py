"""
Security lockdown ("Now" step): fail-closed credentials, fail-closed webhooks, and a connector
that exposes no knowledge-base tools.

Regressions guarded:
- An empty VALID_API_KEYS used to accept ANY string (on /mcp and every api_key route).
- The literal "dev-mode" key bypassed the report-chat check in production.
- An empty WEBHOOK_SECRET accepted any webhook (anyone could grant themselves credits).
- The connector served the knowledge base (get_trap_detection_rules, ask_about_traps,
  render_trap_report, the run_trap_analysis prompt) and had a no-key public mode.
- The embedded analyzer passes its WordPress login token as `api_key` on some older routes; that
  must KEEP working after fail-closed.
"""
import asyncio
from types import SimpleNamespace

import pytest

import app as app_module
import src.auth.dependencies as deps
from src.mcp_server import mcp, MCP_AUTH_DISABLED

FAKE_JWT = "eyJhbGciOiJIUzI1NiJ9.eyJ1c2VySWQiOiIxMDYifQ.sig"


@pytest.fixture
def prod(monkeypatch):
    """Production-like: DEV_MODE off, no allowed keys, no webhook secret."""
    monkeypatch.setenv("DEV_MODE", "false")
    monkeypatch.setattr(app_module, "VALID_API_KEYS", set())
    monkeypatch.setattr(app_module, "WEBHOOK_SECRET", "")
    monkeypatch.setattr(app_module, "verify_wordpress_token", lambda t: None)


# ── verify_api_key ────────────────────────────────────────────────────────────

def test_empty_key_list_rejects_arbitrary_key_in_production(prod):
    assert app_module.verify_api_key("anything-at-all") is False
    assert app_module.verify_api_key("dev-mode") is False
    assert app_module.verify_api_key("") is False


def test_empty_key_list_still_open_in_dev_mode(prod, monkeypatch):
    monkeypatch.setenv("DEV_MODE", "true")
    assert app_module.verify_api_key("anything-at-all") is True


def test_valid_wordpress_token_accepted_even_with_empty_key_list(prod, monkeypatch):
    # The embedded analyzer's report chat sends its login token as api_key — must keep working.
    monkeypatch.setattr(app_module, "verify_wordpress_token", lambda t: "106" if t == FAKE_JWT else None)
    assert app_module.verify_api_key(FAKE_JWT) is True
    assert app_module.verify_api_key("eyJnot.a.realtoken") is False


def test_listed_key_accepted_unlisted_rejected(prod, monkeypatch):
    monkeypatch.setattr(app_module, "VALID_API_KEYS", {"good-key"})
    assert app_module.verify_api_key("good-key") is True
    assert app_module.verify_api_key("bad-key") is False


# ── verify_wordpress_token ────────────────────────────────────────────────────

def _stub_decode(monkeypatch, payload=None, exc=None):
    monkeypatch.setattr(deps, "_get_jwt_secret", lambda: "x" * 32)

    def _decode(token, secret):
        if exc:
            raise exc
        return payload

    monkeypatch.setattr(deps, "decode_wordpress_jwt", _decode)


def test_non_jwt_string_is_not_a_wordpress_token(monkeypatch):
    _stub_decode(monkeypatch, payload={"userId": "1", "hasActiveSubscription": True})
    assert deps.verify_wordpress_token("plain-api-key") is None


def test_active_subscriber_token_returns_user_id(monkeypatch):
    _stub_decode(monkeypatch, payload={"userId": 106, "hasActiveSubscription": True})
    assert deps.verify_wordpress_token(FAKE_JWT) == "106"


def test_inactive_subscriber_rejected_unless_db_says_active(monkeypatch):
    _stub_decode(monkeypatch, payload={"userId": "106", "hasActiveSubscription": False})
    monkeypatch.setattr(deps, "_live_subscription_active", lambda uid: False)
    assert deps.verify_wordpress_token(FAKE_JWT) is None
    monkeypatch.setattr(deps, "_live_subscription_active", lambda uid: True)
    assert deps.verify_wordpress_token(FAKE_JWT) == "106"


def test_bad_signature_or_expired_token_rejected(monkeypatch):
    import jwt
    _stub_decode(monkeypatch, exc=jwt.InvalidTokenError("bad sig"))
    assert deps.verify_wordpress_token(FAKE_JWT) is None


def test_missing_jwt_secret_rejects_instead_of_crashing(monkeypatch):
    def _boom():
        raise RuntimeError("JWT_SECRET must be at least 32 characters")
    monkeypatch.setattr(deps, "_get_jwt_secret", _boom)
    assert deps.verify_wordpress_token(FAKE_JWT) is None


# ── Webhook secret ────────────────────────────────────────────────────────────

def _req(secret_header=None):
    headers = {} if secret_header is None else {"X-Webhook-Secret": secret_header}
    return SimpleNamespace(headers=headers)


def test_webhook_rejected_when_secret_unset_in_production(prod):
    assert app_module._verify_webhook_secret(_req("whatever")) is False


def test_webhook_allowed_when_secret_unset_in_dev_mode(prod, monkeypatch):
    monkeypatch.setenv("DEV_MODE", "true")
    assert app_module._verify_webhook_secret(_req()) is True


def test_webhook_log_only_switch_allows_but_does_not_change_matching(prod, monkeypatch):
    monkeypatch.setenv("WEBHOOK_LOG_ONLY", "true")
    assert app_module._verify_webhook_secret(_req("whatever")) is True   # no secret configured
    monkeypatch.setattr(app_module, "WEBHOOK_SECRET", "s3cret")
    assert app_module._verify_webhook_secret(_req("wrong")) is True      # mismatch, but log-only
    monkeypatch.setenv("WEBHOOK_LOG_ONLY", "false")
    assert app_module._verify_webhook_secret(_req("wrong")) is False     # switch off → enforced


def test_webhook_secret_must_match(prod, monkeypatch):
    monkeypatch.setattr(app_module, "WEBHOOK_SECRET", "s3cret")
    assert app_module._verify_webhook_secret(_req("s3cret")) is True
    assert app_module._verify_webhook_secret(_req("wrong")) is False
    assert app_module._verify_webhook_secret(_req()) is False


# ── Connector surface ─────────────────────────────────────────────────────────

def test_connector_exposes_only_analysis_and_question_tools():
    tools = {t.name for t in asyncio.run(mcp.list_tools())}
    assert tools == {"analyze_screenshots", "analyze_figma", "analyze_pdf", "analyze_video",
                     "analyze_website", "get_upload_link", "analyze_uploaded", "ask_about_traps",
                     # collects a long analysis's result — the caller's own jobs only (2026-12-22)
                     "get_analysis_result"}


def test_connector_has_no_prompts_and_no_kb_tools():
    assert asyncio.run(mcp.list_prompts()) == []
    tools = {t.name for t in asyncio.run(mcp.list_tools())}
    for removed in ("get_trap_detection_rules", "render_trap_report"):
        assert removed not in tools


def test_no_key_mode_is_gone():
    assert MCP_AUTH_DISABLED is False


def test_connector_offers_no_resources():
    """Nothing taken from the knowledge base, not even the tenet glosses (Steve, 2026-12-14)."""
    assert asyncio.run(mcp.list_resources()) == []
