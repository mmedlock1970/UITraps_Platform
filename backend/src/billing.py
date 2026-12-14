"""
One balance for every way a subscriber runs an analysis.

A subscriber's analyses all come out of the same place, the `user_subscriptions` row that the
WooCommerce webhooks keep in sync (monthly allowance first, then purchased extras), whether
they run the analysis:
  - on the website (the embedded analyzer, /api/ask),
  - through the older routes the embedded analyzer still calls with its login token in the
    `api_key` field (chat-mode Figma/PDF and others), or
  - through the connector (MCP), after signing in with their email.

Rules:
  - One analysis costs 1 (sizing by screen count is a later step).
  - Charge only after the analysis succeeds; if one is taken up front, give it back on failure.
  - People listed in SMOKE_TEST_USER_IDS (our own test accounts) are never charged.

Plain API keys (not subscribers) keep their separate per-key pool in usage_service.py.
"""

import os
from typing import Optional

from sqlmodel import Session

from .subscription_service import (
    check_balance,
    consume_analysis,
    refund_analysis,
    remaining_analyses,
)

ANALYSIS_COST = 1

# Same prefix mcp_oauth uses for a signed-in subscriber's connector identity.
CREDIT_KEY_PREFIX = "wp-user:"


def credit_key(user_id: str) -> str:
    """The identity we record in usage logs for a subscriber (never their login token)."""
    return f"{CREDIT_KEY_PREFIX}{user_id}"


def _smoke_test_users() -> set:
    return {u.strip() for u in os.environ.get("SMOKE_TEST_USER_IDS", "").split(",") if u.strip()}


def is_exempt(user_id: str) -> bool:
    """Our own test accounts are never charged."""
    return str(user_id) in _smoke_test_users()


def subscriber_for_api_key(api_key: str) -> Optional[str]:
    """WordPress user ID if `api_key` is a valid subscriber login token (JWT), else None."""
    if not api_key:
        return None
    from .auth.dependencies import verify_wordpress_token
    return verify_wordpress_token(api_key)


def subscriber_for_credit_key(key: str) -> Optional[str]:
    """WordPress user ID if `key` is a signed-in connector subscriber's identity, else None."""
    if key and key.startswith(CREDIT_KEY_PREFIX):
        uid = key[len(CREDIT_KEY_PREFIX):]
        return uid or None
    return None


def precheck(session: Session, user_id: str) -> tuple[bool, int, str]:
    """Before running: is there at least one analysis left? Consumes nothing.

    Returns (allowed, remaining, reason).
    """
    if is_exempt(user_id):
        return True, remaining_analyses(session, user_id), "ok"
    return check_balance(session, user_id)


def charge(session: Session, user_id: str) -> tuple[int, int]:
    """After a successful analysis: take one from the balance.

    Returns (charged, remaining). Never raises for an empty balance: the analysis already ran
    and was delivered, so a race that emptied the balance in between is not the user's problem.
    """
    if is_exempt(user_id):
        return 0, remaining_analyses(session, user_id)
    ok, _reason, _source = consume_analysis(session, user_id)
    return (ANALYSIS_COST if ok else 0), remaining_analyses(session, user_id)


def take_upfront(session: Session, user_id: str) -> tuple[bool, str, Optional[str]]:
    """For routes that must charge before running: take one now; hand `source` to give_back()
    if the analysis then fails. Returns (allowed, reason, source)."""
    if is_exempt(user_id):
        return True, "ok", None
    return consume_analysis(session, user_id)


def give_back(session: Session, user_id: str, source: Optional[str]) -> None:
    """Undo take_upfront() after a failed analysis."""
    refund_analysis(session, user_id, source)
