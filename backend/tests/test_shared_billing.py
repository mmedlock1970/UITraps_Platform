"""
One balance for subscribers, wherever they run an analysis (website, older embedded routes,
connector), charged only when the analysis succeeds; and connector access ends when WordPress
says the subscription expired.

Regressions guarded:
- Chat-mode Figma/PDF (and other older routes) called with the subscriber's login token were
  charged to a separate per-key pool keyed on the token string, not the subscriber's balance.
- A WordPress login token used directly on the connector got its own anonymous pool too.
- /api/ask took an analysis up front and never gave it back if the analysis failed.
- The connector charged before running and kept the charge when the analysis failed.
- An "expired" webhook left the subscriber's connector sessions working until the next re-check.
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlmodel import Session, SQLModel, create_engine, select

import app as app_module
from src import billing, mcp_oauth, subscription_service as subs
from src.database import APIKey, McpOAuthGrant, McpSubscriber, UserSubscription
from src.mcp_context import mcp_api_key


@pytest.fixture(autouse=True)
def _billing_on(monkeypatch):
    """These tests check charging; a developer-mode server never charges (billing.is_exempt)."""
    monkeypatch.setenv("DEV_MODE", "false")


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _sub(db, user_id="500", limit=2, used=0, bonus=0, status="active"):
    now = datetime.now(timezone.utc)
    row = UserSubscription(user_id=user_id, monthly_limit=limit, monthly_used=used, bonus_tokens=bonus,
                           subscription_status=status, subscription_start=now, monthly_reset_at=now)
    db.add(row)
    db.commit()
    return row


# ── The balance itself ────────────────────────────────────────────────────────

def test_check_balance_consumes_nothing(db):
    _sub(db, limit=2, used=1, bonus=3)
    assert subs.check_balance(db, "500") == (True, 4, "ok")
    assert subs.remaining_analyses(db, "500") == 4


def test_consume_monthly_then_purchased_and_refund_to_same_pool(db):
    row = _sub(db, limit=1, used=0, bonus=1)
    ok, _, src1 = subs.consume_analysis(db, "500")
    ok2, _, src2 = subs.consume_analysis(db, "500")
    assert (ok, src1, ok2, src2) == (True, "monthly", True, "purchased")
    ok3, reason, _ = subs.consume_analysis(db, "500")
    assert not ok3 and "out of credits" in reason
    subs.refund_analysis(db, "500", src2)
    db.refresh(row)
    assert (row.monthly_used, row.bonus_tokens) == (1, 1)
    subs.refund_analysis(db, "500", src1)
    db.refresh(row)
    assert row.monthly_used == 0


def test_check_and_consume_token_unchanged_for_existing_callers(db):
    _sub(db, limit=1)
    assert subs.check_and_consume_token(db, "500") == (True, "ok")
    ok, reason = subs.check_and_consume_token(db, "500")
    assert not ok and "out of credits" in reason
    assert subs.check_and_consume_token(db, "nobody") == (False, "No active subscription found.")


def test_inactive_subscription_is_refused(db):
    _sub(db, status="expired")
    ok, remaining, reason = subs.check_balance(db, "500")
    assert not ok and remaining == 0 and "not active" in reason


def test_smoke_test_accounts_are_never_charged(db, monkeypatch):
    row = _sub(db, limit=1)
    monkeypatch.setenv("SMOKE_TEST_USER_IDS", "4,500")
    assert billing.charge(db, "500", 2) == (0, 1)
    assert billing.take_upfront(db, "500", 3) == (True, "ok", None)
    db.refresh(row)
    assert row.monthly_used == 0


def test_billing_charge_after_success(db, monkeypatch):
    monkeypatch.delenv("SMOKE_TEST_USER_IDS", raising=False)
    _sub(db, limit=2)
    assert billing.precheck(db, "500") == (True, 2, "ok")
    assert billing.charge(db, "500") == (1, 1)


def test_credit_key_prefix_matches_connector_sign_in():
    assert billing.CREDIT_KEY_PREFIX == mcp_oauth.CREDIT_KEY_PREFIX
    assert billing.subscriber_for_credit_key("wp-user:42") == "42"
    assert billing.subscriber_for_credit_key("some-api-key") is None


# ── Older routes called with the subscriber's login token ─────────────────────

def test_older_routes_turn_away_subscriber_with_nothing_left(monkeypatch):
    monkeypatch.setattr(billing, "precheck", lambda s, uid, n=1: (False, 0, "You're out of credits"))
    logged = []
    monkeypatch.setattr(app_module, "log_analysis", lambda *a, **k: logged.append(a))
    with pytest.raises(HTTPException) as ei:
        app_module._require_subscriber_balance(None, "106", "/analyze-figma", "figma")
    assert ei.value.status_code == 402 and "out of credits" in ei.value.detail
    assert logged[0][1] == "wp-user:106"   # logged under the subscriber, never the login token


def test_older_routes_charge_one_analysis_after_success(monkeypatch):
    monkeypatch.setattr(billing, "charge", lambda s, uid, n=1: (n, 4))
    monkeypatch.setattr(app_module, "log_analysis", lambda *a, **k: None)
    used, limit = app_module._charge_subscriber(None, "106", "/analyze-pdf", "pdf")
    assert (used, limit - used) == (1, 4)


def test_subscriber_lookup_only_for_login_tokens(monkeypatch):
    import src.auth.dependencies as deps
    monkeypatch.setattr(deps, "verify_wordpress_token", lambda t: "106" if t == "jwt" else None)
    assert app_module._subscriber_for_key("jwt") == "106"
    assert app_module._subscriber_for_key("plain-key") is None


# ── /api/ask: give the analysis back when it fails ────────────────────────────

class _NoDbSession:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_api_ask_refunds_when_analysis_fails(monkeypatch):
    given_back = []
    monkeypatch.setattr(app_module, "Session", _NoDbSession)
    monkeypatch.setattr(billing, "give_back", lambda s, uid, alloc: given_back.append((uid, alloc)))

    @app_module._refund_ask_on_failure
    async def failing():
        state = app_module._ask_billing.get()
        state["user_id"] = "106"
        state["allocations"].append({"monthly": 2, "purchased": 0})
        state["credits"] += 2
        raise HTTPException(status_code=500, detail="Analysis failed")

    with pytest.raises(HTTPException):
        asyncio.run(failing())
    assert given_back == [("106", {"monthly": 2, "purchased": 0})]


def test_api_ask_success_keeps_charge_tops_up_and_reports(monkeypatch):
    """45 screens found after the work: 1 credit taken up front, 4 more after (1 per 1–10 screens)."""
    given_back, extra = [], []
    monkeypatch.setattr(app_module, "Session", _NoDbSession)
    monkeypatch.setattr(billing, "give_back", lambda s, uid, alloc: given_back.append(alloc))
    monkeypatch.setattr(billing, "charge", lambda s, uid, n: extra.append(n) or (n, 7))
    monkeypatch.setattr(billing, "remaining_analyses", lambda s, uid: 7)

    @app_module._refund_ask_on_failure
    async def ok():
        state = app_module._ask_billing.get()
        state["user_id"] = "106"
        state["allocations"].append({"monthly": 1})
        state["credits"] += 1
        app_module._note_ask_screens(45)
        return {"success": True}

    out = asyncio.run(ok())
    assert given_back == [] and extra == [4]
    assert out == {"success": True, "credits_used": 5, "credits_remaining": 7, "screens_found": 45}


def test_api_ask_image_files_billed_per_file_not_per_screen(monkeypatch):
    """Up to 20 image files = 1 credit, even if they show 45 screens; screens_found still reported."""
    extra = []
    monkeypatch.setattr(app_module, "Session", _NoDbSession)
    monkeypatch.setattr(billing, "charge", lambda s, uid, n: extra.append(n) or (n, 7))
    monkeypatch.setattr(billing, "remaining_analyses", lambda s, uid: 7)

    @app_module._refund_ask_on_failure
    async def ok():
        state = app_module._ask_billing.get()
        state["user_id"] = "106"
        state["per_file"] = True
        state["allocations"].append({"monthly": 1})
        state["credits"] += 1
        app_module._note_ask_screens(45)
        return {"success": True}

    out = asyncio.run(ok())
    assert extra == []
    assert out == {"success": True, "credits_used": 1, "credits_remaining": 7, "screens_found": 45}


def test_api_ask_route_keeps_its_parameters():
    """The refund wrapper must not hide the endpoint's form fields from FastAPI."""
    route = next(r for r in app_module.app.routes if getattr(r, "path", "") == "/api/ask")
    names = {p.name for p in route.dependant.body_params}
    assert {"message", "files", "users", "tasks", "figma_url"} <= names
    # Fields older pages still send stay accepted (additive rule), even though the server ignores them.
    assert {"mode", "pass1_model"} <= names


def test_api_ask_ignores_two_pass_and_model_choice():
    """Steve 2026-12-14: customers choose neither the route nor the model; old pages' choices are ignored."""
    import inspect
    src = inspect.getsource(app_module)
    assert 'mode == "twopass" and os.environ.get("ALLOW_TWOPASS"' in src
    assert 'mode = "single"' in src
    assert 'os.environ.get("ALLOW_MODEL_OVERRIDE", "false")' in src


# ── Connector: website login token bills the subscriber ───────────────────────

def _fake_request(token):
    return SimpleNamespace(
        url=SimpleNamespace(path="/mcp/"), method="POST",
        headers={"Authorization": f"Bearer {token}"}, query_params={},
    )


def test_connector_with_login_token_bills_subscriber_balance(monkeypatch):
    monkeypatch.setattr(app_module, "verify_wordpress_token", lambda t: "106" if t == "eyJ.jwt.x" else None)
    seen = {}

    async def call_next(req):
        seen["key"] = mcp_api_key.get()
        return "ok"

    assert asyncio.run(app_module.mcp_auth_middleware(_fake_request("eyJ.jwt.x"), call_next)) == "ok"
    assert seen["key"] == "wp-user:106"


# ── Connector: charge only after success ──────────────────────────────────────

def test_connector_failed_analysis_is_not_charged(monkeypatch):
    from src import mcp_server
    commits = []
    monkeypatch.setattr(mcp_server, "_precheck", lambda n: (True, ""))
    monkeypatch.setattr(mcp_server, "_commit", lambda n: commits.append(n) or {"credits_used": 1})

    class Boom:
        def analyze_images(self, *a, **k):
            raise RuntimeError("model unavailable")

    monkeypatch.setattr(mcp_server, "_get_multi_analyzer", lambda: Boom())
    fn = getattr(mcp_server.analyze_screenshots, "fn", mcp_server.analyze_screenshots)
    out = fn(images_base64=["aGVsbG8="], users="u", tasks="t")
    assert "error" in out and commits == []


# ── Connector access ends when the subscription expires ───────────────────────

def test_revoke_subscriber_access_ends_all_sessions(db, monkeypatch):
    far = datetime.utcnow() + timedelta(days=30)
    for i, kind in enumerate(("access", "refresh", "access")):
        db.add(McpOAuthGrant(token_hash=f"h{i}", kind=kind, client_id="c", subject="500", expires_at=far))
    db.add(McpOAuthGrant(token_hash="other", kind="access", client_id="c", subject="501", expires_at=far))
    db.add(McpSubscriber(user_id="500", email="a@b.com", active=True))
    db.add(APIKey(key="wp-user:500", tier="subscriber", monthly_limit=5, is_active=True))
    db.commit()

    assert mcp_oauth.revoke_subscriber_access(db, "500") == 3
    grants = db.exec(select(McpOAuthGrant)).all()
    assert all(g.revoked for g in grants if g.subject == "500")
    assert not any(g.revoked for g in grants if g.subject == "501")
    assert db.exec(select(McpSubscriber)).first().active is False
    assert db.exec(select(APIKey).where(APIKey.key == "wp-user:500")).first().is_active is False


def test_expired_webhook_ends_connector_sessions(monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(app_module, "WEBHOOK_SECRET", "s3cret")
    monkeypatch.setattr(app_module, "Session", _NoDbSession)
    revoked = []
    monkeypatch.setattr(app_module, "expire_subscription",
                        lambda s, uid: SimpleNamespace(subscription_status="expired"))
    monkeypatch.setattr(app_module, "cancel_subscription",
                        lambda s, uid: SimpleNamespace(subscription_status="cancelled"))
    monkeypatch.setattr(mcp_oauth, "revoke_subscriber_access", lambda s, uid: revoked.append(uid) or 1)

    c = TestClient(app_module.app)
    r = c.post("/api/webhook/subscription", json={"event": "expired", "user_id": "500"},
               headers={"X-Webhook-Secret": "s3cret"})
    assert r.status_code == 200, r.text
    assert revoked == ["500"]

    # "cancelled" keeps access until the paid period ends, like the website.
    r = c.post("/api/webhook/subscription", json={"event": "cancelled", "user_id": "501"},
               headers={"X-Webhook-Secret": "s3cret"})
    assert r.status_code == 200 and revoked == ["500"]


# ── Multi-credit balance ──────────────────────────────────────────────────────

def test_consume_credits_all_or_nothing_across_pools_and_refund(db):
    row = _sub(db, limit=5, used=3, bonus=4)          # 2 monthly + 4 purchased = 6
    ok, reason, _ = subs.consume_credits(db, "500", 7)
    assert not ok and "needs 7 credits and you have 6" in reason
    ok, _, alloc = subs.consume_credits(db, "500", 3)
    assert ok and alloc == {"monthly": 2, "purchased": 1}
    db.refresh(row)
    assert (row.monthly_used, row.bonus_tokens) == (5, 3)
    subs.refund_credits(db, "500", alloc)
    db.refresh(row)
    assert (row.monthly_used, row.bonus_tokens) == (3, 4)


def test_charge_after_success_takes_what_is_left_never_more(db, monkeypatch):
    monkeypatch.delenv("SMOKE_TEST_USER_IDS", raising=False)
    _sub(db, limit=1, used=0, bonus=0)
    assert billing.charge(db, "500", 3) == (1, 0)


# ── Chat: 1 credit per 1-10 turns, from the first turn ─────────────────────────

def test_chat_credits_due_turns_away_when_owed_and_empty(monkeypatch):
    """Questions are counted on our server per subscriber per month, not from the browser's history."""
    monkeypatch.setenv("DEV_MODE", "false")
    monkeypatch.setattr(billing, "is_exempt", lambda uid: False)
    monkeypatch.setattr(app_module, "Session", _NoDbSession)
    monkeypatch.setattr(billing, "precheck", lambda s, uid, n: (False, 0, "You're out of credits"))
    tally = {"v": (9, 1)}
    monkeypatch.setattr(app_module, "_website_question_tally", lambda uid: tally["v"])
    assert app_module._chat_credits_due("106", []) == 0                  # 10th question: covered
    tally["v"] = (10, 1)
    with pytest.raises(HTTPException) as ei:
        app_module._chat_credits_due("106", [{"role": "user", "content": "q"}])   # 11th: 1 credit
    assert ei.value.status_code == 402
    tally["v"] = (0, 0)
    with pytest.raises(HTTPException):
        app_module._chat_credits_due("106", [])                          # 1st of the month: 1 credit
    assert app_module._chat_credits_due(None, []) == 0                   # not a subscriber


def test_question_count_ignores_trimmed_browser_history(monkeypatch):
    """The browser sends only the last 10 messages; the 11th question must still be charged."""
    monkeypatch.setenv("DEV_MODE", "false")
    monkeypatch.setattr(billing, "is_exempt", lambda uid: False)
    monkeypatch.setattr(app_module, "_website_question_tally", lambda uid: (10, 1))
    monkeypatch.setattr(app_module, "Session", _NoDbSession)
    monkeypatch.setattr(billing, "precheck", lambda s, uid, n: (True, 3, "ok"))
    trimmed = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}] * 5
    assert app_module._chat_credits_due("106", trimmed) == 1


def test_question_charge_self_corrects_after_a_slip(monkeypatch):
    """Two questions at once can both look like the 10th; the next one settles the missed credit,
    and two questions that both looked like the 1st don't cost 2 credits for the next 8."""
    monkeypatch.setattr(app_module, "_website_question_tally", lambda uid: (11, 1))
    assert app_module._question_credits_due("106") == 1        # 12th question, block 2 unpaid
    monkeypatch.setattr(app_module, "_website_question_tally", lambda uid: (2, 2))
    assert app_module._question_credits_due("106") == 0        # 3rd question: already over-paid


def test_website_questions_are_counted_in_the_database():
    """_record_question + _website_questions_today round-trip through the audit log."""
    import uuid
    from sqlmodel import Session as _S, select as _sel
    from src.database import APIKey as _K, AnalysisAudit as _A
    uid = f"test-{uuid.uuid4().hex[:8]}"
    try:
        assert app_module._website_questions_today(uid) == 0
        for _ in range(3):
            app_module._record_question(uid, 0, "/api/chat")
        assert app_module._website_questions_today(uid) == 3
    finally:
        with _S(app_module.engine) as s:
            k = s.exec(_sel(_K).where(_K.key == billing.credit_key(uid))).first()
            if k:
                for a in s.exec(_sel(_A).where(_A.api_key_id == k.id)).all():
                    s.delete(a)
                s.delete(k)
                s.commit()
