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

# Figma's annotation category colours, nearest to each Tenet's colour (all eight distinct).
TENET_ANNOTATION_COLORS = {
    "UNDERSTANDABLE": "blue", "COMFORTABLE": "red", "RESPONSIVE": "yellow", "EFFICIENT": "pink",
    "ACCURATE": "green", "PROTECTIVE": "violet", "HABITUATING": "teal", "BEAUTIFUL": "orange",
    "FORGIVING": "violet", "DISCREET": "violet",
}

# Figma's AI may only add review feedback as native annotations (it said so, 2026-12-22), so the
# findings go in as annotations: one per finding, pinned to the element. The coloured category
# label is the TRAP name, in its Tenet's nearest annotation colour (Steve, 2026-12-22).
DISPLAY_INSTRUCTIONS = (
    "If the user wants the findings on the canvas (or didn't say), do this now: add each entry in "
    "figma_callouts.findings to the Figma file as a native annotation. If they chose the chat "
    "only, skip this.\n"
    "Categories: create (or reuse) one annotation category per trap, labelled with the trap name "
    "(finding.annotation.category) in finding.annotation.category_color (its Tenet's colour). Give "
    "each annotation its finding's category.\n"
    "Where: pin it to the smallest layer inside the analyzed frame (figma_callouts.frame.node_id) "
    "that covers the finding's first location (a box in pixels from the frame's top-left). If "
    "nothing fits, or the finding has no locations, pin it to the frame.\n"
    "Text: use finding.annotation.label_markdown exactly as given (the finding, severity and "
    "confidence, and a short fix). Don't add the Tenet name, trap number or more detail.\n"
    "Before adding, remove the annotations an earlier UI Traps run left on this frame, so findings "
    "aren't duplicated or shown in an old format. Remove an annotation only if its text looks like "
    "ours: it contains 'severity · ' and 'confidence' (the current format), or 'Severity:' and "
    "'Confidence:', or '· Trap ' followed by a number (older formats). Leave every other annotation "
    "alone, even in a category with a trap or Tenet name: the team may have written it. "
    "Don't draw shapes, text boxes, stickies or comments.\n"
    "worth_a_closer_look lists open questions, not findings: mention them in the chat, not on the canvas."
)


SHORT = 120   # characters for the finding and the fix (Steve: "reduced by at least half")


def _first_sentence(text: str, limit: int = SHORT) -> str:
    """The first sentence, trimmed to `limit` characters (Figma annotations stay short)."""
    import re
    text = " ".join((text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    out = m.group(1) if m else text
    return out if len(out) <= limit else out[: limit - 1].rsplit(" ", 1)[0] + "…"


def _label(it: dict) -> str:
    """Concise annotation text (Steve, 2026-12-22). The trap name is the coloured category label,
    so the text is just: the finding, severity · confidence, and a short fix."""
    lines = []
    if it.get("headline"):
        lines.append(_first_sentence(it["headline"]))
    lines.append(f"{it['severity']} severity · {it['confidence']} confidence")
    if it.get("recommendation"):
        lines.append(f"**Fix:** {_first_sentence(it['recommendation'])}")
    return "\n".join(lines)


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
        it = items[-1]
        it["annotation"] = {
            "category": it["trap_name"].title(),
            "category_color": TENET_ANNOTATION_COLORS.get(tenet, "blue"),
            "label_markdown": _label(it),
        }
    items.sort(key=lambda i: i["trap_number"])
    return {
        "frame": {"node_id": frame.get("id", ""), "name": frame.get("name", ""),
                  "width": round(W), "height": round(H)},
        "coordinates": "pixels from the frame's top-left corner, in the frame's own units",
        "style": REPORT_STYLE,
        "findings": items,
        # The report's "Worth a closer look" section: open questions a check would settle.
        "worth_a_closer_look": [
            {"trap_name": str(p.get("trap_name") or "").strip().title(),
             "question": _first_sentence(p.get("why_it_matters") or p.get("observation") or "", 200),
             "check": _first_sentence(p.get("check") or p.get("why_uncertain") or "", 200)}
            for p in (report.get("potential_issues") or []) if isinstance(p, dict) and p.get("trap_name")
        ],
    }
