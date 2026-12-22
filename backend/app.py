"""
UITraps Unified Platform - Web API

Combines UI Traps analysis (image/video) and RAG chat into a single API.
Existing endpoints (/analyze, /analyze-multi, /analyze-video) unchanged.
New endpoints (/api/chat, /api/ask) use JWT auth for the unified experience.

Copyright © 2009-present UI Traps LLC. All Rights Reserved.
"""

import os
import re
import json
import secrets
import asyncio
import math
import concurrent.futures
import logging
import tempfile
import time
import traceback
from datetime import datetime
from typing import Optional, List
import contextvars
import functools
from pathlib import Path

from dotenv import load_dotenv
load_dotenv()  # Load .env file before other imports

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends, Request, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, HTMLResponse
from pydantic import BaseModel

# Import the existing analyzer
from src.analyzer import UITrapsAnalyzer, MAX_FLOW_SCREENS, skipped_notice
from src.multi_analyzer import MultiAnalyzer
from src.estimator import (
    estimate_single_image,
    estimate_multi_image,
    estimate_video,
    detect_input_type,
    EstimationConstants
)
from src.video_processor import is_ffmpeg_available, VideoProcessor

# Figma, Web Crawler, Site Analyzer, and PDF Analyzer
from src.figma_analyzer import FigmaAnalyzer, FrameLinkRequired, FigmaTokenExpired
from src.formatters import format_report_as_html, get_report_statistics
from src.web_crawler import WebCrawler
from src.site_analyzer import SiteAnalyzer
from src.pdf_analyzer import PdfAnalyzer, is_pymupdf_available
from src import live_findings
from src import screen_counts, screen_groups

# Database persistence for usage tracking
from sqlmodel import Session, select
from sqlalchemy.exc import OperationalError
from src.database import init_db, engine, check_db_connection, is_using_fallback_sqlite
from src.usage_service import (
    get_usage,
    increment_usage,
    get_monthly_limit,
    verify_api_key_db,
    log_analysis,
    get_current_month
)

# Report saver for automatic report persistence
from src.report_saver import save_analysis_report, get_report_saver
from src.database import AnalysisReport

# Subscription and token management
from src.subscription_service import (
    activate_subscription,
    renew_subscription,
    cancel_subscription,
    expire_subscription,
    add_bonus_tokens,
    check_and_consume_token,
    get_usage_summary,
    _parse_iso_utc,
)

# NEW: JWT auth for unified platform
from src.auth import get_current_user
from src.auth.dependencies import verify_wordpress_token

# NEW: Full-context chat pipeline (no RAG - knowledge base injected directly)
from src.chat.ai_service import ChatAIService
from src.chat.chat_service import ChatService

# NEW: Intent router for unified endpoint
from src.router import detect_intent, IntentMode

# MCP server — exposes analysis tools for Claude Desktop, Claude Code, Cursor, etc.
from src.mcp_server import mcp, MCP_AUTH_DISABLED
from src.mcp_context import mcp_api_key
from src import mcp_oauth
from src import billing
from src import credits

logger = logging.getLogger(__name__)

# File-based error log so we can capture crashes regardless of terminal
_LOG_FILE = os.path.join(os.path.dirname(__file__), 'uitraps_error.log')
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(name)s: %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(_LOG_FILE, encoding='utf-8'),
    ]
)

# --- Configuration ---

# Explicit origins for CORS (localhost for dev; uitraps.com domains covered by regex below)
ALLOWED_ORIGINS = os.environ.get(
    "ALLOWED_ORIGINS",
    "http://localhost:3000,http://localhost:5173,http://127.0.0.1:5173"
).split(",")

# Allows uitraps.com and any subdomain (e.g. adrian.uitraps.com, shed.uitraps.com)
ALLOWED_ORIGIN_REGEX = r"https://([\w-]+\.)?uitraps\.com"

# Monthly analysis limit per API key
MONTHLY_LIMIT = int(os.environ.get("MONTHLY_LIMIT", "20"))

# Shared secret for WooCommerce webhook calls (set same value in WordPress and Railway env vars)
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")

# Safety net: on Railway's production environment the local-testing switches are forced off, even
# if someone leaves them set. DEV_MODE there would mean free analyses and an open connector;
# ALLOW_MODEL_OVERRIDE / ALLOW_TWOPASS would let customers choose the model or route.
_FORCED_OFF = []
if os.environ.get("RAILWAY_ENVIRONMENT_NAME", "").strip().lower() == "production":
    for _flag in ("DEV_MODE", "ALLOW_MODEL_OVERRIDE", "ALLOW_TWOPASS"):
        if os.environ.get(_flag, "false").strip().lower() in ("true", "1", "yes"):
            os.environ[_flag] = "false"
            _FORCED_OFF.append(_flag)
    if _FORCED_OFF:
        logger.warning("[security-config] forced OFF on production: %s (delete them in Railway)",
                       ", ".join(_FORCED_OFF))

# One startup line saying which security settings are PRESENT (never their values), so the deploy
# log shows at a glance whether production is configured. Logged on every start, including uvicorn.
logger.info(
    "[security-config] VALID_API_KEYS=%s WEBHOOK_SECRET=%s JWT_SECRET=%s DEV_MODE=%s MCP_AUTH_DISABLED=%s "
    "ALLOW_MODEL_OVERRIDE=%s ALLOW_TWOPASS=%s",
    "set" if os.environ.get("VALID_API_KEYS", "").strip() else "EMPTY",
    "set" if WEBHOOK_SECRET else "EMPTY",
    "set" if len(os.environ.get("JWT_SECRET", "")) >= 32 else "MISSING/SHORT",
    os.environ.get("DEV_MODE", "false").lower() in ("true", "1", "yes"),
    "present (ignored)" if os.environ.get("MCP_AUTH_DISABLED", "").strip() else "absent",
    os.environ.get("ALLOW_MODEL_OVERRIDE", "false").lower() in ("true", "1", "yes"),
    os.environ.get("ALLOW_TWOPASS", "false").lower() in ("true", "1", "yes"),
)

# Simple in-memory cache for Figma file data (avoids hitting API twice for estimate + analyze)
# Key: file_key, Value: {"data": file_data, "timestamp": time.time()}
_figma_cache = {}
FIGMA_CACHE_TTL = 300  # 5 minutes

def get_cached_figma_data(file_key: str):
    """Get Figma file data from cache if still valid."""
    if file_key in _figma_cache:
        cached = _figma_cache[file_key]
        if time.time() - cached["timestamp"] < FIGMA_CACHE_TTL:
            return cached["data"]
        else:
            del _figma_cache[file_key]
    return None

def set_cached_figma_data(file_key: str, data: dict):
    """Cache Figma file data."""
    _figma_cache[file_key] = {"data": data, "timestamp": time.time()}
    # Cleanup old entries (keep max 20)
    if len(_figma_cache) > 20:
        oldest_key = min(_figma_cache.keys(), key=lambda k: _figma_cache[k]["timestamp"])
        del _figma_cache[oldest_key]

def _friendly_api_error(e: Exception) -> HTTPException:
    """Convert raw Anthropic/network errors to user-friendly HTTP exceptions."""
    err = str(e).lower()
    if "credit" in err or "balance" in err or "billing" in err:
        return HTTPException(status_code=402, detail="The AI service is temporarily unavailable due to insufficient API credits. Please contact the administrator.")
    if "rate_limit" in err or "429" in err:
        return HTTPException(status_code=429, detail="Too many requests. Please wait a moment and try again.")
    if "overloaded" in err or "529" in err:
        return HTTPException(status_code=503, detail="The AI service is temporarily overloaded. Please try again in a moment.")
    if "timeout" in err or "timed out" in err:
        return HTTPException(status_code=504, detail="The request timed out. Please try again.")
    return HTTPException(status_code=500, detail="Analysis failed. Please try again.")


# --- Initialize Database ---
# Deployed environments (e.g. Railway) set these; used only to decide how loud to be.
_IS_DEPLOYED = bool(
    os.environ.get("RAILWAY_ENVIRONMENT")
    or os.environ.get("RAILWAY_PROJECT_ID")
    or os.environ.get("RAILWAY_SERVICE_ID")
)

# Module-level DB health, surfaced by /health so a broken connection is visible
# to monitoring instead of only showing up when a webhook fails.
DB_HEALTHY: bool = False
DB_ERROR: Optional[str] = None


def _startup_db_check() -> None:
    """Initialize the DB and verify it is actually reachable, loudly.

    We intentionally do NOT crash the process on failure — image/flow analysis
    works without a database, so the app stays up in degraded mode. But unlike
    before, a bad connection is logged at ERROR with an actionable message and
    reported by /health, rather than being swallowed as a warning.
    """
    global DB_HEALTHY, DB_ERROR

    # A missing DATABASE_URL on a deployed host means we silently fell back to a
    # throwaway SQLite file — the exact class of misconfiguration that hid a
    # broken Postgres connection for a month. Call it out unmistakably.
    if is_using_fallback_sqlite() and _IS_DEPLOYED:
        logger.error(
            "DATABASE_URL is not set on a deployed host — falling back to a local "
            "SQLite file that will NOT persist across restarts. Subscriptions, usage, "
            "and saved reports will be lost. Set DATABASE_URL to your Postgres URL."
        )

    try:
        init_db()  # Create tables if they don't exist
    except Exception as _db_init_err:
        DB_HEALTHY, DB_ERROR = False, str(_db_init_err)
        logger.error(
            "Database is UNREACHABLE at startup — report persistence, usage tracking, "
            "and subscription webhooks are disabled until this is fixed. "
            "Check that DATABASE_URL points at your database. Error: %s",
            _db_init_err,
        )
        return

    ok, err = check_db_connection()
    DB_HEALTHY, DB_ERROR = ok, err
    if ok:
        logger.info("Database connection verified — persistence enabled.")
    else:
        logger.error(
            "Database created its engine but is UNREACHABLE (SELECT 1 failed). "
            "Persistence and webhooks are disabled until this is fixed. Error: %s",
            err,
        )


_startup_db_check()


def _save_report_db(user_id: str, result: dict, analysis_type: str,
                    design_name: str = "", file_name: str = ""):
    """Save an analysis report to the database (JWT-authenticated endpoints only)."""
    if not user_id:
        return
    try:
        stats = dict(result.get("statistics") or {})
        # Persist run details (model, cost, tokens, duration) next to the issue counts so
        # per-customer activity reports can read them from SQL (statistics->'run_details'),
        # not only from the rendered report HTML. Best-effort: absent keys are simply omitted.
        meta = result.get("metadata") or {}
        usage = meta.get("usage") or {}
        _tok_total = sum(
            v for v in (usage.get("input"), usage.get("output"),
                        usage.get("cache_read"), usage.get("cache_creation"))
            if isinstance(v, (int, float))
        ) or meta.get("total_tokens")
        _run_details = {
            "model": meta.get("model"),
            "estimated_cost": meta.get("estimated_cost") or meta.get("total_estimated_cost"),
            "duration_seconds": meta.get("duration_seconds") or meta.get("total_duration_seconds"),
            "mode": meta.get("mode"),
            "tokens_input": usage.get("input"),
            "tokens_output": usage.get("output"),
            "tokens_cache_read": usage.get("cache_read"),
            "tokens_total": _tok_total,
        }
        _run_details = {k: v for k, v in _run_details.items() if v is not None}
        if _run_details:
            stats["run_details"] = _run_details
        report = AnalysisReport(
            user_id=user_id,
            analysis_type=analysis_type,
            design_name=design_name or None,
            file_name=file_name or None,
            html=result.get("html", ""),
            markdown=result.get("markdown"),
            statistics=json.dumps(stats) if stats else None,
        )
        with Session(engine) as session:
            session.add(report)
            session.commit()
    except Exception as e:
        logger.warning(f"[report_db] failed to save report: {e}")

# --- Simple API Key Validation ---
# In production, validate against WooCommerce, Stripe, or database

# For MVP: comma-separated list of valid API keys in environment variable
VALID_API_KEYS = set(
    key.strip()
    for key in os.environ.get("VALID_API_KEYS", "").split(",")
    if key.strip()
)

def _dev_mode_enabled() -> bool:
    return os.environ.get("DEV_MODE", "false").lower() in ("true", "1", "yes")


def verify_api_key(api_key: str, session: Session = None) -> bool:
    """
    Verify API key is valid.

    Accepts, in order:
      1. A valid WordPress-issued JWT for an active subscriber. The embedded analyzer passes its
         login token in the api_key slot of some older routes (report chat, chat-mode PDF/Figma),
         which only worked before because an empty VALID_API_KEYS accepted anything.
      2. A key listed in VALID_API_KEYS (and not deactivated in the database).

    FAIL CLOSED: with VALID_API_KEYS empty, nothing else is accepted unless DEV_MODE is on.
    (Previously an empty list accepted ANY string, including on /mcp.)
    """
    if not api_key:
        return False
    if verify_wordpress_token(api_key):
        return True
    if not VALID_API_KEYS:
        return _dev_mode_enabled()
    if session:
        return verify_api_key_db(session, api_key, VALID_API_KEYS)
    return api_key in VALID_API_KEYS


# --- One balance for subscribers ---
# The embedded analyzer calls some older routes (chat-mode Figma/PDF, ...) with the subscriber's
# login token in the `api_key` field. Those analyses are charged to the subscriber's own balance
# (the same one /api/ask and the connector use), not to a separate per-key pool. See src/billing.py.

def _subscriber_for_key(api_key: str) -> Optional[str]:
    return billing.subscriber_for_api_key(api_key)


def _require_subscriber_balance(session: Session, user_id: str, endpoint: str, kind: str,
                                credits_needed: int = 1) -> None:
    """Turn a subscriber away BEFORE the analysis runs if they don't have the credits for it."""
    ok, _remaining, reason = billing.precheck(session, user_id, credits_needed)
    if not ok:
        log_analysis(session, billing.credit_key(user_id), endpoint, kind, 0, "quota_exceeded")
        raise HTTPException(status_code=402, detail=reason)


_QUESTION_AUDIT_TYPE = "chat_question"


def _website_question_tally(user_id: Optional[str]) -> tuple[int, int]:
    """(questions answered, credits charged for them) for this subscriber on the website this
    calendar month (UTC) — the billing window: 1 credit per 10 questions however they're spread
    (Steve, 2026-12-14). All chats: general, report and /api/ask chat. Counted on OUR server from
    the audit log, never from the conversation the browser sends (the browser trims it)."""
    if not user_id:
        return 0, 0
    from datetime import datetime as _dt
    from sqlmodel import select as _select, func as _func
    from src.database import APIKey as _APIKey, AnalysisAudit as _Audit
    month_start = _dt.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    try:
        with Session(engine) as session:
            db_key = session.exec(_select(_APIKey).where(_APIKey.key == billing.credit_key(user_id))).first()
            if not db_key:
                return 0, 0
            count, charged = session.exec(
                _select(_func.count(), _func.coalesce(_func.sum(_Audit.credits_used), 0)).select_from(_Audit).where(
                    _Audit.api_key_id == db_key.id,
                    _Audit.analysis_type == _QUESTION_AUDIT_TYPE,
                    _Audit.created_at >= month_start,
                )
            ).one()
            return int(count or 0), int(charged or 0)
    except Exception:
        logger.exception("[billing] could not read this month's questions for user %s", user_id)
        return 0, 0


def _website_questions_today(user_id: Optional[str]) -> int:
    """Questions this subscriber has had answered on the website this month (name kept for callers)."""
    return _website_question_tally(user_id)[0]


def _question_credits_due(user_id: Optional[str]) -> int:
    """Credits the next question owes: what this month's questions should have used in all (1 per
    1-10, including this one) minus what they did use. Self-correcting: if two questions run at
    once and the count slips, the next question settles the difference."""
    count, charged = _website_question_tally(user_id)
    return max(0, math.ceil((count + 1) / credits.CHAT_TURNS_PER_CREDIT) - charged)


def _record_question(user_id: Optional[str], charged: int, endpoint: str) -> None:
    """Count one answered website question for this month's tally (and log any credit it used)."""
    if not user_id:
        return
    try:
        with Session(engine) as session:
            log_analysis(session, billing.credit_key(user_id), endpoint, _QUESTION_AUDIT_TYPE,
                         int(charged or 0), "success")
    except Exception:
        logger.exception("[billing] could not record a question for user %s", user_id)


def _chat_credits_due(user_id: Optional[str], history=None) -> int:
    """Questions: 1 credit per 1-10, charged at a subscriber's 1st, 11th, 21st... question of the
    day (UTC), counted on our server. Turns away a subscriber who owes a credit and has none (402).
    Returns the credits to charge after the reply succeeds (0 when already covered, and for
    non-subscribers, dev mode and smoke-test accounts). `history` is no longer used for counting."""
    if not user_id or _dev_mode_enabled():
        return 0
    due = _question_credits_due(user_id)
    if due and not billing.is_exempt(user_id):
        with Session(engine) as session:
            ok, _remaining, reason = billing.precheck(session, user_id, due)
        if not ok:
            raise HTTPException(status_code=402, detail=reason)
    return due


def _charge_chat(user_id: Optional[str], due: int, endpoint: str = "/chat") -> dict:
    """After a successful chat reply: charge what _chat_credits_due said and count the question.
    Returns the credits_used / credits_remaining fields for the response (empty for
    non-subscribers). Never fails the request: the reply has already been produced."""
    if not user_id:
        return {}
    try:
        with Session(engine) as session:
            charged, remaining = billing.charge(session, user_id, due) if due else (0, billing.remaining_analyses(session, user_id))
    except Exception:
        logger.exception("[billing] could not charge chat for user %s", user_id)
        return {}
    if not _dev_mode_enabled():
        _record_question(user_id, charged, endpoint)
    return {"credits_used": charged, "credits_remaining": remaining}


def _charge_subscriber(session: Session, user_id: str, endpoint: str, kind: str,
                       details: Optional[dict] = None, credits_used: int = 1) -> tuple[int, int]:
    """Charge credits after success. Returns (used, limit) shaped like the per-key numbers the
    older responses report, so that limit - used = credits remaining."""
    charged, remaining = billing.charge(session, user_id, credits_used)
    log_analysis(session, billing.credit_key(user_id), endpoint, kind, charged, "success", details)
    return charged, charged + remaining

# --- FastAPI App ---

# Build the MCP ASGI app first so we can chain its lifespan into FastAPI.
# mcp.http_app() carries a lifespan that starts the Streamable-HTTP session
# manager (an anyio task group). If that lifespan never runs, every MCP call
# raises "Task group is not initialized" and returns 500. Mounting alone does
# NOT run it — the parent app must own the lifespan.
_mcp_asgi = mcp.http_app(path="/")

app = FastAPI(
    title="UI Traps Analyzer API",
    description="Analyze UI designs for usability issues using the UI Tenets & Traps framework",
    version="1.0.0",
    lifespan=_mcp_asgi.lifespan,
)

# CORS middleware - allows uitraps.com, all subdomains, and localhost for dev
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["POST", "GET", "DELETE"],
    allow_headers=["*"],
)

# Connector sign-in: accept the app's id/secret from a Basic header too (Figma), and log failed
# code swaps. See src/oauth_compat.py.
from src.oauth_compat import OAuthClientCompat
app.add_middleware(OAuthClientCompat)

# Redirects stay on https, and /mcp is answered without a redirect (strict MCP clients
# refuse an https -> http redirect). See src/public_scheme.py.
from src.public_scheme import PublicSchemeMiddleware
app.add_middleware(PublicSchemeMiddleware, public_base_url=mcp_oauth.PUBLIC_BASE_URL)

# --- MCP auth middleware ---
# Validates API keys for all /mcp/* requests before the MCP sub-app sees them.
# The authenticated key is stored in a contextvar so tools can track usage.

@app.middleware("http")
async def mcp_auth_middleware(request: Request, call_next):
    # Exactly /mcp and /mcp/... (not e.g. /mcp-anything).
    _path = request.url.path
    if not (_path == "/mcp" or _path.startswith("/mcp/")):
        return await call_next(request)

    # Let OPTIONS pass through so CORS preflight works without auth
    if request.method == "OPTIONS":
        return await call_next(request)

    # Public quick-look mode (MCP_AUTH_DISABLED=true): skip the API-key check entirely.
    # No key is read, no key/credits table is touched — the request goes straight to the
    # MCP app (which, in this mode, only exposes the key-free tools/prompt/resource).
    if MCP_AUTH_DISABLED:
        return await call_next(request)

    # Accept key from Authorization: Bearer header or ?api_key= query param
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        api_key = auth_header[7:].strip()
    else:
        api_key = request.query_params.get("api_key", "").strip()

    if not api_key:
        # The WWW-Authenticate header points MCP clients (Claude, Figma, ...) at our OAuth
        # sign-in, so subscribers can connect with their email instead of an API key.
        return JSONResponse(
            status_code=401,
            content={"error": "Authentication required. Sign in with your UI Traps subscription, "
                              "or set Authorization: Bearer <api_key> header."},
            headers={"WWW-Authenticate": mcp_oauth.www_authenticate_header()},
        )

    # Subscriber OAuth token (from the email sign-in). Never falls through to the API-key path,
    # so an expired token gets a 401 (and the client refreshes) instead of being taken as a key.
    if mcp_oauth.is_oauth_token(api_key):
        result = await mcp_oauth.authenticate_oauth_token(api_key)
        if result.error:
            headers = {}
            if result.status == 401:
                headers["WWW-Authenticate"] = mcp_oauth.www_authenticate_header("invalid_token")
            return JSONResponse(status_code=result.status, content={"error": result.error}, headers=headers)
        token = mcp_api_key.set(result.credit_key)
        try:
            return await call_next(request)
        finally:
            mcp_api_key.reset(token)

    # "wp-user:<id>" keys meter subscribers' credits; they can't be used as API keys.
    if api_key.startswith(mcp_oauth.CREDIT_KEY_PREFIX):
        return JSONResponse(status_code=403, content={"error": "Invalid or expired API key."})

    # A subscriber's WordPress login token: bill their own balance (same as the website), by
    # metering under their subscriber identity rather than the token string.
    _wp_user = verify_wordpress_token(api_key)
    if _wp_user:
        token = mcp_api_key.set(mcp_oauth.credit_key_for(_wp_user))
        try:
            return await call_next(request)
        finally:
            mcp_api_key.reset(token)

    with Session(engine) as session:
        if not verify_api_key(api_key, session):
            return JSONResponse(
                status_code=403,
                content={"error": "Invalid or expired API key. Check your UITraps subscription."},
            )

    # Make the key available to MCP tool functions via contextvar
    token = mcp_api_key.set(api_key)
    try:
        return await call_next(request)
    finally:
        mcp_api_key.reset(token)

# --- MCP subscriber sign-in (OAuth) ---
# Discovery (/.well-known/oauth-*), /authorize, /token, /register, /revoke, plus the email
# sign-in pages under /oauth/. See src/mcp_oauth.py.
if not MCP_AUTH_DISABLED:
    app.router.routes.extend(mcp_oauth.oauth_routes())
    app.include_router(mcp_oauth.router)

# --- Mount MCP server ---
# Streamable HTTP endpoint: /mcp  (configure this URL in your MCP client).
# _mcp_asgi is built above (before the FastAPI app) so its lifespan can be
# chained into FastAPI(lifespan=...); mounting here only wires the routes.
try:
    app.mount("/mcp", _mcp_asgi)
    logger.info("MCP server mounted at /mcp")
except Exception as e:
    logger.warning("MCP server could not be mounted: %s", e)


# --- Public report hosting (MCP render_trap_report) ---
# Serves HTML reports the connector stored, at an unguessable path, for 7 days. No auth by
# design — the token IS the credential. Isolated from the /analyze and /mcp paths.
def _report_notice_html(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='UTF-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1.0'>"
        f"<title>{title}</title>"
        "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "font-family:'Open Sans',system-ui,-apple-system,'Segoe UI',sans-serif;background:#f5f7f9;color:#191d22}"
        "@media(prefers-color-scheme:dark){body{background:#1e1e1e;color:#eceef0}}"
        ".c{max-width:440px;text-align:center;padding:32px}"
        "h1{font-family:'Montserrat',system-ui,sans-serif;font-size:20px;margin:0 0 10px}"
        "p{color:#5a6672;line-height:1.6;margin:0}"
        "@media(prefers-color-scheme:dark){p{color:#a2aab3}}</style></head>"
        f"<body><div class='c'><h1>{title}</h1><p>{body}</p></div></body></html>"
    )


@app.get("/r/{token}")
async def serve_connector_report(token: str):
    """Serve a connector-generated HTML report by its unguessable token, for 7 days."""
    from datetime import datetime as _dt, timedelta as _td
    from sqlmodel import Session, select
    from src.database import ConnectorReport
    try:
        with Session(engine) as session:
            row = session.exec(
                select(ConnectorReport).where(ConnectorReport.token == token)
            ).first()
    except Exception as e:
        logger.error("serve_connector_report db error: %s", e)
        return HTMLResponse(
            _report_notice_html("Report unavailable",
                                "This report could not be loaded right now. Please try again later."),
            status_code=503,
        )
    if not row:
        return HTMLResponse(
            _report_notice_html("Report not found",
                                "This report link is not valid. Check that you copied the full link."),
            status_code=404,
        )
    if _dt.utcnow() - row.created_at > _td(days=7):
        return HTMLResponse(
            _report_notice_html("Report expired",
                                "Reports are kept for 7 days. Re-run the analysis to generate a fresh report."),
            status_code=410,
        )
    return HTMLResponse(row.html)


# Initialize analyzer (reuse instance for efficiency)
analyzer = None

def get_analyzer() -> UITrapsAnalyzer:
    """Get or create analyzer instance."""
    global analyzer
    if analyzer is None:
        analyzer = UITrapsAnalyzer()
    return analyzer

# --- Response Models ---

class AnalysisResponse(BaseModel):
    success: bool
    report_html: Optional[str] = None
    report_markdown: Optional[str] = None
    statistics: Optional[dict] = None
    usage: Optional[dict] = None
    error: Optional[str] = None

class UsageResponse(BaseModel):
    used_this_month: int
    limit: int
    remaining: int

class HealthResponse(BaseModel):
    status: str
    timestamp: str
    database: Optional[str] = None       # connected | unavailable | not_configured
    database_error: Optional[str] = None
    version: Optional[str] = None        # short git SHA of the running build


class EstimateResponse(BaseModel):
    success: bool
    input_type: str
    file_count: int
    total_size_mb: float
    estimated_frames: Optional[int] = None
    video_duration_seconds: Optional[float] = None
    time_estimate: dict
    cost_estimate: dict
    ffmpeg_available: bool = True


class MultiAnalysisResponse(BaseModel):
    success: bool
    report_html: Optional[str] = None
    report_markdown: Optional[str] = None
    statistics: Optional[dict] = None
    usage: Optional[dict] = None
    analysis_type: str = "multi_image"
    frame_count: int = 0
    error: Optional[str] = None


class FigmaEstimateResponse(BaseModel):
    success: bool
    file_name: str
    frame_count: int
    has_prototype_flows: bool
    time_estimate: dict
    cost_estimate: dict
    figma_available: bool = True


class UrlEstimateResponse(BaseModel):
    success: bool
    url: str
    estimated_pages: int
    time_estimate: dict
    cost_estimate: dict
    playwright_available: bool = True


class SiteAnalysisResponse(BaseModel):
    success: bool
    report_html: Optional[str] = None
    report_markdown: Optional[str] = None
    statistics: Optional[dict] = None
    site_summary: Optional[dict] = None
    pages_analyzed: int = 0
    analysis_type: str = "site"
    error: Optional[str] = None


# --- Capability Checks ---

# Shown when our own Figma access key has expired: the customer's file is fine, and they can still
# get their analysis by exporting the frame as a PDF.
FIGMA_PRIVATE_MESSAGE = (
    "We can't open this Figma file. It's probably private. In Figma, click Share and set it to "
    "'Anyone with the link can view', then try again.")
FIGMA_NOT_FOUND_MESSAGE = (
    "We couldn't open this Figma file. Check that the link is right and that sharing is set to "
    "'Anyone with the link can view'.")


def _figma_access_error(e: Exception) -> Optional[HTTPException]:
    """A Figma file we may not open (403) or cannot find (404; Figma also says this for some
    private files) -> a 400 that tells the user what to do. None for anything else."""
    status = getattr(getattr(e, "response", None), "status_code", None)
    msg = str(e)
    if status == 403 or (status is None and "403" in msg):
        return HTTPException(status_code=400, detail=FIGMA_PRIVATE_MESSAGE)
    if status == 404 or (status is None and "404" in msg):
        return HTTPException(status_code=400, detail=FIGMA_NOT_FOUND_MESSAGE)
    return None


FIGMA_UNAVAILABLE_MESSAGE = (
    "We can't reach Figma right now (a problem on our side, not with your file or its sharing "
    "settings). Please export the frame as a PDF or PNG and upload that instead, or try again later.")


@app.exception_handler(FigmaTokenExpired)
async def _figma_token_expired(request: Request, exc: FigmaTokenExpired):
    logger.error("[figma] FIGMA_TOKEN rejected (%s): make a new Figma access token and set it in Railway", exc)
    return JSONResponse(status_code=503, content={"detail": FIGMA_UNAVAILABLE_MESSAGE})


def is_figma_available() -> bool:
    """Check if Figma API is configured."""
    return bool(os.environ.get("FIGMA_TOKEN"))


def is_playwright_available() -> bool:
    """Check if Playwright is installed."""
    try:
        from playwright.sync_api import sync_playwright
        return True
    except ImportError:
        return False


# --- Multi-analyzer instance ---
multi_analyzer = None


def get_multi_analyzer() -> MultiAnalyzer:
    """Get or create multi-analyzer instance."""
    global multi_analyzer
    if multi_analyzer is None:
        multi_analyzer = MultiAnalyzer(get_analyzer())
    return multi_analyzer


# --- Chat Service (lazy init) ---
_chat_service = None


def get_chat_service() -> ChatService:
    """
    Get or create chat service instance.

    Uses full context injection - the complete UI Tenets & Traps knowledge base
    is loaded into the system prompt. No external vector database required.

    Returns None if ANTHROPIC_API_KEY is not configured.
    """
    global _chat_service
    if _chat_service is None:
        anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")

        if not anthropic_key:
            return None  # Chat not configured yet

        ai_svc = ChatAIService(
            anthropic_api_key=anthropic_key,
            model=os.environ.get("CHAT_AI_MODEL", "claude-sonnet-5-5"),
            max_tokens=int(os.environ.get("CHAT_MAX_TOKENS", "16000")),
            temperature=float(os.environ.get("CHAT_TEMPERATURE", "0.7")),
        )
        _chat_service = ChatService(ai_svc)
    return _chat_service


# --- Chat Response Models ---

class ChatRequest(BaseModel):
    message: str
    conversationHistory: list[dict] = []


class ChatResponse(BaseModel):
    response: str
    sources: list[str] = []
    usage: Optional[dict] = None
    mode: str = "chat"
    credits_used: Optional[int] = None
    credits_remaining: Optional[int] = None


class UnifiedAskResponse(BaseModel):
    success: bool
    mode: str
    # Chat fields
    response: Optional[str] = None
    sources: Optional[list[str]] = None
    # Analysis fields (single version)
    report_html: Optional[str] = None
    report_markdown: Optional[str] = None
    statistics: Optional[dict] = None
    usage: Optional[dict] = None
    error: Optional[str] = None
    kb_version: Optional[str] = None
    # Credits charged for this request and left afterwards (rule of 10; see src/credits.py).
    credits_used: Optional[int] = None
    credits_remaining: Optional[int] = None
    screens_found: Optional[int] = None    # screens analyzed (what the credits were counted from)


# --- Endpoints ---

@app.get("/", response_model=HealthResponse)
async def root():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat()
    }

# Short git SHA of the running build, injected by Railway at deploy time. Surfaced by /health so
# you can confirm at a glance which commit is actually live (vs. a kept-alive older deployment).
_BUILD_SHA = (os.environ.get("RAILWAY_GIT_COMMIT_SHA", "") or "unknown")[:7]


@app.get("/health", response_model=HealthResponse)
async def health_check():
    """Health check for monitoring.

    Reports database reachability so a broken connection is visible here instead
    of only surfacing when a webhook or persistence call fails. Always returns
    HTTP 200 (the process is up and analysis works even in degraded mode); read
    the `database` field to distinguish healthy from degraded.
    """
    ok, err = check_db_connection()
    if ok:
        database = "connected"
    elif is_using_fallback_sqlite():
        database = "not_configured"
    else:
        database = "unavailable"
    return {
        "status": "healthy" if ok else "degraded",
        "timestamp": datetime.now().isoformat(),
        "database": database,
        "database_error": err,
        "version": _BUILD_SHA,
    }

class AccessCodeRequest(BaseModel):
    code: str = ""

@app.post("/auth/access-code")
async def verify_access_code(body: AccessCodeRequest):
    """Verify a direct-access code for non-WordPress users."""
    code = body.code.strip()
    configured = os.environ.get("DIRECT_ACCESS_CODE", "").strip()
    if not configured:
        return {"success": False, "error": "Access code not configured on server"}
    if code and code == configured:
        return {"success": True}
    return {"success": False, "error": "Invalid access code"}

# ===========================================================
# Analysis Endpoints
#
# SYNC RULE: When adding a new /analyze-* endpoint below,
# also add a corresponding @mcp.tool() in src/mcp_server.py.
# The MCP tools are thin wrappers — all logic stays here in
# the service classes. See src/mcp_server.py for the checklist.
# ===========================================================

@app.post("/analyze", response_model=AnalysisResponse)
async def analyze(
    image: UploadFile = File(..., description="PNG or JPEG image to analyze"),
    users: str = Form(..., description="Who are the users? (e.g., 'First-time visitors, ages 25-45')"),
    tasks: str = Form(..., description="What are they trying to do? (e.g., 'Sign up for an account')"),
    format: str = Form(..., description="What format is this? (e.g., 'Mobile app screenshot')"),
    content_type: str = Form("website", description="Content type: website, mobile_app, desktop_app, game, or other"),
    api_key: str = Form(..., description="Your API key from subscription")
):
    """
    Analyze a UI screenshot for usability issues.

    Upload a PNG or JPEG image along with context about the users and their tasks.
    Returns a detailed HTML report identifying UI Traps and usability issues.

    **Rate Limit**: 20 analyses per month per API key (configurable).
    """
    with Session(engine) as session:
        # 1. Verify API key
        if not verify_api_key(api_key, session):
            log_analysis(session, api_key, "/analyze", "single_image", 0, "failed_auth")
            raise HTTPException(
                status_code=403,
                detail="Invalid or expired API key. Please check your subscription."
            )

        # 2. Get tier-specific limit and check usage quota
        _sub_id = _subscriber_for_key(api_key)
        if _sub_id is not None:
            _require_subscriber_balance(session, _sub_id, "/analyze", "single_image")
        limit = get_monthly_limit(session, api_key, MONTHLY_LIMIT)
        current_usage = get_usage(session, api_key)
        if _sub_id is None and current_usage >= limit:
            log_analysis(session, api_key, "/analyze", "single_image", 0, "quota_exceeded")
            raise HTTPException(
                status_code=402,
                detail=f"Monthly quota exceeded. You've used {current_usage}/{limit} analyses this month. "
                       f"Please upgrade your plan or wait until next month."
            )

        # 3. Validate file type
        if image.content_type not in ["image/png", "image/jpeg", "image/jpg"]:
            raise HTTPException(
                status_code=400,
                detail=f"Only PNG and JPEG images are supported. Received: {image.content_type}"
            )

        # 4. Validate file size (max 10MB)
        contents = await image.read()
        if len(contents) > 10 * 1024 * 1024:
            raise HTTPException(
                status_code=400,
                detail="Image too large. Maximum size is 10MB."
            )

        # 5. Save to temp file (analyzer expects file path)
        suffix = ".png" if image.content_type == "image/png" else ".jpg"

        try:
            logger.info(f"[/analyze] start — file={image.filename} size={len(contents)} content_type={image.content_type}")
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(contents)
                tmp_path = tmp.name
            logger.info(f"[/analyze] temp file written: {tmp_path}")

            # 6. Build user context
            user_context = {
                "users": users,
                "tasks": tasks,
                "format": format,
                "content_type": content_type
            }

            # 7. Run analysis
            logger.info("[/analyze] starting analyze_design")
            analyzer_instance = get_analyzer()
            result = analyzer_instance.analyze_design(
                design_file=tmp_path,
                user_context=user_context,
                report_style="trap",
            )
            logger.info("[/analyze] analyze_design complete")

            # 8. Increment usage after successful analysis
            logger.info("[/analyze] incrementing usage")
            if _sub_id is not None:
                new_usage, limit = _charge_subscriber(
                    session, _sub_id, "/analyze", "single_image",
                    credits_used=credits.credits_for_image_files(1))
            else:
                new_usage = increment_usage(session, api_key, 1, MONTHLY_LIMIT)
                log_analysis(session, api_key, "/analyze", "single_image", 1, "success")
            logger.info(f"[/analyze] usage incremented to {new_usage}")

            # 8.5. Save report to disk
            report_path = save_analysis_report(
                analysis_result=result,
                analysis_type="single_image",
                user_context=user_context,
                metadata={"file_name": image.filename, "api_key": api_key[:8] + "..."}
            )
            logger.info(f"Report saved to: {report_path}")

            # 9. Return response
            return {
                "success": True,
                "report_html": result.get("html"),
                "report_markdown": result.get("markdown"),
                "statistics": result.get("statistics"),
                "usage": {
                    "used_this_month": new_usage,
                    "limit": limit,
                    "remaining": limit - new_usage
                }
            }

        except ValueError as e:
            # Validation errors from analyzer
            raise HTTPException(status_code=400, detail=str(e))

        except Exception as e:
            logger.error(f"Analysis error: {e}\n{traceback.format_exc()}")
            raise _friendly_api_error(e)

        finally:
            # Clean up temp file
            try:
                if 'tmp_path' in locals():
                    os.unlink(tmp_path)
            except:
                pass

@app.get("/usage", response_model=UsageResponse)
async def get_usage_info(api_key: str):
    """
    Get current usage information for an API key.

    Returns how many analyses have been used this month and the limit.
    """
    with Session(engine) as session:
        if not verify_api_key(api_key, session):
            raise HTTPException(status_code=403, detail="Invalid API key")

        current_usage = get_usage(session, api_key)
        limit = get_monthly_limit(session, api_key, MONTHLY_LIMIT)
        return {
            "used_this_month": current_usage,
            "limit": limit,
            "remaining": limit - current_usage
        }


@app.post("/estimate")
async def estimate_analysis(
    files: List[UploadFile] = File(..., description="Files to analyze (images or video)")
):
    """
    Get time and cost estimates before running analysis.

    Upload your files to see how long analysis will take and how many credits it will cost.
    Does NOT run the actual analysis - just provides estimates.
    """
    if not files:
        raise HTTPException(status_code=400, detail="No files provided")

    if len(files) > EstimationConstants.MAX_IMAGES:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum {EstimationConstants.MAX_IMAGES} files allowed"
        )

    # Get file info
    filenames = [f.filename for f in files]
    file_sizes = []

    for f in files:
        content = await f.read()
        file_sizes.append(len(content))
        await f.seek(0)  # Reset for potential later use

    try:
        input_type = detect_input_type(filenames)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    ffmpeg_ok = True

    if input_type == 'video':
        # Need FFmpeg for video
        ffmpeg_ok = is_ffmpeg_available()

        if ffmpeg_ok:
            # Save temp file to get video info
            video_file = files[0]
            content = await video_file.read()
            suffix = Path(video_file.filename).suffix

            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(content)
                tmp_path = tmp.name

            try:
                processor = VideoProcessor()
                video_info = processor.get_video_info(tmp_path)
                estimated_frames = processor.estimate_frames(tmp_path)

                estimate = estimate_video(
                    file_sizes[0],
                    video_info['duration'],
                    estimated_frames
                )
            finally:
                os.unlink(tmp_path)
        else:
            # Can't process video without FFmpeg
            estimate = estimate_video(file_sizes[0], 30, 8)  # Rough estimate

    elif input_type == 'multi_image':
        estimate = estimate_multi_image(file_sizes)

    else:  # single_image
        estimate = estimate_single_image(file_sizes[0])

    result = estimate.to_dict()
    result['success'] = True
    result['ffmpeg_available'] = ffmpeg_ok

    return result


@app.post("/analyze-multi", response_model=MultiAnalysisResponse)
async def analyze_multi(
    images: List[UploadFile] = File(..., description="Multiple PNG or JPEG images"),
    users: str = Form(..., description="Who are the users?"),
    tasks: str = Form(..., description="What are they trying to do?"),
    format: str = Form(..., description="What format is this?"),
    content_type: str = Form("website", description="Content type: website, mobile_app, desktop_app, game, or other"),
    api_key: str = Form(..., description="Your API key")
):
    """
    Analyze multiple screenshots at once.

    Upload 2-10 screenshots of a user flow for comprehensive analysis.
    Results are aggregated across all images.
    """
    with Session(engine) as session:
        # 1. Verify API key
        if not verify_api_key(api_key, session):
            log_analysis(session, api_key, "/analyze-multi", "multi_image", 0, "failed_auth")
            raise HTTPException(status_code=403, detail="Invalid API key")

        # 2. Validate file count
        if len(images) < 1:
            raise HTTPException(status_code=400, detail="At least 1 image required")

        if len(images) > EstimationConstants.MAX_IMAGES:
            raise HTTPException(
                status_code=400,
                detail=f"Maximum {EstimationConstants.MAX_IMAGES} images allowed"
            )

        # 3. Check quota (each image costs 1 credit)
        _sub_id = _subscriber_for_key(api_key)
        if _sub_id is not None:
            _require_subscriber_balance(session, _sub_id, "/analyze-multi", "multi_image",
                                        credits.credits_for_image_files(len(images)))
        limit = get_monthly_limit(session, api_key, MONTHLY_LIMIT)
        current_usage = get_usage(session, api_key)
        credits_needed = len(images)

        if _sub_id is None and current_usage + credits_needed > limit:
            log_analysis(session, api_key, "/analyze-multi", "multi_image", 0, "quota_exceeded")
            raise HTTPException(
                status_code=402,
                detail=f"Not enough credits. You have {limit - current_usage} remaining, "
                       f"but this analysis requires {credits_needed} credits."
            )

        # 4. Save all images to temp files
        tmp_paths = []
        try:
            for img in images:
                if img.content_type not in ["image/png", "image/jpeg", "image/jpg"]:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Only PNG and JPEG images supported. Got: {img.content_type}"
                    )

                content = await img.read()
                if len(content) > 10 * 1024 * 1024:
                    raise HTTPException(status_code=400, detail="Image too large (max 10MB)")

                suffix = ".png" if img.content_type == "image/png" else ".jpg"
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    tmp.write(content)
                    tmp_paths.append(tmp.name)

            # 5. Build context
            user_context = {"users": users, "tasks": tasks, "format": format, "content_type": content_type}

            # 6. Run multi-analysis
            multi = get_multi_analyzer()
            result = multi.analyze_images(tmp_paths, user_context)

            # 7. Increment usage
            if _sub_id is not None:
                new_usage, limit = _charge_subscriber(
                    session, _sub_id, "/analyze-multi", "multi_image", {"image_count": len(images)},
                    credits_used=credits.credits_for_image_files(len(tmp_paths)))
            else:
                new_usage = increment_usage(session, api_key, credits_needed, MONTHLY_LIMIT)
                log_analysis(session, api_key, "/analyze-multi", "multi_image", credits_needed, "success",
                            {"image_count": len(images)})

            # 7.5. Save report to disk
            report_path = save_analysis_report(
                analysis_result=result,
                analysis_type="multi_image",
                user_context=user_context,
                metadata={
                    "image_count": len(images),
                    "file_names": [img.filename for img in images],
                    "api_key": api_key[:8] + "..."
                }
            )
            logger.info(f"Report saved to: {report_path}")

            return {
                "success": True,
                "report_html": result.get("html"),
                "report_markdown": result.get("markdown"),
                "statistics": result.get("statistics"),
                "analysis_type": "multi_image",
                "frame_count": result.get("frame_count", len(images)),
                "usage": {
                    "used_this_month": new_usage,
                    "limit": limit,
                    "remaining": limit - new_usage
                }
            }

        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Analysis failed: {str(e)}")

        finally:
            # Clean up temp files
            for path in tmp_paths:
                try:
                    os.unlink(path)
                except:
                    pass


@app.post("/analyze-video", response_model=MultiAnalysisResponse)
async def analyze_video(
    video: UploadFile = File(..., description="Video file (MP4, MOV, WebM)"),
    users: str = Form(..., description="Who are the users?"),
    tasks: str = Form(..., description="What are they trying to do?"),
    format: str = Form(..., description="What format is this?"),
    content_type: str = Form("website", description="Content type: website, mobile_app, desktop_app, game, or other"),
    api_key: str = Form(..., description="Your API key"),
    max_frames: int = Form(15, description="Maximum frames to analyze (5-20)")
):
    """
    Analyze a video by extracting and analyzing key frames.

    Upload a screen recording and we'll extract frames where the UI changes,
    then analyze each frame for UI Traps.

    **Requires FFmpeg on server.**
    """
    # 1. Check FFmpeg availability
    if not is_ffmpeg_available():
        raise HTTPException(
            status_code=503,
            detail="Video analysis is not available. FFmpeg is not installed on the server."
        )

    with Session(engine) as session:
        # 2. Verify API key
        if not verify_api_key(api_key, session):
            log_analysis(session, api_key, "/analyze-video", "video", 0, "failed_auth")
            raise HTTPException(status_code=403, detail="Invalid API key")

        # 3. Validate max_frames
        max_frames = max(5, min(20, max_frames))

        # 4. Validate file type
        video_types = ["video/mp4", "video/quicktime", "video/webm", "video/x-msvideo"]
        if video.content_type not in video_types:
            raise HTTPException(
                status_code=400,
                detail=f"Only MP4, MOV, WebM videos supported. Got: {video.content_type}"
            )

        # 5. Save video to temp file
        content = await video.read()
        if len(content) > 100 * 1024 * 1024:  # 100MB limit for video
            raise HTTPException(status_code=400, detail="Video too large (max 100MB)")

        suffix = Path(video.filename).suffix or ".mp4"
        tmp_path = None

        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(content)
                tmp_path = tmp.name

            # 6. Estimate frames and check quota
            processor = VideoProcessor()
            estimated_frames = processor.estimate_frames(tmp_path)
            frames_to_use = min(estimated_frames, max_frames)

            _sub_id = _subscriber_for_key(api_key)
            if _sub_id is not None:
                _require_subscriber_balance(session, _sub_id, "/analyze-video", "video",
                                            credits.credits_for_screens(frames_to_use))
            limit = get_monthly_limit(session, api_key, MONTHLY_LIMIT)
            current_usage = get_usage(session, api_key)
            if _sub_id is None and current_usage + frames_to_use > limit:
                log_analysis(session, api_key, "/analyze-video", "video", 0, "quota_exceeded")
                raise HTTPException(
                    status_code=402,
                    detail=f"Not enough credits. You have {limit - current_usage} remaining, "
                           f"but this video may need up to {frames_to_use} credits."
                )

            # 7. Build context
            user_context = {"users": users, "tasks": tasks, "format": format, "content_type": content_type}

            # 8. Run video analysis
            multi = get_multi_analyzer()
            result = multi.analyze_video(tmp_path, user_context, max_frames=max_frames)

            # 9. Increment usage based on actual frames analyzed
            actual_frames = result.get("successful_count", frames_to_use)
            if _sub_id is not None:
                new_usage, limit = _charge_subscriber(session, _sub_id, "/analyze-video", "video",
                                                      {"frame_count": actual_frames},
                                                      credits_used=credits.credits_for_screens(actual_frames))
            else:
                new_usage = increment_usage(session, api_key, actual_frames, MONTHLY_LIMIT)
                log_analysis(session, api_key, "/analyze-video", "video", actual_frames, "success",
                            {"frame_count": actual_frames})

            # 9.5. Save report to disk
            report_path = save_analysis_report(
                analysis_result=result,
                analysis_type="video",
                user_context=user_context,
                metadata={
                    "file_name": video.filename,
                    "frame_count": actual_frames,
                    "api_key": api_key[:8] + "..."
                }
            )
            logger.info(f"Report saved to: {report_path}")

            return {
                "success": True,
                "report_html": result.get("html"),
                "report_markdown": result.get("markdown"),
                "statistics": result.get("statistics"),
                "analysis_type": "video",
                "frame_count": result.get("frame_count", 0),
                "usage": {
                    "used_this_month": new_usage,
                    "limit": limit,
                    "remaining": limit - new_usage
                }
            }

        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Video analysis failed: {str(e)}")

        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except:
                    pass


@app.get("/capabilities")
async def get_capabilities():
    """
    Get server capabilities (video support, limits, etc.)

    Use this to know what features are available before uploading.
    """
    return {
        "video_analysis": is_ffmpeg_available(),
        "figma_analysis": is_figma_available(),
        "url_analysis": bool(os.environ.get("CRAWLER_URL")) or is_playwright_available(),
        "pdf_analysis": is_pymupdf_available(),
        "max_images": EstimationConstants.MAX_IMAGES,
        "max_video_frames": EstimationConstants.MAX_VIDEO_FRAMES,
        "max_pdf_pages": 20,
        "max_crawl_pages": 10,
        "max_image_size_mb": 10,
        "max_video_size_mb": 100,
        "max_pdf_size_mb": 50,
        "supported_image_types": ["image/png", "image/jpeg"],
        "supported_video_types": ["video/mp4", "video/quicktime", "video/webm"],
        "supported_document_types": ["application/pdf"],
        # Live findings while an analysis runs: "on" (everyone), "test" (only ?live=1), "off".
        "live_findings": live_findings.mode(),
    }


@app.get("/runs")
async def get_run_log(limit: int = 50):
    """Recent analysis runs (Phase 4 run log): kb_hash, mode, report_style, model, tokens,
    cost, timestamp — so 'what did run N use?' is answerable after the fact."""
    try:
        from src.run_logger import read_runs
    except ImportError:
        from run_logger import read_runs
    runs = read_runs(limit=max(1, min(int(limit or 50), 500)))
    return {"count": len(runs), "runs": runs}


@app.get("/reports")
async def list_saved_reports(
    limit: int = 20,
    user: dict = Depends(get_current_user)
):
    """List saved analysis reports for the authenticated user (DB-backed)."""
    user_id = str(user.get("id") or user.get("userId", ""))
    try:
        with Session(engine) as session:
            rows = session.exec(
                select(AnalysisReport)
                .where(AnalysisReport.user_id == user_id)
                .order_by(AnalysisReport.timestamp.desc())
                .limit(limit)
            ).all()
            reports = [
                {
                    "id": r.id,
                    "timestamp": r.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                    "analysis_type": r.analysis_type,
                    "design_name": r.design_name,
                    "file_name": r.file_name,
                    "statistics": json.loads(r.statistics) if r.statistics else None,
                }
                for r in rows
            ]
        return {"success": True, "reports": reports, "count": len(reports)}
    except Exception as _db_err:
        logger.warning("Database unavailable for /reports: %s", _db_err)
        return {"success": True, "reports": [], "count": 0, "db_unavailable": True}


@app.get("/reports/{report_id}")
async def get_saved_report(
    report_id: int,
    user: dict = Depends(get_current_user)
):
    """Retrieve a specific saved report by ID (DB-backed)."""
    user_id = str(user.get("id") or user.get("userId", ""))
    try:
        with Session(engine) as session:
            report = session.get(AnalysisReport, report_id)
            if report is None:
                raise HTTPException(status_code=404, detail="Report not found")
            if report.user_id != user_id:
                raise HTTPException(status_code=403, detail="Access denied")
            result = {
                "success": True,
                "report": {
                    "id": report.id,
                    "timestamp": report.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                    "analysis_type": report.analysis_type,
                    "design_name": report.design_name,
                    "file_name": report.file_name,
                    "html": report.html,
                    "markdown": report.markdown,
                    "statistics": json.loads(report.statistics) if report.statistics else None,
                }
            }
        return result
    except HTTPException:
        raise
    except Exception as _db_err:
        logger.warning("Database unavailable for /reports/%s: %s", report_id, _db_err)
        raise HTTPException(status_code=503, detail="Report storage is temporarily unavailable.")


# ===========================================================
# Saved Chats (See past chats) — per signed-in user
# ===========================================================

class SaveChatRequest(BaseModel):
    session_id: str
    messages: list = []


def _chat_title(first_message: str) -> str:
    """A brief Claude-style title for a saved chat; falls back to the trimmed first question."""
    base = (first_message or "New chat").strip().replace("\n", " ")
    fallback = (base[:57].rstrip() + "…") if len(base) > 60 else base
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=20,
            messages=[{
                "role": "user",
                "content": "Write a 3-6 word title (no quotes, no trailing period) summarising this "
                           "question:\n\n" + (first_message or "")[:600],
            }],
        )
        text = "".join(getattr(b, "text", "") for b in resp.content).strip().strip('"').rstrip(".")
        return text or fallback
    except Exception as e:
        logger.warning("chat title generation failed: %s", e)
        return fallback


@app.post("/api/chats")
async def save_chat(req: SaveChatRequest, user: dict = Depends(get_current_user)):
    """Upsert a saved chat (per user, keyed by session_id). Title generated on first save."""
    user_id = str(user.get("id") or user.get("userId", ""))
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    if not req.session_id or not req.messages:
        return {"ok": False}
    from src.database import SavedChat
    first_user = next(
        (m.get("content", "") for m in req.messages if isinstance(m, dict) and m.get("role") == "user"),
        "",
    )
    try:
        with Session(engine) as session:
            row = session.exec(
                select(SavedChat).where(
                    SavedChat.user_id == user_id, SavedChat.session_id == req.session_id
                )
            ).first()
            if row:
                row.messages = json.dumps(req.messages)
                row.updated_at = datetime.utcnow()
                if not row.title:
                    row.title = _chat_title(first_user)
            else:
                row = SavedChat(
                    user_id=user_id,
                    session_id=req.session_id,
                    title=_chat_title(first_user),
                    messages=json.dumps(req.messages),
                )
                session.add(row)
            session.commit()
            title = row.title
        return {"ok": True, "session_id": req.session_id, "title": title}
    except Exception as e:
        logger.warning("save_chat failed: %s", e)
        return {"ok": False}


@app.get("/api/chats")
async def list_chats(user: dict = Depends(get_current_user)):
    """List the signed-in user's saved chats, newest first (title only)."""
    user_id = str(user.get("id") or user.get("userId", ""))
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    from src.database import SavedChat
    try:
        with Session(engine) as session:
            rows = session.exec(
                select(SavedChat).where(SavedChat.user_id == user_id).order_by(SavedChat.updated_at.desc())
            ).all()
            return {"chats": [{"session_id": r.session_id, "title": r.title or "Untitled chat"} for r in rows]}
    except Exception as e:
        logger.warning("list_chats failed: %s", e)
        return {"chats": []}


@app.get("/api/chats/{session_id}")
async def get_chat(session_id: str, user: dict = Depends(get_current_user)):
    """Return one saved chat's messages, for re-opening the conversation."""
    user_id = str(user.get("id") or user.get("userId", ""))
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    from src.database import SavedChat
    try:
        with Session(engine) as session:
            row = session.exec(
                select(SavedChat).where(
                    SavedChat.user_id == user_id, SavedChat.session_id == session_id
                )
            ).first()
            if not row:
                raise HTTPException(status_code=404, detail="Chat not found")
            return {"session_id": row.session_id, "title": row.title, "messages": json.loads(row.messages or "[]")}
    except HTTPException:
        raise
    except Exception as e:
        logger.warning("get_chat failed: %s", e)
        raise HTTPException(status_code=500, detail="Could not load chat")


# ===========================================================
# URL-Based Analysis Endpoints (Figma and Website Crawl)
# ===========================================================

@app.post("/estimate-figma")
async def estimate_figma(
    figma_url: str = Form(..., description="Figma file URL"),
    # Signed-in users only: the lookup uses our own Figma account (Steve, 2026-12-14).
    user: dict = Depends(get_current_user),
):
    """
    Get estimate for Figma file analysis.

    Fetches file metadata without exporting images to provide time/cost estimate.
    """
    if not is_figma_available():
        raise HTTPException(
            status_code=503,
            detail="Figma analysis not available. FIGMA_TOKEN not configured."
        )

    try:
        # The linked frame (customers analyze a frame, never a whole file). Its screens are only
        # counted when it is analyzed, so credits here are an estimate from the frame's size.
        figma = FigmaAnalyzer()
        # Off the event loop: a slow or rate-limited Figma API must not stall other requests.
        _file_key, frame, file_name = await asyncio.to_thread(figma.get_linked_frame, figma_url)
        est_credits = credits.credits_for_screens(credits.screens_for_figma_frames([frame]))
        time_min, time_max = 60, 240

        return {
            "success": True,
            "file_name": file_name,
            "frame_count": 1,
            "has_prototype_flows": False,
            "flow_count": 0,
            "time_estimate": {
                "min_seconds": time_min,
                "max_seconds": time_max,
                "description": "1-4 minutes"
            },
            "cost_estimate": {
                "credits": est_credits,
                "description": (f"About {est_credits} credit{'s' if est_credits != 1 else ''} "
                                f"(1 credit per 1–10 screens found in the frame)")
            },
            "figma_available": True
        }

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch Figma file: {str(e)}")


@app.post("/api/count-screens")
async def count_screens(
    file: Optional[UploadFile] = File(None, description="One PDF"),
    figma_url: Optional[str] = Form(None, description="Link to one Figma frame"),
    # Signed-in users only: each count asks the model (about 1 cent a page) and, for Figma, uses
    # our own Figma account.
    user: dict = Depends(get_current_user),
):
    """
    Count the screens in a PDF or a Figma frame before it is analyzed, and say what it will cost
    (src/screen_counts.py). Send the returned count_id with /api/ask as screen_count_id and the
    analysis is charged exactly these credits. Screenshots need no count: 1 credit per 1-10 files.
    """
    user_id = str(user.get("id") or user.get("userId", ""))
    if not user_id:
        raise HTTPException(status_code=401, detail="Please sign in.")

    url = (figma_url or "").strip()
    if file is not None:
        data = await file.read()
        if not (file.content_type == "application/pdf" or (file.filename or "").lower().endswith(".pdf")):
            raise HTTPException(status_code=400, detail=(
                "Only PDFs and Figma frames are counted. Screenshots cost 1 credit per 1-10 files."))
        if len(data) > 50 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="PDF too large (max 50MB)")
        if not is_pymupdf_available():
            raise HTTPException(status_code=503, detail="PDF analysis is not available on this server.")
        key = screen_counts.pdf_key(data)

        def _find():
            # Pages are rendered exactly as /api/ask renders them, so the analysis finds the
            # finder's answers in its cache and sees the same screens.
            with tempfile.TemporaryDirectory() as tmp_dir:
                pdf_path = os.path.join(tmp_dir, "upload.pdf")
                with open(pdf_path, "wb") as f:
                    f.write(data)
                pages = PdfAnalyzer().convert_pages_to_images(pdf_path, output_dir=tmp_dir, max_pages=20)
                paths = [p for p, _ in pages]
                if not paths:
                    raise ValueError("No pages could be read from this PDF.")
                found, _usage = screen_groups.find_screens_many(get_analyzer(), paths)
                return len(paths), found
    elif url:
        if not is_figma_available():
            raise HTTPException(status_code=503, detail="Figma analysis not available.")
        key = screen_counts.figma_key(url)

        def _find():
            with tempfile.TemporaryDirectory() as tmp_dir:
                frames = FigmaAnalyzer().analyze_figma_file(url, tmp_dir)["frames"]
                paths = [fr["image_path"] for fr in frames if fr.get("image_path")]
                if not paths:
                    raise ValueError("The Figma frame could not be exported.")
                found, _usage = screen_groups.find_screens_many(get_analyzer(), paths)
                return len(paths), found
    else:
        raise HTTPException(status_code=400, detail="Send one PDF or a Figma frame link.")

    if not screen_counts.allow(user_id):
        raise HTTPException(status_code=429, detail=(
            "Too many screen counts this hour. The analysis will still count the screens when it runs."))

    try:
        # Off the event loop: page rendering, Figma export and the model call all block.
        pages, found = await asyncio.to_thread(_find)
    except FrameLinkRequired as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FigmaTokenExpired:
        raise   # app-level handler: 503 "a problem on our side"
    except Exception as e:
        if url and (_access := _figma_access_error(e)):
            raise _access
        raise

    screens = screen_groups.screens_from_found(found)
    credits_due = credits.credits_for_screens(screens)
    return {
        "success": True,
        "screens": screens,
        "credits": credits_due,
        "pages": pages,
        "count_id": screen_counts.record(user_id, key, screens),
    }


@app.post("/estimate-url")
async def estimate_url(
    url: str = Form(..., description="Website URL to analyze"),
    max_pages: int = Form(10, description="Maximum pages to crawl (1-10)"),
    device_type: Optional[str] = Form(None, description="Device type: mobile, tablet, or desktop")
):
    """
    Get estimate for website crawl and analysis.

    Returns estimated time and cost based on max pages setting.
    """
    if not is_playwright_available():
        raise HTTPException(
            status_code=503,
            detail="URL analysis not available. Playwright not installed."
        )

    # Validate max_pages
    max_pages = max(1, min(10, max_pages))

    # Determine viewport from device type
    viewport_presets = {
        "mobile": (390, 844, "iPhone 13"),
        "tablet": (768, 1024, "iPad"),
        "desktop": (1920, 1080, "Desktop")
    }
    viewport_width, viewport_height, device_name = viewport_presets.get(
        device_type,
        (1920, 1080, "Desktop")
    )

    # Estimate: ~20 seconds per page for crawl, ~30 seconds per page for analysis
    time_per_page = 50  # seconds
    time_min = max_pages * 40
    time_max = max_pages * 60

    return {
        "success": True,
        "url": url,
        "estimated_pages": max_pages,
        "device_type": device_type or "desktop",
        "viewport": {
            "width": viewport_width,
            "height": viewport_height,
            "description": f"{device_name} ({viewport_width}×{viewport_height})"
        },
        "time_estimate": {
            "min_seconds": time_min,
            "max_seconds": time_max,
            "description": f"{time_min // 60}-{time_max // 60} minutes (up to {max_pages} pages)"
        },
        "cost_estimate": {
            "credits": credits.credits_for_screens(max_pages),
            "description": (f"Up to {credits.credits_for_screens(max_pages)} credit"
                            f"{'s' if credits.credits_for_screens(max_pages) != 1 else ''} (1 credit per 1–10 pages)")
        },
        "playwright_available": True
    }


@app.post("/analyze-figma", response_model=SiteAnalysisResponse)
async def analyze_figma(
    figma_url: str = Form(..., description="Figma file URL"),
    users: str = Form(..., description="Who are the users?"),
    tasks: str = Form(..., description="What are they trying to do?"),
    format: str = Form("Figma design", description="Format description"),
    content_type: str = Form("website", description="Content type"),
    api_key: str = Form(..., description="Your API key"),
    max_frames: int = Form(10, description="Maximum frames to analyze (1-20)")
):
    """
    Analyze a Figma file for UI Traps.

    Exports frames from Figma and analyzes each for usability issues.
    Includes prototype flow analysis for multi-screen traps.
    """
    if not is_figma_available():
        raise HTTPException(
            status_code=503,
            detail="Figma analysis not available. FIGMA_TOKEN not configured."
        )

    with Session(engine) as session:
        # Verify API key
        if not verify_api_key(api_key, session):
            log_analysis(session, api_key, "/analyze-figma", "figma", 0, "failed_auth")
            raise HTTPException(status_code=403, detail="Invalid API key")

        # Validate max_frames
        max_frames = max(1, min(20, max_frames))

        try:
            # Create temp directory for exports
            with tempfile.TemporaryDirectory() as tmp_dir:
                # Export frames from Figma (use cached file data if available)
                # Pass max_frames to limit exports and speed up analysis
                figma = FigmaAnalyzer()
                file_key, _ = figma.parse_figma_url(figma_url)
                cached_data = get_cached_figma_data(file_key)
                figma_result = await asyncio.to_thread(   # off the event loop (Figma can be slow)
                    figma.analyze_figma_file, figma_url, tmp_dir,
                    cached_file_data=cached_data,
                    max_frames=max_frames
                )

                frames = figma_result["frames"]
                frame_count = len(frames)

                # Check quota
                _sub_id = _subscriber_for_key(api_key)
                if _sub_id is not None:
                    _require_subscriber_balance(session, _sub_id, "/analyze-figma", "figma",
                                                credits.credits_for_screens(credits.screens_for_figma_frames(frames)))
                limit = get_monthly_limit(session, api_key, MONTHLY_LIMIT)
                current_usage = get_usage(session, api_key)
                if _sub_id is None and current_usage + frame_count > limit:
                    log_analysis(session, api_key, "/analyze-figma", "figma", 0, "quota_exceeded")
                    raise HTTPException(
                        status_code=402,
                        detail=f"Not enough credits. You have {limit - current_usage} remaining, "
                               f"but this analysis requires {frame_count} credits."
                    )

                # Prepare pages for SiteAnalyzer
                pages = []
                for frame in frames:
                    if frame.get("image_path"):
                        pages.append({
                            "url": f"figma://{figma_result['file_info']['key']}/{frame['id']}",
                            "title": frame["name"],
                            "screenshot_path": frame["image_path"]
                        })

                if not pages:
                    raise HTTPException(status_code=400, detail="No frames could be exported from Figma file")

                # Run site analysis
                site_analyzer = SiteAnalyzer()
                user_context = {
                    "users": users,
                    "tasks": tasks,
                    "format": format,
                    "content_type": content_type
                }

                result = site_analyzer.analyze_site(pages, user_context)

                # Generate HTML report from results
                from src.report_generator import generate_site_report
                html_report = generate_site_report(result, figma_result["file_info"]["name"])

                # Increment usage
                if _sub_id is not None:
                    _charge_subscriber(session, _sub_id, "/analyze-figma", "figma",
                                       {"frame_count": frame_count, "file_name": figma_result["file_info"]["name"]},
                                       credits_used=credits.credits_for_screens(
                                           _screens_in_site_result(result, credits.screens_for_figma_frames(frames))))
                else:
                    new_usage = increment_usage(session, api_key, frame_count, MONTHLY_LIMIT)
                    log_analysis(session, api_key, "/analyze-figma", "figma", frame_count, "success",
                                {"frame_count": frame_count, "file_name": figma_result["file_info"]["name"]})

                # Save report to disk
                report_path = save_analysis_report(
                    analysis_result={
                        "html": html_report,
                        "statistics": result.get("statistics"),
                        "site_summary": result.get("site_summary"),
                        "page_analyses": result.get("page_analyses"),
                        "flow_analyses": result.get("flow_analyses"),
                        "recommendations": result.get("recommendations")
                    },
                    analysis_type="figma",
                    user_context=user_context,
                    metadata={
                        "figma_url": figma_url,
                        "file_name": figma_result["file_info"]["name"],
                        "frame_count": frame_count,
                        "api_key": api_key[:8] + "..."
                    }
                )
                logger.info(f"Report saved to: {report_path}")

                return {
                    "success": True,
                    "report_html": html_report,
                    "statistics": result.get("statistics"),
                    "site_summary": result.get("site_summary"),
                    "pages_analyzed": frame_count,
                    "analysis_type": "figma"
                }

        except HTTPException:
            raise
        except FigmaTokenExpired:
            raise   # app-level handler: 503 with the "a problem on our side" message
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"Figma analysis error: {e}")
            if (_access := _figma_access_error(e)):
                raise _access
            raise HTTPException(status_code=500, detail=f"Figma analysis failed: {str(e)}")


@app.post("/analyze-url", response_model=SiteAnalysisResponse)
async def analyze_url(
    url: str = Form(..., description="Website URL to analyze"),
    users: str = Form(..., description="Who are the users?"),
    tasks: str = Form(..., description="What are they trying to do?"),
    format: str = Form("Website", description="Format description"),
    content_type: str = Form("website", description="Content type"),
    api_key: str = Form(..., description="Your API key"),
    max_pages: int = Form(10, description="Maximum pages to crawl (1-10)"),
    capture_interactions: bool = Form(False, description="Enable interaction capture (hover, click, form states)"),
    cookies: Optional[str] = Form(None, description="Cookies as JSON string (array or dict format)"),
    device_type: Optional[str] = Form(None, description="Device type: mobile, tablet, or desktop"),
    viewport_width: Optional[int] = Form(None, description="Viewport width override"),
    viewport_height: Optional[int] = Form(None, description="Viewport height override")
):
    """
    Crawl and analyze a website for UI Traps.

    Crawls the website starting from the given URL, captures screenshots,
    and analyzes each page for usability issues.

    With capture_interactions=True, also captures and analyzes:
    - Hover states on interactive elements
    - Click feedback on buttons and links
    - Form validation states
    - Responsive behavior at different viewport sizes

    With cookies parameter, can access authenticated/logged-in pages:
    - Format: '[{"name":"session","value":"abc123","domain":".site.com"}]'
    - Helps avoid false positives from missing authenticated content
    """
    if not is_playwright_available():
        raise HTTPException(
            status_code=503,
            detail="URL analysis not available. Playwright not installed. "
                   "Install with: pip install playwright && playwright install chromium"
        )

    # Only public web pages: never addresses inside our own network (database, Railway services).
    from src.url_safety import problem_with
    url_problem = problem_with(url)
    if url_problem:
        raise HTTPException(status_code=400, detail=url_problem)

    with Session(engine) as session:
        # Verify API key
        if not verify_api_key(api_key, session):
            log_analysis(session, api_key, "/analyze-url", "url", 0, "failed_auth")
            raise HTTPException(status_code=403, detail="Invalid API key")

        # Validate max_pages
        max_pages = max(1, min(10, max_pages))

        # Check quota upfront (estimate)
        _sub_id = _subscriber_for_key(api_key)
        if _sub_id is not None:
            _require_subscriber_balance(session, _sub_id, "/analyze-url", "url")
        limit = get_monthly_limit(session, api_key, MONTHLY_LIMIT)
        current_usage = get_usage(session, api_key)
        if _sub_id is None and current_usage + max_pages > limit:
            log_analysis(session, api_key, "/analyze-url", "url", 0, "quota_exceeded")
            raise HTTPException(
                status_code=402,
                detail=f"Not enough credits. You have {limit - current_usage} remaining, "
                       f"but this analysis may require up to {max_pages} credits."
            )

        try:
            # Apply viewport presets based on device type
            viewport_presets = {
                "mobile": (390, 844),   # iPhone 13
                "tablet": (768, 1024),  # iPad
                "desktop": (1920, 1080)  # Standard desktop
            }

            # Use explicit viewport if provided, otherwise use device preset
            if viewport_width and viewport_height:
                final_viewport_width = viewport_width
                final_viewport_height = viewport_height
            else:
                final_viewport_width, final_viewport_height = viewport_presets.get(
                    device_type,
                    (1920, 1080)  # Default to desktop
                )

            logger.info(f"Using viewport: {final_viewport_width}x{final_viewport_height} (device_type: {device_type})")

            # Create temp directory for screenshots
            with tempfile.TemporaryDirectory() as tmp_dir:
                # Crawl website (with optional interaction capture)
                # Run in thread pool to avoid Playwright sync API conflict with asyncio
                import asyncio
                import concurrent.futures

                def run_crawl():
                    crawler = WebCrawler(
                        max_pages=max_pages,
                        max_depth=2,
                        viewport_width=final_viewport_width,
                        viewport_height=final_viewport_height,
                        cookies=cookies,  # ADD: Cookie support for authenticated crawling
                        enable_interaction_capture=capture_interactions,
                        enable_navigation_graph=True,  # Explicitly enable navigation graph
                        verify_ctas=True  # Verify CTA destinations
                    )
                    crawl_result = crawler.crawl(url, tmp_dir)
                    # Return both crawl result AND the navigation graph
                    return crawl_result, crawler.get_navigation_graph()

                loop = asyncio.get_running_loop()
                with concurrent.futures.ThreadPoolExecutor() as executor:
                    crawl_result, navigation_graph = await loop.run_in_executor(executor, run_crawl)

                pages = crawl_result.get("pages", [])
                if not pages:
                    error_detail = (
                        f"No pages could be crawled from {url}. "
                        "This typically happens when:\n"
                        "1. The site is blocking automated access (bot detection)\n"
                        "2. The site requires authentication or cookies\n"
                        "3. The site is not accessible or has network issues\n"
                        "4. The site uses heavy JavaScript that didn't load in time\n\n"
                        "Try:\n"
                        "- Verifying the URL is accessible in a browser\n"
                        "- Using authentication if the site requires login\n"
                        "- Trying a different URL that may be less protected\n"
                        "- Waiting a few minutes before retrying (rate limiting)"
                    )
                    logger.warning(f"Crawl failed for {url}: No pages captured")
                    raise HTTPException(status_code=400, detail=error_detail)

                # Prepare pages for SiteAnalyzer
                site_pages = []
                for page in pages:
                    if page.get("screenshot_path") and os.path.exists(page["screenshot_path"]):
                        page_data = {
                            "url": page["url"],
                            "title": page["title"],
                            "screenshot_path": page["screenshot_path"],
                            "screenshot_base64": page.get("screenshot_base64")  # ADD: Include base64 for embedding
                        }
                        # Include interactions if captured
                        if page.get("interactions"):
                            page_data["interactions"] = page["interactions"]
                        site_pages.append(page_data)

                if not site_pages:
                    raise HTTPException(status_code=400, detail="No screenshots captured during crawl")

                # Run site analysis
                site_analyzer = SiteAnalyzer()

                # CRITICAL: Set navigation graph for flow-aware analysis
                if navigation_graph:
                    site_analyzer.set_navigation_graph(navigation_graph)
                    logger.info(f"Navigation graph set with {len(navigation_graph.pages)} pages")

                user_context = {
                    "users": users,
                    "tasks": tasks,
                    "format": format,
                    "content_type": content_type,
                    "device_type": device_type or "desktop",
                    "viewport": f"{final_viewport_width}×{final_viewport_height}"
                }

                # Use interaction-aware analysis if interactions were captured
                if capture_interactions:
                    result = site_analyzer.analyze_site_with_interactions(
                        site_pages,
                        user_context,
                        analyze_interactions=True
                    )
                else:
                    result = site_analyzer.analyze_site(site_pages, user_context)

                # Generate HTML report
                from src.report_generator import generate_site_report
                html_report = generate_site_report(result, url)

                # Increment usage based on actual pages analyzed
                pages_analyzed = len(site_pages)
                if _sub_id is not None:
                    _charge_subscriber(session, _sub_id, "/analyze-url", "url",
                                       {"pages_analyzed": pages_analyzed, "url": url},
                                       credits_used=credits.credits_for_screens(pages_analyzed))
                else:
                    new_usage = increment_usage(session, api_key, pages_analyzed, MONTHLY_LIMIT)
                    log_analysis(session, api_key, "/analyze-url", "url", pages_analyzed, "success",
                                {"pages_analyzed": pages_analyzed, "url": url})

                # Save report to disk
                report_path = save_analysis_report(
                    analysis_result={
                        "html": html_report,
                        "statistics": result.get("statistics"),
                        "site_summary": result.get("site_summary"),
                        "page_analyses": result.get("page_analyses"),
                        "flow_analyses": result.get("flow_analyses"),
                        "recommendations": result.get("recommendations"),
                        "interaction_analysis": result.get("interaction_analysis")
                    },
                    analysis_type="url",
                    user_context=user_context,
                    metadata={
                        "url": url,
                        "pages_analyzed": pages_analyzed,
                        "capture_interactions": capture_interactions,
                        "api_key": api_key[:8] + "..."
                    }
                )
                logger.info(f"Report saved to: {report_path}")

                response_data = {
                    "success": True,
                    "report_html": html_report,
                    "statistics": result.get("statistics"),
                    "site_summary": result.get("site_summary"),
                    "pages_analyzed": pages_analyzed,
                    "analysis_type": "url"
                }

                # Include interaction analysis if available
                if capture_interactions and result.get("interaction_analysis"):
                    response_data["interaction_analysis"] = result["interaction_analysis"]

                return response_data

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"URL analysis error: {e}")
            raise HTTPException(status_code=500, detail=f"URL analysis failed: {str(e)}")


# ===========================================================
# PDF Analysis Endpoints
# ===========================================================

@app.post("/estimate-pdf")
async def estimate_pdf(
    file: UploadFile = File(..., description="PDF file to analyze")
):
    """
    Get estimate for PDF document analysis.

    Returns page count and estimated time/cost.
    """
    if not is_pymupdf_available():
        raise HTTPException(
            status_code=503,
            detail="PDF analysis not available. PyMuPDF not installed. "
                   "Install with: pip install pymupdf"
        )

    # Validate file type
    if not file.filename.lower().endswith('.pdf'):
        raise HTTPException(status_code=400, detail="File must be a PDF")

    # Save to temp file to read metadata
    content = await file.read()
    if len(content) > 50 * 1024 * 1024:  # 50MB limit
        raise HTTPException(status_code=400, detail="PDF too large (max 50MB)")

    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp:
            tmp.write(content)
            tmp_path = tmp.name

        pdf_analyzer = PdfAnalyzer()
        pdf_info = pdf_analyzer.get_pdf_info(tmp_path)
        page_count = pdf_info['page_count']

        # Cap at max pages
        pages_to_analyze = min(page_count, pdf_analyzer.MAX_PAGES)

        # Estimate: ~20 seconds per page for conversion + analysis
        time_min = pages_to_analyze * 15
        time_max = pages_to_analyze * 30

        return {
            "success": True,
            "file_name": file.filename,
            "page_count": page_count,
            "pages_to_analyze": pages_to_analyze,
            "pdf_info": {
                "title": pdf_info.get('title', ''),
                "author": pdf_info.get('author', ''),
            },
            "time_estimate": {
                "min_seconds": time_min,
                "max_seconds": time_max,
                "description": f"{time_min // 60}-{time_max // 60} minutes"
            },
            # Billing settles to the screens found (1 credit per 1-10); one screen per page is the
            # estimate shown before the run.
            "cost_estimate": {
                "credits": credits.credits_for_screens(pages_to_analyze),
                "description": (f"About {credits.credits_for_screens(pages_to_analyze)} credit"
                                f"{'s' if credits.credits_for_screens(pages_to_analyze) != 1 else ''} "
                                f"(1 credit per 1–10 screens found)")
            },
            "pymupdf_available": True
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read PDF: {str(e)}")
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass


@app.post("/analyze-pdf")
async def analyze_pdf(
    file: UploadFile = File(..., description="PDF file to analyze"),
    users: str = Form(..., description="Who are the users?"),
    tasks: str = Form(..., description="What are they trying to do?"),
    format: str = Form("PDF document", description="Format description"),
    content_type: str = Form("pdf_document", description="Content type"),
    api_key: str = Form(..., description="Your API key"),
    max_pages: int = Form(20, description="Maximum pages to analyze (1-20)")
):
    """
    Analyze a PDF document for UI/document usability issues.

    Converts PDF pages to images and analyzes each for usability problems.
    Works well for forms, reports, presentations, and document-based interfaces.
    """
    if not is_pymupdf_available():
        raise HTTPException(
            status_code=503,
            detail="PDF analysis not available. PyMuPDF not installed. "
                   "Install with: pip install pymupdf"
        )

    with Session(engine) as session:
        # Verify API key
        if not verify_api_key(api_key, session):
            log_analysis(session, api_key, "/analyze-pdf", "pdf", 0, "failed_auth")
            raise HTTPException(status_code=403, detail="Invalid API key")

        # Validate file type
        if not file.filename.lower().endswith('.pdf'):
            raise HTTPException(status_code=400, detail="File must be a PDF")

        # Validate max_pages
        max_pages = max(1, min(20, max_pages))

        # Save to temp file
        content = await file.read()
        if len(content) > 50 * 1024 * 1024:  # 50MB limit
            raise HTTPException(status_code=400, detail="PDF too large (max 50MB)")

        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp:
                tmp.write(content)
                tmp_path = tmp.name

            # Get page count for quota check
            pdf_analyzer = PdfAnalyzer()
            pdf_info = pdf_analyzer.get_pdf_info(tmp_path)
            pages_to_analyze = min(pdf_info['page_count'], max_pages)

            # Check quota
            _sub_id = _subscriber_for_key(api_key)
            if _sub_id is not None:
                _require_subscriber_balance(session, _sub_id, "/analyze-pdf", "pdf",
                                            credits.credits_for_screens(
                                                credits.screens_for_pdf_path(tmp_path, pages_to_analyze)))
            limit = get_monthly_limit(session, api_key, MONTHLY_LIMIT)
            current_usage = get_usage(session, api_key)
            if _sub_id is None and current_usage + pages_to_analyze > limit:
                log_analysis(session, api_key, "/analyze-pdf", "pdf", 0, "quota_exceeded")
                raise HTTPException(
                    status_code=402,
                    detail=f"Not enough credits. You have {limit - current_usage} remaining, "
                           f"but this analysis requires {pages_to_analyze} credits."
                )

            # Build user context
            user_context = {
                "users": users,
                "tasks": tasks,
                "format": format,
                "content_type": content_type
            }

            # Run PDF analysis
            result = pdf_analyzer.analyze(tmp_path, user_context, max_pages=max_pages)

            # Generate HTML report
            from src.report_generator import generate_site_report
            html_report = generate_site_report(result, file.filename)

            # Increment usage
            actual_pages = result.get('pages_analyzed', pages_to_analyze)
            if _sub_id is not None:
                new_usage, limit = _charge_subscriber(session, _sub_id, "/analyze-pdf", "pdf",
                                                      {"pages_analyzed": actual_pages, "file_name": file.filename},
                                                      # Bill the screens the analysis found (a page
                                                      # may show several); size only as fallback.
                                                      credits_used=credits.credits_for_screens(
                                                          _screens_in_result(result, credits.screens_for_pdf_path(
                                                              tmp_path, actual_pages))))
            else:
                new_usage = increment_usage(session, api_key, actual_pages, MONTHLY_LIMIT)
                log_analysis(session, api_key, "/analyze-pdf", "pdf", actual_pages, "success",
                            {"pages_analyzed": actual_pages, "file_name": file.filename})

            # Save report to disk
            report_path = save_analysis_report(
                analysis_result=result,
                analysis_type="pdf",
                user_context=user_context,
                metadata={
                    "file_name": file.filename,
                    "pages_analyzed": actual_pages,
                    "pdf_info": result.get("pdf_info"),
                    "api_key": api_key[:8] + "..."
                }
            )
            logger.info(f"Report saved to: {report_path}")

            return {
                "success": True,
                "report_html": html_report,
                "report_markdown": result.get("markdown"),
                "statistics": result.get("statistics"),
                "pdf_info": result.get("pdf_info"),
                "pages_analyzed": actual_pages,
                "analysis_type": "pdf",
                "usage": {
                    "used_this_month": new_usage,
                    "limit": limit,
                    "remaining": limit - new_usage
                }
            }

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"PDF analysis error: {e}")
            raise HTTPException(status_code=500, detail=f"PDF analysis failed: {str(e)}")
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass


# ===========================================================
# Subscription & Token Webhook Endpoints (called by WordPress/WooCommerce)
# ===========================================================

def _verify_webhook_secret(request: Request) -> bool:
    """Check the X-Webhook-Secret header matches our shared secret."""
    # FAIL CLOSED: without a matching shared secret anyone could grant themselves credits or
    # activate a subscription. Every call logs which case it was (never the secret itself), so the
    # deploy log shows whether WordPress is sending the right secret.
    #   DEV_MODE=true          → local development: an unset secret is allowed.
    #   WEBHOOK_LOG_ONLY=true  → temporary rollout switch: log what WOULD be rejected, reject nothing.
    sent = request.headers.get("X-Webhook-Secret", "")
    if not WEBHOOK_SECRET:
        if _dev_mode_enabled():
            logger.warning("[webhook-auth] no WEBHOOK_SECRET configured — allowed (DEV_MODE)")
            return True
        outcome = "no_secret_configured"
    elif not sent:
        outcome = "header_missing"
    elif secrets.compare_digest(sent, WEBHOOK_SECRET):
        logger.info("[webhook-auth] ok")
        return True
    else:
        outcome = "header_mismatch"

    if os.environ.get("WEBHOOK_LOG_ONLY", "false").lower() in ("true", "1", "yes"):
        logger.warning(f"[webhook-auth] {outcome} — WOULD REJECT; allowed because WEBHOOK_LOG_ONLY is on")
        return True
    logger.error(f"[webhook-auth] {outcome} — rejected")
    return False


# Monthly analysis allowance by subscription plan. The backend owns these numbers so the business
# rule lives in one place — WooCommerce sends the plan NAME, not the count. An explicit monthly_limit
# in the webhook still wins; if neither plan nor monthly_limit is given, falls back to MONTHLY_LIMIT.
PLAN_ALLOWANCES = {"monthly": 5, "annual": 10}


def _allowance_for_plan(plan: Optional[str], explicit: Optional[int]) -> Optional[int]:
    """Resolve the monthly allowance: an explicit monthly_limit wins, else map the plan name,
    else None (the caller decides the fallback)."""
    if explicit is not None:
        return explicit
    if plan:
        return PLAN_ALLOWANCES.get(plan.strip().lower())
    return None


def _plan_from_dates(
    start_iso: Optional[str], renewal_iso: Optional[str], end_iso: Optional[str]
) -> Optional[str]:
    """Infer the plan from the billing period the webhook already sends — no payload change needed.
    The span from subscription_start to the next renewal (preferred) or end date is ~1 month for a
    monthly plan and ~1 year for an annual one, so a 180-day cutoff separates them cleanly. Returns
    'monthly' | 'annual', or None when the dates are missing/unusable (caller falls back)."""
    start = _parse_iso_utc(start_iso)
    finish = _parse_iso_utc(renewal_iso) or _parse_iso_utc(end_iso)
    if not start or not finish:
        return None
    days = (finish - start).days
    if days <= 0:
        return None
    return "annual" if days >= 180 else "monthly"


class SubscriptionWebhookRequest(BaseModel):
    user_id: str
    event: str  # activated | renewed | cancelled | expired
    plan: Optional[str] = None       # "monthly" | "annual" — backend maps to the allowance (5 / 10)
    monthly_limit: Optional[int] = None  # explicit override; wins over `plan` when both are sent
    subscription_start: Optional[str] = None
    subscription_end: Optional[str] = None
    next_renewal: Optional[str] = None


class TokensWebhookRequest(BaseModel):
    user_id: str
    tokens: int


@app.post("/api/webhook/subscription")
async def webhook_subscription(payload: SubscriptionWebhookRequest, request: Request):
    """
    WooCommerce subscription lifecycle webhook.

    Called by WordPress when a subscription is activated, renewed, cancelled, or expired.
    Secure with X-Webhook-Secret header — set WEBHOOK_SECRET env var on both sides.

    Events:
      activated — new subscription started, resets monthly usage
      renewed   — subscription renewed, resets monthly usage and updates dates
      cancelled — subscription cancelled (access continues until period end)
      expired   — subscription fully expired, access revoked
    """
    if not _verify_webhook_secret(request):
        raise HTTPException(status_code=401, detail="Invalid webhook secret.")

    event = payload.event.lower()
    # Resolve the monthly allowance (5 monthly / 10 annual): explicit monthly_limit wins, else an
    # explicit `plan`, else infer the plan from the subscription dates WooCommerce already sends.
    # None means "could not determine" — activate falls back to MONTHLY_LIMIT, renew leaves the
    # existing allowance unchanged.
    _resolved_limit = _allowance_for_plan(payload.plan, payload.monthly_limit)
    if _resolved_limit is None:
        _derived_plan = _plan_from_dates(
            payload.subscription_start, payload.next_renewal, payload.subscription_end
        )
        if _derived_plan:
            _resolved_limit = PLAN_ALLOWANCES.get(_derived_plan)
    try:
        with Session(engine) as session:
            if event == "activated":
                result = activate_subscription(
                    session, payload.user_id,
                    monthly_limit=_resolved_limit if _resolved_limit is not None else MONTHLY_LIMIT,
                    subscription_start=payload.subscription_start,
                    subscription_end=payload.subscription_end,
                    next_renewal=payload.next_renewal,
                )
            elif event == "renewed":
                result = renew_subscription(
                    session, payload.user_id,
                    monthly_limit=_resolved_limit,
                    next_renewal=payload.next_renewal,
                    subscription_end=payload.subscription_end,
                )
            elif event == "cancelled":
                result = cancel_subscription(session, payload.user_id)
            elif event == "expired":
                result = expire_subscription(session, payload.user_id)
                # End their connector sessions now, not at the next periodic re-check.
                # ("cancelled" keeps access until the paid period ends, like the website.)
                try:
                    mcp_oauth.revoke_subscriber_access(session, payload.user_id)
                except Exception as _revoke_err:
                    logger.error(f"[webhook/subscription] could not end connector sessions for "
                                 f"user={payload.user_id}: {_revoke_err}")
            else:
                raise HTTPException(status_code=400, detail=f"Unknown event: {payload.event}")
    except HTTPException:
        raise
    except OperationalError as e:
        # Genuine database connectivity failure — this message is now only used
        # when the DB really is unreachable, not for every error.
        logger.error(f"[webhook/subscription] DB connection error for user={payload.user_id} event={event}: {e}")
        raise HTTPException(status_code=503, detail="Database temporarily unavailable — please retry shortly.")
    except Exception as e:
        # Anything else (bad data, bug, unexpected state) — do NOT blame the DB.
        logger.error(f"[webhook/subscription] Unexpected error for user={payload.user_id} event={event}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Subscription webhook failed due to an internal error.")

    logger.info(f"[webhook/subscription] user={payload.user_id} event={event} status={result.subscription_status}")
    return {"success": True, "user_id": payload.user_id, "status": result.subscription_status}


@app.post("/api/webhook/tokens")
async def webhook_tokens(payload: TokensWebhookRequest, request: Request):
    """
    WooCommerce token top-up webhook.

    Called by WordPress when a user purchases additional tokens.
    Secure with X-Webhook-Secret header.
    """
    if not _verify_webhook_secret(request):
        raise HTTPException(status_code=401, detail="Invalid webhook secret.")

    if payload.tokens <= 0:
        raise HTTPException(status_code=400, detail="Tokens must be a positive number.")

    try:
        with Session(engine) as session:
            result = add_bonus_tokens(session, payload.user_id, payload.tokens)
    except OperationalError as e:
        logger.error(f"[webhook/tokens] DB connection error for user={payload.user_id}: {e}")
        raise HTTPException(status_code=503, detail="Database temporarily unavailable — please retry shortly.")
    except Exception as e:
        logger.error(f"[webhook/tokens] Unexpected error for user={payload.user_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Token webhook failed due to an internal error.")

    logger.info(f"[webhook/tokens] user={payload.user_id} added={payload.tokens} total_bonus={result.bonus_tokens}")
    return {"success": True, "user_id": payload.user_id, "bonus_tokens": result.bonus_tokens}


@app.get("/api/user/usage")
async def get_user_usage(user: dict = Depends(get_current_user)):
    """
    Get current usage and subscription status for the authenticated user.

    Returns monthly allowance, usage, bonus tokens, and subscription dates.
    """
    user_id = str(user.get("id") or user.get("userId", ""))
    with Session(engine) as session:
        summary = get_usage_summary(session, user_id)
    return {"success": True, **summary}


# ===========================================================
# NEW: Unified Platform Endpoints (JWT auth)
# ===========================================================

@app.get("/api/health")
async def api_health():
    """Health check for the unified API."""
    chat_available = get_chat_service() is not None
    return {
        "status": "ok",
        "timestamp": datetime.now().isoformat(),
        "version": "2.0.0",
        "chat_available": chat_available,
    }


@app.post("/api/chat", response_model=ChatResponse)
async def api_chat(
    request: ChatRequest,
    user: dict = Depends(get_current_user),
):
    """
    RAG chat endpoint. Requires JWT authentication.

    Matches the contract from the Node.js backend exactly:
    - Input: {message, conversationHistory}
    - Output: {response, sources, usage}
    """
    # Validate message (matching Node chat.js lines 19-33)
    if not request.message or not request.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")
    if len(request.message) > 2000:
        raise HTTPException(
            status_code=400, detail="Message too long (max 2000 characters)"
        )

    chat_svc = get_chat_service()
    if chat_svc is None:
        raise HTTPException(
            status_code=503,
            detail="Chat service not configured. Missing ANTHROPIC_API_KEY.",
        )

    _chat_user = str(user.get("id") or user.get("userId", "")) or None
    _due = _chat_credits_due(_chat_user, request.conversationHistory)
    try:
        result = chat_svc.handle_chat(
            request.message, request.conversationHistory
        )
    except Exception as e:
        logger.error("Chat error: %s", e)
        raise _friendly_api_error(e)
    if isinstance(result, dict) and result.get("degraded"):
        return result     # no real answer came back: neither charged nor counted
    _credit_fields = _charge_chat(_chat_user, _due, "/api/chat")
    if isinstance(result, dict) and _credit_fields:
        result = {**result, **_credit_fields}
    return result


# ── Upload links for the connector (src/upload_links.py) ──────────────────────
# A screenshot pasted into a Claude chat can't reach a connector tool, so the connector's
# get_upload_link hands the user /upload/<id>: they drop their files here, then tell Claude.

_UPLOAD_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Upload for your Trap Analysis</title>
<style>
 :root{color-scheme:only light}
 body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#f6f7f9;color:#1d1d1f}
 main{max-width:560px;margin:48px auto;padding:0 20px}
 h1{font-size:22px;margin:0 0 8px} p{line-height:1.5;color:#4a4a55;margin:0 0 16px}
 .drop{border:2px dashed #c9ccd4;border-radius:14px;background:#fff;padding:40px 20px;text-align:center;cursor:pointer}
 .drop.over{border-color:#5b6ee1;background:#f3f5ff}
 .hint{font-size:13px;color:#777;margin-top:6px}
 ul{padding-left:20px;font-size:14px;color:#333}
 button{margin-top:16px;padding:11px 22px;border:0;border-radius:999px;background:#5b6ee1;color:#fff;font-size:15px;cursor:pointer}
 button:disabled{background:#c9cff5;cursor:default}
 .msg{margin-top:16px;font-weight:600} .ok{color:#1f7a3a} .err{color:#c0392b}
</style></head><body><main>
<h1>Upload for your Trap Analysis</h1>
<p>Add the screenshots you want analyzed (up to 20, in order), or one PDF. Then go back to Claude and say you're done.</p>
<div class="drop" id="drop" tabindex="0" role="button" aria-label="Choose files">
 <strong>Click to choose files</strong> or drag them here<div class="hint">PNG · JPG · WEBP · PDF</div></div>
<input type="file" id="pick" accept=".png,.jpg,.jpeg,.webp,.pdf" multiple hidden>
<ul id="list"></ul>
<button id="send" disabled>Upload</button>
<div class="msg" id="msg" role="status" aria-live="polite"></div>
<script>
const drop=document.getElementById('drop'),pick=document.getElementById('pick'),list=document.getElementById('list'),
 send=document.getElementById('send'),msg=document.getElementById('msg');let files=[];
function show(){list.innerHTML='';files.forEach(f=>{const li=document.createElement('li');li.textContent=f.name;list.appendChild(li)});send.disabled=!files.length;msg.textContent=''}
function add(fl){files=files.concat([...fl].filter(f=>/\\.(png|jpe?g|webp|pdf)$/i.test(f.name)));show()}
drop.onclick=()=>pick.click();drop.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();pick.click()}};
pick.onchange=()=>{add(pick.files);pick.value=''};
drop.ondragover=e=>{e.preventDefault();drop.classList.add('over')};drop.ondragleave=()=>drop.classList.remove('over');
drop.ondrop=e=>{e.preventDefault();drop.classList.remove('over');add(e.dataTransfer.files)};
send.onclick=async()=>{send.disabled=true;msg.className='msg';msg.textContent='Uploading…';
 const fd=new FormData();files.forEach(f=>fd.append('files',f));
 try{const r=await fetch(location.pathname,{method:'POST',body:fd});const d=await r.json().catch(()=>({}));
  if(r.ok){msg.className='msg ok';msg.textContent='Uploaded '+d.count+' file'+(d.count===1?'':'s')+'. Go back to Claude and say you’re done.';files=[];list.innerHTML=''}
  else{msg.className='msg err';msg.textContent=d.detail||'Upload failed. Please try again.';send.disabled=false}}
 catch(e){msg.className='msg err';msg.textContent='Upload failed. Please try again.';send.disabled=false}};
</script></main></body></html>"""

_UPLOAD_GONE_PAGE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<title>Upload link expired</title></head><body style="font-family:sans-serif;max-width:560px;margin:48px auto;padding:0 20px">
<h1 style="font-size:22px">This upload link has expired</h1>
<p>Upload links work for 30 minutes. Go back to Claude and ask for a new one.</p></body></html>"""


@app.get("/upload/{link_id}", response_class=HTMLResponse)
async def upload_page(link_id: str):
    """The page a connector user drops screenshots on (link from the get_upload_link tool)."""
    from src import upload_links
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Robots-Tag": "noindex"}
    if not upload_links.exists(link_id):
        return HTMLResponse(_UPLOAD_GONE_PAGE, status_code=404, headers=headers)
    return HTMLResponse(_UPLOAD_PAGE, headers=headers)


@app.post("/upload/{link_id}")
async def upload_files(link_id: str, files: List[UploadFile] = File(...)):
    """Receive the files for an upload link. No sign-in: the long random link id is the secret, and
    only the connector user who made the link can analyze what's uploaded (src/upload_links.py)."""
    from src import upload_links
    if not upload_links.exists(link_id):
        raise HTTPException(status_code=404, detail="This upload link has expired. Ask Claude for a new one.")
    received = []
    for f in files[: upload_links.MAX_IMAGES + 1]:
        name = f.filename or "file"
        lower = name.lower()
        ctype = (f.content_type or "").lower()
        data = await f.read(upload_links.MAX_PDF_BYTES + 1)
        if ctype == "application/pdf" or lower.endswith(".pdf"):
            received.append((name, "pdf", data))
        elif ctype in ("image/png", "image/jpeg", "image/jpg", "image/webp") or lower.endswith(
                (".png", ".jpg", ".jpeg", ".webp")):
            if ctype == "image/webp" or lower.endswith(".webp"):
                try:
                    data, name = _webp_to_png(data), os.path.splitext(name)[0] + ".png"
                except Exception:
                    raise HTTPException(status_code=400, detail=f"{name} couldn't be read.")
            received.append((name, "image", data))
        else:
            raise HTTPException(status_code=400, detail=f"{name}: use PNG, JPG, WEBP or PDF.")
    ok, message = upload_links.add(link_id, received)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "count": len(received)}


CHAT_ATTACHMENT_MAX_IMAGES = 20          # screenshots + PDF pages in one chat message
CHAT_DEFAULT_IMAGE_QUESTION = "What UI Traps do you see in this screenshot, and how would you fix them?"


@app.post("/api/chat-with-files", response_model=UnifiedAskResponse)
async def api_chat_with_files(
    message: str = Form("", description="The question about the attached screenshots"),
    conversationHistory: str = Form("[]", description="JSON list of earlier {role, content} turns"),
    files: List[UploadFile] = File(..., description="Screenshots (PNG/JPG/WEBP) or PDFs"),
    user: dict = Depends(get_current_user),
):
    """
    A chat question with screenshots attached: the assistant looks at them while it answers.
    Billed like an analysis: 1 credit per 1-10 UI screens found in the attachments (PDF pages are
    screens too). The question itself is not charged or counted toward the monthly question tally.
    /api/chat (text only) is unchanged.
    """
    text = (message or "").strip() or CHAT_DEFAULT_IMAGE_QUESTION
    if len(text) > 2000:
        raise HTTPException(status_code=400, detail="Message too long (max 2000 characters)")
    if not files:
        raise HTTPException(status_code=400, detail="Attach at least one screenshot.")
    try:
        history = json.loads(conversationHistory or "[]")
        if not isinstance(history, list):
            raise ValueError
        history = [h for h in history if isinstance(h, dict) and h.get("role") in ("user", "assistant")
                   and isinstance(h.get("content"), str)]
    except ValueError:
        raise HTTPException(status_code=400, detail="conversationHistory must be a JSON list.")

    chat_svc = get_chat_service()
    if chat_svc is None:
        raise HTTPException(status_code=503, detail="Chat service not configured. Missing ANTHROPIC_API_KEY.")

    uploads = []
    for f in files:
        data = await f.read()
        name = (f.filename or "").lower()
        ctype = (f.content_type or "").lower()
        if ctype == "application/pdf" or name.endswith(".pdf"):
            if len(data) > 50 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="PDF too large (max 50MB)")
            if not is_pymupdf_available():
                raise HTTPException(status_code=503, detail="PDFs are not available on this server.")
            uploads.append(("pdf", data))
        elif ctype in ("image/png", "image/jpeg", "image/jpg", "image/webp") or name.endswith(
                (".png", ".jpg", ".jpeg", ".webp")):
            if len(data) > 10 * 1024 * 1024:
                raise HTTPException(status_code=400, detail=f"{f.filename} is too large (max 10MB)")
            if ctype == "image/webp" or name.endswith(".webp"):
                data, suffix = _webp_to_png(data), ".png"
            else:
                suffix = ".png" if (ctype == "image/png" or name.endswith(".png")) else ".jpg"
            uploads.append((suffix, data))
        else:
            raise HTTPException(status_code=400, detail=(
                f"{f.filename or 'That file'} can't be attached. Use PNG, JPG, WEBP or PDF."))

    _chat_user = str(user.get("id") or user.get("userId", "")) or None
    analyzer = get_analyzer()

    def _prepare(tmp_dir: str):
        """Write the attachments out as images, count the UI screens in them, and load them for
        the model. PDF pages are rendered exactly as the analyzer renders them, so the screen
        finder answers from its cache when the same file is analyzed later."""
        paths = []
        for i, (kind, data) in enumerate(uploads):
            if kind == "pdf":
                pdf_path = os.path.join(tmp_dir, f"upload{i}.pdf")
                with open(pdf_path, "wb") as fh:
                    fh.write(data)
                room = CHAT_ATTACHMENT_MAX_IMAGES - len(paths)
                if room <= 0:
                    break
                pages = PdfAnalyzer().convert_pages_to_images(pdf_path, output_dir=tmp_dir, max_pages=room)
                paths.extend(p for p, _ in pages)
            else:
                img_path = os.path.join(tmp_dir, f"upload{i}{kind}")
                with open(img_path, "wb") as fh:
                    fh.write(data)
                paths.append(img_path)
        paths = paths[:CHAT_ATTACHMENT_MAX_IMAGES]
        if not paths:
            raise ValueError("Nothing could be read from the attachment.")
        found, _usage = screen_groups.find_screens_many(analyzer, paths)
        return [analyzer._load_image(p) for p in paths], screen_groups.screens_from_found(found)

    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            images, screens = await asyncio.to_thread(_prepare, tmp_dir)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Bill the screens, as an analysis would; no question credit and no question tally.
    due = credits.credits_for_screens(screens)
    charge_user = bool(_chat_user) and not _dev_mode_enabled() and not billing.is_exempt(_chat_user)
    if charge_user:
        with Session(engine) as session:
            ok, _remaining, reason = billing.precheck(session, _chat_user, due)
        if not ok:
            raise HTTPException(status_code=402, detail=reason)

    try:
        result = await asyncio.to_thread(chat_svc.handle_chat, text, history, images)
    except Exception as e:
        logger.error("Chat (with files) error: %s", e)
        raise _friendly_api_error(e)

    response = {
        "success": True,
        "mode": "chat",
        "response": result.get("response"),
        "sources": result.get("sources") or [],
        "usage": result.get("usage"),
        "screens_found": screens,
    }
    if result.get("degraded"):
        return response     # no real answer came back: not charged
    if _chat_user:
        try:
            with Session(engine) as session:
                if charge_user:
                    charged, remaining = billing.charge(session, _chat_user, due)
                    log_analysis(session, billing.credit_key(_chat_user), "/api/chat-with-files",
                                 "chat_screenshot", charged, "success", {"screens": screens})
                else:
                    charged, remaining = 0, billing.remaining_analyses(session, _chat_user)
            response.update(credits_used=charged, credits_remaining=remaining)
        except Exception:
            logger.exception("[billing] could not charge chat-with-files for user %s", _chat_user)
    return response


def _webp_to_png(data: bytes) -> bytes:
    """Convert WEBP image bytes to PNG so the downstream analyzer (which accepts PNG/JPEG only)
    can use them. Claude's vision supports WEBP, but the analyzer re-encodes by file extension."""
    import io
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


_ask_billing: contextvars.ContextVar = contextvars.ContextVar("ask_billing", default=None)


def _note_ask_screens(screens: int) -> None:
    """A branch of /api/ask that learns the real screen count during the work (screens found in an
    image, Figma frames, URL crawl) records it here; after success the wrapper settles the bill to
    that count, charging extra or giving back the difference (bill the screens we find)."""
    state = _ask_billing.get()
    if state is not None:
        state["found"] = int(screens)
        # Uploaded images are billed per file, not per screen; a count shown before the run is final.
        if not state.get("per_file") and not state.get("fixed"):
            state["screens"] = int(screens)


def _note_result_screens(result) -> None:
    """Record the screens an analysis actually analyzed (analyze_design metadata.screens_found)."""
    try:
        n = int(((result or {}).get("metadata") or {}).get("screens_found") or 0)
    except (TypeError, ValueError, AttributeError):
        return
    if n > 0:
        _note_ask_screens(n)


async def _in_thread(fn):
    """Run blocking work off the event loop WITH this request's context, so the work can report the
    screens it found to the request's billing record (a plain run_in_executor would not see it)."""
    ctx = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(None, functools.partial(ctx.run, fn))


def _give_back_some(session, user_id: str, allocations: list, n: int) -> int:
    """Give back up to n credits from what this request took (purchased first, then monthly — the
    reverse of how they were taken). Returns how many were given back."""
    given = 0
    for alloc in reversed(allocations or []):
        if given >= n or not isinstance(alloc, dict):
            continue
        p = min(int(alloc.get("purchased", 0) or 0), n - given)
        m = min(int(alloc.get("monthly", 0) or 0), n - given - p)
        if p or m:
            billing.give_back(session, user_id, {"monthly": m, "purchased": p})
            alloc["purchased"] = int(alloc.get("purchased", 0) or 0) - p
            alloc["monthly"] = int(alloc.get("monthly", 0) or 0) - m
            given += p + m
    return given


def _check_artifact_rule(files, figma_url: Optional[str]) -> None:
    """What one analysis takes: ONE PDF, or ONE Figma frame, or up to MAX_FLOW_SCREENS images (each
    image may show one screen or several; billing counts the screens found). Raises 400 otherwise."""
    files = list(files or [])
    pdfs = [f for f in files if getattr(f, "content_type", "") == "application/pdf"
            or (getattr(f, "filename", "") or "").lower().endswith(".pdf")]
    if figma_url and figma_url.strip() and files:
        raise HTTPException(status_code=400, detail=(
            "Analyze either a Figma frame or uploaded files, not both. "
            "Remove the files or the Figma link and try again."))
    if len(pdfs) > 1:
        raise HTTPException(status_code=400, detail="Please upload one PDF at a time.")
    if pdfs and len(files) > 1:
        raise HTTPException(status_code=400, detail=(
            f"Upload either one PDF or up to {MAX_FLOW_SCREENS} screenshots, not both."))
    if len(files) > MAX_FLOW_SCREENS:
        raise HTTPException(status_code=400, detail=(
            f"One analysis takes up to {MAX_FLOW_SCREENS} screenshots. You uploaded {len(files)}."))


def _screens_in_result(result, fallback: int) -> int:
    """Screens one analysis reported (metadata.screens_found), else the size-based fallback."""
    try:
        n = int(((result or {}).get("metadata") or {}).get("screens_found") or 0)
    except (TypeError, ValueError, AttributeError):
        n = 0
    return n if n > 0 else fallback


def _screens_in_site_result(result, fallback: int) -> int:
    """Screens found across a page-by-page (site) analysis — each page's analysis reports its own
    metadata.screens_found. Falls back to the size-based count if none reported."""
    total = 0
    for page in (result or {}).get("page_analyses") or []:
        try:
            total += int((((page or {}).get("analysis") or {}).get("metadata") or {}).get("screens_found") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
    return total if total > 0 else fallback


async def _counted_screens(count_id, user_id: str, files, figma_url) -> Optional[int]:
    """Screens counted for this user and this exact design by POST /api/count-screens, or None.
    Only one PDF, or a Figma link with no files, can match. Leaves any file rewound."""
    if not count_id:
        return None
    files = list(files or [])
    if len(files) == 1 and ((files[0].content_type or "") == "application/pdf"
                            or (files[0].filename or "").lower().endswith(".pdf")):
        data = await files[0].read()
        await files[0].seek(0)
        return screen_counts.screens_for(count_id, user_id, screen_counts.pdf_key(data))
    if not files and figma_url and figma_url.strip():
        return screen_counts.screens_for(count_id, user_id, screen_counts.figma_key(figma_url))
    return None


async def _measure_upload_screens(files) -> int:
    """Screens in the uploaded files, by size (see src/credits.py). Leaves each file rewound."""
    total = 0
    for f in files or []:
        data = await f.read()
        await f.seek(0)
        ct = (f.content_type or "").lower()
        if ct == "application/pdf" or (f.filename or "").lower().endswith(".pdf"):
            total += credits.screens_for_pdf_bytes(data, max_pages=20)
        else:
            total += credits.screens_for_image_bytes(data)
    return max(1, total)


def _track_live_findings(fn):
    """Live findings (src/live_findings.py): when the browser sends a progress_id, record the
    analysis's findings as they're written so GET /api/live/{id} can show them. The response of
    /api/ask is unchanged; without a progress_id (or with LIVE_FINDINGS=off) nothing happens."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        pid = kwargs.get("progress_id")
        user = kwargs.get("user") or {}
        uid = str(user.get("id") or user.get("userId", "")) or None
        if not (pid and live_findings.start(pid, uid)):
            return await fn(*args, **kwargs)
        token = live_findings.CURRENT_ID.set(pid)
        try:
            result = await fn(*args, **kwargs)
        except BaseException:
            live_findings.set_phase(pid, "failed")
            raise
        finally:
            live_findings.CURRENT_ID.reset(token)
        failed = isinstance(result, dict) and result.get("error") and not result.get("report_html")
        live_findings.set_phase(pid, "failed" if failed else "done")
        return result
    return wrapper


@app.get("/api/live/{progress_id}")
async def live_progress(progress_id: str, authorization: Optional[str] = Header(None)):
    """Findings recorded so far for a running analysis (see _track_live_findings). Only the
    signed-in subscriber who started it can read it; the id itself is random and unguessable."""
    snap = live_findings.snapshot(progress_id) if live_findings.valid_id(progress_id) else None
    if snap is None:
        raise HTTPException(status_code=404, detail="Not found")
    if snap["user_id"] and not _dev_mode_enabled():
        tok = (authorization or "")[7:].strip() if (authorization or "").startswith("Bearer ") else ""
        if not tok or str(verify_wordpress_token(tok) or "") != snap["user_id"]:
            raise HTTPException(status_code=404, detail="Not found")
    snap.pop("user_id", None)
    return snap


def _refund_ask_on_failure(fn):
    """Charge only for work that succeeds. /api/ask takes the credits it can measure before it runs
    (so two tabs can't both spend the last one); if the request fails it gives them back. When the
    real size is only known later (Figma flow, URL crawl), it charges the difference after success.
    Successful results report credits_used and credits_remaining."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        state = {"user_id": None, "allocations": [], "credits": 0, "screens": None}
        token = _ask_billing.set(state)
        try:
            try:
                result = await fn(*args, **kwargs)
            except BaseException:
                for alloc in state["allocations"]:
                    try:
                        with Session(engine) as session:
                            billing.give_back(session, state["user_id"], alloc)
                        logger.info("[billing] request failed — gave back credits to user %s", state["user_id"])
                    except Exception:
                        logger.exception("[billing] could not give back credits to user %s", state["user_id"])
                raise
            user_id = state["user_id"]
            if user_id:
                try:
                    with Session(engine) as session:
                        if state["screens"] is not None:
                            extra = credits.credits_for_screens(state["screens"]) - state["credits"]
                            if extra > 0:
                                charged, _ = billing.charge(session, user_id, extra)
                                state["credits"] += charged
                            elif extra < 0:
                                state["credits"] -= _give_back_some(
                                    session, user_id, state["allocations"], -extra)
                        remaining = billing.remaining_analyses(session, user_id)
                    if isinstance(result, dict):
                        result.setdefault("credits_used", state["credits"])
                        result.setdefault("credits_remaining", remaining)
                        _found = state.get("found") or state["screens"]
                        if _found is not None:
                            result.setdefault("screens_found", _found)
                except Exception:
                    logger.exception("[billing] could not settle credits for user %s", user_id)
            return result
        finally:
            _ask_billing.reset(token)
    return wrapper


# Live web pages waiting for the crawler service (see the URL branch of /api/ask).
_WEBSITE_MAX_WAITING = 3
_website_waiting = 0


@app.post("/api/ask", response_model=UnifiedAskResponse)
@_refund_ask_on_failure
@_track_live_findings
async def unified_ask(
    user: dict = Depends(get_current_user),
    message: Optional[str] = Form(None),
    files: List[UploadFile] = File(default=[]),
    users: Optional[str] = Form(None),
    tasks: Optional[str] = Form(None),
    format: Optional[str] = Form(None),
    content_type: str = Form("website"),
    conversation_history: Optional[str] = Form(None),
    chat_context: Optional[str] = Form(None),
    extra_context: Optional[str] = Form(None),
    product_context: Optional[str] = Form(None),
    physical_env: Optional[str] = Form(None),
    lighting: Optional[str] = Form(None),
    grip_position: Optional[str] = Form(None),
    attentional_state: Optional[str] = Form(None),
    tenet_filter: Optional[str] = Form(None),
    design_name: Optional[str] = Form(None),
    kb_version: str = Form("v2"),
    report_style: str = Form("trap"),
    verbosity: str = Form("standard"),
    pass1_model: Optional[str] = Form(None),
    thorough_mode: Optional[str] = Form(None),
    mode: str = Form("single"),
    profile: str = Form("default"),
    task_list: Optional[str] = Form(None),
    input_type: Optional[str] = Form(None),
    flow_mode: Optional[str] = Form(None),
    figma_url: Optional[str] = Form(None),
    progress_id: Optional[str] = Form(None),
    # From POST /api/count-screens: charge exactly the credits shown when the design was added.
    screen_count_id: Optional[str] = Form(None),
    # A live, public web page to analyze (the Trap Analyzer's link box): our crawler takes the
    # screenshot, then it's analyzed like an uploaded screenshot. 1 credit.
    website_url: Optional[str] = Form(None),
):
    """
    Unified endpoint: auto-routes to analysis, chat, or hybrid based on input.

    - Text only → RAG chat
    - Files + context → Trap analysis
    - Files + question (no context) → Hybrid
    """
    # Customers never choose the model: the system picks it per task (Sonnet for analyses).
    # A client's pass1_model is ignored unless ALLOW_MODEL_OVERRIDE=true (local testing only).
    if os.environ.get("ALLOW_MODEL_OVERRIDE", "false").lower() not in ("true", "1", "yes"):
        pass1_model = None
    # Every analysis takes the same route: screen finding, a whole-flow pass, close looks in small
    # groups, billed by screens found (Steve, 2026-12-14). The old "Two-pass" choice skipped all of
    # that, so a client's mode=twopass is ignored unless ALLOW_TWOPASS=true (local testing only).
    if mode == "twopass" and os.environ.get("ALLOW_TWOPASS", "false").lower() not in ("true", "1", "yes"):
        mode = "single"

    # Sonnet 5 and Opus 4.8 are the offered models (Haiku dropped): reject anything else at the edge
    # with a clean 400 — before token spend — rather than silently falling back, which would make the
    # report's config line claim a model the run didn't use. analyze_design re-checks (defense in
    # depth). None/"" defaults to Sonnet 5 downstream.
    if pass1_model is not None and str(pass1_model).strip().lower() not in ("", "sonnet", "opus"):
        raise HTTPException(status_code=400, detail="model not available: choose Sonnet 5 or Opus 4.8.")

    if website_url and website_url.strip():
        # A web page is analyzed on its own: never silently dropped next to files, or read as a
        # chat question.
        if files or (message and message.strip()) or (figma_url and figma_url.strip()):
            raise HTTPException(status_code=400, detail=(
                "Analyze either uploaded files, a Figma link or a web page in one analysis, not "
                "more than one. Remove the others and try again."))
        message = website_url.strip()
        if not re.match(r"^https?://", message, re.IGNORECASE):
            message = "https://" + message
    intent = detect_intent(message, files, users, tasks, format, figma_url=figma_url, input_type=input_type)

    # Validate uploaded file types BEFORE consuming a token, so a rejected upload (e.g. video, or
    # an unsupported image format) never costs the user an analysis.
    if files:
        _ALLOWED_CT = {"image/png", "image/jpeg", "image/jpg", "image/webp", "application/pdf"}
        _any_pdf = False
        for _f in files:
            _ct = (_f.content_type or "").lower()
            _is_pdf = _ct == "application/pdf" or (_f.filename or "").lower().endswith(".pdf")
            _any_pdf = _any_pdf or _is_pdf
            if _ct not in _ALLOWED_CT and not _is_pdf:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported file type: {_f.content_type or _f.filename or 'unknown'}. "
                           "Supported formats: PNG, JPG, WEBP, PDF.",
                )
        if _any_pdf and not is_pymupdf_available():
            raise HTTPException(
                status_code=503,
                detail="PDF analysis is not available on this server. Please upload PNG, JPG, or WEBP images instead.",
            )

    # Charge credits (src/credits.py): screenshots per file (1 per 1-10), PDFs/frames by the
    # screens found (1 per 1-10), questions 1 per 1-10 a month. Skipped in dev mode and for smoke-test user IDs (SMOKE_TEST_USER_IDS).
    _dev_mode = os.environ.get("DEV_MODE", "false").lower() in ("true", "1", "yes")
    _smoke_users = {u.strip() for u in os.environ.get("SMOKE_TEST_USER_IDS", "").split(",") if u.strip()}
    _is_analysis = intent.mode in (IntentMode.ANALYSIS, IntentMode.HYBRID, IntentMode.URL_ANALYSIS)
    if (_is_analysis or intent.mode == IntentMode.CHAT) and not _dev_mode:
        user_id = str(user.get("id") or user.get("userId", ""))
        if user_id not in _smoke_users:
            _billing_state = _ask_billing.get()
            if intent.mode == IntentMode.CHAT:
                # Counted on our server per subscriber per month (see _website_question_tally).
                _credits_due = _question_credits_due(user_id)
            else:
                # Hybrid (a question about a design) analyzes only the first file: bill only that.
                _bill_files = files[:1] if intent.mode == IntentMode.HYBRID else files
                if _bill_files and all(
                        credits.is_image_upload(f.filename or "", f.content_type or "") for f in _bill_files):
                    # Screenshots: 1 credit per 1-10 files, however many screens they show (Steve 2026-12-14).
                    _credits_due = credits.credits_for_image_files(len(_bill_files))
                    if _billing_state is not None:
                        _billing_state["per_file"] = True
                else:
                    # Counted when the design was added (POST /api/count-screens)? Then that count
                    # is the price, whatever the analysis finds (Steve, 2026-12-19).
                    _counted = await _counted_screens(screen_count_id, user_id, _bill_files, figma_url)
                    if _counted is not None:
                        _screens = _counted
                    else:
                        _screens = await _measure_upload_screens(_bill_files) if _bill_files else 1
                    _credits_due = credits.credits_for_screens(_screens)
                    if _billing_state is not None:
                        _billing_state["screens"] = _screens
                        if _counted is not None:
                            _billing_state["fixed"] = True
            if _credits_due > 0:
                with Session(engine) as session:
                    allowed, reason, _alloc = billing.take_upfront(session, user_id, _credits_due)
                if not allowed:
                    raise HTTPException(status_code=402, detail=reason)
                # If the work below fails, _refund_ask_on_failure gives these back.
                if _billing_state is not None:
                    _billing_state["allocations"].append(_alloc)
                    _billing_state["credits"] += _credits_due
            if _billing_state is not None:
                _billing_state["user_id"] = user_id

    if intent.mode == IntentMode.CHAT:
        # --- Pure chat ---
        chat_svc = get_chat_service()
        if chat_svc is None:
            raise HTTPException(
                status_code=503,
                detail="Chat service not configured.",
            )

        if not message or not message.strip():
            raise HTTPException(status_code=400, detail="Message cannot be empty")
        if len(message) > 2000:
            raise HTTPException(status_code=400, detail="Message too long (max 2000 characters)")

        # Parse conversation history from JSON string
        history = []
        if conversation_history:
            try:
                history = json.loads(conversation_history)
            except json.JSONDecodeError:
                pass

        try:
            result = chat_svc.handle_chat(message, history)
        except Exception as e:
            logger.error("Chat error in /api/ask: %s", e)
            raise _friendly_api_error(e)
        _qstate = _ask_billing.get()
        if isinstance(result, dict) and result.get("degraded"):
            # No real answer came back: give back anything taken and don't count the question.
            if _qstate is not None:
                for _alloc in _qstate.get("allocations") or []:
                    try:
                        with Session(engine) as _s:
                            billing.give_back(_s, _qstate["user_id"], _alloc)
                    except Exception:
                        logger.exception("[billing] could not give back a chat credit")
                _qstate["allocations"], _qstate["credits"] = [], 0
        elif _qstate is not None and _qstate.get("user_id"):
            _record_question(_qstate["user_id"], _qstate.get("credits", 0), "/api/ask")
        return {
            "success": True,
            "mode": "chat",
            "response": result["response"],
            "sources": result["sources"],
            "usage": result.get("usage"),
        }

    elif intent.mode == IntentMode.ANALYSIS:
        # --- Trap analysis ---
        _has_figma_flow = bool(figma_url and figma_url.strip() and (input_type or '') == 'flow_diagram')
        if not files and not _has_figma_flow:
            raise HTTPException(status_code=400, detail="No files provided for analysis")

        if not intent.has_context:
            raise HTTPException(
                status_code=400,
                detail="Analysis requires context. Please provide users, tasks, and format descriptions.",
            )

        _task_list_parsed = []
        if task_list:
            try:
                _task_list_parsed = json.loads(task_list)
                if not isinstance(_task_list_parsed, list):
                    _task_list_parsed = []
            except (json.JSONDecodeError, TypeError):
                _task_list_parsed = []

        _input_type = input_type or 'screenshot'
        _is_flow_diagram = _input_type == 'flow_diagram'

        _check_artifact_rule(files, figma_url if _is_flow_diagram else None)

        # ── Figma URL flow path ──────────────────────────────────────────────
        if _is_flow_diagram and figma_url and figma_url.strip():
            if not is_figma_available():
                raise HTTPException(
                    status_code=503,
                    detail="Figma analysis not available. FIGMA_TOKEN not configured."
                )
            # Offload ALL blocking work (Figma REST fetch, image downloads, one/two multi-minute
            # Claude calls, PIL crops) to a worker thread. Running it directly on the async event
            # loop would stall the whole FastAPI worker for the duration of a flow run — every
            # sibling analysis path already offloads via run_in_executor.
            def _run_flow_analysis():
                with tempfile.TemporaryDirectory() as _tmp_dir:
                    _figma = FigmaAnalyzer()
                    # Export the ONE frame the link points to (a whole-file or whole-page link is
                    # refused with instructions). The frame may show several screens; the
                    # analyzer finds them.
                    _figma_result = _figma.analyze_figma_file(figma_url.strip(), _tmp_dir)
                    _frames = _figma_result['frames']
                    # Provisional count by frame size; settled below to the screens analyzed.
                    _note_ask_screens(credits.screens_for_figma_frames(_frames))
                    _total_frames = _figma_result.get('total_frames', len(_frames))
                    # Truncate-with-notice (NOT hard-reject): a real Figma file the user didn't
                    # curate for this run routinely has far more than MAX_FLOW_SCREENS frames, so
                    # analyze the first 6 (document order, exported above) and disclose the skipped
                    # count in the report. analyze_design's ValueError stays the hard ceiling (we
                    # only ever pass it <=6). analyze_flow_diagram builds the notice from total_frames.
                    _fctx = {
                        "users": users,
                        "tasks": tasks,
                        "format": format,
                        "content_type": content_type,
                        "extra_context": extra_context or "",
                        "product_context": product_context or "",
                        "physical_env": physical_env or "",
                        "lighting": lighting or "",
                        "grip_position": grip_position or "",
                        "attentional_state": attentional_state or "",
                        "tenet_filter": tenet_filter or "",
                        "design_name": design_name or "",
                        "task_list": _task_list_parsed,
                        "input_type": _input_type,
                    }
                    # Delegate to the shared engine: same cross-screen single call, dispatch
                    # (one-pass vs two-pass), coaching lock (profile), report_style, chat context,
                    # and rev6 rendering as the image path — no flow-specific pipeline. Reuse the
                    # process singleton (warm Anthropic client + connection pool) rather than building
                    # a fresh analyzer per request, matching every other entry point.
                    _fres = get_analyzer().analyze_flow_diagram(
                        frames=_frames,
                        user_context=_fctx,
                        kb_version=kb_version,
                        verbosity=verbosity,
                        pass1_model=pass1_model,
                        profile=profile,
                        report_style=report_style,
                        mode=mode,
                        chat_context=chat_context,
                        page_context=None,
                        total_frames=_total_frames,
                    )
                    _note_result_screens(_fres)
                    return _fres
            try:
                _result = await _in_thread(_run_flow_analysis)
                return {
                    "success": True,
                    "mode": "analysis",
                    "report_html": _result.get("html"),
                    "report_markdown": _result.get("markdown"),
                    "statistics": _result.get("statistics"),
                    "kb_version": kb_version,
                }
            except HTTPException:
                raise
            except FrameLinkRequired as _e:
                raise HTTPException(status_code=400, detail=str(_e))
            except FigmaTokenExpired as _e:
                logger.error("[figma] FIGMA_TOKEN rejected (%s): make a new Figma access token and set it in Railway", _e)
                raise HTTPException(status_code=503, detail=FIGMA_UNAVAILABLE_MESSAGE)
            except Exception as _e:
                logger.error(f"Flow Figma analysis error: {_e}")
                _err_str = str(_e)
                if '401' in _err_str or 'Unauthorized' in _err_str:
                    raise HTTPException(
                        status_code=401,
                        detail="Figma access token has expired or is invalid. Please contact support."
                    )
                if (_access := _figma_access_error(_e)):
                    raise _access
                raise HTTPException(status_code=500, detail=f"Flow analysis failed: {_err_str}")

        # ── PDF path: convert pages to images, then route through normal pipeline ──
        _pdf_file = next(
            (f for f in files
             if f.content_type == 'application/pdf' or (f.filename or '').lower().endswith('.pdf')),
            None
        )
        if _pdf_file is not None:
            if not is_pymupdf_available():
                raise HTTPException(
                    status_code=503,
                    detail="PDF analysis is not available on this server. Please export your PDF pages as PNG or JPEG images and upload those instead."
                )
            _pdf_contents = await _pdf_file.read()
            if len(_pdf_contents) > 50 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="PDF too large (max 50MB)")
            _pdf_tmp_path = None
            try:
                with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as _pdf_tmp:
                    _pdf_tmp.write(_pdf_contents)
                    _pdf_tmp_path = _pdf_tmp.name
                _pdf_analyzer_inst = PdfAnalyzer()
                with tempfile.TemporaryDirectory() as _pdf_img_dir:
                    _page_tuples = _pdf_analyzer_inst.convert_pages_to_images(
                        _pdf_tmp_path, output_dir=_pdf_img_dir, max_pages=20
                    )
                    _pdf_img_paths = [p for p, _ in _page_tuples]
                    if not _pdf_img_paths:
                        raise HTTPException(status_code=400, detail="No pages could be extracted from the PDF.")
                    try:
                        _pdf_total_pages = _pdf_analyzer_inst.get_pdf_info(_pdf_tmp_path).get("page_count")
                    except Exception:
                        _pdf_total_pages = None
                    _pdf_notice = skipped_notice(len(_pdf_img_paths), _pdf_total_pages, "page")

                    user_context = {
                        "users": users, "tasks": tasks, "format": format,
                        "content_type": content_type,
                        "extra_context": extra_context or "",
                        "product_context": product_context or "",
                        "physical_env": physical_env or "",
                        "lighting": lighting or "",
                        "grip_position": grip_position or "",
                        "attentional_state": attentional_state or "",
                        "tenet_filter": tenet_filter or "",
                        "design_name": design_name or "",
                        "task_list": _task_list_parsed,
                        "input_type": _input_type,
                    }
                    user_id = str(user.get("id") or user.get("userId", ""))
                    logger.info(f"[/api/ask pdf] {len(_pdf_img_paths)} page(s) extracted from {_pdf_file.filename}")

                    if len(_pdf_img_paths) == 1:
                        def _run_pdf_analysis():
                            return get_analyzer().analyze_design(
                                design_file=_pdf_img_paths[0],
                                user_context=user_context,
                                chat_context=chat_context,
                                kb_version=kb_version,
                                report_style=report_style,
                                verbosity=verbosity,
                                pass1_model=pass1_model,
                                thorough_mode=(thorough_mode == 'true'),
                                mode=mode,
                                profile=profile,
                                frame_notice=_pdf_notice,
                            )
                        result = await _in_thread(_run_pdf_analysis)
                        _note_result_screens(result)
                        save_analysis_report(
                            analysis_result=result,
                            analysis_type="single_image",
                            user_context=user_context,
                            metadata={"file_name": _pdf_file.filename, "source": "pdf"},
                            user_id=user_id,
                        )
                        return {
                            "success": True,
                            "mode": "analysis",
                            "kb_version": kb_version,
                            "report_html": result.get("html"),
                            "report_markdown": result.get("markdown"),
                            "statistics": result.get("statistics"),
                        }
                    else:
                        _multi_opts = {"kb_version": kb_version, "verbosity": verbosity, "pass1_model": pass1_model, "thorough_mode": (thorough_mode == 'true'), "mode": mode, "profile": profile}
                        if _pdf_notice:
                            _multi_opts["frame_notice"] = _pdf_notice
                        def _run_multi_pdf_analysis():
                            return get_multi_analyzer().analyze_images(
                                _pdf_img_paths, user_context, chat_context=chat_context, analysis_opts=_multi_opts
                            )
                        result = await _in_thread(_run_multi_pdf_analysis)
                        _note_result_screens(result)
                        save_analysis_report(
                            analysis_result=result,
                            analysis_type="multi_image",
                            user_context=user_context,
                            metadata={"file_name": _pdf_file.filename, "source": "pdf", "page_count": len(_pdf_img_paths)},
                            user_id=user_id,
                        )
                        return {
                            "success": True,
                            "mode": "analysis",
                            "report_html": result.get("html"),
                            "report_markdown": result.get("markdown"),
                            "statistics": result.get("statistics"),
                        }
            except HTTPException:
                raise
            except Exception as _pdf_err:
                logger.error(f"[/api/ask pdf] error: {_pdf_err}\n{traceback.format_exc()}")
                raise _friendly_api_error(_pdf_err)
            finally:
                if _pdf_tmp_path:
                    try:
                        os.unlink(_pdf_tmp_path)
                    except Exception:
                        pass

        # Determine single vs multi image
        if len(files) == 1:
            image = files[0]
            _ct = (image.content_type or "").lower()
            if _ct not in ("image/png", "image/jpeg", "image/jpg", "image/webp"):
                raise HTTPException(status_code=400, detail=f"Unsupported image type: {image.content_type}. Use PNG, JPG, or WEBP.")

            contents = await image.read()
            if len(contents) > 10 * 1024 * 1024:
                raise HTTPException(status_code=400, detail="Image too large (max 10MB)")

            if _ct == "image/webp":
                contents = _webp_to_png(contents)  # analyzer re-encodes by extension (PNG/JPEG only)
                suffix = ".png"
            else:
                suffix = ".png" if _ct == "image/png" else ".jpg"
            try:
                logger.info(f"[/api/ask analysis] start — file={image.filename} size={len(contents)} kb_version={kb_version}")
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    tmp.write(contents)
                    tmp_path = tmp.name
                logger.info(f"[/api/ask analysis] temp file written: {tmp_path}")

                user_context = {"users": users, "tasks": tasks, "format": format, "content_type": content_type, "extra_context": extra_context or "", "product_context": product_context or "", "physical_env": physical_env or "", "lighting": lighting or "", "grip_position": grip_position or "", "attentional_state": attentional_state or "", "tenet_filter": tenet_filter or "", "design_name": design_name or "", "task_list": _task_list_parsed, "input_type": _input_type}
                user_id = str(user.get("id") or user.get("userId", ""))

                logger.info(f"[/api/ask analysis] calling analyze_design (kb_version={kb_version} verbosity={verbosity} pass1_model={pass1_model} thorough={thorough_mode} mode={mode})")
                def _run_single_analysis():
                    return get_analyzer().analyze_design(
                        design_file=tmp_path, user_context=user_context,
                        chat_context=chat_context, kb_version=kb_version,
                        report_style=report_style,
                        verbosity=verbosity, pass1_model=pass1_model,
                        thorough_mode=(thorough_mode == 'true'),
                        mode=mode,
                        profile=profile,
                    )
                # Run the blocking multi-pass analysis off the event loop so it doesn't
                # stall other requests for its whole (possibly minutes-long) duration.
                result = await _in_thread(_run_single_analysis)
                _note_result_screens(result)
                logger.info("[/api/ask analysis] analyze_design complete")

                save_analysis_report(
                    analysis_result=result,
                    analysis_type="single_image",
                    user_context=user_context,
                    metadata={"file_name": image.filename},
                    user_id=user_id
                )
                _save_report_db(user_id, result, "single_image",
                                design_name=design_name or "", file_name=image.filename)

                return {
                    "success": True,
                    "mode": "analysis",
                    "kb_version": kb_version,
                    "report_html": result.get("html"),
                    "report_markdown": result.get("markdown"),
                    "statistics": result.get("statistics"),
                }
            except Exception as e:
                logger.error(f"[/api/ask analysis] error: {e}\n{traceback.format_exc()}")
                raise _friendly_api_error(e)
            finally:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass
        else:
            # Multi-image (flow). Hard-cap the screen count with a clear stop rather than
            # silently truncating output past the single-call ceiling.
            if len(files) > MAX_FLOW_SCREENS:
                raise HTTPException(
                    status_code=400,
                    detail=(f"Flow analysis supports at most {MAX_FLOW_SCREENS} screens per run. "
                            f"You submitted {len(files)}. Please upload {MAX_FLOW_SCREENS} or fewer."),
                )
            tmp_paths = []
            try:
                for img in files:
                    _ct = (img.content_type or "").lower()
                    if _ct not in ("image/png", "image/jpeg", "image/jpg", "image/webp"):
                        raise HTTPException(status_code=400, detail=f"Unsupported image type: {img.content_type}. Use PNG, JPG, or WEBP.")
                    content = await img.read()
                    if len(content) > 10 * 1024 * 1024:
                        raise HTTPException(status_code=400, detail="Image too large (max 10MB)")
                    if _ct == "image/webp":
                        content = _webp_to_png(content)
                        suffix = ".png"
                    else:
                        suffix = ".png" if _ct == "image/png" else ".jpg"
                    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                        tmp.write(content)
                        tmp_paths.append(tmp.name)

                user_context = {"users": users, "tasks": tasks, "format": format, "content_type": content_type, "extra_context": extra_context or "", "product_context": product_context or "", "physical_env": physical_env or "", "lighting": lighting or "", "grip_position": grip_position or "", "attentional_state": attentional_state or "", "tenet_filter": tenet_filter or "", "design_name": design_name or "", "task_list": _task_list_parsed, "input_type": _input_type}
                # Flow-aware multi-screen: analyze ALL screens together in ONE call (per KB G7),
                # honoring the user's settings incl. report_style — replaces the retired
                # MultiAnalyzer per-screen loop (which ignored report_style and always produced a
                # By-Trap frame report).
                user_id = str(user.get("id") or user.get("userId", ""))
                def _run_multi_analysis():
                    return get_analyzer().analyze_design(
                        design_file=tmp_paths[0],
                        additional_design_files=tmp_paths[1:],
                        user_context=user_context,
                        chat_context=chat_context,
                        kb_version=kb_version,
                        verbosity=verbosity,
                        pass1_model=pass1_model,
                        thorough_mode=(thorough_mode == 'true'),
                        mode=mode,
                        report_style=report_style,
                        profile=profile,
                        user_id=user_id,
                    )
                result = await _in_thread(_run_multi_analysis)
                _note_result_screens(result)
                save_analysis_report(
                    analysis_result=result,
                    analysis_type="multi_image",
                    user_context=user_context,
                    metadata={"file_names": [f.filename for f in files]},
                    user_id=user_id
                )
                _save_report_db(user_id, result, "multi_image",
                                design_name=design_name or "",
                                file_name=", ".join(f.filename for f in files))

                return {
                    "success": True,
                    "mode": "analysis",
                    "report_html": result.get("html"),
                    "report_markdown": result.get("markdown"),
                    "statistics": result.get("statistics"),
                }
            finally:
                for path in tmp_paths:
                    try:
                        os.unlink(path)
                    except Exception:
                        pass

    elif intent.mode == IntentMode.HYBRID:
        # --- Hybrid: run analysis, then use result as context for chat ---
        if not files:
            raise HTTPException(status_code=400, detail="No files provided")

        # For hybrid, we do a basic analysis then answer the question using both
        # analysis results and RAG context
        image = files[0]
        if image.content_type not in ["image/png", "image/jpeg", "image/jpg"]:
            raise HTTPException(status_code=400, detail=f"Only PNG and JPEG supported. Got: {image.content_type}")

        contents = await image.read()
        if len(contents) > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Image too large (max 10MB)")

        suffix = ".png" if image.content_type == "image/png" else ".jpg"
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(contents)
                tmp_path = tmp.name

            # Use generic context for hybrid mode
            user_context = {
                "users": users or "General users",
                "tasks": tasks or "General tasks",
                "format": format or "Website or application",
                "content_type": content_type,
            }
            def _run_hybrid_analysis():
                return get_analyzer().analyze_design(
                    design_file=tmp_path, user_context=user_context,
                    chat_context=chat_context, kb_version=kb_version,
                    report_style=report_style, verbosity=verbosity,
                    pass1_model=pass1_model, thorough_mode=(thorough_mode == 'true'),
                    mode=mode,
                    profile=profile,
                )
            result = await _in_thread(_run_hybrid_analysis)
            _note_result_screens(result)

            # If chat is available, also answer the question with RAG + analysis context
            chat_response = None
            sources = []
            chat_svc = get_chat_service()
            if chat_svc and message:
                try:
                    chat_result = chat_svc.handle_chat(message)
                    chat_response = chat_result["response"]
                    sources = chat_result["sources"]
                except Exception:
                    pass  # Chat failure shouldn't block the analysis result

            return {
                "success": True,
                "mode": "hybrid",
                "report_html": result.get("html"),
                "report_markdown": result.get("markdown"),
                "statistics": result.get("statistics"),
                "response": chat_response,
                "sources": sources,
            }
        finally:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass

    elif intent.mode == IntentMode.URL_ANALYSIS:
        # --- A live web page ---
        # The separate crawler service (src/site_capture.py) opens the page and takes the
        # screenshot; it's then analyzed exactly like an uploaded screenshot (same report).
        # Billed 1 credit per 1-10 pages; if the page can't be opened nothing is charged
        # (the error below makes _refund_ask_on_failure give the credit back).
        from src.url_safety import problem_with
        from src.site_capture import capture_site, CaptureProblem, sections_note, BUSY_MESSAGE

        url = (intent.message or "").strip()
        if not url:
            raise HTTPException(status_code=400, detail="No web address provided.")
        # Looking up the address can take seconds: don't hold up other requests meanwhile.
        url_problem = await _in_thread(lambda: problem_with(url))
        if url_problem:
            raise HTTPException(status_code=400, detail=url_problem)
        if not intent.has_context:
            raise HTTPException(
                status_code=400,
                detail="Analysis requires context. Please provide users, tasks, and format descriptions.",
            )

        _task_list_parsed = []
        if task_list:
            try:
                _task_list_parsed = json.loads(task_list)
                if not isinstance(_task_list_parsed, list):
                    _task_list_parsed = []
            except (json.JSONDecodeError, TypeError):
                _task_list_parsed = []

        # The crawler opens one page at a time; people waiting for it each hold a worker thread
        # here, which every analysis needs. Only a few may wait; the rest hear "busy" at once.
        global _website_waiting
        if _website_waiting >= _WEBSITE_MAX_WAITING:
            raise HTTPException(status_code=503, detail=BUSY_MESSAGE)
        _website_waiting += 1
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    site_pages, _nav = await _in_thread(lambda: capture_site(url, 1, tmp_dir))
                except CaptureProblem as problem:
                    raise HTTPException(status_code=422, detail=str(problem))
                finally:
                    _website_waiting -= 1
                _note_ask_screens(len(site_pages))
                _state = _ask_billing.get()
                if _state is not None:
                    _state["per_file"] = True   # priced per page, like uploaded screenshots
                # Long pages come as readable sections, top to bottom (src/site_capture.py).
                paths = [s for p in site_pages for s in (p.get("section_paths") or [p["screenshot_path"]])]

                _extra = "\n".join(x for x in (f"Live web page: {url}", sections_note(site_pages),
                                                extra_context or "") if x)
                user_context = {"users": users, "tasks": tasks, "format": format, "content_type": content_type,
                                "extra_context": _extra, "product_context": product_context or "",
                                "physical_env": physical_env or "", "lighting": lighting or "",
                                "grip_position": grip_position or "", "attentional_state": attentional_state or "",
                                "tenet_filter": tenet_filter or "", "design_name": design_name or "",
                                "task_list": _task_list_parsed, "input_type": "screenshot"}
                user_id = str(user.get("id") or user.get("userId", ""))

                def _run_page_analysis():
                    return get_analyzer().analyze_design(
                        design_file=paths[0],
                        additional_design_files=paths[1:] or None,
                        user_context=user_context,
                        chat_context=chat_context,
                        kb_version=kb_version,
                        verbosity=verbosity,
                        pass1_model=pass1_model,
                        thorough_mode=(thorough_mode == 'true'),
                        mode=mode,
                        report_style=report_style,
                        profile=profile,
                        user_id=user_id,
                    )
                result = await _in_thread(_run_page_analysis)
                _note_result_screens(result)
                save_analysis_report(
                    analysis_result=result,
                    analysis_type="url",
                    user_context=user_context,
                    metadata={"url": url, "pages_analyzed": len(site_pages)},
                    user_id=user_id,
                )
                _save_report_db(user_id, result, "url", design_name=design_name or "", file_name=url)
                return {
                    "success": True,
                    "mode": "analysis",
                    "kb_version": kb_version,
                    "report_html": result.get("html"),
                    "report_markdown": result.get("markdown"),
                    "statistics": result.get("statistics"),
                }
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[/api/ask url_analysis] error: {e}\n{traceback.format_exc()}")
            raise _friendly_api_error(e)


# ===========================================================
# Report Chat Endpoint
# ===========================================================

class ReportChatRequest(BaseModel):
    message: str
    report_markdown: str
    conversation: list[dict] = []
    api_key: str


@app.post("/analyze/chat")
async def report_chat(request: ReportChatRequest):
    """
    Conversational Q&A about a completed analysis report.

    Accepts the report markdown + prior conversation + a new user message.
    Returns a grounded response without re-running analysis.
    Credits: 1 credit per 1-10 turns, from the first turn (src/credits.py).
    """
    # The literal "dev-mode" key used to bypass this check even in production. Now only a server
    # running with DEV_MODE=true skips it; everyone else needs a valid key or WordPress login token.
    _dev_mode = os.environ.get("DEV_MODE", "false").lower() in ("true", "1", "yes")
    if not _dev_mode:
        with Session(engine) as session:
            if not verify_api_key(request.api_key, session):
                raise HTTPException(status_code=403, detail="Invalid API key")

    if not request.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty")

    if len(request.message) > 2000:
        raise HTTPException(status_code=400, detail="Message too long (max 2000 characters)")

    # Chat: 1 credit per 1-10 turns about a report, charged at turns 1, 11, 21, ...
    _chat_user = _subscriber_for_key(request.api_key)
    _due = _chat_credits_due(_chat_user, request.conversation)

    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not anthropic_key:
        raise HTTPException(status_code=503, detail="AI service not configured")

    try:
        import anthropic
        client = anthropic.Anthropic(api_key=anthropic_key)

        system_prompt = (
            "You are a UI/UX expert assistant helping a designer or researcher discuss their "
            "UI analysis report. The report was generated using the UI Tenets & Traps framework, "
            "which identifies specific usability patterns called 'traps'.\n\n"
            "Here is the analysis report:\n\n"
            "---\n"
            f"{request.report_markdown}\n"
            "---\n\n"
            "IMPORTANT — Re-run Analysis:\n"
            "There is a 'Re-run Analysis' button at the top of this chat panel. When the user "
            "clicks it, the ENTIRE conversation — including everything they have told you — is "
            "automatically passed to the analyzer as context. You do NOT need to tell the user "
            "to update any fields or re-enter anything manually.\n\n"
            "CRITICAL — NEVER attempt an inline re-analysis. You cannot see the original images "
            "and you cannot produce a structured report. If the user asks you to 're-run', "
            "'rerun', 'run it again', 'redo', 're-analyze', or uses any similar phrasing, "
            "do NOT generate a new analysis, do NOT describe what the findings would be, "
            "do NOT say 'Here is how the findings changed'. Instead, respond with exactly one "
            "short sentence: 'Click **Re-run Analysis** above and I'll apply this automatically.'\n\n"
            "When the user provides clarifying context that would change the analysis (e.g. "
            "'those users are adults', 'that modal is intentional', 'this is for kids'), "
            "acknowledge the clarification briefly, then say: "
            "'Click **Re-run Analysis** and I'll take this into account.' "
            "Do NOT tell them to update user context fields, re-enter descriptions, or go back "
            "to the main screen. Just point them to the button — everything else is automatic.\n\n"
            "Guidelines:\n"
            "- Answer questions about specific findings in the report\n"
            "- Explain what a trap means and why it was flagged\n"
            "- If the user provides context that changes the interpretation of a finding, "
            "acknowledge it and say: 'Click Re-run Analysis and I'll apply this new context.'\n"
            "- Be concise. One to three short paragraphs is usually enough.\n"
            "- Do not invent findings that are not in the report\n"
            "- Stay focused on the report and UI/UX topics"
        )

        messages = []
        for msg in request.conversation:
            role = msg.get("role", "")
            content = msg.get("content", "")
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": request.message})

        model = os.environ.get("CHAT_AI_MODEL", "claude-sonnet-5-5")
        response = client.messages.create(
            model=model,
            max_tokens=16000,
            system=system_prompt,
            messages=messages,
        )

        # Robust to a leading thinking block (a thinking-on model would put it at content[0]).
        _text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), "")
        _credit_fields = _charge_chat(_chat_user, _due, "/analyze/chat")
        return {"success": True, "response": _text, **_credit_fields}

    except Exception as e:
        logger.error(f"Report chat error: {e}")
        raise _friendly_api_error(e)


# --- Error Handlers ---

@app.exception_handler(HTTPException)
async def http_exception_handler(request, exc):
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "success": False,
            "error": exc.detail
        }
    )

# --- Run with Uvicorn ---

if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8000))

    print(f"Starting UITraps Unified Platform on port {port}")
    print(f"Allowed origins: {ALLOWED_ORIGINS}")
    print(f"Monthly limit: {MONTHLY_LIMIT} analyses per API key")
    print(f"Chat available: {get_chat_service() is not None}")

    if not VALID_API_KEYS:
        print("NOTE: VALID_API_KEYS is empty. Only WordPress login tokens are accepted"
              " (plus any key when DEV_MODE=true).")

    uvicorn.run(app, host="0.0.0.0", port=port)
