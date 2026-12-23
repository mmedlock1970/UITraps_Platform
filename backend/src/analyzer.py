"""
Main UI Traps Analyzer - Claude API Integration

Copyright © 2009-present UI Traps LLC. All Rights Reserved.
PROPRIETARY & CONFIDENTIAL - UI Tenets & Traps Framework

This software is provided exclusively to authorized subscribers.
Unauthorized reproduction, distribution, or use is prohibited.
"""
import os
import ast
import base64
import hashlib
import json
import logging
import contextvars
import re
import tempfile
import threading
import time
from typing import Dict, Any, List, Optional, Tuple
from pathlib import Path
from anthropic import Anthropic

logger = logging.getLogger(__name__)

# Floor for the per-request API timeout on an analysis pass. A heavy two-pass adjudication
# (many matched traps → many chunks loaded + up to 8,000 output tokens) can take several
# minutes to generate; the old 120s default timed out mid-generation and forced SDK retries
# that wasted the whole attempt. 600s lets a single attempt finish. (Anthropic recommends
# streaming for high max_tokens; this floor is the low-risk fix pending that.)
_ANALYSIS_API_TIMEOUT_S = 600

# Most screens one analysis takes. Beyond 3 screens the work is split (src/screen_groups.py): a
# whole-flow pass over all screens plus close looks in groups of ~3, so detail does not thin out as
# screens are added. Raised from 12 to 20 (2026-12-14); larger flows (~100) need the planned
# large-flow design (time limits, request size) before this goes higher.
MAX_FLOW_SCREENS = 20

# Above this many screens, the whole-flow pass sees smaller copies (its job is how screens connect;
# the close-look groups see every screen at full detail). Keeps one request well under the API's
# size limit.
FLOW_PASS_FULL_DETAIL_MAX = 12
FLOW_PASS_REDUCED_SIDE = 1000


def skipped_notice(analyzed: int, total: Optional[int], unit: str = "frame") -> Optional[str]:
    """Report banner text when only part of a file was analyzed (e.g. the first 20 of 23 pages),
    so a problem on an unanalyzed page is never mistaken for a miss. None when nothing was skipped."""
    if not total or total <= analyzed:
        return None
    skipped = total - analyzed
    return (f"Analyzed {analyzed} of {total} {unit}s in this file; {skipped} {unit}"
            f"{'s' if skipped != 1 else ''} {'were' if skipped != 1 else 'was'} not analyzed.")


def resolve_artifact_class(input_type: Optional[str], n_files: int) -> str:
    """Which rung of the observability scale the SUBMITTED artifact sits on — a mechanical fact about
    the input medium (tool-owned, like screen count). The KB owns the per-Trap floors on this scale
    (Ledger 26 ASSESSABILITY-DIGEST); the disposition gate compares this class against those floors.
    Conservative by construction: a medium is mapped to a rung only when it genuinely exposes that
    rung's evidence, and ties break DOWN — over-claiming a class would wrongly license "Not present"
    verdicts the artifact can't support, the exact error the gate exists to stop. Scale order:
    static-screenshot < disconnected-screens < flow < live < code. The video→live and
    flow_diagram→flow mappings are tool-owned tuning, re-rulable if the medium's real coverage differs.
    """
    it = (input_type or "").strip().lower()
    if it == "video":
        return "live"                 # a recording exposes real-time feedback / timing / activation
    if it == "flow_diagram":
        return "flow"                 # a flow shows the screen-to-screen transitions in one artifact
    if it in ("multi_image", "multi-image", "multi_screen") or n_files > 1:
        return "disconnected-screens"  # separate stills, no wired transitions between them
    return "static-screenshot"        # a single still — the most restrictive, default rung

# Stream generations at/above this max_tokens ceiling. Streaming is the Anthropic-recommended path
# for high-max_tokens calls: it keeps the HTTP connection active so a multi-minute generation can't
# trip the idle timeout and force an SDK retry that re-runs the entire attempt. The final Message is
# identical to messages.create()'s, so downstream parsing is unchanged.
_STREAM_MIN_TOKENS = 8000

# Public list price per 1M tokens (USD): (input, output, cache_write, cache_read).
# Used only for the estimated-cost line in the report header — not billing.
_MODEL_PRICING = {
    "claude-fable-5-2":           (8.0, 40.0, 10.00, 0.20), # most capable tier (model comparison tests)
    "claude-opus-5-5":            (4.0, 20.0, 5.00, 0.20),  # current Opus (strong tier)
    "claude-sonnet-5-5":          (2.0, 10.0, 2.50, 0.20),  # current Sonnet (efficient tier)
    "claude-opus-4-8":            (5.0, 25.0, 6.25, 0.50),
    "claude-sonnet-5":            (3.0, 15.0, 3.75, 0.30),  # standard list price ($2/$10 intro through 2026-08-31)
    "claude-sonnet-4-6":          (3.0, 15.0, 3.75, 0.30),
    "claude-haiku-4-5-20251001":  (1.0,  5.0, 1.25, 0.10),
    "claude-haiku-4-5":           (1.0,  5.0, 1.25, 0.10),
}

# Models that require the current Messages API shape: thinking can't be disabled (effort is the
# only depth control) and tool_choice can't force a specific tool. For these we drop a `disabled`
# thinking request (thinking runs adaptively) and convert a forced tool_choice to "auto", steering
# the model to the structured-output tool via a system-prompt instruction instead. Every analyzer
# call routes through _create_message, which applies this before streaming/creating.
_CURRENT_GEN_MODELS = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"}

# Set (to a threading.Event) by a caller that wants to know when its model call has started
# answering — i.e. the prompt has been read and its cached part is now reusable by other calls.
# Used by _screen_passes so the close-look passes reuse the whole-flow pass's cached knowledge base
# instead of each paying to cache it again.
_CALL_STARTED: contextvars.ContextVar = contextvars.ContextVar("uitraps_call_started", default=None)


def _normalize_for_model(kwargs: dict) -> dict:
    """Rewrite request kwargs that the current-generation models reject (disabled thinking,
    forced tool_choice) into their supported equivalents. No-op for every other model."""
    if kwargs.get("model", "") not in _CURRENT_GEN_MODELS:
        return kwargs
    out = dict(kwargs)
    # 1. Thinking can't be disabled — drop the override so it runs adaptively.
    think = out.get("thinking")
    if isinstance(think, dict) and think.get("type") == "disabled":
        out.pop("thinking", None)
    # 2. Forced tool_choice is rejected — switch to "auto" and instruct the tool call in the prompt
    #    (the response parsers already find the tool_use block past any leading thinking block).
    tc = out.get("tool_choice")
    if isinstance(tc, dict) and tc.get("type") == "tool":
        forced = tc.get("name", "")
        out["tool_choice"] = {"type": "auto"}
        if forced:
            nudge = (f"\n\nRespond ONLY by calling the {forced} tool with the complete structured "
                     f"output. Do not reply with plain text.")
            sys_val = out.get("system")
            if isinstance(sys_val, str):
                out["system"] = sys_val + nudge
            elif isinstance(sys_val, list):
                out["system"] = sys_val + [{"type": "text", "text": nudge.strip()}]
            else:
                out["system"] = nudge.strip()
    return out


def _usage_from_response(response, model: str):
    """Token usage + estimated USD cost from an API response's usage block (None if absent)."""
    u = getattr(response, "usage", None)
    if u is None:
        return None
    inp = getattr(u, "input_tokens", 0) or 0
    out = getattr(u, "output_tokens", 0) or 0
    cr = getattr(u, "cache_read_input_tokens", 0) or 0
    cw = getattr(u, "cache_creation_input_tokens", 0) or 0
    pin, pout, pcw, pcr = _MODEL_PRICING.get(model, _MODEL_PRICING["claude-sonnet-5"])
    # 1-hour cache writes are billed at 2x input (5-minute writes at the 1.25x in the table).
    cw_1h = getattr(getattr(u, "cache_creation", None), "ephemeral_1h_input_tokens", 0) or 0
    if not isinstance(cw_1h, (int, float)):
        cw_1h = 0
    cw_1h = min(cw_1h, cw)
    cost = (inp * pin + out * pout + (cw - cw_1h) * pcw + cw_1h * pin * 2 + cr * pcr) / 1_000_000
    return {"input": inp, "output": out, "cache_read": cr, "cache_creation": cw, "cost": cost}


def _sum_usage(*usages):
    """Sum any number of _usage dicts (None-safe) into one, for multi-call passes."""
    total = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0, "cost": 0.0}
    seen = False
    for u in usages:
        if not u:
            continue
        seen = True
        for k in total:
            total[k] += u.get(k, 0) or 0
    return total if seen else None

try:
    from .validators import validate_file_format, validate_context, is_figma_url
    from .prompts import (
        build_system_prompt, build_user_message, build_figma_message, build_multi_screen_blocks,
        INTERACTION_ANALYSIS_SYSTEM_PROMPT, build_interaction_message,
        build_enrichment_system_prompt, build_enrichment_user_message,
    )
    try:
        from .formatters import parse_claude_response, format_report_as_markdown, format_report_as_html, get_report_statistics, format_bytrap_report_as_html
    except ImportError:
        from .formatters import parse_claude_response, format_report_as_markdown, format_report_as_html, get_report_statistics
        format_bytrap_report_as_html = None
    from .schema import get_ui_analysis_schema, get_interaction_analysis_schema, get_user_issues_schema, is_new_kb, normalize_relationship
    from .knowledge_extractor import collect_found_trap_names, extract_trap_sections, extract_trap_images
    from .knowledge_base import get_chunks_for_traps
    from . import pack_generator
    from . import run_logger
    from . import screen_groups
    from . import live_findings
except ImportError:
    # Fallback for direct script execution
    from validators import validate_file_format, validate_context, is_figma_url
    from prompts import (
        build_system_prompt, build_user_message, build_figma_message, build_multi_screen_blocks,
        INTERACTION_ANALYSIS_SYSTEM_PROMPT, build_interaction_message,
        build_enrichment_system_prompt, build_enrichment_user_message,
    )
    try:
        from formatters import parse_claude_response, format_report_as_markdown, format_report_as_html, get_report_statistics, format_bytrap_report_as_html
    except ImportError:
        from formatters import parse_claude_response, format_report_as_markdown, format_report_as_html, get_report_statistics
        format_bytrap_report_as_html = None
    from schema import get_ui_analysis_schema, get_interaction_analysis_schema, get_user_issues_schema, is_new_kb, normalize_relationship
    from knowledge_extractor import collect_found_trap_names, extract_trap_sections, extract_trap_images
    from knowledge_base import get_chunks_for_traps
    import pack_generator
    import run_logger
    import screen_groups
    import live_findings


class UITrapsAnalyzer:
    """
    Main analyzer class for UI Tenets & Traps evaluation.

    Usage:
        analyzer = UITrapsAnalyzer(api_key="your-key")
        report = analyzer.analyze_design(
            design_file="path/to/image.png",
            user_context={
                "users": "Professional designers and PMs",
                "tasks": "Creating projects, reviewing designs",
                "format": "PNG screenshot"
            }
        )
    """

    def __init__(self, api_key: Optional[str] = None, use_caching: bool = True):
        """
        Initialize the analyzer.

        Args:
            api_key: Anthropic API key (or set ANTHROPIC_API_KEY env var)
            use_caching: Use prompt caching to reduce costs (recommended for production)
        """
        self.api_key = api_key or os.environ.get('ANTHROPIC_API_KEY')
        if not self.api_key:
            raise ValueError(
                "Anthropic API key required. Either pass api_key parameter or "
                "set ANTHROPIC_API_KEY environment variable."
            )

        self.client = Anthropic(api_key=self.api_key, max_retries=3)
        self.use_caching = use_caching
        # Analyses run on Opus (Steve, 2026-12-14: Opus for analyses, Sonnet for questions).
        # ANALYSIS_MODEL overrides it on the server (e.g. claude-sonnet-5-5 to cut costs).
        self.model = os.environ.get("ANALYSIS_MODEL", "claude-opus-5-5")   # full visual analysis
        self.opus_model = "claude-opus-5-5"
        self.sonnet_model = "claude-sonnet-5-5"
        self.helper_model = "claude-sonnet-5-5"              # screen finder + duplicate merge (simple jobs)
        self.enrich_model = "claude-haiku-4-5-20251001"    # Pass 2: text enrichment only

    def analyze_design(
        self,
        design_file: str,
        user_context: Dict[str, str],
        timeout: int = 120,
        additional_design_files: Optional[List[str]] = None,
        user_id: Optional[str] = None,
        page_context: Optional[Dict[str, Any]] = None,
        chat_context: Optional[str] = None,
        kb_version: str = "v2",
        verbosity: str = "standard",
        pass1_model: Optional[str] = None,
        thorough_mode: bool = False,
        report_style: str = "trap",
        mode: str = "single",
        profile: str = "default",
        frame_notice: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Analyze a UI design using the UI Tenets & Traps framework.

        frame_notice: optional disclosure banner rendered at the top of the report (e.g. the
        Figma flow path truncating a large file to the first MAX_FLOW_SCREENS frames). Reflects
        reality in the report itself so a truncation-caused miss is never misread as a KB gap.

        Args:
            design_file: Path to image/video file or Figma URL
            user_context: Dict with 'users', 'tasks', 'format' keys
            timeout: Maximum time to wait for response (seconds)
            user_id: Optional user ID for tracking
            page_context: Optional dict for multi-page analysis context:
                - page_role: Classified page type (homepage, product, etc.)
                - page_title: Title of this page
                - page_url: URL of this page
                - site_pages: List of other page titles on the site
                - relevant_tasks: Tasks appropriate for this page type
            thorough_mode: Deprecated/ignored. The legacy tenet-parallel pipeline was removed;
                accepted only for API backward-compatibility.
            report_style: "trap" (default) for per-Trap HTML report; "issues" for user-centric issues synthesis.

        Returns:
            Dictionary containing:
                - report: Parsed report with all findings
                - metadata: Analysis metadata (tokens, cost, duration)
                - markdown: Formatted markdown report
                - statistics: Report statistics

        Raises:
            ValueError: If validation fails
            Exception: If API call fails
        """
        start_time = time.time()

        # Step 1: Validate inputs
        is_valid_context, context_msg = validate_context(user_context)
        if not is_valid_context:
            raise ValueError(f"Invalid context: {context_msg}")

        is_valid_file, file_msg = validate_file_format(design_file)
        if not is_valid_file:
            raise ValueError(f"Invalid file: {file_msg}")

        # Sonnet 5 and Opus 4.8 are the offered models (Haiku dropped). Hard-reject any other model
        # instead of silently falling back — a report's config line must never claim a model the run
        # did not use, so a silent fallback would make that line lie. None defaults to Sonnet; "sonnet"
        # and "opus" are explicit; anything else (stale client, saved config, hand-edited payload) is
        # rejected here, the single chokepoint every call path (image, flow, multi-screen) passes through.
        if pass1_model is not None and str(pass1_model).strip().lower() not in ("", "sonnet", "opus"):
            raise ValueError(f"model not available: {pass1_model!r} — choose Sonnet 5.5 or Opus 5.5.")

        # The By-Issue report style is retired — every run renders By Trap. Pinning here forces the
        # by-trap schema/prompt/formatter for ALL profiles (including self-serve, 1D) and makes the
        # legacy issue-mode branches below inert. The `report_style` param is kept for API/signature
        # compatibility but no longer selects a rendering.
        report_style = "trap"

        # Self-serve (raw-KB) profile: single-pass, by-trap, rev6 template, with the harness's
        # minimal prompt + relaxed schema — regardless of KB lineage. This is an experimental
        # condition; the output contract is harness-provided and identical in kind to the other
        # conditions, and the minimal prompt is deliberately NOT strengthened.
        _self_serve = (profile == "self-serve")
        if _self_serve:
            # Self-serve is always ONE call against the raw KB — force single-pass and off
            # thorough (a separate legacy pipeline that would bypass the self-serve
            # prompt/schema). report_style is honored: 'issues' → bare issues schema, 'trap' →
            # bare per-trap schema; both use the minimal KB-only prompt, no coaching, no
            # enrichment pass. This keeps the KB-only condition clean for either report style.
            mode = "single"
            thorough_mode = False

        # Multi-screen (flow) analysis: load ALL screens and pack them into one labeled
        # image_data_list so the model reasons across the whole flow in a SINGLE call
        # (flow-aware, per KB G7) rather than per-screen in isolation. Single-image runs keep
        # preloaded_images=None and behave exactly as before.
        _design_files = [design_file] + [p for p in (additional_design_files or []) if p]
        if len(_design_files) > MAX_FLOW_SCREENS:
            raise ValueError(
                f"Multi-screen flow analysis supports at most {MAX_FLOW_SCREENS} screens in one "
                f"analysis; received {len(_design_files)}. Please submit {MAX_FLOW_SCREENS} or fewer."
            )
        # Attention that scales with the number of screens (src/screen_groups.py). Each artifact
        # image (uploaded image, PDF page, Figma frame) may show one screen or several (a flow
        # diagram, a board of mockups): the screen finder looks at every one. When the artifacts
        # hold 4+ screens in all, or any artifact holds several, the run is a whole-flow pass over
        # the artifacts as submitted (so a diagram's arrows are read) PLUS close looks at the
        # screens in groups of ~3, merged into one report. Customers are billed for the screens
        # given close looks. Standard one-pass analysis only; self-serve and two-pass keep theirs.
        _screen_plan = None
        _screen_tmp = None
        _find_seconds = None
        _finder_usage = None
        if (not _self_serve and mode != "twopass"
                and all(Path(p).suffix.lower() in (".png", ".jpg", ".jpeg") for p in _design_files)):
            _t_find = time.time()
            _found, _finder_usage = screen_groups.find_screens_many(self, _design_files)
            _find_seconds = round(time.time() - _t_find, 1)
            _split_any = any(_found)
            _n_found = sum(len(b) if b else 1 for b in _found)
            if _split_any or _n_found >= screen_groups.MIN_SCREENS_FOR_GROUPS:
                if _split_any:
                    _screen_tmp = tempfile.TemporaryDirectory(prefix="uitraps_screens_")
                _screens, _labels = [], []
                # Where each screen sits in its artifact (normalized), so a finding's box can be
                # placed back on the original — e.g. call-outs on a Figma frame (src/figma_callouts.py).
                _boxes_out = []
                _cap = screen_groups.MAX_CLOSE_LOOK_SCREENS
                for _i, (_p, _boxes) in enumerate(zip(_design_files, _found)):
                    _room = _cap - len(_screens)
                    if _room <= 0:
                        break               # don't cut out screens that won't get a close look
                    if _boxes:
                        _boxes = _boxes[:_room]
                        _screens += screen_groups.crop_screens(
                            _p, _boxes, os.path.join(_screen_tmp.name, f"artifact_{_i + 1:02d}"))
                        _labels += [b["label"] for b in _boxes]
                        _boxes_out += [screen_groups.crop_box(b, _i) for b in _boxes]
                    else:
                        _screens.append(_p)
                        _labels.append("")
                        _boxes_out.append({"artifact": _i, "x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0})
                if _n_found > _cap:
                    _cap_note = (f"Found {_n_found} screens; the first {_cap} were reviewed closely "
                                 f"and billed. The whole-flow review covered every screen.")
                    frame_notice = f"{frame_notice} {_cap_note}" if frame_notice else _cap_note
                    _screens, _labels = _screens[:_cap], _labels[:_cap]
                    _boxes_out = _boxes_out[:_cap]
                _screen_plan = {"screens": _screens, "boxes": _boxes_out,
                                "labels": _labels if any(_labels) else None,
                                "artifacts": list(_design_files) if _split_any else None}
                if _split_any:
                    print(f"[UITraps] {len(_design_files)} artifact(s) show {_n_found} screens; analyzing "
                          f"the whole flow plus the screens in groups")

        preloaded_images = None
        if len(_design_files) > 1 and _screen_plan is None:
            _side = FLOW_PASS_REDUCED_SIDE if len(_design_files) > FLOW_PASS_FULL_DETAIL_MAX else 1568
            _image_dicts = [self._load_image(p, max_side=_side) for p in _design_files]
            preloaded_images = build_multi_screen_blocks(_image_dicts)

        # Steps 2–5: Pass 1 visual analysis. Mode selects the architecture:
        #   "twopass" — detection→adjudication over sliced packs (new KBs only)
        #   "single"  — one call with the whole KB
        if _screen_plan is not None:
            report = self._screen_passes(
                _screen_plan,
                user_context=user_context,
                timeout=timeout,
                kb_version=kb_version,
                verbosity=verbosity,
                pass1_model=pass1_model,
                chat_context=chat_context,
                page_context=page_context,
                report_style=report_style,
                profile=profile,
            )
            # Region crops index into: the screens, then (when screens were cut out of artifacts)
            # the original artifacts, which the whole-flow pass looked at.
            _design_files = list(_screen_plan["screens"]) + list(_screen_plan["artifacts"] or [])
        elif mode == "twopass" and is_new_kb(kb_version):
            report = self._twopass(
                design_file=design_file,
                user_context=user_context,
                timeout=timeout,
                kb_version=kb_version,
                verbosity=verbosity,
                pass1_model=pass1_model,
                chat_context=chat_context,
                page_context=page_context,
                preloaded_images=preloaded_images,
                report_style=report_style,
                profile=profile,
            )
        elif mode == "twopass":
            # Guard: twopass is unsupported for legacy KBs — fall back to single, loudly.
            print(f"[UITraps] twopass mode requested for legacy KB {kb_version!r}; falling back to single-pass")
            report = self._pass1(
                design_file=design_file,
                user_context=user_context,
                timeout=timeout,
                kb_version=kb_version,
                verbosity=verbosity,
                pass1_model=pass1_model,
                chat_context=chat_context,
                page_context=page_context,
                report_style=report_style,
            )
        else:
            # Single-pass. The Thorough coverage option (the legacy tenet-parallel pipeline)
            # is deprecated and removed; `thorough_mode` is still accepted for API
            # compatibility but is ignored for every supported config.
            # The single pass is the whole analysis: it feeds live findings directly.
            _live_id = live_findings.CURRENT_ID.get()
            _live_tok = None
            if _live_id:
                live_findings.set_screens(_live_id, len(_design_files))
                _live_tok = live_findings.LIVE_TARGET.set((_live_id, 0))
            try:
                report = self._pass1(
                    design_file=design_file,
                    user_context=user_context,
                    timeout=timeout,
                    kb_version=kb_version,
                    verbosity=verbosity,
                    pass1_model=pass1_model,
                    chat_context=chat_context,
                    page_context=page_context,
                    preloaded_images=preloaded_images,
                    report_style=report_style,
                    profile=profile,
                )
            finally:
                if _live_tok is not None:
                    live_findings.LIVE_TARGET.reset(_live_tok)

        report["_design_file"] = design_file
        report["_design_files"] = _design_files
        # Token usage / estimated cost across all passes (read-only telemetry for the
        # report header). Each API pass attaches "_usage_last"; accrue and pop it here.
        _usage_total = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0, "cost": 0.0}

        def _accrue_usage(rep):
            u = rep.pop("_usage_last", None) if isinstance(rep, dict) else None
            if not u:
                return
            for _k in _usage_total:
                _usage_total[_k] += u.get(_k, 0) or 0

        _accrue_usage(report)
        if _finder_usage:
            for _k in _usage_total:
                _usage_total[_k] += _finder_usage.get(_k, 0) or 0
        # Screens analyzed, as the customer sees them: the screens found in one image, else one per
        # file. Billing reads this (src/credits.py).
        _screens_found = len(_screen_plan["screens"]) if _screen_plan else len(_design_files)
        _screen_pass_info = report.pop("_screen_passes", None)
        # Where the time went, step by step (observability only; Steve: make it faster, 2026-12-22).
        if isinstance(_screen_pass_info, dict):
            _steps = _screen_pass_info.setdefault("step_seconds", {})
            if _find_seconds is not None:
                _steps["find_screens"] = _find_seconds
            _steps["before_finishing"] = round(time.time() - start_time, 1)

        # Step 6: Calculate metadata
        duration = time.time() - start_time
        # Report the model actually used for pass 1 (pass1_model="haiku" routes to enrich_model).
        _effective_model = {"opus": getattr(self, "opus_model", self.model), "sonnet": getattr(self, "sonnet_model", self.model), "haiku": self.enrich_model}.get(pass1_model or "", self.model)
        metadata = {
            "model": _effective_model,
            "duration_seconds": round(duration, 2),
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "user_id": user_id,
        }

        if _self_serve:
            # Self-serve BY-TRAP: the single call already produced the per-trap report. This is
            # the KB-only condition, so there is NO enrichment pass (that would be a second call
            # carrying legacy guidance) and NO legacy completeness backfill. The tool fills only
            # presentation the model was never asked for: the tenet for each finding's pill
            # (derived from its trap name) and the coverage complement (traps not reported).
            # Keep only dict findings — the bare schema is permissive, and a stray non-dict
            # item (string/None) would crash the formatter's per-finding reads. traps_checked
            # is derived below (overwritten); positives are strings.
            for _opt in ('critical_issues', 'moderate_issues', 'minor_issues'):
                report[_opt] = [f for f in (report.get(_opt) or []) if isinstance(f, dict)]
            for _opt in ('positive_observations', 'traps_checked_not_found'):
                if not isinstance(report.get(_opt), list):
                    report[_opt] = []
            self._fill_selfserve_trap_tenets(report, kb_version)
            self._derive_selfserve_trap_coverage(report, kb_version)
            self._crop_issue_regions(report, _design_files)
        else:
            # Step 7: Pass 2 — Enrich findings using full book sections (per-trap path)
            try:
                report = self._enrich_report(report, timeout=timeout, kb_version=kb_version, verbosity=verbosity)
            except Exception as e:
                # Enrichment failure is non-fatal — use Pass 1 report as-is
                print(f"[UITraps] Pass 2 enrichment skipped (non-fatal): {e}")
            _accrue_usage(report)

            # Step 8: Generate outputs
            # Normalize optional fields after enrichment — Pass 2 may omit fields that were
            # present in Pass 1, causing formatter KeyErrors.
            for _opt in ['critical_issues', 'moderate_issues', 'minor_issues',
                         'positive_observations', 'potential_issues', 'traps_checked_not_found',
                         'flagged_for_human_review', 'incomplete_flow_findings']:
                if not isinstance(report.get(_opt), list):
                    report[_opt] = []
            # Drop any non-dict finding element — the formatter reads .get() per finding and a
            # stray string/None would crash the whole render (positives are strings, so skip them).
            for _opt in ('critical_issues', 'moderate_issues', 'minor_issues',
                         'potential_issues', 'flagged_for_human_review', 'incomplete_flow_findings'):
                report[_opt] = [f for f in report[_opt] if isinstance(f, dict)]

            # Retain the additive issue-level substrate (issue_groups, KB ledger 22): normalize to
            # a list of dicts and canonicalize each bound trap's G3 relationship. This renders
            # nothing in the report body; the Emergent Patterns synthesis section reads it.
            _ig = report.get("issue_groups")
            if isinstance(_ig, str):
                # The model occasionally JSON-encodes an array field as a string (the same failure
                # the per-finding arrays above recover from). Recover it so the substrate isn't
                # silently dropped → Emergent Patterns / disposition attribution would go blank.
                for _loader in (json.loads, ast.literal_eval):
                    try:
                        _ig = _loader(_ig)
                        break
                    except Exception:
                        continue
            report["issue_groups"] = [g for g in _ig if isinstance(g, dict)] if isinstance(_ig, list) else []
            for _g in report["issue_groups"]:
                _gt = _g.get("traps")
                _g["traps"] = [t for t in _gt if isinstance(t, dict)] if isinstance(_gt, list) else []
                for _t in _g["traps"]:
                    _t["relationship"] = normalize_relationship(_t.get("relationship"))

            # Guarantee report completeness across KB versions: backfill the per-trap
            # "Could Not Evaluate" breakdown. This makes v1 and v2 reports symmetric.
            self._normalize_report_completeness(report, kb_version=kb_version)
            self._crop_issue_regions(report, _design_files)

        if chat_context and chat_context.strip():
            user_context = dict(user_context)
            user_context['chat_context_used'] = True
            user_context['chat_context_content'] = chat_context.strip()
        _elapsed = time.time() - start_time
        _twopass_meta = report.pop('_twopass_meta', None)
        _pass_metrics = report.pop('_pass_metrics', None)  # single-pass latency/stop_reason/tokens
        _truncated = bool(report.pop('_truncated', False))
        _analysis_settings = {
            'verbosity': verbosity,
            'pass1_model': pass1_model,
            'kb_version': kb_version,
            'elapsed_seconds': _elapsed,
            'thorough_mode': thorough_mode,
            'report_style': report_style,
            'mode': mode,
            'profile': profile,
            'truncated': _truncated,
            'frame_notice': frame_notice,
            'usage': dict(_usage_total),
            # Observability rung of the submitted artifact — the disposition gate (Ledger 26) compares
            # this against each Trap's KB-owned floor to decide whether a "Not present" verdict is even
            # eligible. Derived from the declared input medium + screen count (tool mechanics).
            'artifact_class': resolve_artifact_class(user_context.get('input_type'), len(_design_files)),
        }
        metadata['usage'] = dict(_usage_total)
        metadata['estimated_cost'] = round(_usage_total['cost'], 4)
        metadata['mode'] = mode
        metadata['profile'] = profile
        metadata['truncated'] = _truncated
        metadata['screens_found'] = _screens_found
        # Where each screen_index of a finding's regions sits in the submitted artifacts: the
        # screens (cut-outs or whole artifacts), then — when screens were cut out — the artifacts.
        if _screen_plan is not None:
            metadata['screen_map'] = {
                "screens": list(_screen_plan.get("boxes") or []),
                "artifacts_after_screens": len(_screen_plan["artifacts"] or []),
            }
        if _screen_pass_info:
            metadata['screen_passes'] = _screen_pass_info
        if _self_serve:
            # The output contract (tool schema + minimal instruction) is harness-provided and
            # identical in kind across all conditions — the KB material supplies content, not
            # the output shape. Recorded so comparative runs can attest the contract was fixed.
            _ss_tool = 'ui_analysis_report'  # By-Trap is the sole self-serve output (By-Issue retired).
            metadata['output_contract'] = f'harness-provided (self-serve): minimal instruction + {_ss_tool} schema; KB injected verbatim, no evaluation guidance'
        if _truncated:
            logger.error("[UITraps] Analysis returned with truncated output (max_tokens) — report is incomplete.")
        if _twopass_meta is not None:
            metadata['twopass'] = _twopass_meta
        # Apply the disposition gate ONCE to the source report (self-guards to v2-coached only) so the
        # markdown export, the statistics, and the returned report object all agree with the HTML — the
        # HTML formatter re-runs it on its escaped copy idempotently. Runs after the run-log counts are
        # unaffected (it changes coverage_status labels, not counts).
        try:
            from .formatters import _apply_disposition_gate
        except ImportError:
            from formatters import _apply_disposition_gate
        _apply_disposition_gate(report, _analysis_settings)
        markdown_report = format_report_as_markdown(report, user_context, kb_version=kb_version)
        # rev6 BY-TRAP report for new-KB / self-serve; the legacy formatter is the fallback for any
        # other lineage. The public entry escapes settings at the boundary.
        if (is_new_kb(kb_version) or _self_serve) and format_bytrap_report_as_html is not None:
            html_report = format_bytrap_report_as_html(report, user_context, analysis_settings=_analysis_settings)
        else:
            html_report = format_report_as_html(report, user_context, analysis_settings=_analysis_settings)
        statistics = get_report_statistics(report)

        # ── Run log (Phase 4) — one JSONL record per analysis; best-effort, never fatal ──
        try:
            # Self-serve records the sha of the RAW KB file on disk (the exact bytes injected,
            # pre-stripping) so the condition is reproducible from the file; other profiles use
            # the standard master/training hash.
            _kb_hash = self._raw_kb_file_sha(kb_version) if _self_serve else self._current_kb_hash(kb_version)
            metadata['kb_hash'] = _kb_hash
            # Count issues whenever an issues report was produced (new-KB or legacy synthesis).
            _n_issues = None
            _n_findings = sum(
                len(report.get(f, [])) for f in ('critical_issues', 'moderate_issues', 'minor_issues'))
            run_logger.log_run({
                "timestamp": metadata.get("timestamp"),
                "kb_version": kb_version,
                "kb_hash": _kb_hash,
                "mode": mode,
                "profile": profile,
                "report_style": report_style,
                "thorough_mode": bool(thorough_mode),
                "verbosity": verbosity,
                "pass1_model": pass1_model,
                "model": metadata.get("model"),
                "duration_seconds": metadata.get("duration_seconds"),
                "tokens": dict(_usage_total),
                "estimated_cost": metadata.get("estimated_cost"),
                "truncated": _truncated,
                "n_findings": _n_findings,
                "n_issues": _n_issues,
                "design_name": (user_context or {}).get("design_name"),
                "user_id": user_id,
                "twopass": _twopass_meta,
                # Per-pass breakdown (latency/stop_reason/input/output/cache_read/cost):
                # detection+adjudication for two-pass, the single pass otherwise.
                "passes": (_twopass_meta.get("passes") if isinstance(_twopass_meta, dict) and _twopass_meta.get("passes")
                           else ([_pass_metrics] if _pass_metrics else None)),
            })
        except Exception as _log_err:
            print(f"[UITraps] run-log skipped: {_log_err}")

        if _screen_tmp is not None:
            _screen_tmp.cleanup()
        return {
            "report": report,
            "metadata": metadata,
            "markdown": markdown_report,
            "html": html_report,
            "statistics": statistics,
            "status": "success"
        }

    def _screen_passes(self, plan: Dict[str, Any], **common) -> Dict[str, Any]:
        """Whole-flow pass + close-look passes in groups, run in parallel, merged into one raw
        Pass-1 report (src/screen_groups.py). `plan`: screens (paths, flow order), labels (or
        None), artifacts (the submitted images the screens were cut from, or None). The whole-flow
        pass must succeed; a failed group is left out (its screens are still covered by the
        whole-flow pass)."""
        from concurrent.futures import ThreadPoolExecutor
        screens, labels, artifacts = plan["screens"], plan.get("labels"), plan.get("artifacts")
        n = len(screens)
        _t0 = time.time()
        _clock = {"groups": {}}
        images = [self._load_image(p) for p in screens]
        groups = screen_groups.plan_groups(n)

        # The close-look passes start once the whole-flow pass has begun answering: by then the
        # knowledge base (the large, cached part of every pass's prompt) is cached, so they read it
        # from the cache instead of each writing it again (~4x cheaper on that part).
        started = threading.Event()
        _live_id = live_findings.CURRENT_ID.get()
        live_findings.set_screens(_live_id, n)

        def _flow():
            _CALL_STARTED.set(started)
            _a = time.time()
            try:
                if artifacts:
                    # Screens were cut out of artifacts: the whole-flow pass sees the artifacts as
                    # submitted, so a diagram's arrows and the order between artifacts are kept.
                    if len(artifacts) == 1:
                        return self._pass1(design_file=artifacts[0], **common)
                    side = FLOW_PASS_REDUCED_SIDE if len(artifacts) > FLOW_PASS_FULL_DETAIL_MAX else 1568
                    return self._pass1(design_file=artifacts[0], preloaded_images=build_multi_screen_blocks(
                        [self._load_image(p, max_side=side) for p in artifacts]), **common)
                flow_images = images if n <= FLOW_PASS_FULL_DETAIL_MAX else [
                    self._load_image(p, max_side=FLOW_PASS_REDUCED_SIDE) for p in screens]
                return self._pass1(design_file=screens[0],
                                   preloaded_images=build_multi_screen_blocks(flow_images, labels=labels), **common)
            finally:
                _clock["whole_flow_pass"] = round(time.time() - _a, 1)
                started.set()

        def _group(rng):
            a, b = rng
            blocks = build_multi_screen_blocks(images[a:b], labels=(labels[a:b] if labels else None),
                                               part_of=(a + 1, b, n))
            # Close looks feed live findings (screen numbers shifted to the whole flow's).
            if _live_id:
                live_findings.LIVE_TARGET.set((_live_id, a))
            _a = time.time()
            try:
                return self._pass1(design_file=screens[a], preloaded_images=blocks, **common)
            finally:
                _clock["groups"][f"screens {a + 1}-{b}"] = round(time.time() - _a, 1)

        ex = ThreadPoolExecutor(max_workers=1 + min(len(groups), screen_groups.MAX_PARALLEL_PASSES))
        try:
            f_flow = ex.submit(_flow)
            started.wait(timeout=90)
            _clock["wait_before_close_looks"] = round(time.time() - _t0, 1)
            # The whole-flow pass must succeed: if it already failed, don't start (and pay for) the
            # close looks — the analysis fails either way.
            if f_flow.done() and f_flow.exception() is not None:
                raise f_flow.exception()
            f_groups = [ex.submit(_group, g) for g in groups]
            try:
                flow_rep = f_flow.result()
            except BaseException:
                for f in f_groups:
                    f.cancel()          # close looks not yet started are not run (or billed)
                raise
            group_reps = []
            for g, fut in zip(groups, f_groups):
                try:
                    group_reps.append(fut.result())
                except Exception as e:
                    logger.warning("[UITraps] close-look pass for screens %d-%d failed: %s", g[0] + 1, g[1], e)
                    group_reps.append(None)
        finally:
            ex.shutdown(wait=True, cancel_futures=True)

        usages = [r.pop("_usage_last", None) for r in [flow_rep] + group_reps if isinstance(r, dict)]
        truncated = any(bool(r.pop("_truncated", False)) for r in [flow_rep] + group_reps if isinstance(r, dict))
        for r in group_reps:
            if isinstance(r, dict):
                r.pop("_pass_metrics", None)
        # Whole-flow findings point at artifact i → its copy after the screens in the crop list.
        flow_map = ((lambda i: n + min(max(i, 0), len(artifacts) - 1)) if artifacts
                    else (lambda i: min(max(i, 0), n - 1)))
        live_findings.set_phase(_live_id, "merging")
        _clock["passes_total"] = round(time.time() - _t0, 1)
        _tm = time.time()
        merged, merge_usage = screen_groups.merge_reports(
            self, flow_rep, flow_map, group_reps, [g[0] for g in groups], [g[1] - g[0] for g in groups])
        _clock["merge_duplicates"] = round(time.time() - _tm, 1)
        merged["_usage_last"] = _sum_usage(*usages, merge_usage)
        if truncated:
            merged["_truncated"] = True
        merged["_screen_passes"]["groups_failed"] = sum(1 for r in group_reps if r is None)
        merged["_screen_passes"]["step_seconds"] = _clock
        return merged

    def _crop_findings_regions(self, findings, image_paths) -> None:
        """Crop every finding's regions[] against the screen each box names (0-based
        screen_index) and attach the base64 PNG to that region entry as region['image_b64'].
        `image_paths` is a list of screen paths (index 0 = first/only screen). Screens are opened
        once and reused across all findings/boxes."""
        try:
            from PIL import Image
        except Exception as e:
            print(f"[UITraps] Region crop unavailable: {e}")
            return
        cache: Dict[int, Any] = {}
        def _screen(idx):
            if idx not in cache:
                cache[idx] = None
                if 0 <= idx < len(image_paths):
                    try:
                        im = Image.open(image_paths[idx])
                        cache[idx] = (im, im.size[0], im.size[1])
                    except Exception as e:
                        print(f"[UITraps] screen {idx} unavailable for crop: {e}")
            return cache[idx]
        try:
            for f in findings:
                if not isinstance(f, dict):
                    continue
                for region in (f.get('regions') or []):
                    if not isinstance(region, dict):
                        continue
                    try:
                        idx = int(region.get('screen_index', 0) or 0)
                    except (TypeError, ValueError):
                        idx = 0
                    got = _screen(idx)
                    if not got:
                        continue
                    b64 = self._crop_one_region(got[0], got[1], got[2], region)
                    if b64:
                        region['image_b64'] = b64
        finally:
            for v in cache.values():
                if v:
                    try:
                        v[0].close()
                    except Exception:
                        pass

    def _crop_issue_regions(self, report: Dict[str, Any], image_paths) -> None:
        """By-Trap: crop each finding's regions[] (across all severities). `image_paths` may be a
        single path (single-screen) or a list of screen paths (multi-screen flow)."""
        if isinstance(image_paths, str):
            image_paths = [image_paths]
        findings = []
        for severity in ('critical_issues', 'moderate_issues', 'minor_issues'):
            findings += [f for f in (report.get(severity) or []) if isinstance(f, dict)]
        self._crop_findings_regions(findings, image_paths)

    def _crop_one_region(self, img, img_w, img_h, region) -> Optional[str]:
        """Crop a single normalized region (15% padding, clamped) → base64 PNG, or None."""
        import io
        try:
            x = max(0.0, min(1.0, float(region.get('x', 0))))
            y = max(0.0, min(1.0, float(region.get('y', 0))))
            w = max(0.01, min(1.0 - x, float(region.get('width', 0))))
            h = max(0.01, min(1.0 - y, float(region.get('height', 0))))
            pad_x, pad_y = w * 0.15, h * 0.15
            x1, y1 = max(0, int((x - pad_x) * img_w)), max(0, int((y - pad_y) * img_h))
            x2, y2 = min(img_w, int((x + w + pad_x) * img_w)), min(img_h, int((y + h + pad_y) * img_h))
            if x2 > x1 and y2 > y1:
                crop = img.crop((x1, y1, x2, y2))
                # Skip near-blank crops — a uniform dark/empty region (e.g. a coordinate over
                # a plain hero background) renders as a black box that adds no visual evidence.
                try:
                    lo, hi = crop.convert("L").getextrema()
                    if (hi - lo) < 12:
                        return None
                except Exception:
                    pass
                buf = io.BytesIO()
                crop.save(buf, format='PNG', optimize=True)
                return base64.standard_b64encode(buf.getvalue()).decode('utf-8')
        except Exception as crop_err:
            print(f"[UITraps] Region crop skipped: {crop_err}")
        return None

    def _fill_selfserve_trap_tenets(self, report: Dict[str, Any], kb_version: str = None) -> None:
        """Self-serve BY-TRAP: the bare KB-only schema does not require `tenet`, but the by-trap
        formatter needs it for each finding's pill. Derive a missing/blank tenet from the trap
        name (the coached formatters get it from the model), using the version's OWN taxonomy —
        v1 findings get v1 Tenets (the frozen v1.0 card-deck map), not the v2 table. Fills only
        when absent; leaves any tenet the model did provide untouched. Tolerates non-dict findings."""
        try:
            from .formatters import _tenet_for
        except ImportError:
            from formatters import _tenet_for
        for _sev in ('critical_issues', 'moderate_issues', 'minor_issues'):
            for _f in (report.get(_sev) or []):
                if isinstance(_f, dict) and not (_f.get('tenet') or '').strip():
                    _t = _tenet_for(_f.get('trap_name', ''), version=kb_version)
                    if _t:
                        _f['tenet'] = _t

    def _derive_selfserve_trap_coverage(self, report: Dict[str, Any], kb_version: str) -> None:
        """By-Trap self-serve coverage: coverage = every trap in the KB's set NOT named in a
        critical/moderate/minor finding. ALWAYS replaces any coverage the model
        emitted (the KB-only condition is never shown coverage vocabulary). Marked not_present
        ('Did not find')."""
        try:
            from .schema import _valid_trap_names
        except ImportError:
            from schema import _valid_trap_names
        _nz = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())
        reported = set()
        for _arr in ('critical_issues', 'moderate_issues', 'minor_issues'):
            for f in report.get(_arr, []):
                if isinstance(f, dict) and f.get('trap_name'):
                    reported.add(_nz(f['trap_name']))
        all_traps = _valid_trap_names(kb_version) or []
        # Emit BOTH coverage vocabularies so the entry renders correctly regardless of the KB
        # lineage the legacy formatter branches on: new-KB reads `coverage_status`, legacy
        # (v1/v2) reads the `testable` boolean. testable=True ⇒ "evaluated, not present".
        report["traps_checked_not_found"] = [
            {"trap_name": name, "coverage_status": "not_present", "testable": True}
            for name in all_traps if _nz(name) not in reported
        ]

    def _raw_kb_file_sha(self, kb_version: str) -> Optional[str]:
        """sha256 of the RAW KB file on disk for this version (the exact bytes, pre-stripping).
        Used by the self-serve profile so the condition is reproducible from the file itself."""
        try:
            try:
                from .knowledge_base import _KB_PATHS
            except ImportError:
                from knowledge_base import _KB_PATHS
            p = _KB_PATHS.get(kb_version)
            if p and p.exists():
                return hashlib.sha256(p.read_bytes()).hexdigest()
        except Exception:
            pass
        return None

    def _current_kb_hash(self, kb_version: str) -> Optional[str]:
        """sha256 of the KB the run used — the master file for new KBs (matches the pack
        manifest's master_sha256), else the loaded training content for legacy versions."""
        try:
            if is_new_kb(kb_version):
                return pack_generator.master_hash(kb_version)
        except Exception:
            pass
        try:
            from .prompts import load_training_content
        except ImportError:
            from prompts import load_training_content
        try:
            return hashlib.sha256(load_training_content(version=kb_version).encode("utf-8")).hexdigest()
        except Exception:
            return None

    def analyze_flow_diagram(
        self,
        frames: List[Dict],
        user_context: Dict[str, str],
        timeout: int = 120,
        kb_version: str = "v2",
        verbosity: str = "standard",
        pass1_model: Optional[str] = None,
        profile: str = "default",
        report_style: str = "trap",
        mode: str = "single",
        chat_context: Optional[str] = None,
        page_context: Optional[Dict[str, Any]] = None,
        total_frames: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Analyze Figma frames as ONE cross-screen flow — full parity with the image path.

        The exported frames (already capped/ordered by the caller) are handed to analyze_design
        as a single multi-screen artifact (design_file + additional_design_files), so the whole
        flow goes to the model in ONE call with [SCREEN i] labels and the model reasons across
        screens (KB G7) exactly as a multi-screenshot run does — NOT N stitched per-frame
        reports. This delegates to the shared evaluation engine, so every config axis is honored
        identically: profile (coaching lock: v1 → self-serve, so no deprecation-guard trip),
        mode (one-pass via _pass1 vs two-pass via _twopass), verbosity, model, chat/page
        context, the MAX_FLOW_SCREENS
        ceiling, and the rev6 renderer. There is no flow-specific prompt, schema, pass structure,
        text-injected flow context, or formatter — the previous per-frame-loop + separate
        flow-pass + _merge_reports + legacy-enrichment architecture is retired.
        """
        valid_frames = [f for f in frames if f.get('image_path')]
        if not valid_frames:
            raise ValueError("No exportable frames found")
        _paths = [f['image_path'] for f in valid_frames]
        # Truncate-with-notice: the caller exports/passes only the first MAX_FLOW_SCREENS frames
        # (Figma document order). When the source file had more, disclose BOTH counts in the
        # report so a trap that lived on an un-analyzed frame reads as a truncation artifact, not
        # a KB miss. total_frames is the full pre-truncation count (analyze_figma_file.total_frames).
        _analyzed = len(valid_frames)
        _frame_notice = skipped_notice(_analyzed, total_frames, "frame")
        return self.analyze_design(
            design_file=_paths[0],
            additional_design_files=_paths[1:],
            user_context=user_context,
            timeout=timeout,
            chat_context=chat_context,
            page_context=page_context,
            kb_version=kb_version,
            verbosity=verbosity,
            pass1_model=pass1_model,
            report_style=report_style,
            mode=mode,
            profile=profile,
            frame_notice=_frame_notice,
        )

    def _create_message(self, **kwargs):
        """Call the Messages API, STREAMING when the requested max_tokens is large.

        Streaming keeps the connection active so a long generation can't trip the idle timeout and
        force an SDK retry that re-runs the whole attempt. `stream().get_final_message()` returns the
        same Message object `create()` would, so callers read `.content`/`.stop_reason`/`.usage`
        unchanged. Falls back to `create()` when max_tokens is small, when the client's `stream` is
        not a real context manager (e.g. a test Mock), or if streaming rejects a kwarg — so behaviour
        (and the create-mocking test suite) degrades safely to the previous path.
        """
        # Rewrite disabled-thinking / forced-tool-choice for current-generation models (no-op otherwise).
        kwargs = _normalize_for_model(kwargs)
        if kwargs.get("max_tokens", 0) >= _STREAM_MIN_TOKENS:
            _stream = getattr(self.client.messages, "stream", None)
            if callable(_stream):
                # Guard ONLY the construction + capability probe. Once we've decided to stream, a
                # failure inside get_final_message() must propagate — NOT fall through to create(),
                # which would re-run the whole (multi-minute, billed) generation.
                _cm = None
                try:
                    _cm = _stream(**kwargs)
                    # Real SDK yields a context manager; a bare Mock's type has no __enter__, so
                    # tests (and a stream() that rejects a kwarg) fall through to create().
                    _streamable = getattr(type(_cm), "__enter__", None) is not None
                except (TypeError, AttributeError):
                    _streamable = False
                if _streamable:
                    with _cm as _s:
                        _started = _CALL_STARTED.get()
                        _live = live_findings.LIVE_TARGET.get()
                        if _live is not None:
                            # Live findings (src/live_findings.py): read the answer as it is
                            # written and record each finding as soon as it is complete. Display
                            # only — the final message (and the report) is unchanged.
                            _pid, _offset = _live
                            _parser = None
                            for _event in _s:
                                if _started is not None and not _started.is_set():
                                    _started.set()
                                try:
                                    _et = getattr(_event, "type", None)
                                    if _et == "content_block_start":
                                        _blk = getattr(_event, "content_block", None)
                                        _parser = (live_findings.FindingsStreamParser()
                                                   if getattr(_blk, "type", None) == "tool_use" else None)
                                    elif _et == "content_block_delta" and _parser is not None:
                                        _d = getattr(_event, "delta", None)
                                        if getattr(_d, "type", None) == "input_json_delta":
                                            for _bucket, _item in _parser.feed(getattr(_d, "partial_json", "") or ""):
                                                live_findings.add_finding(_pid, _bucket, _item, _offset)
                                except Exception:
                                    _parser = None   # never let the preview affect the analysis
                        elif _started is not None:
                            for _event in _s:      # first event = the prompt has been read
                                break
                            _started.set()
                        return _s.get_final_message()
        try:
            return self.client.messages.create(**kwargs)
        finally:
            _started = _CALL_STARTED.get()
            if _started is not None:
                _started.set()

    def _pass1(
        self,
        design_file: str,
        user_context: Dict[str, str],
        timeout: int = 120,
        kb_version: str = "v2",
        verbosity: str = "standard",
        pass1_model: Optional[str] = None,
        chat_context: Optional[str] = None,
        page_context: Optional[Dict[str, Any]] = None,
        preloaded_image: Optional[Dict[str, Any]] = None,
        preloaded_images: Optional[list] = None,
        max_tokens_override: Optional[int] = None,
        system_prompt_override: Optional[list] = None,
        extra_user_blocks: Optional[list] = None,
        report_style: str = "trap",
        profile: str = "default",
    ) -> Dict[str, Any]:
        """Run Pass 1 visual analysis and return the raw report dict.

        preloaded_images (multi-screen flow): a pre-built content list of interleaved SCREEN
        labels + image blocks (see prompts.build_multi_screen_blocks). When provided it takes
        precedence over preloaded_image / design_file and all screens go to the model in ONE call.

        Emits the per-trap report (ui_analysis_report tool); By-Issue rendering is retired.

        system_prompt_override / extra_user_blocks let twopass mode reuse this call's
        parse+normalize machinery for its adjudication pass: the system prompt carries
        the sliced packs (core + flagged chunks) and the extra blocks carry the Pass-1
        candidate list."""
        _model_map = {"opus": getattr(self, "opus_model", self.model), "sonnet": getattr(self, "sonnet_model", self.model), "haiku": self.enrich_model}
        effective_model = _model_map.get(pass1_model or "", self.model)
        # Multi-screen (flow) analysis sends N screens in ONE call; count them for the output
        # ceiling and for build_system_prompt's multi-screen note (screen_index reinforcement).
        _n_screens = (sum(1 for b in preloaded_images if isinstance(b, dict) and b.get("type") == "image")
                      if preloaded_images else 1)
        # New-KB single mode does the whole analysis in this one call, so its output ceiling
        # must clear the KB's ≥8,000-token floor — truncation drops the coverage section and
        # can cut off adjudication (a run error, not a formatting artifact). Legacy v1/v2 keep
        # their prior caps (Pass 2 rewrites their final report). Thorough sub-calls pass an
        # explicit override and are unaffected.
        if max_tokens_override:
            pass1_max_tokens = max_tokens_override
        elif is_new_kb(kb_version) or profile == "self-serve":
            # COMPLETENESS OVER SPEED (author-ruled): a truncated report is an incomplete
            # evaluation = a reliability failure, so give the KB report a HIGH ceiling a full report
            # (all findings + coverage + Emergent Patterns + disposition index) never reaches.
            # max_tokens is a CEILING, not a target — a short report stops early, so raising it costs
            # nothing except letting a long report complete (accepted: slower/costlier when it does).
            # Stays ≥ _STREAM_MIN_TOKENS so it streams; scales with screen count for multi-screen.
            # Ceilings carry ~30% headroom for the Opus-4.7/Sonnet-5 tokenizer (more output tokens per report).
            pass1_max_tokens = min(31000 + max(0, _n_screens - 1) * 5200, 42000)
        else:
            # Legacy By-Issue ceiling. Raised from 4000/6500: current-gen models always run thinking
            # (it can't be disabled), and those tokens share this budget, so the old caps risked
            # truncating the report. max_tokens is a ceiling — a short report still stops early.
            pass1_max_tokens = 9000 if verbosity == "brief" else 12000

        _self_serve = (profile == "self-serve")

        if system_prompt_override is not None:
            system_prompt = system_prompt_override
        else:
            system_prompt = build_system_prompt(
                use_caching=self.use_caching, version=kb_version, image_count=_n_screens,
                report_style=report_style, profile=profile,
            )

        # NOTE: page_context is passed by KEYWORD below. It was previously passed positionally
        # as the 3rd arg, which binds to build_user_message's `image_data_list` slot — a latent
        # bug (benign only because page_context was None on this path).
        if preloaded_images is not None:
            # Multi-screen flow: labeled SCREEN blocks + images already built upstream.
            user_message = build_user_message(
                user_context, image_data_list=preloaded_images, page_context=page_context,
                verbosity=verbosity, version=kb_version, profile=profile,
            )
        else:
            if preloaded_image is not None:
                image_data = preloaded_image
            else:
                if is_figma_url(design_file):
                    raise NotImplementedError(
                        "Figma URL support requires additional implementation. "
                        "Please export your Figma design as PNG/JPG and upload the image file."
                    )
                image_data = self._load_image(design_file)
            user_message = build_user_message(
                user_context, image_data, page_context=page_context, verbosity=verbosity,
                version=kb_version, profile=profile,
            )

        if chat_context and chat_context.strip():
            context_block = {
                "type": "text",
                "text": (
                    "CRITICAL OVERRIDE — UPDATED CONTEXT FROM USER:\n"
                    "The user has provided corrections or clarifications in a prior conversation. "
                    "These corrections OVERRIDE any conflicting values in the structured context "
                    "that follows (users, tasks, format, etc.). "
                    "If the user corrected the user group, tasks, or any other context field, "
                    "use their corrected values and DISREGARD the original values below.\n\n"
                    f"{chat_context.strip()}\n\n"
                    "--- END OF USER CORRECTIONS — use these when analyzing ---\n"
                )
            }
            user_message = [context_block] + list(user_message)

        if extra_user_blocks:
            user_message = list(extra_user_blocks) + list(user_message)

        # self_serve here means By-Trap KB-only: the BARE per-trap schema (no enums, no
        # guidance). Default keeps the full trap schema.
        schema = get_ui_analysis_schema(version=kb_version, self_serve=_self_serve)
        tool_name = "ui_analysis_report"
        tool_desc = "Submit the complete UI Tenets & Traps analysis report"
        _t_call = time.time()
        try:
            response = self._create_message(
                model=effective_model,
                max_tokens=pass1_max_tokens,
                thinking={"type": "disabled"},   # Sonnet 5/Opus 4.8 reject sampling params; keep thinking off for deterministic structured output
                system=system_prompt,
                messages=[{"role": "user", "content": user_message}],
                tools=[{
                    "name": tool_name,
                    "description": tool_desc,
                    "input_schema": schema
                }],
                tool_choice={"type": "tool", "name": tool_name},
                # Give a heavy generation room to finish in one attempt rather than timing out
                # mid-stream and burning retries; honor a caller that explicitly asked for more.
                timeout=max(timeout or 0, _ANALYSIS_API_TIMEOUT_S),
            )
        except Exception as e:
            raise Exception(f"Claude API call failed: {e}")
        _pass_latency_s = round(time.time() - _t_call, 2)  # wall-clock incl. any SDK retries

        if getattr(response, "stop_reason", None) == "max_tokens":
            logger.error(
                "[UITraps] Pass-1 hit max_tokens (%s) — output truncated. This is a RUN ERROR: "
                "the report (coverage notes, and possibly adjudication) is incomplete.",
                pass1_max_tokens,
            )
            print(f"[UITraps][RUN ERROR] Pass-1 truncated at max_tokens={pass1_max_tokens}")

        try:
            tool_use_block = next(
                (block for block in response.content if block.type == "tool_use"), None
            )
            if not tool_use_block:
                # No tool call (rare with the current-gen "auto" nudge) — recover from the first text
                # block, skipping any leading thinking block. New-KB reports are JSON dicts; the legacy
                # By-Issue text format is handled by parse_claude_response.
                _text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), "")
                try:
                    report = json.loads(_text)
                except (ValueError, TypeError):
                    report = parse_claude_response(_text)
            else:
                report = tool_use_block.input
                # Truncation (stop_reason == max_tokens) can return a PARTIAL dict missing later
                # required fields. Coerce missing keys to safe defaults instead of raising — the
                # by-issue path already tolerates this, and the _truncated banner marks the report
                # incomplete downstream, so we degrade gracefully rather than 500 on exactly the
                # runs that hit the length ceiling.
                for field in ['summary_headline', 'summary_narrative']:
                    report.setdefault(field, '')
                for field in ['critical_issues', 'moderate_issues', 'minor_issues']:
                    report.setdefault(field, [])
                if not isinstance(report.get('summary_headline'), str):
                    report['summary_headline'] = ''
                if not isinstance(report.get('summary_narrative'), str):
                    report['summary_narrative'] = ''
                for issue_field in ['critical_issues', 'moderate_issues', 'minor_issues']:
                    val = report.get(issue_field)
                    if isinstance(val, str):
                        # Claude sometimes JSON-encodes array fields as strings.
                        # Try json.loads first, then ast.literal_eval as fallback.
                        parsed = None
                        try:
                            parsed = json.loads(val)
                        except (json.JSONDecodeError, ValueError):
                            try:
                                parsed = ast.literal_eval(val)
                            except (ValueError, SyntaxError):
                                logger.warning(
                                    f"Could not parse {issue_field} as JSON or literal; "
                                    f"treating as empty. First 300 chars: {val[:300]!r}"
                                )
                        report[issue_field] = parsed if isinstance(parsed, list) else []
                    elif not isinstance(val, list):
                        report[issue_field] = []
                for opt_field in ['positive_observations', 'potential_issues',
                                  'traps_checked_not_found', 'flagged_for_human_review',
                                  'incomplete_flow_findings']:
                    val = report.get(opt_field)
                    if isinstance(val, str):
                        parsed = None
                        try:
                            parsed = json.loads(val)
                        except (json.JSONDecodeError, ValueError):
                            try:
                                parsed = ast.literal_eval(val)
                            except (ValueError, SyntaxError):
                                pass
                        report[opt_field] = parsed if isinstance(parsed, list) else []
                    elif not isinstance(val, list):
                        report[opt_field] = []
        except Exception as e:
            raise ValueError(
                f"Failed to parse Claude's response: {e}\n\nResponse content: {response.content}"
            )

        _u = _usage_from_response(response, effective_model)
        if _u:
            report["_usage_last"] = _u
        _stop = getattr(response, "stop_reason", None)
        if _stop == "max_tokens":
            # Surface truncation to the caller — the report is incomplete, not a clean success.
            report["_truncated"] = True
        # Per-pass metrics (latency + stop_reason + token breakdown incl. cache_read) for the
        # run log — completes the per-pass logging spec. Caller (_twopass / analyze_design) reads it.
        report["_pass_metrics"] = {
            "latency_s": _pass_latency_s,
            "stop_reason": _stop,
            "model": effective_model,
            **({} if not _u else {k: _u.get(k) for k in ("input", "output", "cache_read", "cache_creation", "cost")}),
        }
        return report

    def _twopass(
        self,
        design_file: str,
        user_context: Dict[str, str],
        timeout: int = 120,
        kb_version: str = "v2",
        verbosity: str = "standard",
        pass1_model: Optional[str] = None,
        chat_context: Optional[str] = None,
        page_context: Optional[Dict[str, Any]] = None,
        preloaded_image: Optional[Dict[str, Any]] = None,
        preloaded_images: Optional[list] = None,
        report_style: str = "trap",
        profile: str = "default",
    ) -> Dict[str, Any]:
        """
        Two-pass analysis for the new (v2-lineage) KBs.

        preloaded_images (multi-screen flow): interleaved SCREEN-labeled image blocks sent to
        BOTH passes in one call each; takes precedence over preloaded_image / design_file.

        Pass 1 (detection): the whole master's detection procedures are injected and the
        model emits a recall-oriented candidate list — no adjudication. We match those
        candidates against the manifest (tolerantly), load the full chunk for each matched
        trap, and hand only those chunks + the always-loaded core pack to Pass 2.

        Pass 2 (adjudication): reuses _pass1's call/parse/normalize machinery, but with the
        sliced KB in the system prompt and the Pass-1 candidate list in the user turn, so
        every candidate is confirmed/dismissed/reclassified with full definitions and the
        coverage pass runs over all traps.

        The staleness guard (pack_generator.ensure_current) regenerates the packs if the
        master hash has moved — twopass never runs against stale packs.
        """
        if not is_new_kb(kb_version):
            raise ValueError(
                f"two-pass mode is only supported for new KBs (v1.1, v2); got {kb_version!r}"
            )

        # Staleness guard: regenerate derived packs if the master changed. Automatic swap.
        manifest = pack_generator.ensure_current(kb_version)

        # Load the artifact once and reuse across both passes. Multi-screen flow: the labeled
        # SCREEN blocks (image_data_list) are the artifact; image_data stays None.
        image_data = None
        _n_screens = 1
        if preloaded_images is not None:
            _n_screens = sum(1 for b in preloaded_images if isinstance(b, dict) and b.get("type") == "image")
        elif preloaded_image is not None:
            image_data = preloaded_image
        elif is_figma_url(design_file):
            raise NotImplementedError(
                "Figma URL support requires additional implementation. "
                "Please export your Figma design as PNG/JPG and upload the image file."
            )
        else:
            image_data = self._load_image(design_file)

        _model_map = {"opus": getattr(self, "opus_model", self.model), "sonnet": getattr(self, "sonnet_model", self.model), "haiku": self.enrich_model}
        effective_model = _model_map.get(pass1_model or "", self.model)

        # ── Pass 1: detection (candidate list, no tool) ─────────────────────────
        detection_system = build_system_prompt(
            use_caching=self.use_caching, version=kb_version, image_count=_n_screens,
            training_override=pack_generator.load_pack(kb_version, "pass1"), mode="detect",
        )
        # page_context passed by KEYWORD (was positionally in the image_data_list slot — a bug).
        if preloaded_images is not None:
            detection_user = build_user_message(
                user_context, image_data_list=preloaded_images, page_context=page_context,
                verbosity=verbosity, version=kb_version, mode="detect",
            )
        else:
            detection_user = build_user_message(
                user_context, image_data, page_context=page_context,
                verbosity=verbosity, version=kb_version, mode="detect",
            )
        if chat_context and chat_context.strip():
            detection_user = [{
                "type": "text",
                "text": (
                    "CRITICAL OVERRIDE — UPDATED CONTEXT FROM USER:\n"
                    f"{chat_context.strip()}\n\n"
                    "--- END OF USER CORRECTIONS — use these when scanning ---\n"
                )
            }] + list(detection_user)

        # A truncated candidate list loses recall. Scale the ceiling with screen count — a
        # multi-screen flow surfaces candidates on every screen, so a fixed 4000 would clip the
        # tail (and the tail is exactly the cross-screen traps this rebuild exists to catch).
        _detection_max_tokens = min(10500 + max(0, _n_screens - 1) * 2600, 21000)  # ~30% headroom for the new tokenizer
        _t_det = time.time()
        try:
            det_response = self._create_message(
                model=effective_model,
                max_tokens=_detection_max_tokens,
                thinking={"type": "disabled"},   # Sonnet 5/Opus 4.8 reject sampling params
                system=detection_system,
                messages=[{"role": "user", "content": detection_user}],
                timeout=max(timeout or 0, _ANALYSIS_API_TIMEOUT_S),
            )
        except Exception as e:
            raise Exception(f"Claude API call failed (detection pass): {e}")
        _det_latency_s = round(time.time() - _t_det, 2)
        _det_stop = getattr(det_response, "stop_reason", None)

        if _det_stop == "max_tokens":
            print(f"[UITraps][twopass][RUN ERROR] Detection pass truncated at max_tokens={_detection_max_tokens} — candidate list may be incomplete (lost recall)")

        raw_candidates = "".join(
            b.text for b in det_response.content if getattr(b, "type", None) == "text"
        )
        det_usage = _usage_from_response(det_response, effective_model)

        # ── Match candidates → flagged traps → load their chunks ────────────────
        matched, unmatched = pack_generator.match_candidates(raw_candidates, manifest)
        print(f"[UITraps][twopass] detection surfaced {len(matched)} matched trap(s), "
              f"{len(unmatched)} unmatched line(s)")
        if unmatched:
            # Surface, never silently drop — the KB Claude's "no silent caps" rule.
            print(f"[UITraps][twopass] unmatched candidate lines: {unmatched[:20]}")

        chunks_text = pack_generator.load_chunks(kb_version, matched, manifest=manifest) if matched else ""
        if matched and not chunks_text.strip():
            print("[UITraps][twopass][RUN ERROR] candidates matched but no chunk text loaded — "
                  "adjudication will run on the core pack only")
        core_pack = pack_generator.load_pack(kb_version, "pass2")

        # ── Pass-1 candidates for the adjudication turn ──────────────────────────
        # Forward the detection pass's RAW output verbatim, not just the matched names: it
        # carries each candidate's screen/element/condition observation (context the
        # adjudicator would otherwise re-derive) and preserves any candidate whose name did
        # not normalize to a canonical trap, so nothing is silently dropped. The note tells
        # the adjudicator which traps arrived with full definitions loaded.
        raw_block = raw_candidates.strip() or "(the detection pass returned no candidate lines)"
        if matched:
            loaded_note = "Full definitions are loaded below for these matched traps: " + ", ".join(matched) + "."
        else:
            loaded_note = "No candidate matched a canonical trap name; adjudicate from the core pack."
        candidate_block = {
            "type": "text",
            "text": (
                "PASS-1 CANDIDATES (raw detection output) — a recall-oriented starting list, "
                "NOT confirmed findings. Each line is one observed candidate in the form "
                "TRAP | screen | element | condition. For EACH candidate, run its full "
                "detection procedure and adjudication rules and decide where it belongs: an "
                "Issue, a Worth-a-closer-look entry, or a Coverage note. Then run the coverage "
                "pass over EVERY remaining trap in the framework — the candidate list is a "
                "floor for recall, not a ceiling.\n\n"
                f"{raw_block}\n\n--- END CANDIDATES ---\n"
                f"{loaded_note}\n"
            ),
        }

        # ── Pass 2: adjudication (reuse _pass1 machinery, sliced KB) ─────────────
        # core_pack is the stable cached prefix; the variable flagged-trap chunks go in the
        # uncached extra_training slot so the core pack keeps hitting cache across runs.
        adjudication_system = build_system_prompt(
            use_caching=self.use_caching, version=kb_version, image_count=_n_screens,
            training_override=core_pack,
            extra_training=(chunks_text if chunks_text.strip() else None),
            mode="report", report_style=report_style, profile=profile,
        )
        report = self._pass1(
            design_file=design_file,
            user_context=user_context,
            timeout=timeout,
            kb_version=kb_version,
            verbosity=verbosity,
            pass1_model=pass1_model,
            report_style=report_style,
            chat_context=chat_context,
            page_context=page_context,
            preloaded_image=image_data,
            preloaded_images=preloaded_images,
            system_prompt_override=adjudication_system,
            extra_user_blocks=[candidate_block],
        )

        # Per-pass metrics for the run log — latency / stop_reason / token breakdown incl.
        # cache_read — completing the per-pass logging spec. Capture the adjudication usage
        # BEFORE folding it into the combined total below.
        _adj_metrics = report.pop("_pass_metrics", {}) or {}
        _adj_usage = report.get("_usage_last")
        report["_usage_last"] = _sum_usage(det_usage, _adj_usage)

        _det_pass = {"pass": "detection", "latency_s": _det_latency_s, "stop_reason": _det_stop,
                     "model": effective_model, "max_tokens": _detection_max_tokens}
        for _k in ("input", "output", "cache_read", "cache_creation", "cost"):
            _det_pass[_k] = (det_usage or {}).get(_k)
        _adj_pass = {"pass": "adjudication"}
        for _k in ("latency_s", "stop_reason", "model", "input", "output", "cache_read", "cache_creation", "cost"):
            _adj_pass[_k] = _adj_metrics.get(_k)

        report["_twopass_meta"] = {
            "candidates_matched": matched,
            "candidates_unmatched": unmatched,
            "chunks_loaded": len(matched),
            "kb_master_sha256": manifest.get("master_sha256"),
            "passes": [_det_pass, _adj_pass],
        }
        # A truncated detection pass drops candidates (lost recall) — surface it as an
        # incomplete run just like an adjudication truncation.
        if _det_stop == "max_tokens":
            report["_truncated"] = True
        return report

    def _enrich_report(self, pass1_report: Dict[str, Any], timeout: int = 120, kb_version: str = "v2", verbosity: str = "standard") -> Dict[str, Any]:
        """
        Pass 2: Enrich Pass 1 findings using full book sections for found traps.

        Extracts the relevant book sections for each trap identified in Pass 1,
        then calls Claude to rewrite the problem descriptions and recommendations
        with richer, more educational content.

        Args:
            pass1_report: Structured report from Pass 1 detection
            timeout: API call timeout in seconds

        Returns:
            Enriched report (same schema as Pass 1, with enhanced text fields).
            Falls back to pass1_report unchanged if no traps were found.
        """
        # New-KB (v2-lineage) versions are self-instructing and use the new output
        # vocabulary (Confirmed/Probable/Flagged, coverage_status). The legacy Pass-2
        # enrichment prompt speaks the old vocabulary (high/medium/low, testable) and
        # would conflict with the new schema, so skip enrichment — Pass 1 output stands.
        if is_new_kb(kb_version):
            print(f"[UITraps] Pass 2 enrichment skipped for new KB ({kb_version}) — Pass 1 output is authoritative")
            return pass1_report

        # Collect trap names found in Pass 1
        found_trap_names = collect_found_trap_names(pass1_report)

        # If nothing was found, no enrichment needed
        if not found_trap_names:
            return pass1_report

        # Load structured knowledge base chunks for the found traps
        knowledge_chunks = get_chunks_for_traps(found_trap_names, version=kb_version) or None
        if knowledge_chunks:
            print(f"[UITraps] Pass 2: loaded {kb_version} KB chunks for {len(found_trap_names)} trap(s)")

        # Fall back to extracted book sections if KB chunks unavailable
        trap_sections = {} if knowledge_chunks else extract_trap_sections(found_trap_names)

        # Only fetch book illustration images when KB text chunks are unavailable —
        # images are redundant and expensive (input tokens) when text chunks already
        # supply the same knowledge for enrichment.
        if not knowledge_chunks:
            trap_images = extract_trap_images(found_trap_names, version=kb_version)
            if kb_version == "v1":
                trap_images = {k: v[:1] for k, v in trap_images.items()}
            if trap_images:
                n_imgs = sum(len(v) for v in trap_images.values())
                print(f"[UITraps] Pass 2: including {n_imgs} book illustration(s) for {len(trap_images)} trap(s)")
        else:
            trap_images = {}
            print(f"[UITraps] Pass 2: skipping book images — KB text chunks sufficient")

        # Build Pass 2 prompts
        system_prompt = build_enrichment_system_prompt()
        user_message = build_enrichment_user_message(
            pass1_report, trap_sections, trap_images, knowledge_chunks=knowledge_chunks, verbosity=verbosity
        )
        schema = get_ui_analysis_schema()

        print(f"[UITraps] Pass 2: enriching {len(found_trap_names)} trap(s): {', '.join(found_trap_names)}")

        pass2_max_tokens = 2200 if verbosity == "brief" else 3500
        response = self._create_message(
            model=self.enrich_model,
            max_tokens=pass2_max_tokens,
            temperature=0,
            system=system_prompt,
            messages=[{"role": "user", "content": user_message}],
            tools=[
                {
                    "name": "ui_analysis_report",
                    "description": "Submit the enriched UI Tenets & Traps analysis report",
                    "input_schema": schema
                }
            ],
            tool_choice={"type": "tool", "name": "ui_analysis_report"},
            timeout=max(timeout or 0, _ANALYSIS_API_TIMEOUT_S),
        )

        # Parse enriched report
        tool_use_block = next(
            (block for block in response.content if block.type == "tool_use"),
            None
        )

        if not tool_use_block:
            print("[UITraps] Pass 2: no tool use block in response, using Pass 1 report")
            return pass1_report

        enriched = tool_use_block.input

        # Always restore traps_checked_not_found from Pass 1 — Pass 2 regenerates
        # this field with all testable:true, overwriting the correct testable:false
        # values set by Pass 1 based on the detectability rules.
        enriched['traps_checked_not_found'] = pass1_report.get('traps_checked_not_found', [])

        # Preserve other Pass 1 fields that Pass 2 might omit
        for field in (
            "critical_issues", "moderate_issues", "minor_issues",
            "potential_issues", "bugs_detected",
            "incomplete_flow_findings", "flagged_for_human_review",
        ):
            if field in pass1_report and field not in enriched:
                enriched[field] = pass1_report[field]



        print(f"[UITraps] Pass 2: enrichment complete ({response.usage.input_tokens} input tokens)")
        _u = _usage_from_response(response, self.enrich_model)
        if _u:
            enriched["_usage_last"] = _u
        return enriched

    def _normalize_report_completeness(self, report: Dict[str, Any], kb_version: str = "v2") -> None:
        """
        Make v1 and v2 reports structurally symmetric. Mutates report in place.

        Two model-output gaps that this fixes:
        1. `traps_checked_not_found` sometimes ships with items missing the
           `testable` flag, missing a `reason`, or not covering every trap in
           the version's canonical list. We backfill every non-confirmed trap
           with the right testable flag and a default reason when needed.
        2. `traps_checked_not_found` entries are normalised here to ensure
           were confirmed. We synthesize a single fallback user_issue from the
           confirmed traps in that case so the section always renders.
        """
        # New-KB versions own coverage via the G4 `coverage_status` labels the model
        # emits directly. The legacy testable-based rebuild below would clobber them.
        if is_new_kb(kb_version):
            if not isinstance(report.get("traps_checked_not_found"), list):
                report["traps_checked_not_found"] = []
            return

        try:
            from .prompts import _TRAP_NAMES_V1, _TRAP_NAMES_V2
            from .formatters import _normalize_trap_name
        except ImportError:
            from prompts import _TRAP_NAMES_V1, _TRAP_NAMES_V2
            from formatters import _normalize_trap_name

        src = _TRAP_NAMES_V1 if kb_version == "v1" else _TRAP_NAMES_V2
        canonical_traps = [t.strip() for t in src.split(",") if t.strip()]

        # Traps that are always evaluable from a single screenshot — default testable:true.
        testable_true_norm = {
            "POOR GROUPING", "FORCED SYNTAX", "INFORMATION OVERLOAD",
            "UNNECESSARY STEP(S)", "UNNECESSARY STEP", "UNNECESSARY STEPS",
            "GRATUITOUS REDUNDANCY",
            "INCORRECT INFORMATION", "INCORRECT INFO",
            "BAD PREDICTION",
        }
        # Traps that are never evaluable from a static artifact — force testable:false always,
        # regardless of what the model output.
        testable_always_false_norm = {
            "SLOW OR NO RESPONSE",
            "POOR AESTHETIC", "UNATTRACTIVE APPEARANCE",
        }

        confirmed_norm = set()
        for sev_field in ("critical_issues", "moderate_issues", "minor_issues"):
            for issue in report.get(sev_field, []):
                tn = (issue or {}).get("trap_name", "")
                if tn:
                    confirmed_norm.add(_normalize_trap_name(tn))

        existing_by_norm: Dict[str, Dict[str, Any]] = {}
        for item in report.get("traps_checked_not_found", []) or []:
            if isinstance(item, dict):
                tn = item.get("trap_name", "")
                if tn:
                    existing_by_norm[_normalize_trap_name(tn)] = item
            elif isinstance(item, str) and item.strip():
                existing_by_norm[_normalize_trap_name(item)] = {
                    "trap_name": item, "testable": True
                }

        new_tcnf = []
        for canonical in canonical_traps:
            norm = _normalize_trap_name(canonical)
            if norm in confirmed_norm:
                continue
            existing = existing_by_norm.get(norm)
            if existing is not None:
                item = dict(existing)
                item.pop("reason", None)
                if norm in testable_always_false_norm:
                    item["testable"] = False
                elif norm in testable_true_norm:
                    item.setdefault("testable", True)
                new_tcnf.append(item)
            else:
                if norm in testable_true_norm:
                    new_tcnf.append({"trap_name": canonical, "testable": True})
                else:
                    new_tcnf.append({"trap_name": canonical, "testable": False})

        report["traps_checked_not_found"] = new_tcnf


    def _load_image(self, image_path: str, max_side: int = 1568) -> Dict[str, Any]:
        """
        Load image file and prepare for Claude vision API.

        Resizes to `max_side` (default 1568px) on the longest side before encoding. A smaller
        max_side gives a reduced copy, encoded as JPEG to keep large multi-screen requests small.
        Claude Vision scales images to this limit internally anyway, so
        pre-resizing reduces upload payload and token count without any
        loss in what Claude can perceive.
        """
        import io
        from PIL import Image

        ext = Path(image_path).suffix.lower()
        media_type_map = {
            '.png': 'image/png',
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg'
        }
        media_type = media_type_map.get(ext)
        if not media_type:
            raise ValueError(f"Unsupported image format: {ext}")

        MAX_SIDE = max_side
        _file_media_type = media_type
        if max_side < 1568:
            media_type = 'image/jpeg'
        try:
            img = Image.open(image_path)
            w, h = img.size
            if max(w, h) > MAX_SIDE:
                scale = MAX_SIDE / max(w, h)
                new_w, new_h = int(w * scale), int(h * scale)
                img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                print(f"[UITraps] Image resized {w}x{h} -> {new_w}x{new_h}")

            buf = io.BytesIO()
            if media_type == 'image/jpeg':
                if img.mode in ('RGBA', 'LA', 'P'):
                    img = img.convert('RGB')
                img.save(buf, format='JPEG', quality=92, optimize=True)
            else:
                # No optimize= on the PNG upload encode: it runs a slow extra compression pass for a
                # marginally smaller payload that does NOT change Claude's vision token count (the image
                # is re-processed server-side regardless). Saves encode CPU per screen per analysis.
                img.save(buf, format='PNG')
            img.close()
            image_data = base64.standard_b64encode(buf.getvalue()).decode('utf-8')
        except Exception as e:
            print(f"[UITraps] Image resize failed ({e}), using raw file")
            media_type = _file_media_type
            with open(image_path, 'rb') as f:
                image_data = base64.standard_b64encode(f.read()).decode('utf-8')

        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": media_type,
                "data": image_data
            }
        }

    def _estimate_cost(self, usage) -> float:
        """
        Estimate API cost based on token usage.

        Claude Sonnet 4.6 pricing:
        - Input: $3 per million tokens
        - Output: $15 per million tokens
        - Cache writes: $3.75 per million tokens
        - Cache reads: $0.30 per million tokens

        Args:
            usage: Usage object from Claude API response

        Returns:
            Estimated cost in USD
        """
        input_cost = (usage.input_tokens / 1_000_000) * 3.0
        output_cost = (usage.output_tokens / 1_000_000) * 15.0

        cache_write_cost = 0
        cache_read_cost = 0

        if hasattr(usage, 'cache_creation_input_tokens'):
            cache_write_cost = (usage.cache_creation_input_tokens / 1_000_000) * 3.75

        if hasattr(usage, 'cache_read_input_tokens'):
            cache_read_cost = (usage.cache_read_input_tokens / 1_000_000) * 0.30

        total_cost = input_cost + output_cost + cache_write_cost + cache_read_cost
        return round(total_cost, 4)

    def analyze_design_stream(
        self,
        design_file: str,
        user_context: Dict[str, str],
        callback=None
    ):
        """
        Analyze design with streaming response (for real-time UI updates).

        Args:
            design_file: Path to image/video file
            user_context: Dict with 'users', 'tasks', 'format' keys
            callback: Optional function to call with each chunk of response

        Yields:
            Chunks of the analysis as they're generated

        Note: This is a placeholder for future streaming implementation.
        Claude API supports streaming, which can provide better UX.
        """
        raise NotImplementedError(
            "Streaming analysis not yet implemented. "
            "Use analyze_design() for now."
        )

    def analyze_interaction_sequence(
        self,
        images: list,
        interaction_type: str,
        element_description: str,
        labels: list,
        user_context: Optional[Dict[str, str]] = None,
        timeout: int = 60
    ) -> Dict[str, Any]:
        """
        Analyze a UI interaction sequence using multi-image analysis.

        This method analyzes screenshot sequences captured during user interactions
        (hover, click, form validation, scroll, responsive) to detect interaction-specific
        UI Traps like FEEDBACK FAILURE, ACCIDENTAL ACTIVATION, etc.

        Args:
            images: List of image dicts (base64 encoded) in sequence order
                   Each dict should have: {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "..."}}
            interaction_type: Type of interaction ("hover", "click", "form", "scroll", "responsive")
            element_description: Description of the element being interacted with
            labels: List of labels for each screenshot (e.g., ["before_hover", "during_hover"])
            user_context: Optional user context dict with 'users', 'tasks' keys
            timeout: Maximum time to wait for response (seconds)

        Returns:
            Dictionary containing:
                - analysis: Structured interaction analysis result
                - metadata: Analysis metadata (tokens, cost, duration)

        Raises:
            ValueError: If inputs are invalid
            Exception: If API call fails
        """
        start_time = time.time()

        # Validate inputs
        if not images:
            raise ValueError("At least one image is required")
        if len(images) != len(labels):
            raise ValueError(f"Number of images ({len(images)}) must match number of labels ({len(labels)})")
        if interaction_type not in ["hover", "click", "form", "scroll", "responsive"]:
            raise ValueError(f"Invalid interaction type: {interaction_type}")

        # Build message with images
        user_message = build_interaction_message(
            images=images,
            interaction_type=interaction_type,
            element_description=element_description,
            labels=labels,
            user_context=user_context
        )

        # Get interaction analysis schema
        schema = get_interaction_analysis_schema()

        # Build system prompt for interaction analysis
        system_prompt = [
            {
                "type": "text",
                "text": INTERACTION_ANALYSIS_SYSTEM_PROMPT
            }
        ]

        try:
            # Route through _create_message so the current-gen thinking/tool_choice normalization applies.
            response = self._create_message(
                model=self.model,
                max_tokens=9000,   # headroom for the report + the always-on thinking on current-gen models
                thinking={"type": "disabled"},   # normalized away on current-gen models (thinking runs adaptively)
                system=system_prompt,
                messages=[
                    {
                        "role": "user",
                        "content": user_message
                    }
                ],
                tools=[
                    {
                        "name": "interaction_analysis_report",
                        "description": "Submit the interaction analysis report",
                        "input_schema": schema
                    }
                ],
                tool_choice={"type": "tool", "name": "interaction_analysis_report"},
                timeout=max(timeout or 0, _ANALYSIS_API_TIMEOUT_S),
            )
        except Exception as e:
            raise Exception(f"Claude API call failed: {e}")

        # Parse response
        try:
            tool_use_block = next(
                (block for block in response.content if block.type == "tool_use"),
                None
            )

            if tool_use_block:
                analysis = tool_use_block.input
            else:
                # Current-gen models run tool_choice "auto" (forced choice is rejected), so a rare
                # plain-text reply is possible — recover the report from a JSON text block before failing.
                _txt = next((b.text for b in response.content if getattr(b, "type", None) == "text"), "")
                try:
                    analysis = json.loads(_txt)
                except (ValueError, TypeError):
                    raise ValueError("No tool use or parseable JSON found in interaction response")

            # Validate required fields
            required_fields = [
                'interaction_type', 'element_analyzed', 'feedback_quality',
                'state_transition', 'traps_detected', 'overall_assessment', 'summary'
            ]
            for field in required_fields:
                if field not in analysis:
                    raise ValueError(f"Missing required field: {field}")

            # Ensure arrays are arrays
            if not isinstance(analysis.get('traps_detected'), list):
                analysis['traps_detected'] = []
            if not isinstance(analysis.get('accessibility_concerns'), list):
                analysis['accessibility_concerns'] = []
            if not isinstance(analysis.get('positive_observations'), list):
                analysis['positive_observations'] = []

        except Exception as e:
            raise ValueError(f"Failed to parse response: {e}")

        # Calculate metadata
        duration = time.time() - start_time

        metadata = {
            "model": self.model,
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "total_tokens": response.usage.input_tokens + response.usage.output_tokens,
            "duration_seconds": round(duration, 2),
            "estimated_cost": self._estimate_cost(response.usage),
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "interaction_type": interaction_type,
            "image_count": len(images)
        }

        return {
            "analysis": analysis,
            "metadata": metadata,
            "status": "success"
        }

    def analyze_all_interactions(
        self,
        interactions: list,
        user_context: Optional[Dict[str, str]] = None,
        progress_callback: Optional[callable] = None
    ) -> Dict[str, Any]:
        """
        Analyze multiple interaction sequences and aggregate results.

        Args:
            interactions: List of interaction dicts, each containing:
                - images: List of base64 image dicts
                - interaction_type: Type of interaction
                - element_description: Description of element
                - labels: List of labels for screenshots
            user_context: Optional user context
            progress_callback: Optional callback(current, total, message)

        Returns:
            Dictionary containing:
                - individual_analyses: List of individual analysis results
                - summary: Aggregated summary of all interactions
                - statistics: Aggregate statistics
                - metadata: Combined metadata
        """
        if not interactions:
            return {
                "individual_analyses": [],
                "summary": {"message": "No interactions to analyze"},
                "statistics": {},
                "metadata": {}
            }

        start_time = time.time()
        individual_analyses = []
        total_cost = 0
        total_tokens = 0

        for i, interaction in enumerate(interactions):
            if progress_callback:
                progress_callback(
                    i + 1,
                    len(interactions),
                    f"Analyzing {interaction.get('interaction_type', 'unknown')} interaction..."
                )

            try:
                result = self.analyze_interaction_sequence(
                    images=interaction.get('images', []),
                    interaction_type=interaction.get('interaction_type', 'click'),
                    element_description=interaction.get('element_description', 'Unknown element'),
                    labels=interaction.get('labels', []),
                    user_context=user_context
                )
                individual_analyses.append({
                    "success": True,
                    "interaction_type": interaction.get('interaction_type'),
                    "element": interaction.get('element_description'),
                    "analysis": result.get('analysis'),
                    "metadata": result.get('metadata')
                })
                total_cost += result.get('metadata', {}).get('estimated_cost', 0)
                total_tokens += result.get('metadata', {}).get('total_tokens', 0)

            except Exception as e:
                individual_analyses.append({
                    "success": False,
                    "interaction_type": interaction.get('interaction_type'),
                    "element": interaction.get('element_description'),
                    "error": str(e)
                })

        # Generate aggregate statistics
        successful = [a for a in individual_analyses if a.get('success')]
        statistics = {
            "total_analyzed": len(interactions),
            "successful": len(successful),
            "failed": len(interactions) - len(successful),
            "by_type": {},
            "issues_found": {
                "critical": 0,
                "moderate": 0,
                "minor": 0
            }
        }

        # Count by type and collect issues
        all_traps = []
        for analysis in successful:
            itype = analysis.get('interaction_type', 'unknown')
            if itype not in statistics['by_type']:
                statistics['by_type'][itype] = {"count": 0, "issues": 0}
            statistics['by_type'][itype]['count'] += 1

            traps = analysis.get('analysis', {}).get('traps_detected', [])
            for trap in traps:
                severity = trap.get('severity', 'minor')
                statistics['issues_found'][severity] = statistics['issues_found'].get(severity, 0) + 1
                statistics['by_type'][itype]['issues'] += 1
                all_traps.append({
                    **trap,
                    'interaction_type': itype,
                    'element': analysis.get('element')
                })

        # Generate summary
        summary = {
            "total_interactions": len(interactions),
            "overall_assessment": self._determine_overall_assessment(statistics),
            "critical_findings": [t for t in all_traps if t.get('severity') == 'critical'],
            "all_issues": all_traps
        }

        duration = time.time() - start_time

        return {
            "individual_analyses": individual_analyses,
            "summary": summary,
            "statistics": statistics,
            "metadata": {
                "total_duration_seconds": round(duration, 2),
                "total_estimated_cost": round(total_cost, 4),
                "total_tokens": total_tokens,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
            }
        }

    def _determine_overall_assessment(self, statistics: dict) -> str:
        """Determine overall assessment based on issues found."""
        issues = statistics.get('issues_found', {})
        if issues.get('critical', 0) > 0:
            return "poor"
        elif issues.get('moderate', 0) > 2:
            return "needs_improvement"
        elif issues.get('moderate', 0) > 0 or issues.get('minor', 0) > 3:
            return "acceptable"
        else:
            return "good"


# Convenience function for simple usage
def analyze_design(
    design_file: str,
    user_context: Dict[str, str],
    api_key: Optional[str] = None,
    use_caching: bool = True
) -> Dict[str, Any]:
    """
    Convenience function to analyze a design without creating analyzer instance.

    Args:
        design_file: Path to image/video file or Figma URL
        user_context: Dict with 'users', 'tasks', 'format' keys
        api_key: Anthropic API key (or set ANTHROPIC_API_KEY env var)
        use_caching: Use prompt caching to reduce costs

    Returns:
        Analysis results dictionary

    Example:
        result = analyze_design(
            design_file="screenshot.png",
            user_context={
                "users": "Software developers and testers",
                "tasks": "Running tests, viewing results",
                "format": "PNG"
            }
        )
        print(result['markdown'])
    """
    analyzer = UITrapsAnalyzer(api_key=api_key, use_caching=use_caching)
    return analyzer.analyze_design(design_file, user_context)
