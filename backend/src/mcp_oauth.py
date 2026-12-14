"""
MCP subscriber sign-in (OAuth 2.1) for the UITraps MCP connector.

How it works, in plain terms:
  1. A subscriber adds the connector in Claude / Figma / Cursor. The app sees a 401 from /mcp
     and discovers our OAuth server through the standard /.well-known metadata.
  2. The app registers itself (dynamic client registration) and opens our sign-in page.
  3. The subscriber types their email. We email them a 6-digit code (proves they own the email).
  4. They type the code. We ask WordPress (Ahmed's aita/v1/mcp/subscription-check endpoint)
     whether that email has an active subscription and what its monthly limit is.
  5. Active -> the app gets an access token. Not active -> a friendly "no subscription" page.
  6. While the token is in use, the subscription is re-checked every
     MCP_SUBSCRIPTION_RECHECK_MINUTES (default 60). Lapsed subscribers are turned away.

Credits: each subscriber is metered through the same api_keys/usage_records tables as API keys,
under a reserved synthetic key "wp-user:<wordpress user id>", whose monthly_limit is kept in sync
with WordPress's monthly_limit. So _charge() in mcp_server.py works unchanged.

Old API keys keep working (see app.py's MCP middleware). OAuth tokens start with "uitr_at_",
so they are never mistaken for an API key.

Environment variables (all optional except where noted):
  MCP_PUBLIC_BASE_URL            Public URL of this backend. Default: the Railway production URL.
  MCP_SUBSCRIPTION_CHECK_URL     WordPress subscription-check endpoint. Default: staging12.
  WEBHOOK_SECRET                 Already set on Railway; sent as X-Webhook-Secret to WordPress.
  MCP_SUBSCRIPTION_RECHECK_MINUTES  How often to re-check WordPress while a token is used (60).
  MCP_SUBSCRIPTION_GRACE_HOURS   If WordPress can't be reached, trust the last answer this long (72).
  MCP_SUBSCRIBE_URL              Where "not subscribed" people are sent. Default https://uitraps.com/
  MCP_EMAIL_PROVIDER             wordpress | resend | smtp | log. Default: wordpress on Railway,
                                 log (prints the code) locally, unless resend/smtp settings are set.
  MCP_EMAIL_FROM                 From address for sign-in codes (resend / smtp).
  RESEND_API_KEY                 For MCP_EMAIL_PROVIDER=resend.
  MCP_WP_SEND_CODE_URL           WordPress endpoint that emails the code. Default: same site as
                                 MCP_SUBSCRIPTION_CHECK_URL, path .../aita/v1/mcp/send-code.
  MCP_SMTP_HOST / MCP_SMTP_PORT / MCP_SMTP_USER / MCP_SMTP_PASSWORD   For smtp.

Copyright © 2009-present UI Traps LLC. All Rights Reserved.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import smtplib
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from sqlmodel import Session, select

from fastmcp.server.auth.auth import AccessToken, OAuthProvider

from .database import (
    APIKey,
    McpOAuthClient,
    McpOAuthGrant,
    McpSignInRequest,
    McpSubscriber,
    engine,
)

logger = logging.getLogger(__name__)

# ── Settings ──────────────────────────────────────────────────────────────────

PUBLIC_BASE_URL = os.environ.get(
    "MCP_PUBLIC_BASE_URL", "https://uitrapsplatform-production.up.railway.app"
).rstrip("/")
MCP_PATH = "/mcp"
RESOURCE_URL = f"{PUBLIC_BASE_URL}{MCP_PATH}"
RESOURCE_METADATA_URL = f"{PUBLIC_BASE_URL}/.well-known/oauth-protected-resource{MCP_PATH}"

SUBSCRIPTION_CHECK_URL = os.environ.get(
    "MCP_SUBSCRIPTION_CHECK_URL",
    "https://staging12.uitraps.com/wp-json/aita/v1/mcp/subscription-check",
)
# Ahmed's plugin endpoint that emails the sign-in code (same site + secret as the subscription check).
WP_SEND_CODE_URL = os.environ.get(
    "MCP_WP_SEND_CODE_URL",
    SUBSCRIPTION_CHECK_URL.rsplit("/", 1)[0] + "/send-code",
)
SUBSCRIBE_URL = os.environ.get("MCP_SUBSCRIBE_URL", "https://uitraps.com/")
RECHECK_SECONDS = int(os.environ.get("MCP_SUBSCRIPTION_RECHECK_MINUTES", "60")) * 60
GRACE_SECONDS = int(os.environ.get("MCP_SUBSCRIPTION_GRACE_HOURS", "72")) * 3600

SCOPE = "uitraps"
ACCESS_TOKEN_PREFIX = "uitr_at_"
REFRESH_TOKEN_PREFIX = "uitr_rt_"
CODE_PREFIX = "uitr_ac_"
ACCESS_TOKEN_TTL = 3600                 # 1 hour
REFRESH_TOKEN_TTL = 30 * 24 * 3600      # 30 days
AUTH_CODE_TTL = 300                     # 5 minutes
SIGNIN_TTL = 20 * 60                    # sign-in page valid for 20 minutes
EMAIL_CODE_TTL = 10 * 60                # emailed code valid for 10 minutes
MAX_CODE_ATTEMPTS = 5
MAX_CODES_PER_EMAIL_PER_HOUR = 5

# Shared allowance (default): the connector draws from the SAME monthly allowance as the website
# analyzer (user_subscriptions, synced by the WooCommerce webhooks; 5 monthly / 10 annual plus any
# purchased extra analyses), 1 per analysis. Set MCP_SHARED_ALLOWANCE=false to give the connector
# its own separate pool of WordPress's monthly_limit credits (1 per image/page/frame).
SHARED_ALLOWANCE = os.environ.get("MCP_SHARED_ALLOWANCE", "true").strip().lower() not in ("0", "false", "no", "off")

# Synthetic api_keys row that meters a subscriber's credits. Reserved: app.py refuses
# any bearer API key that starts with this, so nobody can spend a subscriber's credits.
CREDIT_KEY_PREFIX = "wp-user:"


def credit_key_for(user_id: str) -> str:
    return f"{CREDIT_KEY_PREFIX}{user_id}"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.utcnow()


def _normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def _looks_like_email(email: str) -> bool:
    if not email or len(email) > 254 or " " in email or email.count("@") != 1:
        return False
    local, domain = email.split("@")
    return bool(local) and "." in domain and not domain.startswith(".") and not domain.endswith(".")


# ── WordPress subscription check ──────────────────────────────────────────────

class SubscriptionCheckError(Exception):
    """WordPress could not be reached or gave an unusable answer."""


@dataclass
class SubscriptionInfo:
    user_id: Optional[str]
    email: str
    active: bool
    status: Optional[str]
    monthly_limit: int
    subscription_end: Optional[str]
    subscription_start: Optional[str] = None
    next_renewal: Optional[str] = None


async def check_subscription(email: str) -> SubscriptionInfo:
    """Ask WordPress whether this email has an active subscription (Ahmed's endpoint)."""
    secret = os.environ.get("WEBHOOK_SECRET", "")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                SUBSCRIPTION_CHECK_URL,
                json={"email": email},
                headers={"X-Webhook-Secret": secret, "Accept": "application/json"},
            )
    except httpx.HTTPError as e:
        raise SubscriptionCheckError(f"could not reach WordPress: {e}") from e

    # A "no such user" answer may come back as 404 — treat it as "not subscribed".
    if resp.status_code == 404:
        return SubscriptionInfo(None, email, False, "not_found", 0, None)
    if resp.status_code != 200:
        raise SubscriptionCheckError(f"WordPress returned HTTP {resp.status_code}: {resp.text[:200]}")
    try:
        data = resp.json()
    except ValueError as e:
        raise SubscriptionCheckError("WordPress returned non-JSON") from e

    user_id = data.get("user_id")
    active = bool(data.get("active_subscription")) and user_id not in (None, "", 0, "0")
    try:
        limit = int(data.get("monthly_limit") or 0)
    except (TypeError, ValueError):
        limit = 0
    return SubscriptionInfo(
        user_id=str(user_id) if user_id not in (None, "") else None,
        email=_normalize_email(data.get("email") or email),
        active=active,
        status=data.get("subscription_status"),
        monthly_limit=limit,
        subscription_end=data.get("subscription_end"),
        subscription_start=data.get("subscription_start"),
        next_renewal=data.get("next_renewal"),
    )


def _save_subscriber(session: Session, info: SubscriptionInfo) -> Optional[McpSubscriber]:
    """Store the latest WordPress answer and keep the credit key's monthly limit in sync."""
    if not info.user_id:
        return None
    sub = session.exec(select(McpSubscriber).where(McpSubscriber.user_id == info.user_id)).first()
    if not sub:
        sub = McpSubscriber(user_id=info.user_id, email=info.email)
    sub.email = info.email
    sub.active = info.active
    sub.subscription_status = info.status
    sub.monthly_limit = info.monthly_limit
    sub.subscription_end = info.subscription_end
    sub.last_checked_at = _now()
    session.add(sub)

    key = credit_key_for(info.user_id)
    api_key = session.exec(select(APIKey).where(APIKey.key == key)).first()
    if not api_key:
        api_key = APIKey(key=key, tier="subscriber", monthly_limit=info.monthly_limit)
    api_key.monthly_limit = info.monthly_limit
    api_key.is_active = info.active
    api_key.updated_at = _now()
    session.add(api_key)
    session.commit()
    if SHARED_ALLOWANCE and info.active:
        _ensure_shared_allowance(session, info)
    session.refresh(sub)
    return sub


def _ensure_shared_allowance(session: Session, info: SubscriptionInfo) -> None:
    """Make sure the website's allowance row exists for this subscriber. The WooCommerce webhooks
    own that row; we only create it when it's missing (e.g. a subscriber who has never been
    synced), and never reset usage on an existing one."""
    from .database import UserSubscription
    from .subscription_service import _parse_iso_utc

    row = session.exec(select(UserSubscription).where(UserSubscription.user_id == info.user_id)).first()
    if row:
        return
    def _dt(v):
        try:
            return _parse_iso_utc(v)
        except (TypeError, ValueError):
            return None
    session.add(UserSubscription(
        user_id=info.user_id,
        subscription_status="active",
        monthly_limit=info.monthly_limit,
        subscription_start=_dt(info.subscription_start),
        subscription_end=_dt(info.subscription_end),
        next_renewal=_dt(info.next_renewal),
    ))
    session.commit()


# ── Sign-in code email ────────────────────────────────────────────────────────

class EmailNotConfigured(Exception):
    pass


def _email_provider() -> str:
    explicit = os.environ.get("MCP_EMAIL_PROVIDER", "").strip().lower()
    if explicit:
        return explicit
    if os.environ.get("MCP_WP_SEND_CODE_URL"):
        return "wordpress"
    if os.environ.get("RESEND_API_KEY"):
        return "resend"
    if os.environ.get("MCP_SMTP_HOST"):
        return "smtp"
    deployed = any(os.environ.get(v) for v in ("RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID", "RAILWAY_SERVICE_ID"))
    # On Railway the website sends the code (decided 2026-12). Locally, just log it.
    return "wordpress" if deployed else "log"


def _code_email_text(code: str, client_name: str) -> tuple[str, str]:
    subject = f"Your UI Traps sign-in code: {code}"
    body = (
        f"Your UI Traps sign-in code is {code}\n\n"
        f"Enter it on the sign-in page to connect {client_name} to the UI Traps Analyzer.\n"
        f"The code expires in {EMAIL_CODE_TTL // 60} minutes.\n\n"
        "If you didn't try to sign in, you can ignore this email.\n"
    )
    return subject, body


async def send_code_email(email: str, code: str, client_name: str) -> None:
    provider = _email_provider()
    subject, body = _code_email_text(code, client_name)
    sender = os.environ.get("MCP_EMAIL_FROM", "UI Traps <no-reply@uitraps.com>")

    if provider == "resend":
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {os.environ.get('RESEND_API_KEY', '')}"},
                json={"from": sender, "to": [email], "subject": subject, "text": body},
            )
        if resp.status_code >= 300:
            raise RuntimeError(f"Resend returned HTTP {resp.status_code}: {resp.text[:200]}")
        return

    if provider == "wordpress":
        # WordPress (which already sends store emails) sends the code via Ahmed's plugin:
        # POST {email, code, expires_minutes, client_name} with X-Webhook-Secret -> 2xx when sent.
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                WP_SEND_CODE_URL,
                headers={"X-Webhook-Secret": os.environ.get("WEBHOOK_SECRET", "")},
                json={"email": email, "code": code, "expires_minutes": EMAIL_CODE_TTL // 60,
                      "client_name": client_name},
            )
        if resp.status_code >= 300:
            raise RuntimeError(f"WordPress send-code returned HTTP {resp.status_code}: {resp.text[:200]}")
        return

    if provider == "smtp":
        # Note: Railway blocks outbound SMTP on some plans; prefer resend/wordpress there.
        def _send():
            msg = EmailMessage()
            msg["From"], msg["To"], msg["Subject"] = sender, email, subject
            msg.set_content(body)
            port = int(os.environ.get("MCP_SMTP_PORT", "587"))
            with smtplib.SMTP(os.environ["MCP_SMTP_HOST"], port, timeout=15) as s:
                s.starttls()
                if os.environ.get("MCP_SMTP_USER"):
                    s.login(os.environ["MCP_SMTP_USER"], os.environ.get("MCP_SMTP_PASSWORD", ""))
                s.send_message(msg)
        await asyncio.to_thread(_send)
        return

    if provider == "log":
        # Local development only — never chosen automatically on Railway.
        logger.warning("[mcp-oauth] DEV sign-in code for %s: %s", email, code)
        return

    raise EmailNotConfigured("No email provider configured for MCP sign-in codes.")


# ── OAuth authorization server ────────────────────────────────────────────────

class UITrapsOAuthProvider(OAuthProvider):
    """OAuth server for MCP clients, backed by Postgres. Users are WordPress subscribers."""

    def __init__(self):
        super().__init__(
            base_url=PUBLIC_BASE_URL,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        )

    # Clients ---------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with Session(engine) as session:
            row = session.exec(select(McpOAuthClient).where(McpOAuthClient.client_id == client_id)).first()
        return OAuthClientInformationFull.model_validate_json(row.client_info) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with Session(engine) as session:
            session.add(McpOAuthClient(client_id=client_info.client_id, client_info=client_info.model_dump_json()))
            session.commit()

    # Authorization ---------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Park the request and send the user to our email sign-in page."""
        request_id = secrets.token_urlsafe(24)
        with Session(engine) as session:
            session.add(McpSignInRequest(
                request_id=request_id,
                client_id=client.client_id,
                params=params.model_dump_json(),
                expires_at=_now() + timedelta(seconds=SIGNIN_TTL),
            ))
            session.commit()
        return f"{PUBLIC_BASE_URL}/oauth/signin?{urlencode({'req': request_id})}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        with Session(engine) as session:
            g = self._find_grant(session, authorization_code, "code")
            if not g or g.client_id != client.client_id:
                return None
            extra = json.loads(g.extra or "{}")
            return AuthorizationCode(
                code=authorization_code,
                scopes=g.scopes.split() if g.scopes else [],
                expires_at=_epoch(g.expires_at),
                client_id=g.client_id,
                code_challenge=extra["code_challenge"],
                redirect_uri=extra["redirect_uri"],
                redirect_uri_provided_explicitly=extra["redirect_uri_provided_explicitly"],
                resource=g.resource,
                subject=g.subject,
            )

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        with Session(engine) as session:
            g = self._find_grant(session, authorization_code.code, "code")
            if not g:
                raise TokenError("invalid_grant", "authorization code already used or expired")
            g.revoked = True  # single use
            session.add(g)
            token = self._issue_tokens(session, client.client_id, g.subject,
                                       authorization_code.scopes, authorization_code.resource)
            session.commit()
            return token

    # Refresh ---------------------------------------------------------------

    async def load_refresh_token(self, client, refresh_token: str) -> RefreshToken | None:
        with Session(engine) as session:
            g = self._find_grant(session, refresh_token, "refresh")
            if not g or g.client_id != client.client_id:
                return None
            return RefreshToken(token=refresh_token, client_id=g.client_id,
                                scopes=g.scopes.split() if g.scopes else [],
                                expires_at=_epoch(g.expires_at), resource=g.resource, subject=g.subject)

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        with Session(engine) as session:
            g = self._find_grant(session, refresh_token.token, "refresh")
            if not g:
                raise TokenError("invalid_grant", "refresh token revoked or expired")
            sub = session.exec(select(McpSubscriber).where(McpSubscriber.user_id == g.subject)).first()
            if sub is not None and not sub.active:
                raise TokenError("invalid_grant", "subscription is not active")
            g.revoked = True  # rotate
            session.add(g)
            token = self._issue_tokens(session, client.client_id, g.subject,
                                       scopes or refresh_token.scopes, g.resource)  # older mcp RefreshToken has no .resource
            session.commit()
            return token

    # Access tokens ---------------------------------------------------------

    async def load_access_token(self, token: str) -> AccessToken | None:
        with Session(engine) as session:
            g = self._find_grant(session, token, "access")
            if not g:
                return None
            # `subject` is a field only in newer mcp releases; also carry it in `claims` so the
            # WordPress user ID survives on older ones (read back via _token_subject).
            return AccessToken(token=token, client_id=g.client_id,
                               scopes=g.scopes.split() if g.scopes else [],
                               expires_at=_epoch(g.expires_at), resource=g.resource, subject=g.subject,
                               claims={"sub": g.subject})

    async def revoke_token(self, token) -> None:
        with Session(engine) as session:
            g = session.exec(select(McpOAuthGrant).where(McpOAuthGrant.token_hash == _hash(token.token))).first()
            if g:
                g.revoked = True
                session.add(g)
                session.commit()

    # Helpers ---------------------------------------------------------------

    @staticmethod
    def _find_grant(session: Session, raw: str, kind: str) -> Optional[McpOAuthGrant]:
        g = session.exec(select(McpOAuthGrant).where(McpOAuthGrant.token_hash == _hash(raw))).first()
        if not g or g.kind != kind or g.revoked or g.expires_at <= _now():
            return None
        return g

    @staticmethod
    def _issue_tokens(session: Session, client_id: str, subject: str, scopes: list[str],
                      resource: Optional[str]) -> OAuthToken:
        access = ACCESS_TOKEN_PREFIX + secrets.token_urlsafe(32)
        refresh = REFRESH_TOKEN_PREFIX + secrets.token_urlsafe(32)
        scope_str = " ".join(scopes or [])
        for raw, kind, ttl in ((access, "access", ACCESS_TOKEN_TTL), (refresh, "refresh", REFRESH_TOKEN_TTL)):
            session.add(McpOAuthGrant(token_hash=_hash(raw), kind=kind, client_id=client_id,
                                      subject=subject, scopes=scope_str, resource=resource,
                                      expires_at=_now() + timedelta(seconds=ttl)))
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TOKEN_TTL,
                          refresh_token=refresh, scope=scope_str or None)


def _epoch(dt: datetime) -> int:
    # Stored datetimes are naive UTC.
    return int((dt - datetime(1970, 1, 1)).total_seconds())


provider = UITrapsOAuthProvider()


def oauth_routes():
    """Discovery + OAuth endpoints to add at the app root: /.well-known/*, /authorize, /token,
    /register, /revoke."""
    return provider.get_routes(mcp_path=MCP_PATH)


# ── Ending a subscriber's connector access ────────────────────────────────────

def revoke_subscriber_access(session: Session, user_id: str) -> int:
    """End a subscriber's connector sessions right away (their subscription expired).

    Called from the WooCommerce "expired" webhook, so access stops now instead of at the next
    periodic WordPress re-check. Every access and refresh token they hold is revoked, so their AI
    tool must sign in again, and that sign-in asks WordPress, which will say no until they renew.
    Returns how many tokens were revoked.
    """
    user_id = str(user_id)
    grants = session.exec(
        select(McpOAuthGrant).where(McpOAuthGrant.subject == user_id, McpOAuthGrant.revoked == False)  # noqa: E712
    ).all()
    for g in grants:
        g.revoked = True
        session.add(g)

    sub = session.exec(select(McpSubscriber).where(McpSubscriber.user_id == user_id)).first()
    if sub:
        sub.active = False
        sub.subscription_status = "expired"
        sub.last_checked_at = _now()
        session.add(sub)

    key = session.exec(select(APIKey).where(APIKey.key == credit_key_for(user_id))).first()
    if key:
        key.is_active = False
        key.updated_at = _now()
        session.add(key)

    session.commit()
    if grants:
        logger.info("[mcp-oauth] subscription expired for user %s — revoked %d connector token(s)",
                    user_id, len(grants))
    return len(grants)


# ── Request authentication for /mcp ───────────────────────────────────────────

@dataclass
class McpAuthResult:
    credit_key: Optional[str] = None   # api_keys.key to meter against
    status: int = 200
    error: Optional[str] = None


def _token_subject(access) -> Optional[str]:
    """The WordPress user ID on an access token, whichever mcp release built the object."""
    subject = getattr(access, "subject", None)
    if not subject:
        subject = (getattr(access, "claims", None) or {}).get("sub")
    return subject or None


def is_oauth_token(token: str) -> bool:
    return token.startswith(ACCESS_TOKEN_PREFIX)


async def authenticate_oauth_token(token: str) -> McpAuthResult:
    """Validate an OAuth access token and the subscriber's subscription (re-checked periodically)."""
    access = await provider.load_access_token(token)
    subject = _token_subject(access) if access else None
    if not subject:
        return McpAuthResult(status=401, error="invalid_token")

    with Session(engine) as session:
        sub = session.exec(select(McpSubscriber).where(McpSubscriber.user_id == subject)).first()
    if not sub:
        return McpAuthResult(status=401, error="invalid_token")

    age = (_now() - sub.last_checked_at).total_seconds()
    if age > RECHECK_SECONDS:
        try:
            info = await check_subscription(sub.email)
            if info.user_id and info.user_id != sub.user_id:
                # Email now maps to a different WordPress user; refuse the old token.
                info = SubscriptionInfo(sub.user_id, sub.email, False, "user_changed", 0, None)
            elif not info.user_id:
                info = SubscriptionInfo(sub.user_id, sub.email, False, info.status, 0, None)
            with Session(engine) as session:
                sub = _save_subscriber(session, info) or sub
        except SubscriptionCheckError as e:
            logger.warning("[mcp-oauth] subscription re-check failed for user %s: %s", sub.user_id, e)
            if age > GRACE_SECONDS:
                return McpAuthResult(status=503, error=(
                    "We couldn't confirm your UI Traps subscription right now. Please try again later."))

    if not sub.active:
        return McpAuthResult(status=403, error=(
            f"Your UI Traps subscription isn't active. Renew it at {SUBSCRIBE_URL} "
            "and then reconnect the connector."))
    return McpAuthResult(credit_key=credit_key_for(sub.user_id))


def www_authenticate_header(error: Optional[str] = None) -> str:
    parts = [f'resource_metadata="{RESOURCE_METADATA_URL}"', f'scope="{SCOPE}"']
    if error:
        parts.insert(0, f'error="{error}"')
    return "Bearer " + ", ".join(parts)


# ── Sign-in pages ─────────────────────────────────────────────────────────────

router = APIRouter()

_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0"><title>{title}</title>
<style>
body{{margin:0;font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f5f6f8;color:#1f2937}}
.card{{max-width:420px;margin:64px auto;background:#fff;border-radius:12px;padding:32px;box-shadow:0 4px 24px rgba(0,0,0,.08)}}
h1{{font-size:22px;margin:0 0 8px}} p{{line-height:1.5;color:#4b5563}}
label{{display:block;font-weight:600;margin:20px 0 6px}}
input{{width:100%;box-sizing:border-box;padding:12px;border:1px solid #d1d5db;border-radius:8px;font-size:16px}}
button,.btn{{display:inline-block;margin-top:20px;width:100%;box-sizing:border-box;padding:12px;border:0;border-radius:8px;
background:#1d4ed8;color:#fff;font-size:16px;font-weight:600;cursor:pointer;text-align:center;text-decoration:none}}
.err{{background:#fef2f2;color:#991b1b;padding:10px 12px;border-radius:8px;margin-top:16px}}
.brand{{font-weight:700;letter-spacing:.04em;color:#1d4ed8;font-size:13px;text-transform:uppercase}}
.small{{font-size:13px;color:#6b7280}}
</style></head><body><div class="card"><div class="brand">UI Traps</div>{body}</div></body></html>"""


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=html.escape(title), body=body), status_code=status,
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


def _load_request(session: Session, request_id: str) -> Optional[McpSignInRequest]:
    if not request_id:
        return None
    r = session.exec(select(McpSignInRequest).where(McpSignInRequest.request_id == request_id)).first()
    if not r or r.completed or r.expires_at <= _now():
        return None
    return r


def _client_name(client_id: str) -> str:
    with Session(engine) as session:
        row = session.exec(select(McpOAuthClient).where(McpOAuthClient.client_id == client_id)).first()
    if row:
        try:
            name = json.loads(row.client_info).get("client_name")
            if name:
                return str(name)[:80]
        except ValueError:
            pass
    return "your AI app"


def _expired_page() -> HTMLResponse:
    return _page("Sign-in expired", "<h1>This sign-in link has expired</h1>"
                 "<p>Go back to your AI app and connect the UI Traps connector again.</p>", 400)


def _email_form(req: str, client_name: str, error: str = "", email: str = "") -> HTMLResponse:
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    return _page("Sign in to UI Traps", f"""
<h1>Sign in to UI Traps</h1>
<p>Connect <b>{html.escape(client_name)}</b> to the UI Traps Analyzer. Use the email address of your
UI Traps subscription. We'll email you a 6-digit code.</p>{err}
<form method="post" action="/oauth/send-code">
<input type="hidden" name="req" value="{html.escape(req)}">
<label for="email">Email</label>
<input id="email" name="email" type="email" autocomplete="email" required value="{html.escape(email)}" autofocus>
<button type="submit">Email me a code</button></form>""")


def _code_form(req: str, email: str, error: str = "") -> HTMLResponse:
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    return _page("Enter your code", f"""
<h1>Check your email</h1>
<p>We sent a 6-digit code to <b>{html.escape(email)}</b>. It expires in {EMAIL_CODE_TTL // 60} minutes.</p>{err}
<form method="post" action="/oauth/verify">
<input type="hidden" name="req" value="{html.escape(req)}">
<label for="code">Code</label>
<input id="code" name="code" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9 ]*" maxlength="7" required autofocus>
<button type="submit">Sign in</button></form>
<p class="small">Didn't get it? Check your spam folder, or <a href="/oauth/signin?req={html.escape(req)}">use a different email</a>.</p>""")


@router.get("/oauth/signin", include_in_schema=False)
async def signin_page(req: str = ""):
    with Session(engine) as session:
        r = _load_request(session, req)
    if not r:
        return _expired_page()
    return _email_form(req, _client_name(r.client_id))


@router.post("/oauth/send-code", include_in_schema=False)
async def send_code(req: str = Form(""), email: str = Form("")):
    email = _normalize_email(email)
    with Session(engine) as session:
        r = _load_request(session, req)
        if not r:
            return _expired_page()
        client_name = _client_name(r.client_id)
        if not _looks_like_email(email):
            return _email_form(req, client_name, "Please enter a valid email address.", email)

        hour_ago = _now() - timedelta(hours=1)
        recent = session.exec(select(McpSignInRequest).where(
            McpSignInRequest.email == email, McpSignInRequest.code_sent_at != None,  # noqa: E711
            McpSignInRequest.code_sent_at > hour_ago)).all()
        if len(recent) >= MAX_CODES_PER_EMAIL_PER_HOUR:
            return _email_form(req, client_name, "Too many codes were sent to this email. "
                               "Please wait a while and try again.", email)

        code = f"{secrets.randbelow(1_000_000):06d}"
        r.email = email
        r.code_hash = _hash(f"{r.request_id}:{code}")
        r.code_sent_at = _now()
        r.attempts = 0
        session.add(r)
        session.commit()

    try:
        await send_code_email(email, code, client_name)
    except EmailNotConfigured:
        logger.error("[mcp-oauth] sign-in email is not configured (set MCP_EMAIL_PROVIDER)")
        return _email_form(req, client_name, "Sign-in by email isn't set up yet. Please contact UI Traps support.", email)
    except Exception as e:
        logger.error("[mcp-oauth] could not send sign-in code to %s: %s", email, e)
        return _email_form(req, client_name, "We couldn't send the email. Please try again.", email)
    return _code_form(req, email)


@router.post("/oauth/verify", include_in_schema=False)
async def verify_code(req: str = Form(""), code: str = Form("")):
    code = "".join(ch for ch in code if ch.isdigit())
    with Session(engine) as session:
        r = _load_request(session, req)
        if not r or not r.email or not r.code_hash or not r.code_sent_at:
            return _expired_page()
        email = r.email
        if (_now() - r.code_sent_at).total_seconds() > EMAIL_CODE_TTL:
            return _email_form(req, _client_name(r.client_id), "That code has expired. Please request a new one.", email)
        if r.attempts >= MAX_CODE_ATTEMPTS:
            return _email_form(req, _client_name(r.client_id), "Too many wrong codes. Please request a new one.", email)
        r.attempts += 1
        session.add(r)
        session.commit()
        if not hmac.compare_digest(r.code_hash, _hash(f"{r.request_id}:{code}")):
            return _code_form(req, email, "That code isn't right. Please check it and try again.")

    # Email is verified. Now ask WordPress about the subscription.
    try:
        info = await check_subscription(email)
    except SubscriptionCheckError as e:
        logger.error("[mcp-oauth] subscription check failed for %s: %s", email, e)
        return _page("Please try again", "<h1>We couldn't check your subscription</h1>"
                     "<p>Something went wrong on our side. Please try again in a few minutes.</p>", 503)

    with Session(engine) as session:
        _save_subscriber(session, info)
        if not info.active or not info.user_id:
            return _page("No active subscription", f"""
<h1>No active subscription</h1>
<p>We couldn't find an active UI Traps subscription for <b>{html.escape(email)}</b>.
The AI connector is included with a UI Traps subscription.</p>
<a class="btn" href="{html.escape(SUBSCRIBE_URL)}">See plans</a>
<p class="small">Subscribed with a different email? <a href="/oauth/signin?req={html.escape(req)}">Try another email</a>.</p>""", 403)

        r = _load_request(session, req)
        if not r:
            return _expired_page()
        params = AuthorizationParams.model_validate_json(r.params)
        client_id = r.client_id
        auth_code = CODE_PREFIX + secrets.token_urlsafe(32)
        session.add(McpOAuthGrant(
            token_hash=_hash(auth_code), kind="code", client_id=r.client_id, subject=info.user_id,
            scopes=" ".join(params.scopes or [SCOPE]), resource=params.resource,
            extra=json.dumps({
                "code_challenge": params.code_challenge,
                "redirect_uri": str(params.redirect_uri),
                "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            }),
            expires_at=_now() + timedelta(seconds=AUTH_CODE_TTL),
        ))
        r.completed = True
        session.add(r)
        session.commit()

    query = {"code": auth_code}
    if params.state is not None:
        query["state"] = params.state
    redirect = str(params.redirect_uri)
    sep = "&" if "?" in redirect else "?"
    logger.info("[mcp-oauth] signed in WordPress user %s via %s", info.user_id, client_id)
    return RedirectResponse(f"{redirect}{sep}{urlencode(query)}", status_code=302)
