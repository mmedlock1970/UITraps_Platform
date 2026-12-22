"""Call-outs for showing a Figma analysis on the Figma canvas.

The connector doesn't draw in Figma: the client's AI (e.g. Figma's agent) reads what
analyze_figma returns and places the findings itself. Two additive fields steer it:

  figma_callouts             — each finding as structured data, with where it sits on the frame
                               (pixels from the frame's top-left), its trap, Tenet and colours.
  figma_display_instructions — plain-language rules for how to draw them: a call-out box next to
                               the issue, in the report's colours and fonts, trap name as white
                               text on the Tenet's colour (Steve, 2026-12-22).

Presentation only: nothing here changes how a design is judged or scored.
"""

from typing import Any, Dict, List, Optional

from .formatters import TENET_COLORS, _compute_card_numbers, parse_tasks

# The report's palette and type (formatters.py _NEW_KB_ISSUES_CSS), light theme.
REPORT_STYLE = {
    "fonts": {
        "heading": "Montserrat",          # trap name, headline
        "body": "Open Sans",              # description, recommendation, labels
    },
    "colors": {
        "card_background": "#FFFFFF",
        "card_border": "#E2E5EA",
        "text": "#1B1E24",
        "text_secondary": "#565D68",
        "text_faint": "#8B929C",
        "leader_line": "#8B929C",
        "issue_outline": "#3498DB",
    },
    "severity_colors": {"High": "#B4232A", "Medium": "#B3860C", "Low": "#3A7CA5"},
    "corner_radius": 11,
    "trap_name_label": {"text_color": "#FFFFFF", "font": "Open Sans", "weight": "Bold",
                        "size": 11.5, "uppercase": True, "corner_radius": 6,
                        "padding": [5, 11]},
}

_SEVERITY = {"high": "High", "critical": "High", "medium": "Medium", "moderate": "Medium",
             "low": "Low", "minor": "Low"}
_ARRAYS = (("critical_issues", "High"), ("moderate_issues", "Medium"), ("minor_issues", "Low"))
_CONFIDENCE = {"high": "High", "medium": "Medium", "low": "Low"}

DISPLAY_INSTRUCTIONS = (
    "To show these findings in Figma: if you can run Figma Plugin API code in the file, run each "
    "script in figma_draw_scripts exactly as given, one run per script, in order (the first clears "
    "call-outs from an earlier run; each adds its boxes to the group 'UI Traps findings'). They "
    "draw every call-out beside the frame in the UI Traps house style (trap name in white on its "
    "Tenet colour, the report's fonts and severity colours), with an outline on each issue and a "
    "leader line. Don't rewrite them or draw the call-outs one by one. If a script is still too "
    "long for one run, say so and give its length.\n"
    "Never use Figma annotations, Dev Mode annotations, comments or sticky notes for these: they "
    "are fixed dark boxes and can't show the Tenet colours.\n"
    "Only if you can't run code: draw each finding in figma_callouts.findings yourself as a "
    "regular frame with text layers, next to the frame (figma_callouts.frame.node_id), not inside "
    "it. White box, 1px card_border, corner radius 11, 320px wide, 16px padding. At the top, the "
    "trap name in a label: white text on the finding's tenet_color, uppercase, bold Open Sans "
    "11.5px, radius 6, then 'Trap NN' in text_faint. Then the headline (Montserrat semibold 15px), "
    "'Severity: X | Confidence: Y' with the severity word in its severity colour, the description, "
    "and the recommendation (Open Sans 13px). Place it beside the issue's box from 'locations' "
    "(pixels from the frame's top-left) on the nearer side. Use the colours and fonts in "
    "figma_callouts.style; if a font is missing, use Inter."
)


def _num(v, lo=0.0, hi=1.0) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return max(lo, min(hi, f))


def _screen_box(idx: int, screen_map: Optional[dict]) -> Optional[dict]:
    """Where screen `idx` (a region's screen_index) sits in the frame image, normalized.
    Only artifact 0 exists for a single Figma frame."""
    full = {"artifact": 0, "x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}
    if not screen_map:
        return full if idx == 0 else None
    screens = screen_map.get("screens") or []
    if 0 <= idx < len(screens):
        return screens[idx]
    extra = idx - len(screens)
    if 0 <= extra < int(screen_map.get("artifacts_after_screens") or 0):
        return {**full, "artifact": extra}
    return None


def _locations(finding: dict, screen_map: Optional[dict], W: float, H: float) -> List[dict]:
    out = []
    for r in finding.get("regions") or []:
        if not isinstance(r, dict):
            continue
        try:
            idx = int(r.get("screen_index", 0) or 0)
        except (TypeError, ValueError):
            idx = 0
        sb = _screen_box(idx, screen_map)
        if not sb or sb.get("artifact", 0) != 0:
            continue
        x, y, w, h = (_num(r.get(k)) for k in ("x", "y", "width", "height"))
        if None in (x, y, w, h) or w <= 0 or h <= 0:
            continue
        fx = (sb["x"] + x * sb["width"]) * W
        fy = (sb["y"] + y * sb["height"]) * H
        out.append({"x": round(fx), "y": round(fy),
                    "width": max(1, round(min(w, 1 - x) * sb["width"] * W)),
                    "height": max(1, round(min(h, 1 - y) * sb["height"] * H))})
    return out


def build_callouts(report: dict, frame: dict, metadata: Optional[dict] = None,
                   user_context: Optional[dict] = None) -> dict:
    """figma_callouts for one analyzed Figma frame. `frame`: id, name, width, height (Figma units)."""
    report = report or {}
    W = float(frame.get("width") or 0) or 1.0
    H = float(frame.get("height") or 0) or 1.0
    screen_map = (metadata or {}).get("screen_map")

    findings = []
    for arr, sev in _ARRAYS:
        for f in report.get(arr) or []:
            if isinstance(f, dict) and f.get("trap_name"):
                findings.append({**f, "_src_sev": sev})

    # Same card numbers as the report's "Trap NN" (formatters single source); sequential if that fails.
    try:
        uc = user_context or {}
        tl = uc.get("task_list") or []
        task_names = [(t.get("name") or t.get("description") or "").strip()
                      for t in tl if isinstance(t, dict) and (t.get("name") or t.get("description"))]
        if len(task_names) <= 1 and uc.get("tasks"):
            parsed = [t for t in parse_tasks(uc.get("tasks", "")) if t]
            if len(parsed) > 1:
                task_names = parsed
        numbers = _compute_card_numbers(findings, task_names, uc) or {}
    except Exception:
        numbers = {}

    seen: Dict[str, int] = {}
    items = []
    for f in findings:
        trap = str(f.get("trap_name") or "").strip()
        num = numbers.get(id(f)) or seen.setdefault(trap.upper(), len(seen) + 1)
        tenet = str(f.get("tenet") or "").strip().upper()
        items.append({
            "trap_number": num,
            "trap_name": trap.upper(),
            "tenet": tenet.title(),
            "tenet_color": TENET_COLORS.get(tenet, "#4A4744"),
            "severity": _SEVERITY.get(str(f.get("severity_label") or "").strip().lower(), f["_src_sev"]),
            "confidence": _CONFIDENCE.get(str(f.get("confidence") or "").strip().lower(), "Low"),
            "headline": str(f.get("headline") or "").strip(),
            "description": str(f.get("problem") or f.get("location") or "").strip(),
            "recommendation": str(f.get("recommendation") or "").strip(),
            "locations": _locations(f, screen_map, W, H),
        })
    items.sort(key=lambda i: i["trap_number"])
    return {
        "frame": {"node_id": frame.get("id", ""), "name": frame.get("name", ""),
                  "width": round(W), "height": round(H)},
        "coordinates": "pixels from the frame's top-left corner, in the frame's own units",
        "style": REPORT_STYLE,
        "findings": items,
    }
