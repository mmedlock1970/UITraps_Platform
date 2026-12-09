"""
Database models and connection management for usage tracking.

Uses SQLModel (Pydantic + SQLAlchemy) for type-safe database operations.
"""

import os
import logging
from datetime import datetime, timezone
from typing import Optional
from pathlib import Path

from sqlmodel import Field, SQLModel, Session, create_engine
from sqlalchemy import UniqueConstraint, text, Column, DateTime

logger = logging.getLogger(__name__)


# --- Models ---

class APIKey(SQLModel, table=True):
    """API key with tier-based limits."""
    __tablename__ = "api_keys"

    id: Optional[int] = Field(default=None, primary_key=True)
    key: str = Field(unique=True, index=True)
    tier: str = Field(default="basic")
    monthly_limit: int = Field(default=20)
    is_active: bool = Field(default=True)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class UsageRecord(SQLModel, table=True):
    """Monthly usage count per API key."""
    __tablename__ = "usage_records"
    __table_args__ = (
        UniqueConstraint("api_key_id", "month", name="unique_key_month"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    api_key_id: int = Field(foreign_key="api_keys.id", index=True)
    month: str = Field(index=True)  # Format: YYYY-MM
    count: int = Field(default=0)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class AnalysisAudit(SQLModel, table=True):
    """Audit trail for all analysis requests."""
    __tablename__ = "analysis_audit"

    id: Optional[int] = Field(default=None, primary_key=True)
    api_key_id: int = Field(foreign_key="api_keys.id", index=True)
    endpoint: str
    analysis_type: Optional[str] = None
    credits_used: int = Field(default=1)
    status: str = Field(default="success")
    request_metadata: Optional[str] = None  # JSON string
    created_at: datetime = Field(default_factory=datetime.utcnow, index=True)


# --- Subscription & Token Models ---

class UserSubscription(SQLModel, table=True):
    """Per-user subscription status and token balance, keyed by WordPress user ID."""
    __tablename__ = "user_subscriptions"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: str = Field(unique=True, index=True)  # WordPress user ID (from JWT)
    subscription_status: str = Field(default="inactive")  # active | cancelled | expired | inactive
    monthly_limit: int = Field(default=0)
    monthly_used: int = Field(default=0)
    bonus_tokens: int = Field(default=0)
    subscription_start: Optional[datetime] = Field(default=None)
    subscription_end: Optional[datetime] = Field(default=None)
    next_renewal: Optional[datetime] = Field(default=None)
    # Timezone-aware (UTC): the user_subscriptions columns are timestamptz, so naive
    # datetime.utcnow() values are rejected ("Datetime values must have timezone information").
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    # Start of the current monthly allowance period (when monthly_used was last reset). Drives the
    # lazy monthly reset so the allowance resets monthly for ALL plans — including annual, whose
    # renewal webhook only fires yearly. Added after the table existed → see init_db migration.
    monthly_reset_at: Optional[datetime] = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


# --- Analysis Report Storage ---

class AnalysisReport(SQLModel, table=True):
    """Persisted analysis reports, keyed by WordPress user ID."""
    __tablename__ = "analysis_reports"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: str = Field(index=True)
    timestamp: datetime = Field(default_factory=datetime.utcnow, index=True)
    analysis_type: str = Field(default="single_image")
    design_name: Optional[str] = None
    file_name: Optional[str] = None
    html: str = Field(sa_column_kwargs={"nullable": False})
    markdown: Optional[str] = None
    statistics: Optional[str] = None  # JSON string


# --- Connector report hosting (MCP render_trap_report) ---

class ConnectorReport(SQLModel, table=True):
    """HTML reports produced by the MCP connector's render_trap_report tool. Served publicly
    at /r/{token} for 7 days — the unguessable token IS the credential (no auth on that route)."""
    __tablename__ = "connector_reports"

    id: Optional[int] = Field(default=None, primary_key=True)
    token: str = Field(unique=True, index=True)
    html: str = Field(sa_column_kwargs={"nullable": False})
    created_at: datetime = Field(default_factory=datetime.utcnow, index=True)


# --- MCP subscriber sign-in (OAuth) ---
# Subscribers connect the MCP connector from Claude, Figma, etc. with a standard OAuth sign-in:
# they enter their email, get a one-time code, and the server checks WordPress
# (aita/v1/mcp/subscription-check) to see if that email has an active subscription.
# Secrets (codes, tokens) are stored only as SHA-256 hashes.

class McpOAuthClient(SQLModel, table=True):
    """An MCP client app (Claude, Figma, Cursor...) registered via OAuth dynamic client registration."""
    __tablename__ = "mcp_oauth_clients"

    id: Optional[int] = Field(default=None, primary_key=True)
    client_id: str = Field(unique=True, index=True)
    client_info: str  # OAuthClientInformationFull as JSON
    created_at: datetime = Field(default_factory=datetime.utcnow)


class McpSignInRequest(SQLModel, table=True):
    """A pending sign-in: the client's /authorize parameters, plus the emailed code once sent."""
    __tablename__ = "mcp_signin_requests"

    id: Optional[int] = Field(default=None, primary_key=True)
    request_id: str = Field(unique=True, index=True)
    client_id: str
    params: str  # AuthorizationParams as JSON
    email: Optional[str] = Field(default=None, index=True)
    code_hash: Optional[str] = None
    code_sent_at: Optional[datetime] = None
    attempts: int = Field(default=0)
    completed: bool = Field(default=False)
    created_at: datetime = Field(default_factory=datetime.utcnow, index=True)
    expires_at: datetime


class McpOAuthGrant(SQLModel, table=True):
    """Issued authorization codes, access tokens and refresh tokens (hashed)."""
    __tablename__ = "mcp_oauth_grants"

    id: Optional[int] = Field(default=None, primary_key=True)
    token_hash: str = Field(unique=True, index=True)
    kind: str = Field(index=True)  # "code" | "access" | "refresh"
    client_id: str = Field(index=True)
    subject: str = Field(index=True)  # WordPress user ID
    scopes: str = Field(default="")
    resource: Optional[str] = None
    extra: Optional[str] = None  # JSON (auth code: code_challenge, redirect_uri, ...)
    expires_at: datetime = Field(index=True)
    revoked: bool = Field(default=False)
    created_at: datetime = Field(default_factory=datetime.utcnow)


class McpSubscriber(SQLModel, table=True):
    """Last known subscription state for an MCP subscriber, from the WordPress check."""
    __tablename__ = "mcp_subscribers"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: str = Field(unique=True, index=True)  # WordPress user ID
    email: str = Field(index=True)
    active: bool = Field(default=False)
    subscription_status: Optional[str] = None
    monthly_limit: int = Field(default=0)
    subscription_end: Optional[str] = None
    last_checked_at: datetime = Field(default_factory=datetime.utcnow)
    created_at: datetime = Field(default_factory=datetime.utcnow)


# --- Chat Models (for unified platform) ---

class ConversationSession(SQLModel, table=True):
    """Track conversation sessions for follow-up context."""
    __tablename__ = "conversation_sessions"

    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(unique=True, index=True)
    user_id: int = Field(index=True)  # From JWT payload
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    last_analysis_summary: Optional[str] = None  # JSON string of last analysis


class ChatMessageRecord(SQLModel, table=True):
    """Individual messages within a conversation."""
    __tablename__ = "chat_messages"

    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(index=True)
    role: str  # "user" | "assistant"
    content: str
    mode: Optional[str] = None  # "analysis" | "chat" | "hybrid"
    sources: Optional[str] = None  # JSON array of source URLs
    created_at: datetime = Field(default_factory=datetime.utcnow)


# --- Saved chats (See past chats) ---

class SavedChat(SQLModel, table=True):
    """A saved 'Ask a question' conversation, per signed-in user, for the See-past-chats list.
    The whole message list is stored as a JSON blob; one row per (user_id, session_id)."""
    __tablename__ = "saved_chats"
    __table_args__ = (
        UniqueConstraint("user_id", "session_id", name="unique_user_session"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: str = Field(index=True)
    session_id: str = Field(index=True)
    title: str = Field(default="")
    messages: str = Field(default="[]")  # JSON array of chat messages
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow, index=True)


# --- Database Connection ---

# Whether DATABASE_URL was explicitly provided. When it wasn't, we fall back to a
# local SQLite file — fine for local dev, but on a deployed host that file is
# throwaway and it silently masks a missing DATABASE_URL (see check at startup).
DATABASE_URL_FROM_ENV = "DATABASE_URL" in os.environ

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    f"sqlite:///{Path(__file__).parent.parent / 'usage.db'}"
)

# Railway provides postgres:// but SQLAlchemy requires postgresql://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# SQLite needs check_same_thread=False; PostgreSQL does not accept that arg
_is_sqlite = DATABASE_URL.startswith("sqlite")
engine = create_engine(
    DATABASE_URL,
    echo=os.environ.get("DEBUG_SQL", "").lower() == "true",
    **( {"connect_args": {"check_same_thread": False}} if _is_sqlite else {} )
)


def is_using_fallback_sqlite() -> bool:
    """True when we fell back to the local SQLite file because DATABASE_URL was unset."""
    return _is_sqlite and not DATABASE_URL_FROM_ENV


def check_db_connection() -> tuple[bool, Optional[str]]:
    """Confirm the database is actually reachable with a trivial query.

    Returns (ok, error_message); error_message is None when ok is True.
    Use this instead of assuming the engine is usable — creating the engine
    never opens a connection, so a bad DATABASE_URL looks fine until first use.
    """
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True, None
    except Exception as e:
        return False, str(e)


def _add_column_if_missing(table: str, column: str, sql_type: str) -> None:
    """Add a column to an existing table if it isn't there yet (create_all does not ALTER).
    Idempotent on both SQLite (local) and Postgres (Railway)."""
    try:
        with engine.begin() as conn:
            if _is_sqlite:
                existing = [row[1] for row in conn.exec_driver_sql(
                    f"PRAGMA table_info({table})").fetchall()]
                if column not in existing:
                    conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
            else:
                conn.exec_driver_sql(
                    f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {sql_type}")
    except Exception as e:
        logger.warning("init_db: could not add %s.%s (%s)", table, column, e)


def init_db():
    """Create all tables, then apply idempotent column additions (create_all does not ALTER
    existing tables). Safe to call multiple times."""
    SQLModel.metadata.create_all(engine)
    _add_column_if_missing(
        "user_subscriptions", "monthly_reset_at",
        "TIMESTAMP" if _is_sqlite else "TIMESTAMPTZ",
    )


def get_session():
    """Get a database session. Use as dependency or context manager."""
    with Session(engine) as session:
        yield session
