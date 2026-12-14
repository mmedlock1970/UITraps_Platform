"""
UITraps MCP Server

Exposes the UITraps analysis engine as MCP tools for use with Claude Desktop,
Claude Code, Cursor, and any other MCP-compatible AI client.

Authentication: Authorization: Bearer <credential> header, validated by the middleware in
  app.py before any tool is called. Accepted: a key in VALID_API_KEYS, or a WordPress login
  token (JWT) for an active subscriber. Fails closed: nothing else is accepted in production.

Usage tracking: Each tool call charges credits against the API key's monthly quota.
  - analyze_screenshots: 1 credit per image
  - analyze_figma: 1 credit per Figma frame
  - analyze_pdf: 1 credit per PDF page
  - analyze_video: 1 credit per extracted frame
  (Billing still uses the per-key pool in usage_service.py, not the subscriber's balance —
   unifying them is planned separately.)

Knowledge-base protection: the connector exposes NO tool that returns knowledge-base text.
  Do not add one. Results are only reports for the user's own design.

Copyright © 2009-present UI Traps LLC. All Rights Reserved.
"""

import os
import re
import base64
import tempfile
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
#   (Removed: ask_about_traps, get_trap_detection_rules, render_trap_report, run_trap_analysis.)
#
# What stays in sync automatically (no action needed):
#   - Bug fixes and prompt changes in the analyzer service classes
#   - Report format changes in report_generator.py
#   - Quota and usage logic in usage_service.py
# ─────────────────────────────────────────────────────────────────────────────

mcp = FastMCP(
    "UITraps Analyzer",
    instructions=(
        "Analyze UI designs for usability issues using the proprietary UI Tenets & Traps "
        "framework. Always provide 'users' (who uses the interface) and 'tasks' (what "
        "they are trying to accomplish) for the most accurate analysis. All analysis "
        "runs on UITraps servers — no design files are stored. Each analysis type "
        "deducts credits from your monthly quota."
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
    """Register an analysis tool (kept as a single place to gate tool registration)."""
    return mcp.tool()(fn)


# ── Lazy service factories ────────────────────────────────────────────────────

def _get_multi_analyzer():
    from .analyzer import UITrapsAnalyzer
    from .multi_analyzer import MultiAnalyzer
    return MultiAnalyzer(UITrapsAnalyzer())


# ── Quota helpers ─────────────────────────────────────────────────────────────

def _charge(credits: int) -> tuple[bool, str]:
    """
    Check quota and increment usage for the authenticated API key.
    Returns (ok, error_message). Call before running any analysis.
    """
    from sqlmodel import Session
    from .database import engine
    from .usage_service import get_usage, get_monthly_limit, increment_usage, log_analysis

    api_key = mcp_api_key.get()
    if not api_key:
        return False, "No authenticated API key in context."

    # Subscribers signed in by email (OAuth) share the website's monthly allowance by default:
    # one analysis = 1, drawn from user_subscriptions like the web analyzer. See mcp_oauth.py.
    from . import mcp_oauth
    if api_key.startswith(mcp_oauth.CREDIT_KEY_PREFIX) and mcp_oauth.SHARED_ALLOWANCE:
        from .subscription_service import check_and_consume_token
        user_id = api_key[len(mcp_oauth.CREDIT_KEY_PREFIX):]
        with Session(engine) as session:
            ok, reason = check_and_consume_token(session, user_id)
            if not ok:
                return False, reason
            log_analysis(session, api_key, "/mcp", "mcp_tool", 1, "success")
        return True, ""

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
        increment_usage(session, api_key, credits, limit)
        log_analysis(session, api_key, "/mcp", "mcp_tool", credits, "success")
    return True, ""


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


# ── Tools ─────────────────────────────────────────────────────────────────────

@_keyed_tool
def analyze_screenshots(
    images_base64: list[str],
    users: str,
    tasks: str,
    format: str = "UI screenshot",
    content_type: str = "website",
) -> dict:
    """
    Analyze UI screenshots for usability traps (1–10 images).

    Each image costs 1 credit. Provide base64-encoded PNG or JPEG screenshots.
    Data-URI format ("data:image/png;base64,...") is also accepted.

    Args:
        images_base64: List of base64-encoded screenshots. 1–10 images.
        users: Who uses this interface — be specific.
               Example: "elderly patients reviewing lab results for the first time"
        tasks: What they are trying to accomplish.
               Example: "find their most recent blood-panel results and book a follow-up"
        format: What kind of UI this is.
               Example: "Mobile iOS checkout flow", "Admin dashboard", "Onboarding wizard"
        content_type: One of: website | mobile_app | desktop_app | game | other

    Returns:
        report_markdown, report_html, statistics, frame_count, credits_used
    """
    count = len(images_base64)
    if not 1 <= count <= 10:
        return {"error": "Provide between 1 and 10 images."}

    ok, err = _charge(count)
    if not ok:
        return {"error": err}

    tmp_paths = []
    try:
        for b64 in images_base64:
            cleaned, suffix = _image_suffix(b64)
            tmp_paths.append(_b64_to_temp(cleaned, suffix))

        user_context = {
            "users": users,
            "tasks": tasks,
            "format": format,
            "content_type": content_type,
        }
        result = _get_multi_analyzer().analyze_images(tmp_paths, user_context)

        return {
            "report_markdown": result.get("markdown", ""),
            "report_html": result.get("html", ""),
            "statistics": result.get("statistics", {}),
            "frame_count": result.get("frame_count", count),
            "credits_used": count,
        }

    except Exception as e:
        logger.error("analyze_screenshots error: %s", e)
        return {"error": f"Analysis failed: {e}"}

    finally:
        for p in tmp_paths:
            try:
                os.unlink(p)
            except Exception:
                pass


@_keyed_tool
def analyze_figma(
    figma_url: str,
    users: str,
    tasks: str,
    format: str = "Figma design",
    content_type: str = "website",
    max_frames: int = 10,
) -> dict:
    """
    Analyze a Figma file for UI usability traps.

    Exports frames from Figma and analyzes each screen. Each frame costs 1 credit.
    Prototype flows are analyzed for multi-screen trap detection.
    Requires FIGMA_TOKEN to be configured on the UITraps server.

    Args:
        figma_url: Full Figma file URL.
                   Example: https://www.figma.com/file/abc123/My-App?node-id=0%3A1
        users: Who uses this interface (e.g. "mobile-first shoppers aged 18–35").
        tasks: What they are trying to accomplish.
        format: Format description (default "Figma design").
        content_type: website | mobile_app | desktop_app | game | other
        max_frames: Maximum frames to export and analyze. Range 1–20 (default 10).

    Returns:
        report_html, statistics, site_summary, pages_analyzed, file_name, credits_used
    """
    if not os.environ.get("FIGMA_TOKEN"):
        return {"error": "Figma analysis unavailable — FIGMA_TOKEN not configured on server."}

    max_frames = max(1, min(20, max_frames))

    try:
        from .figma_analyzer import FigmaAnalyzer
        from .site_analyzer import SiteAnalyzer
        from .report_generator import generate_site_report

        with tempfile.TemporaryDirectory() as tmp_dir:
            figma = FigmaAnalyzer()
            figma_result = figma.analyze_figma_file(
                figma_url, tmp_dir, cached_file_data=None, max_frames=max_frames
            )

            frames = figma_result["frames"]
            file_name = figma_result["file_info"]["name"]
            frame_count = len(frames)

            if frame_count == 0:
                return {"error": "No frames could be exported from the Figma file."}

            ok, err = _charge(frame_count)
            if not ok:
                return {"error": err}

            pages = [
                {
                    "url": f"figma://{figma_result['file_info']['key']}/{f['id']}",
                    "title": f["name"],
                    "screenshot_path": f["image_path"],
                }
                for f in frames
                if f.get("image_path")
            ]

            user_context = {
                "users": users,
                "tasks": tasks,
                "format": format,
                "content_type": content_type,
            }
            result = SiteAnalyzer().analyze_site(pages, user_context)
            html = generate_site_report(result, file_name)

            return {
                "report_html": html,
                "statistics": result.get("statistics", {}),
                "site_summary": result.get("site_summary", {}),
                "pages_analyzed": len(pages),
                "file_name": file_name,
                "credits_used": frame_count,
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

    Converts each PDF page to an image and analyzes it. Each page costs 1 credit.
    Works well for forms, reports, presentations, and document-based interfaces.

    Args:
        pdf_base64: Base64-encoded PDF file content.
                    Data-URI format ("data:application/pdf;base64,...") also accepted.
        users: Who reads or fills out this document (e.g. "job applicants").
        tasks: What they are trying to accomplish (e.g. "complete and submit the form").
        file_name: Original filename for report context (e.g. "intake-form-v3.pdf").
        content_type: Content type (default "pdf_document").
        max_pages: Maximum pages to analyze (1–20, default 20).

    Returns:
        report_html, report_markdown, statistics, pages_analyzed, credits_used
    """
    from .pdf_analyzer import PdfAnalyzer, is_pymupdf_available
    from .report_generator import generate_site_report

    if not is_pymupdf_available():
        return {"error": "PDF analysis unavailable — PyMuPDF not installed on server."}

    max_pages = max(1, min(20, max_pages))
    tmp_path = None
    try:
        tmp_path = _b64_to_temp(pdf_base64, ".pdf")

        pdf_analyzer = PdfAnalyzer()
        pdf_info = pdf_analyzer.get_pdf_info(tmp_path)
        pages_to_analyze = min(pdf_info["page_count"], max_pages)

        ok, err = _charge(pages_to_analyze)
        if not ok:
            return {"error": err}

        user_context = {
            "users": users,
            "tasks": tasks,
            "format": f"PDF document: {file_name}",
            "content_type": content_type,
        }
        result = pdf_analyzer.analyze(tmp_path, user_context, max_pages=max_pages)
        html = generate_site_report(result, file_name)
        actual_pages = result.get("pages_analyzed", pages_to_analyze)

        return {
            "report_html": html,
            "report_markdown": result.get("markdown", ""),
            "statistics": result.get("statistics", {}),
            "pages_analyzed": actual_pages,
            "credits_used": actual_pages,
        }

    except Exception as e:
        logger.error("analyze_pdf error: %s", e)
        return {"error": f"PDF analysis failed: {e}"}

    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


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
    Each extracted frame costs 1 credit. Requires FFmpeg on the server.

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
        report_markdown, report_html, statistics, frame_count, credits_used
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

        ok, err = _charge(frames_to_use)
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
            "credits_used": actual_frames,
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


# ── Removed: knowledge-base tools ─────────────────────────────────────────────
# ask_about_traps, get_trap_detection_rules, render_trap_report and the run_trap_analysis prompt
# were removed: they handed the knowledge base (or a Claude primed with all of it) to the caller's
# AI app, and had that app run the analysis itself. All analysis now runs on our server through
# the analyze_* tools, which return only results for the user's own design.
# (The /r/{token} route in app.py still serves reports rendered before removal until they expire.)

_KB_SOURCE_LABEL = "UI Tenets & Traps Knowledge Base"
_TENET_RE = re.compile(r'^##\s+TRAP CHUNKS\s+[—–-]\s+(.+?)\s*$')
_TENETS_CACHE = None


def _kb_v2_path() -> Path:
    """Canonical path to the v2 knowledge base (reuses knowledge_base._KB_PATHS)."""
    try:
        from .knowledge_base import _KB_PATHS
        p = _KB_PATHS.get("v2")
        if p:
            return p
    except Exception:
        pass
    return Path(__file__).parent.parent / "data" / "trap_kb_v2.md"


def _load_tenets() -> dict:
    """Tenet names (in KB order) and their one-line glosses. Reads nothing else from the KB."""
    global _TENETS_CACHE
    if _TENETS_CACHE is None:
        text = _kb_v2_path().read_text(encoding="utf-8")
        ordered = []
        for line in text.split("\n"):
            m = _TENET_RE.match(line)
            if m:
                name = m.group(1).strip().title()
                if name not in ordered:
                    ordered.append(name)
        glosses = {}
        block = re.search(r'<!-- TENET-GLOSSES:START -->(.*?)<!-- TENET-GLOSSES:END -->', text, re.S)
        if block:
            for mm in re.finditer(r'-\s*less\s+(\w+):\s*"([^"]*)"', block.group(1)):
                glosses[mm.group(1).strip().lower()] = mm.group(2).strip()
        _TENETS_CACHE = {"ordered": ordered, "glosses": glosses}
    return _TENETS_CACHE


# ── Resource: the 8 Tenets ────────────────────────────────────────────────────

@mcp.resource(
    "uitraps://tenets",
    name="The 8 Tenets",
    description="The eight UI Tenets with their one-line glosses from the knowledge base.",
    mime_type="text/markdown",
)
def tenets_resource() -> str:
    """List the 8 UI Tenets with the KB's one-line gloss for each."""
    t = _load_tenets()
    glosses = t["glosses"]
    ordered = t["ordered"]
    lines = [
        "# The 8 UI Tenets",
        "",
        "One-line glosses from the UI Tenets & Traps knowledge base — each says what the "
        "interface is like when that Tenet is not met:",
        "",
    ]
    for tenet in ordered:
        g = glosses.get(tenet.lower(), "")
        lines.append(f'- **{tenet}** — when it is missing: "{g}"' if g else f"- **{tenet}**")
    lines += ["", f"Source: {_KB_SOURCE_LABEL}"]
    return "\n".join(lines)
