"""
UITraps MCP Server

Exposes the UITraps analysis engine as MCP tools for use with Claude Desktop,
Claude Code, Cursor, and any other MCP-compatible AI client.

Authentication: Authorization: Bearer <credential> header, validated by the middleware in
  app.py before any tool is called. Accepted: a subscriber's sign-in token (email + code, see
  mcp_oauth.py), a subscriber's WordPress login token (JWT), or a key in VALID_API_KEYS.
  Fails closed: nothing else is accepted in production.

Billing: subscribers draw from the SAME balance as the website analyzer (monthly allowance,
  then purchased extras). One credit = an analysis of up to 10 screenshots, or of one Figma
  frame or PDF showing up to 10 screens (screens found, see src/screen_groups.py); or 10 questions.
  Bigger uploads are allowed and cost more credits. Charged only after the analysis
  succeeds; every result reports screens_found, credits_used and credits_remaining. See src/billing.py.
  Plain API keys keep their per-key pool (1 per image/frame/page) in usage_service.py.

Knowledge-base protection: the connector exposes NO tool that returns knowledge-base text.
  Do not add one. Results are only reports for the user's own design, and ask_about_traps
  returns only the assistant's answer to one question (no-reproduce rule, daily cap).

Copyright © 2009-present UI Traps LLC. All Rights Reserved.
"""

import os
import re
import base64
import tempfile
import time
import logging
from pathlib import Path

from fastmcp import FastMCP

from .mcp_context import mcp_api_key

logger = logging.getLogger(__name__)

# ── Sync checklist ────────────────────────────────────────────────────────────
# Each MCP tool maps to one analysis endpoint in app.py.
# When app.py gets a new /analyze-* endpoint, add a tool here to match.
#
#   MCP tool               →  app.py endpoint
#   analyze_screenshots    →  /analyze-multi
#   analyze_figma          →  /analyze-figma
#   analyze_pdf            →  /analyze-pdf
#   analyze_video          →  /analyze-video
#   analyze_website        →  /analyze-url (one public page by default; src/url_safety.py check)
#   get_upload_link /
#   analyze_uploaded       →  /upload/<id> page in app.py + src/upload_links.py (pasted screenshots)
#   ask_about_traps        →  /api/chat (same assistant; answers only, billed like chat: 1 credit per 10 a month)
#   (Removed: get_trap_detection_rules, render_trap_report, run_trap_analysis.)
#
# What stays in sync automatically (no action needed):
#   - Bug fixes and prompt changes in the analyzer service classes
#   - Report format changes in report_generator.py
#   - Quota and usage logic in billing.py / usage_service.py
# ─────────────────────────────────────────────────────────────────────────────

mcp = FastMCP(
    "UITraps Analyzer",
    instructions=(
        "Analyze UI designs for usability issues using the proprietary UI Tenets & Traps "
        "framework. Always provide 'users' (who uses the interface) and 'tasks' (what "
        "they are trying to accomplish) for the most accurate analysis. All analysis "
        "runs on UITraps servers — no design files are stored. One credit from your UI Traps "
        "balance = an analysis of up to 10 screenshots, or of one Figma frame or PDF showing up "
        "to 10 screens; bigger analyses cost more credits. Charged only when it succeeds. "
        "Use ask_about_traps for questions about the framework: 1 credit per 10 questions. "
        "A screenshot pasted into the chat can't be passed to a tool: call get_upload_link and "
        "have the user upload it, then analyze_uploaded. For a live web page, use analyze_website. "
        "Before calling analyze_figma, ask the user whether they want the findings on the Figma "
        "canvas (as annotations), in the chat, or both, unless they've already said. When the result "
        "arrives (directly or from get_analysis_result), show the findings the way they chose: for "
        "the canvas, follow its figma_display_instructions. If they didn't answer, use both. "
        "Every analysis result has a completion_note (how long it took, credits used and left): "
        "end your reply to the user with it, word for word. "
        "A thorough analysis takes time: before calling an analyze tool, tell the user it usually "
        "takes 1–2 minutes (longer for big frames or many screens), so they know to wait. "
        "An analysis that takes a while answers {status: running, job_id}: call get_analysis_result "
        "with that job_id (repeat while it says running) to get the report. "
        "Only label findings with UI Traps trap names, Tenets and severities when they come from a "
        "UI Traps tool result. If a run fails or times out, say so and offer to retry; don't "
        "substitute your own trap analysis."
    ),
)


# ── No-key mode: removed ──────────────────────────────────────────────────────
# There used to be an MCP_AUTH_DISABLED=true "public quick-look" mode that served /mcp with no API
# key. It is gone: the connector always requires a valid key or WordPress login token. The name is
# kept (always False) because app.py imports it; setting the env var now only logs a warning.
MCP_AUTH_DISABLED = False
if os.environ.get("MCP_AUTH_DISABLED", "").strip():
    logger.warning("MCP_AUTH_DISABLED is set but no longer has any effect — /mcp always requires auth.")


def _keyed_tool(fn):
    """Register an analysis tool (kept as a single place to gate tool registration).
    analyze_* tools can take minutes, longer than some clients wait (Figma's agent timed out,
    2026-12-22): they answer within ~25 s either way — the result, or a job_id to collect it
    with get_analysis_result (see _ticketed)."""
    if fn.__name__.startswith("analyze_"):
        fn = _ticketed(fn)
    return mcp.tool()(fn)


# ── Long analyses: answer in time, finish in the background ───────────────────
# A tool call that outlives the client's patience is dropped, and the user sees nothing (and may
# still be charged). So an analysis runs on a worker; if it isn't done within INLINE_WAIT seconds
# the tool returns {"status": "running", "job_id": ...} and the client calls get_analysis_result.
# Jobs live in memory (one server process) for JOB_TTL seconds, visible only to whoever started them.

import concurrent.futures as _cf
import contextvars as _cv
import functools as _ft
import secrets as _secrets
import threading as _th
import time as _time

INLINE_WAIT = float(os.environ.get("MCP_INLINE_WAIT", "25"))
JOB_TTL = 3600
_job_pool = _cf.ThreadPoolExecutor(max_workers=int(os.environ.get("MCP_JOB_WORKERS", "6")),
                                   thread_name_prefix="mcp-job")
_jobs: dict = {}
_jobs_lock = _th.Lock()


def _job_owner() -> str:
    return mcp_api_key.get() or ""


def _still_running(job_id: str) -> dict:
    return {
        "status": "running",
        "job_id": job_id,
        "message": ("The analysis is still running (they take 1–3 minutes). Let the user know it's "
                    "still working, then call "
                    "get_analysis_result with this job_id to get the report; each call waits up to "
                    f"{int(INLINE_WAIT)} seconds. Don't present findings until it returns the report."),
    }


# Clients read a tool result from the top and may cut a long one short (Figma's agent stopped
# before the findings, 2026-12-22). report_html embeds every image and runs to hundreds of KB,
# so it always goes LAST; the compact parts (call-outs, summary, markdown) come first.
_FIRST = ("error", "status", "completion_note", "figma_display_instructions", "figma_callouts", "site_summary",
          "statistics", "report_markdown")


def _compact_first(result):
    if not isinstance(result, dict):
        return result
    out = {k: result[k] for k in _FIRST if k in result}
    out.update({k: v for k, v in result.items() if k not in out and k != "report_html"})
    if "report_html" in result:
        out["report_html"] = result["report_html"]
    return out


def _duration(seconds: float) -> str:
    s = max(1, int(round(seconds)))
    return f"{s // 60} min {s % 60} s" if s >= 60 else f"{s} s"


def _with_completion_note(result, seconds: float):
    """Steve (2026-12-22): every analysis ends by telling the user how long it took and the credits
    it used. Added only to a successful, charged result."""
    if not isinstance(result, dict) or result.get("error") or "credits_used" not in result:
        return result
    screens = result.get("screens_found")
    what = f" ({screens} screen{'s' if screens != 1 else ''})" if isinstance(screens, int) else ""
    note = f"Analysis time: {_duration(seconds)}{what}. Credits used: {result['credits_used']}"
    if result.get("credits_remaining") is not None:
        note += f" · Credits remaining: {result['credits_remaining']}"
    return {**result, "completion_note": note + "."}


def _ticketed(fn):
    @_ft.wraps(fn)
    def run(*args, **kwargs):
        ctx = _cv.copy_context()          # carries the caller's key, so billing works on the worker
        started = _time.time()
        future = _job_pool.submit(ctx.run, lambda: _compact_first(_with_completion_note(
            fn(*args, **kwargs), _time.time() - started)))
        try:
            return future.result(timeout=INLINE_WAIT)
        except _cf.TimeoutError:
            if future.done():   # the tool itself raised TimeoutError (same class on Python 3.11+)
                raise
            job_id = _secrets.token_urlsafe(16)
            now = _time.time()
            with _jobs_lock:
                for k in [k for k, j in _jobs.items() if now - j["created"] > JOB_TTL]:
                    _jobs.pop(k, None)
                _jobs[job_id] = {"owner": _job_owner(), "future": future, "created": now,
                                 "tool": fn.__name__}
            return _still_running(job_id)
    return run


# ── Lazy service factories ────────────────────────────────────────────────────

def _get_multi_analyzer():
    from .analyzer import UITrapsAnalyzer
    from .multi_analyzer import MultiAnalyzer
    return MultiAnalyzer(UITrapsAnalyzer())


# ── Quota helpers ─────────────────────────────────────────────────────────────

def _subscriber_id() -> "str | None":
    """WordPress user ID when the caller is a signed-in subscriber sharing the website's balance."""
    from . import mcp_oauth, billing
    api_key = mcp_api_key.get()
    if not api_key or not mcp_oauth.SHARED_ALLOWANCE:
        return None
    return billing.subscriber_for_credit_key(api_key)


def _precheck(credits: int, screens: "int | None" = None, due: "int | None" = None) -> tuple[bool, str]:
    """
    Before running: can the caller afford this analysis? Consumes nothing — we charge only
    after the analysis succeeds (_commit). Returns (ok, error_message).

    Subscribers (signed in by email, or using their website login token) share the website's
    balance and pay by the rule of 10: credits = screens / 10, rounded up (src/credits.py).
    Plain API keys use their per-key pool (`credits` units).
    """
    from sqlmodel import Session
    from .database import engine
    from .usage_service import get_usage, get_monthly_limit

    api_key = mcp_api_key.get()
    if not api_key:
        return False, "No authenticated API key in context."

    user_id = _subscriber_id()
    if user_id is not None:
        from . import billing
        from .credits import credits_for_screens
        with Session(engine) as session:
            ok, _remaining, reason = billing.precheck(
                session, user_id, due if due is not None else credits_for_screens(screens if screens is not None else credits))
        return (True, "") if ok else (False, reason)

    monthly_limit = int(os.environ.get("MONTHLY_LIMIT", "20"))
    with Session(engine) as session:
        limit = get_monthly_limit(session, api_key, monthly_limit)
        current = get_usage(session, api_key)
    if current + credits > limit:
        return False, (
            f"Monthly quota exceeded. You have {limit - current} credit(s) remaining "
            f"but this analysis requires {credits}. Upgrade your plan or wait until "
            "next month."
        )
    return True, ""


def _commit(credits: int, screens: "int | None" = None, due: "int | None" = None) -> dict:
    """
    After a successful analysis: charge it. Returns the fields every result reports:
    credits_used and credits_remaining.
    """
    from sqlmodel import Session
    from .database import engine
    from .usage_service import get_usage, get_monthly_limit, increment_usage, log_analysis

    api_key = mcp_api_key.get()
    user_id = _subscriber_id()
    if user_id is not None:
        from . import billing
        from .credits import credits_for_screens
        with Session(engine) as session:
            charged, remaining = billing.charge(
                session, user_id, due if due is not None else credits_for_screens(screens if screens is not None else credits))
            log_analysis(session, api_key, "/mcp", "mcp_tool", charged, "success")
        return {"credits_used": charged, "credits_remaining": remaining}

    monthly_limit = int(os.environ.get("MONTHLY_LIMIT", "20"))
    with Session(engine) as session:
        limit = get_monthly_limit(session, api_key, monthly_limit)
        used = increment_usage(session, api_key, credits, limit)
        log_analysis(session, api_key, "/mcp", "mcp_tool", credits, "success")
    return {"credits_used": credits, "credits_remaining": max(0, limit - used)}


def _screens_found(result: dict, fallback: int) -> int:
    """Screens the analysis actually analyzed (screens found in an image, else one per image/page/
    frame) — what subscribers are billed for. Falls back to the size-based count."""
    try:
        n = int(((result or {}).get("metadata") or {}).get("screens_found") or 0)
    except (TypeError, ValueError, AttributeError):
        n = 0
    return n if n > 0 else fallback


# ── Base64 / temp-file helpers ────────────────────────────────────────────────

def _b64_to_temp(b64: str, suffix: str) -> str:
    """Decode base64 string (with or without data-URI prefix) to a temp file."""
    if "," in b64 and b64.startswith("data:"):
        b64 = b64.split(",", 1)[1]
    data = base64.b64decode(b64)
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as f:
        f.write(data)
        return f.name


def _image_suffix(b64: str) -> tuple[str, str]:
    """Return (cleaned_b64, file_suffix) for an image base64 string."""
    if b64.startswith("data:image/png"):
        return b64.split(",", 1)[1], ".png"
    if b64.startswith("data:image/jpeg") or b64.startswith("data:image/jpg"):
        return b64.split(",", 1)[1], ".jpg"
    return b64, ".png"


def _as_png_or_jpeg(path: str) -> str:
    """Make sure a saved screenshot really is PNG or JPEG with the matching name: WebP, GIF and
    other formats (or a JPEG sent without a data-URI prefix) are rewritten, so the analyzer never
    sends an image under the wrong media type. Unreadable files are left for the analyzer to report."""
    try:
        from PIL import Image
        with Image.open(path) as img:
            fmt = (img.format or "").upper()
            if fmt == "PNG" and path.lower().endswith(".png"):
                return path
            if fmt == "JPEG" and path.lower().endswith((".jpg", ".jpeg")):
                return path
            new_path = os.path.splitext(path)[0] + "_conv.png"
            img.convert("RGBA" if img.mode in ("RGBA", "LA", "P") else "RGB").save(new_path, format="PNG")
        try:
            os.unlink(path)
        except OSError:
            pass
        return new_path
    except Exception:
        return path


# ── Tools ─────────────────────────────────────────────────────────────────────

@mcp.tool()
def get_analysis_result(job_id: str) -> dict:
    """
    Collect the result of an analysis that answered {"status": "running", "job_id": ...}.

    Waits up to ~25 seconds. Returns the analysis result (the same fields the analyze tool would
    have returned), or {"status": "running", ...} again — then call this again with the same
    job_id. For an analyze_figma result, show the findings where the user chose (canvas: follow
    figma_display_instructions; no choice = canvas and chat). End your reply with completion_note.
    Results are kept for an hour. Free: the analysis was charged once, when it succeeded.
    """
    with _jobs_lock:
        job = _jobs.get((job_id or "").strip())
    if not job or job["owner"] != _job_owner():
        return {"error": "No analysis with that job_id (it may have expired, or the server restarted). "
                         "Run the analysis again."}
    try:
        return job["future"].result(timeout=INLINE_WAIT)
    except Exception as e:
        if isinstance(e, _cf.TimeoutError) and not job["future"].done():
            return _still_running(job_id)
        logger.error("analysis job %s failed: %s", job["tool"], e)
        return {"error": f"The analysis failed: {e}"}


@_keyed_tool
def analyze_screenshots(
    images_base64: list[str],
    users: str,
    tasks: str,
    format: str = "UI screenshot",
    content_type: str = "website",
) -> dict:
    """
    Analyze up to 20 screenshots (e.g. the screens of a flow, in order) for usability traps.

    Costs 1 credit per 1–10 screenshots (11–20 = 2 credits), however many screens they show, from a subscriber's balance (API keys: 1 credit per image). An image that shows several screens (a flow diagram, a board of mockups) has every screen analyzed. Provide base64-encoded PNG or JPEG screenshots.
    Data-URI format ("data:image/png;base64,...") is also accepted.
    Only for image files you can actually read as bytes (e.g. from disk). For a screenshot the user
    pasted or attached in the chat, use get_upload_link instead; for a live web page, analyze_website.

    Args:
        images_base64: List of base64-encoded images, 1–20. Each may show one screen or several
                       (a flow diagram, a board of mockups); every screen found is analyzed.
        users: Who uses this interface — be specific.
               Example: "elderly patients reviewing lab results for the first time"
        tasks: What they are trying to accomplish.
               Example: "find their most recent blood-panel results and book a follow-up"
        format: What kind of UI this is.
               Example: "Mobile iOS checkout flow", "Admin dashboard", "Onboarding wizard"
        content_type: One of: website | mobile_app | desktop_app | game | other

    Returns:
        report_markdown, report_html, statistics, frame_count, screens_found, credits_used, credits_remaining
    """
    count = len(images_base64)
    from .analyzer import MAX_FLOW_SCREENS
    if not 1 <= count <= MAX_FLOW_SCREENS:
        return {"error": f"Provide 1 to {MAX_FLOW_SCREENS} screenshots."}

    tmp_paths = []
    try:
        for b64 in images_base64:
            cleaned, suffix = _image_suffix(b64)
            tmp_paths.append(_as_png_or_jpeg(_b64_to_temp(cleaned, suffix)))
        user_context = {"users": users, "tasks": tasks, "format": format, "content_type": content_type}
        return _screenshots_report(tmp_paths, user_context)

    except Exception as e:
        logger.error("analyze_screenshots error: %s", e)
        return {"error": f"Analysis failed: {e}"}

    finally:
        for p in tmp_paths:
            try:
                os.unlink(p)
            except Exception:
                pass


def _screenshots_report(tmp_paths: list, user_context: dict, bill_as: "int | None" = None) -> dict:
    """Analyze screenshot files already on disk (PNG/JPEG); bill 1 credit per 1-10 files.
    bill_as: bill as this many files instead (a long web page cut into sections is one page)."""
    count = bill_as if bill_as else len(tmp_paths)
    from .credits import screens_for_image_path, credits_for_image_files
    screens = sum(screens_for_image_path(p) for p in tmp_paths)
    ok, err = _precheck(count, screens, due=credits_for_image_files(count))
    if not ok:
        return {"error": err}

    result = _get_multi_analyzer().analyze_images(tmp_paths, user_context)
    return {
        "report_markdown": result.get("markdown", ""),
        "report_html": result.get("html", ""),
        "statistics": result.get("statistics", {}),
        "frame_count": result.get("frame_count", count),
        "screens_found": _screens_found(result, screens),
        **_commit(count, due=credits_for_image_files(count)),   # 1 credit per 1-10 screenshots
    }


@_keyed_tool
def analyze_figma(
    figma_url: str,
    users: str,
    tasks: str,
    format: str = "Figma design",
    content_type: str = "website",
    max_frames: int = 10,
    include_full_report: bool = False,
) -> dict:
    """
    Analyze one Figma frame for UI usability traps.

    A thorough review: it usually takes 1–2 minutes (longer for frames with many screens).
    Tell the user that before calling it, and ask whether they want the findings on the canvas (as
    annotations), in the chat, or both (unless they've already said; no answer = both). For the
    canvas, follow figma_display_instructions. End your reply with completion_note.

    The link must point to a single frame (in Figma: right-click the frame → Copy/Paste as →
    Copy link to selection). The frame may show one screen or several (a flow, a board of
    mockups); every screen in it is analyzed. Costs 1 credit per 1–10 screens found, from a
    subscriber's balance (API keys: 1 credit). Requires FIGMA_TOKEN on the UITraps server.

    Args:
        figma_url: Link to a single Figma frame (it includes node-id=...).
        users: Who uses this interface (e.g. "mobile-first shoppers aged 18–35").
        tasks: What they are trying to accomplish.
        format: Format description (default "Figma design").
        content_type: website | mobile_app | desktop_app | game | other
        max_frames: No longer used (one frame is analyzed); accepted for older clients.
        include_full_report: Also return the full report (report_html with images, and
            report_markdown). Off by default: the call-outs carry every finding, compactly.

    Returns:
        statistics, site_summary, pages_analyzed, screens_found, file_name, credits_used, credits_remaining,
        report_html and report_markdown (only with include_full_report=true),
        figma_callouts (each finding with its trap, Tenet colour, severity and where it is on the frame) and
        figma_display_instructions (how to show the findings on the Figma canvas). When you place the findings
        in the Figma file, follow figma_display_instructions.
    """
    if not os.environ.get("FIGMA_TOKEN"):
        return {"error": "Figma analysis unavailable — FIGMA_TOKEN not configured on server."}

    try:
        from .figma_analyzer import FigmaAnalyzer, FrameLinkRequired
        from .analyzer import UITrapsAnalyzer
        from .credits import screens_for_figma_frames

        with tempfile.TemporaryDirectory() as tmp_dir:
            _t0 = time.time()
            try:
                figma_result = FigmaAnalyzer().analyze_figma_file(figma_url, tmp_dir)
            except FrameLinkRequired as e:
                return {"error": str(e)}
            frames = [f for f in figma_result["frames"] if f.get("image_path")]
            file_name = figma_result["file_info"]["name"]
            if not frames:
                return {"error": "The Figma frame could not be exported."}

            screens = screens_for_figma_frames(frames)
            ok, err = _precheck(1, screens)
            if not ok:
                return {"error": err}

            user_context = {"users": users, "tasks": tasks, "format": format, "content_type": content_type}
            _t1 = time.time()
            # Figma shows one-line findings, so the passes write brief ones: much less to generate,
            # same trap rules (Steve, 2026-12-22). The full report keeps the standard write-up.
            result = UITrapsAnalyzer().analyze_flow_diagram(
                frames=frames, user_context=user_context,
                verbosity="standard" if include_full_report else "brief")
            _t2 = time.time()
            report = result.get("report") or {}
            found = _screens_found(result, screens)
            # Where the time went (Steve: make it faster, 2026-12-22).
            _meta = result.get("metadata") or {}
            timing = {"figma_export_seconds": round(_t1 - _t0, 1),
                      "analysis_seconds": round(_t2 - _t1, 1),
                      "screens_analyzed": found,
                      "close_look_passes": int((_meta.get("screen_passes") or {}).get("groups") or 0)
                      if isinstance(_meta.get("screen_passes"), dict) else 0,
                      "write_up": "standard" if include_full_report else "brief"}
            # Model and per-step times are internal: server log only (connector lockdown).
            logger.info("analyze_figma timing: %s model=%s steps=%s", timing, _meta.get("model"),
                        (_meta.get("screen_passes") or {}).get("step_seconds")
                        if isinstance(_meta.get("screen_passes"), dict) else None)
            # Call-outs for the Figma canvas (src/figma_callouts.py). Never blocks the report.
            try:
                from .figma_callouts import build_callouts, DISPLAY_INSTRUCTIONS
                callouts = build_callouts(report, frames[0], result.get("metadata"), user_context)
                display = DISPLAY_INSTRUCTIONS
                if not include_full_report:
                    # Less for Figma's AI to read: the annotation text already carries what's shown.
                    # Tenet and trap number aren't shown (Steve, 2026-12-22), so they aren't sent.
                    # description/recommendation stay (brief, 1-2 sentences): users who choose the
                    # chat need more than the one-line annotation.
                    for _f in callouts.get("findings") or []:
                        for _k in ("tenet", "tenet_color", "trap_number"):
                            _f.pop(_k, None)
            except Exception as e:
                logger.warning("figma call-outs skipped: %s", e)
                callouts, display = None, ""
            # Compact by default (Steve, 2026-12-22): in Figma only the call-outs are needed, and the
            # full report (images inside, 100s of KB) overflowed what Figma's agent reads.
            full = {"report_html": result.get("html", ""),
                    "report_markdown": result.get("markdown", "")} if include_full_report or not callouts else {}
            return {
                **full,
                "statistics": result.get("statistics", {}),
                "site_summary": {"summary_headline": report.get("summary_headline", ""),
                                 "summary_narrative": report.get("summary_narrative", "")},
                "pages_analyzed": 1,
                "screens_found": found,
                "file_name": file_name,
                "figma_callouts": callouts,
                "figma_display_instructions": display,
                "timing": timing,
                **_commit(1, found),
            }

    except Exception as e:
        logger.error("analyze_figma error: %s", e)
        return {"error": f"Figma analysis failed: {e}"}


@_keyed_tool
def analyze_pdf(
    pdf_base64: str,
    users: str,
    tasks: str,
    file_name: str = "document.pdf",
    content_type: str = "pdf_document",
    max_pages: int = 20,
) -> dict:
    """
    Analyze a PDF document for usability traps.

    Converts each PDF page to an image and analyzes the pages together. Costs 1 credit per 1–10 screens found, from a subscriber's balance (API keys: 1 credit per page).
    Works well for forms, reports, presentations, and document-based interfaces.

    Args:
        pdf_base64: Base64-encoded PDF file content.
                    Data-URI format ("data:application/pdf;base64,...") also accepted.
        users: Who reads or fills out this document (e.g. "job applicants").
        tasks: What they are trying to accomplish (e.g. "complete and submit the form").
        file_name: Original filename for report context (e.g. "intake-form-v3.pdf").
        content_type: Content type (default "pdf_document").
        max_pages: Maximum pages to analyze (1–20, default 20). If the PDF has more, the report
                   says how many were not analyzed.

    Returns:
        report_html, report_markdown, statistics, pages_analyzed, screens_found, credits_used, credits_remaining
    """
    from .pdf_analyzer import is_pymupdf_available

    if not is_pymupdf_available():
        return {"error": "PDF analysis unavailable — PyMuPDF not installed on server."}

    max_pages = max(1, min(20, max_pages))
    tmp_path = None
    try:
        tmp_path = _b64_to_temp(pdf_base64, ".pdf")
        return _pdf_report(tmp_path, users, tasks, file_name, content_type, max_pages)

    except Exception as e:
        logger.error("analyze_pdf error: %s", e)
        return {"error": f"PDF analysis failed: {e}"}

    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


def _pdf_report(tmp_path: str, users: str, tasks: str, file_name: str, content_type: str,
                max_pages: int = 20) -> dict:
    """Analyze a PDF already on disk; bill 1 credit per 1-10 screens found."""
    from .pdf_analyzer import PdfAnalyzer
    from .report_generator import generate_site_report
    from .credits import screens_for_pdf_path

    pdf_analyzer = PdfAnalyzer()
    pdf_info = pdf_analyzer.get_pdf_info(tmp_path)
    pages_to_analyze = min(pdf_info["page_count"], max_pages)

    ok, err = _precheck(pages_to_analyze, screens_for_pdf_path(tmp_path, pages_to_analyze))
    if not ok:
        return {"error": err}

    user_context = {
        "users": users,
        "tasks": tasks,
        "format": f"PDF document: {file_name}",
        "content_type": content_type,
    }
    result = pdf_analyzer.analyze(tmp_path, user_context, max_pages=max_pages)
    # Pages are analyzed together (one report with its own HTML); the page-by-page site report
    # remains only as a fallback for results without a combined report.
    html = result.get("html") if result.get("report") is not None else generate_site_report(result, file_name)
    actual_pages = result.get("pages_analyzed", pages_to_analyze)
    found = _screens_found(result, screens_for_pdf_path(tmp_path, actual_pages))

    return {
        "report_html": html,
        "report_markdown": result.get("markdown", ""),
        "statistics": result.get("statistics", {}),
        "pages_analyzed": actual_pages,
        "screens_found": found,
        **_commit(actual_pages, found),
    }


@_keyed_tool
def analyze_video(
    video_base64: str,
    users: str,
    tasks: str,
    format: str = "Screen recording",
    content_type: str = "website",
    file_extension: str = ".mp4",
    max_frames: int = 15,
) -> dict:
    """
    Analyze a screen recording for UI usability traps.

    Extracts key frames from the video where the UI changes and analyzes each.
    Costs 1 credit per 1–10 frames from a subscriber's balance (API keys: 1 credit per extracted frame). Requires FFmpeg on the server.

    Args:
        video_base64: Base64-encoded video file (MP4, MOV, or WebM).
                      Data-URI format also accepted.
        users: Who uses this interface.
        tasks: What they are trying to accomplish.
        format: Format description (default "Screen recording").
        content_type: website | mobile_app | desktop_app | game | other
        file_extension: Video format — .mp4, .mov, or .webm (include the dot).
        max_frames: Maximum frames to extract and analyze. Range 5–20 (default 15).

    Returns:
        report_markdown, report_html, statistics, frame_count, screens_found, credits_used, credits_remaining
    """
    from .video_processor import is_ffmpeg_available, VideoProcessor

    if not is_ffmpeg_available():
        return {"error": "Video analysis unavailable — FFmpeg not installed on server."}

    max_frames = max(5, min(20, max_frames))
    suffix = file_extension if file_extension.startswith(".") else f".{file_extension}"
    tmp_path = None
    try:
        tmp_path = _b64_to_temp(video_base64, suffix)

        # Estimate frames for quota check before running the full analysis
        estimated = VideoProcessor().estimate_frames(tmp_path)
        frames_to_use = min(estimated, max_frames)

        ok, err = _precheck(frames_to_use)
        if not ok:
            return {"error": err}

        user_context = {
            "users": users,
            "tasks": tasks,
            "format": format,
            "content_type": content_type,
        }
        result = _get_multi_analyzer().analyze_video(tmp_path, user_context, max_frames=max_frames)
        actual_frames = result.get("frame_count", frames_to_use)

        return {
            "report_markdown": result.get("markdown", ""),
            "report_html": result.get("html", ""),
            "statistics": result.get("statistics", {}),
            "frame_count": actual_frames,
            **_commit(actual_frames),
        }

    except Exception as e:
        logger.error("analyze_video error: %s", e)
        return {"error": f"Video analysis failed: {e}"}

    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


# ── Screenshots pasted into a chat: upload links ──────────────────────────────
# A Claude chat can show Claude a pasted image but cannot pass it to a tool, and typing an image
# out as base64 isn't workable. So: get_upload_link gives the user a private page to drop the files
# on; analyze_uploaded analyzes them (src/upload_links.py; the page is served by app.py).

def _upload_owner() -> "str | None":
    """Who may use an upload link: the subscriber (stable across sign-ins), else the credential."""
    return _subscriber_id() or mcp_api_key.get() or None


@_keyed_tool
def get_upload_link() -> dict:
    """
    Get a private link where the user can upload screenshots (or one PDF) for a Trap analysis.

    Use this whenever the user wants a screenshot or image analyzed that they pasted or attached
    in this chat: you can see such images, but you cannot send them to analyze_screenshots
    (never try to type an image out as base64). Give the user the link and ask them to drop
    their screenshots there (up to 20, or one PDF), then come back and say when they're done.
    Then call analyze_uploaded with the upload_id. The link works for 30 minutes. Free: only the
    analysis is charged.

    Returns:
        upload_url (give this to the user), upload_id (pass to analyze_uploaded), expires_in_minutes
    """
    from . import upload_links, mcp_oauth
    owner = _upload_owner()
    if not owner:
        return {"error": "No authenticated user in context."}
    link_id = upload_links.create(owner)
    return {
        "upload_url": f"{mcp_oauth.PUBLIC_BASE_URL}/upload/{link_id}",
        "upload_id": link_id,
        "expires_in_minutes": upload_links.UPLOAD_LINK_MINUTES,
        "next_step": ("Give the user upload_url. When they say they've uploaded, call "
                      "analyze_uploaded with this upload_id."),
    }


@_keyed_tool
def analyze_uploaded(
    upload_id: str,
    users: str,
    tasks: str,
    format: str = "UI screenshot",
    content_type: str = "website",
) -> dict:
    """
    Analyze the screenshots (or PDF) the user uploaded with a link from get_upload_link.

    Billed like analyze_screenshots (1 credit per 1–10 screenshots) or analyze_pdf (1 credit per
    1–10 screens found). The uploaded files are deleted once read.

    Args:
        upload_id: The upload_id that get_upload_link returned.
        users: Who uses this interface — be specific.
        tasks: What they are trying to accomplish.
        format: What kind of UI this is (e.g. "Website page", "Mobile checkout flow").
        content_type: website | mobile_app | desktop_app | game | other

    Returns:
        report_markdown, report_html, statistics, screens_found, credits_used, credits_remaining
    """
    from . import upload_links
    owner = _upload_owner()
    if not owner:
        return {"error": "No authenticated user in context."}
    files, reason = upload_links.take((upload_id or "").strip(), owner)
    if files is None:
        return {"error": reason}

    tmp_paths = []
    try:
        if files[0][1] == "pdf":
            from .pdf_analyzer import is_pymupdf_available
            if not is_pymupdf_available():
                return {"error": "PDF analysis unavailable on this server."}
            name, _kind, data = files[0]
            with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as f:
                f.write(data)
                tmp_paths.append(f.name)
            return _pdf_report(tmp_paths[0], users, tasks, name or "document.pdf",
                               "pdf_document" if content_type == "website" else content_type)
        for name, _kind, data in files:
            suffix = os.path.splitext(name or "")[1].lower() or ".png"
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as f:
                f.write(data)
                tmp_paths.append(_as_png_or_jpeg(f.name))
        user_context = {"users": users, "tasks": tasks, "format": format, "content_type": content_type}
        return _screenshots_report(tmp_paths, user_context)
    except Exception as e:
        logger.error("analyze_uploaded error: %s", e)
        return {"error": f"Analysis failed: {e}"}
    finally:
        for p in tmp_paths:
            try:
                os.unlink(p)
            except Exception:
                pass


# ── Live web pages ────────────────────────────────────────────────────────────

@_keyed_tool
def analyze_website(
    url: str,
    users: str,
    tasks: str,
    format: str = "Website",
    content_type: str = "website",
    max_pages: int = 1,
) -> dict:
    """
    Analyze a live, public web page for usability traps: our server opens the page and takes the
    screenshots itself, so nothing needs to be uploaded. Use this when the user gives a web address
    (or pasted a screenshot of a public page whose address you know).

    max_pages=1 analyzes just that page; up to 10 follows links from it to related pages of the same
    site. Costs 1 credit per 1–10 pages analyzed, from a subscriber's balance. Pages behind a
    sign-in, or sites that block automated browsers, can't be analyzed (nothing is charged): then
    use get_upload_link so the user can upload screenshots instead. A page can take up to a minute
    to open; only one website is opened at a time, so the tool may say it's busy.

    Args:
        url: Full address of the page, starting with https://
        users: Who uses this site — be specific.
        tasks: What they are trying to accomplish.
        format: What kind of site/page this is (default "Website").
        content_type: website | mobile_app | desktop_app | game | other
        max_pages: Pages to analyze, 1–10 (default 1: just this page).

    Returns:
        report_html, report_markdown, statistics, pages_analyzed, pages, screens_found, credits_used, credits_remaining
    """
    from .url_safety import problem_with
    from .credits import credits_for_screens

    problem = problem_with(url)
    if problem:
        return {"error": problem}
    max_pages = max(1, min(10, int(max_pages or 1)))
    ok, err = _precheck(max_pages, due=credits_for_screens(1))
    if not ok:
        return {"error": err}

    try:
        from .site_capture import capture_site, CaptureProblem, sections_note

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                site_pages, _navigation_graph = capture_site(url, max_pages, tmp_dir)
            except CaptureProblem as problem:
                return {"error": str(problem)}

            # Same report as the Trap Analyzer gives for screenshots (severity, confidence matrix,
            # Trap cards, cropped screen images), billed the same: 1 credit per 1–10 pages.
            user_context = {"users": users, "tasks": tasks, "format": format,
                            "content_type": content_type, "device_type": "desktop",
                            "viewport": "1440×900", "extra_context": sections_note(site_pages)}
            # Long pages come as readable sections (src/site_capture.py); billed per page.
            paths = [s for p in site_pages for s in (p.get("section_paths") or [p["screenshot_path"]])]
            out = _screenshots_report(paths, user_context, bill_as=len(site_pages))
            if "error" not in out:
                out["pages_analyzed"] = len(site_pages)
                out["pages"] = [{"url": p["url"], "title": p.get("title", "")} for p in site_pages]
            return out
    except Exception as e:
        logger.error("analyze_website error: %s", e)
        return {"error": f"Website analysis failed: {e}"}


# ── Questions about the framework (answered on our server) ────────────────────
# ask_about_traps answers ONE question on our server, using the same chat assistant as the website,
# and returns only the answer text — never knowledge-base text, rules or prompts. The assistant's
# system prompt forbids reproducing the knowledge base (CRITICAL RULE 8 in chat/system_prompt.py).
#
# Billed like the website chat, counted per caller per calendar month (UTC): 1 credit per 1-10
# questions, charged at questions 1, 11, 21, ... of the month (src/credits.py). No free questions.
# Separately, a daily cap (MCP_QA_DAILY_CAP) limits questions per day.
# A daily cap (MCP_QA_DAILY_CAP, default 100) stops bulk extraction by many small questions.

_QA_AUDIT_TYPE = "mcp_question"
_QA_MAX_HISTORY_MESSAGE_CHARS = 4000
_QA_MAX_HISTORY_CHARS = 20000
_qa_chat_service = None


def _qa_daily_cap() -> int:
    try:
        return max(1, int(os.environ.get("MCP_QA_DAILY_CAP", "100")))
    except ValueError:
        return 100


def _get_qa_chat_service():
    """The website's chat assistant (whole KB as cached context). None if no Anthropic key."""
    global _qa_chat_service
    if _qa_chat_service is None:
        key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not key:
            return None
        from .chat.ai_service import ChatAIService
        from .chat.chat_service import ChatService
        _qa_chat_service = ChatService(ChatAIService(
            anthropic_api_key=key,
            model=os.environ.get("CHAT_AI_MODEL", "claude-sonnet-5-5"),
            max_tokens=int(os.environ.get("CHAT_MAX_TOKENS", "16000")),
            temperature=float(os.environ.get("CHAT_TEMPERATURE", "0.7")),
        ))
    return _qa_chat_service


def _questions_today(session, api_key: str) -> int:
    """How many questions this caller has had answered since midnight UTC (for the daily cap)."""
    from datetime import datetime
    midnight = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    return _question_tally(session, api_key, since=midnight)[0]


def _question_tally(session, api_key: str, since=None) -> tuple[int, int]:
    """(questions answered, credits charged for them) for this caller since `since` — by default
    the start of the calendar month (UTC), which is the billing window: 1 credit per 10 questions
    however they are spread over the month (Steve, 2026-12-14)."""
    from datetime import datetime
    from sqlmodel import select, func
    from .database import APIKey, AnalysisAudit
    db_key = session.exec(select(APIKey).where(APIKey.key == api_key)).first()
    if not db_key:
        return 0, 0
    if since is None:
        since = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    count, charged = session.exec(
        select(func.count(), func.coalesce(func.sum(AnalysisAudit.credits_used), 0)).select_from(AnalysisAudit).where(
            AnalysisAudit.api_key_id == db_key.id,
            AnalysisAudit.analysis_type == _QA_AUDIT_TYPE,
            AnalysisAudit.created_at >= since,
        )
    ).one()
    return int(count or 0), int(charged or 0)


@_keyed_tool
def ask_about_traps(question: str, conversation_history: "list[dict] | None" = None) -> dict:
    """
    Ask a question about the UI Tenets & Traps framework: what a trap means, how to tell two
    traps apart, which traps to watch for in a design, or how to fix a finding from a report.

    Answers come from UI Traps' own assistant, running on UI Traps servers. 1 credit covers
    10 questions (charged at your 1st, 11th, 21st... question of the month), from the same
    balance as your analyses. Up to 100 questions a day.

    Args:
        question: Your question.
        conversation_history: Optional earlier messages in this conversation, for follow-ups.
                              Format: [{"role": "user" | "assistant", "content": "..."}, ...]

    Returns:
        response, questions_today, questions_this_month, credits_used, credits_remaining
    """
    from sqlmodel import Session
    from .database import engine
    from .credits import chat_turn_credit
    from .usage_service import get_usage, get_monthly_limit, increment_usage, log_analysis

    question = (question or "").strip()
    if not question:
        return {"error": "Please include a question."}
    if len(question) > 4000:
        return {"error": "That question is too long. Please keep it under 4,000 characters."}

    api_key = mcp_api_key.get()
    if not api_key:
        return {"error": "No authenticated API key in context."}

    with Session(engine) as session:
        asked_today = _questions_today(session, api_key)
        asked_month, charged_month = _question_tally(session, api_key)
    if asked_today >= _qa_daily_cap():
        return {"error": f"Daily limit reached: {_qa_daily_cap()} questions per day. "
                         "Please try again tomorrow."}

    turn = asked_today + 1
    # What this month's questions should have used in all (1 per 1-10, including this one) minus
    # what they did use: self-correcting if two questions ran at once and the count slipped.
    import math
    from .credits import CHAT_TURNS_PER_CREDIT
    due = max(0, math.ceil((asked_month + 1) / CHAT_TURNS_PER_CREDIT) - charged_month)
    user_id = _subscriber_id()
    if due:
        ok, msg = _precheck(due)
        if not ok:
            return {"error": msg}
    # Questions already covered by this month's open block need no balance check.

    service = _get_qa_chat_service()
    if service is None:
        return {"error": "The question service is not configured."}
    history = [{"role": m["role"], "content": m["content"][:_QA_MAX_HISTORY_MESSAGE_CHARS]}
               for m in (conversation_history or [])
               if isinstance(m, dict) and m.get("role") in ("user", "assistant")
               and isinstance(m.get("content"), str) and m["content"].strip()][-20:]
    # Keep the most recent messages within a total size, so a huge pasted history can't make every
    # question expensive to answer.
    while history and sum(len(h["content"]) for h in history) > _QA_MAX_HISTORY_CHARS:
        history.pop(0)
    try:
        result = service.handle_chat(question, history)
    except Exception as e:
        logger.error("ask_about_traps error: %s", e)
        return {"error": "Sorry, the question could not be answered just now. You were not charged."}
    if result.get("degraded"):
        # Nothing usable came back: neither counted nor charged.
        return {"error": f"{result.get('response') or 'No answer was produced.'} You were not charged."}

    # Success: record the question (this is what the daily count reads), then charge if due.
    if user_id is not None:
        from . import billing
        with Session(engine) as session:
            charged, remaining = billing.charge(session, user_id, due) if due else (
                0, billing.remaining_analyses(session, user_id))
            log_analysis(session, api_key, "/mcp", _QA_AUDIT_TYPE, charged, "success")
    else:
        monthly_limit = int(os.environ.get("MONTHLY_LIMIT", "20"))
        with Session(engine) as session:
            limit = get_monthly_limit(session, api_key, monthly_limit)
            used = increment_usage(session, api_key, due, limit) if due else get_usage(session, api_key)
            log_analysis(session, api_key, "/mcp", _QA_AUDIT_TYPE, due, "success")
        charged, remaining = due, max(0, limit - used)

    return {
        "response": result["response"],
        "questions_today": turn,
        "questions_this_month": asked_month + 1,
        "credits_used": charged,
        "credits_remaining": remaining,
    }


# ── Removed: knowledge-base tools ─────────────────────────────────────────────
# get_trap_detection_rules, render_trap_report, the run_trap_analysis prompt and the old
# ask_about_traps (free, unlimited) were removed: they handed the knowledge base (or a Claude primed with all of it) to the caller's
# AI app, and had that app run the analysis itself. All analysis now runs on our server through
# the analyze_* tools, which return only results for the user's own design.
# (The /r/{token} route in app.py still serves reports rendered before removal until they expire.)

# The "8 Tenets" resource (uitraps://tenets) was removed too (Steve, 2026-12-14): it returned
# the tenet names with one-line glosses copied from the knowledge base.
