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
  - Costs are in credits (see credits.py): 1 credit per 1-10 screenshots, or per 1-10 screens
    found in a Figma frame or PDF; 1 credit per 1-10 chat turns, from the first turn.
  - Charge only after the work succeeds; if credits are taken up front, give them back on failure.
  - People listed in SMOKE_TEST_USER_IDS (our own test accounts) are never charged.

Plain API keys (not subscribers) keep their separate per-key pool in usage_service.py.
"""

import os
from typing import Optional

from sqlmodel import Session

from .subscription_service import (
    check_balance,
    consume_credits,
    refund_analysis,
    refund_credits,
    remaining_analyses,
)

# Same prefix mcp_oauth uses for a signed-in subscriber's connector identity.
CREDIT_KEY_PREFIX = "wp-user:"


def credit_key(user_id: str) -> str:
    """The identity we record in usage logs for a subscriber (never their login token)."""
    return f"{CREDIT_KEY_PREFIX}{user_id}"


def _smoke_test_users() -> set:
    return {u.strip() for u in os.environ.get("SMOKE_TEST_USER_IDS", "").split(",") if u.strip()}


def is_exempt(user_id: str) -> bool:
    """Our own test accounts are never charged, and nobody is charged on a DEV_MODE server."""
    if os.environ.get("DEV_MODE", "false").lower() in ("true", "1", "yes"):
        return True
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


def precheck(session: Session, user_id: str, credits: int = 1) -> tuple[bool, int, str]:
    """Before running: does the subscriber have `credits` left? Consumes nothing.

    Returns (allowed, remaining, reason).
    """
    if is_exempt(user_id):
        return True, remaining_analyses(session, user_id), "ok"
    return check_balance(session, user_id, credits)


def charge(session: Session, user_id: str, credits: int = 1) -> tuple[int, int]:
    """After a successful analysis: take `credits` from the balance.

    Returns (charged, remaining). Never raises for a short balance: the work already ran and was
    delivered, so if the balance ran short in between we take what is there, not more.
    """
    credits = max(0, int(credits))
    if credits == 0 or is_exempt(user_id):
        return 0, remaining_analyses(session, user_id)
    ok, _reason, _alloc = consume_credits(session, user_id, credits)
    if ok:
        return credits, remaining_analyses(session, user_id)
    left = remaining_analyses(session, user_id)
    if left > 0:
        consume_credits(session, user_id, left)
        return left, 0
    return 0, 0


def take_upfront(session: Session, user_id: str, credits: int = 1) -> tuple[bool, str, Optional[dict]]:
    """For routes that must charge before running: take `credits` now (all or nothing); hand the
    returned allocation to give_back() if the work then fails. Returns (allowed, reason, allocation)."""
    if is_exempt(user_id):
        return True, "ok", None
    return consume_credits(session, user_id, credits)


def give_back(session: Session, user_id: str, allocation) -> None:
    """Undo take_upfront() / charge() after a failed analysis. Accepts the allocation dict
    (or, from older callers, a single pool name meaning one credit)."""
    if isinstance(allocation, str):
        refund_analysis(session, user_id, allocation)
    elif allocation:
        refund_credits(session, user_id, allocation)
