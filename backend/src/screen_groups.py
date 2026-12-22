"""
Attention that scales with the number of screens.

Steve's quality rule (2026-12-14): an artifact with more UI screens must get MORE attention, never
less. Tests showed that one pass over many screens finds the fewest problems, close looks at a few
screens at a time catch screen-level detail, and only a pass over the WHOLE flow (with a diagram's
arrows, when there is one) catches problems in how the screens connect. So a multi-screen artifact
gets:

  1. a whole-flow pass   — the original diagram/frame when the screens came out of one image,
                            otherwise all screens together (what a multi-screen run always did);
  2. close-look passes   — the screens in groups of about GROUP_SIZE, each told it sees part of a
                            larger flow (prompts.build_multi_screen_blocks part_of=);
  3. one merged report   — the same problem reported by several passes becomes one finding.

The same 8-screen flow gets the same treatment whether it arrives as 8 screenshots, a Figma frame
holding 8 screens, a picture of a flow diagram, or a PDF: find_screens() cuts single images into
the screens they show, and billing counts the screens found (src/credits.py).

This module is mechanics only — splitting, cutting, merging. What to conclude about a design stays
in the knowledge base and the analysis passes; the merge step only recognizes duplicates.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

GROUP_SIZE = 3
MIN_SCREENS_FOR_GROUPS = 4      # 2–3 separate screens: one pass already is a close look
MAX_FOUND_SCREENS = 60          # most screens taken from one artifact (the first 60, in flow order)
MAX_CLOSE_LOOK_SCREENS = 40     # most screens given close looks in one analysis (until the
                                # large-flow work); the whole-flow pass still sees every artifact
MAX_PARALLEL_PASSES = 6         # close-look passes running at once
MIN_SCREEN_AREA = 0.01          # a found box smaller than 1% of the image is not a screen
CROP_MIN_LONG_SIDE = 1200       # small cut-outs are enlarged (up to 4×) so text stays legible

ISSUE_LISTS = ("critical_issues", "moderate_issues", "minor_issues", "potential_issues")
_RANK = {"critical_issues": 0, "moderate_issues": 1, "minor_issues": 2, "potential_issues": 3}


# ── Groups ────────────────────────────────────────────────────────────────────

def plan_groups(n: int, size: int = GROUP_SIZE) -> List[Tuple[int, int]]:
    """Split n screens into balanced consecutive groups of at most `size`: [(start, end), ...]
    with end exclusive. 7 → 3+2+2, 8 → 3+3+2, 4 → 2+2."""
    if n <= 0:
        return []
    k = math.ceil(n / size)
    base, extra = divmod(n, k)
    out, start = [], 0
    for i in range(k):
        end = start + base + (1 if i < extra else 0)
        out.append((start, end))
        start = end
    return out


# ── Finding the screens in one image ──────────────────────────────────────────

_FINDER_TOOL = {
    "name": "report_screens",
    "description": "Report every distinct UI screen shown in the image.",
    "input_schema": {
        "type": "object",
        "properties": {
            "screens": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "description": "The screen's caption or title if the image gives one, else a short name."},
                        "x": {"type": "number", "description": "Left edge, 0.0–1.0 of image width."},
                        "y": {"type": "number", "description": "Top edge, 0.0–1.0 of image height."},
                        "width": {"type": "number", "description": "Width as a fraction of image width."},
                        "height": {"type": "number", "description": "Height as a fraction of image height."},
                    },
                    "required": ["label", "x", "y", "width", "height"],
                },
            }
        },
        "required": ["screens"],
    },
}

_FINDER_PROMPT = (
    "This image may show ONE user-interface screen, or SEVERAL screens laid out together (a flow "
    "diagram, a storyboard, a Figma frame or slide holding several mockups).\n"
    "Report the bounding box of every distinct UI screen in it: each phone, tablet, browser or app "
    "screen or mockup. Include the device frame if one is drawn. Do not report arrows, connector "
    "lines, decision diamonds, sticky notes or captions as screens.\n"
    "If the whole image is a single screen (an ordinary screenshot, however long), report exactly "
    "one screen covering the whole image.\n"
    "List the screens in flow order: follow the arrows if there are any, otherwise left to right, "
    "top to bottom."
)


# Finder answers by image content (sha256 of the file's bytes), kept for an hour, so counting the
# screens when a design is added (POST /api/count-screens) and the analysis that follows ask the
# model once, and agree. Only answers the model actually gave are kept, never failures.
FINDER_CACHE_SECONDS = 3600
_FINDER_CACHE_MAX = 500
_finder_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}
_finder_cache_lock = threading.Lock()


def _image_digest(image_path: str) -> Optional[str]:
    try:
        with open(image_path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def _cached_boxes(digest: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    if not digest:
        return None
    with _finder_cache_lock:
        hit = _finder_cache.get(digest)
        if hit and time.time() - hit[0] < FINDER_CACHE_SECONDS:
            return [dict(b) for b in hit[1]]
        _finder_cache.pop(digest, None)
    return None


def _remember_boxes(digest: Optional[str], boxes: List[Dict[str, Any]]) -> None:
    if not digest:
        return
    with _finder_cache_lock:
        if len(_finder_cache) >= _FINDER_CACHE_MAX:
            del _finder_cache[min(_finder_cache, key=lambda k: _finder_cache[k][0])]
        _finder_cache[digest] = (time.time(), [dict(b) for b in boxes])


def screens_from_found(found: List[List[Dict[str, Any]]]) -> int:
    """Screens an analysis gives close looks (and bills) for these finder results: the screens found
    in each image (an image with no boxes is one screen), at most MAX_CLOSE_LOOK_SCREENS. Matches
    analyzer.analyze_design's metadata.screens_found for PNG/JPEG artifacts."""
    n = sum(len(b) if b else 1 for b in (found or []))
    return max(1, min(n, MAX_CLOSE_LOOK_SCREENS))


def find_screens(analyzer, image_path: str) -> Tuple[List[Dict[str, Any]], Optional[dict]]:
    """Ask a model where the UI screens are in one image. Returns (boxes, usage): boxes is a list of
    {label, x, y, width, height} (normalized) when the image holds 2+ screens, else [] (one screen,
    or anything we cannot trust). Never raises: on any failure the image is simply one screen.
    The same image within the hour is answered from the cache (usage None)."""
    digest = _image_digest(image_path)
    cached = _cached_boxes(digest)
    if cached is not None:
        return cached, None
    try:
        from .analyzer import _usage_from_response
    except ImportError:  # pragma: no cover
        from analyzer import _usage_from_response
    try:
        img = analyzer._load_image(image_path)
        model = getattr(analyzer, "helper_model", analyzer.model)
        resp = analyzer._create_message(
            model=model,
            max_tokens=16000,   # room for the model's thinking as well as the answer
            system="You locate user-interface screens in images. Answer only with the report_screens tool.",
            tools=[_FINDER_TOOL],
            tool_choice={"type": "tool", "name": "report_screens"},
            messages=[{"role": "user", "content": [img, {"type": "text", "text": _FINDER_PROMPT}]}],
        )
        usage = _usage_from_response(resp, model)
        raw = None
        for block in getattr(resp, "content", []) or []:
            if getattr(block, "type", "") == "tool_use" and getattr(block, "name", "") == "report_screens":
                raw = (getattr(block, "input", None) or {}).get("screens")
                break
        boxes = _clean_boxes(raw)
        if raw is not None:          # the model answered: same image, same answer for the hour
            _remember_boxes(digest, boxes)
        return boxes, usage
    except Exception as e:
        logger.warning("[screens] finder failed, treating image as one screen: %s", e)
        return [], None


def _overlap_share(a: dict, b: dict) -> float:
    """Share of the smaller box's area covered by the overlap of boxes a and b (0..1)."""
    ix = max(0.0, min(a["x"] + a["width"], b["x"] + b["width"]) - max(a["x"], b["x"]))
    iy = max(0.0, min(a["y"] + a["height"], b["y"] + b["height"]) - max(a["y"], b["y"]))
    small = min(a["width"] * a["height"], b["width"] * b["height"])
    return (ix * iy) / small if small > 0 else 0.0


def _clean_boxes(raw) -> List[Dict[str, Any]]:
    """Keep plausible boxes only; return [] unless there are at least two real screens."""
    if not isinstance(raw, list):
        return []
    boxes = []
    for b in raw:
        if not isinstance(b, dict):
            continue
        try:
            x = max(0.0, min(1.0, float(b.get("x", 0))))
            y = max(0.0, min(1.0, float(b.get("y", 0))))
            w = max(0.0, min(1.0 - x, float(b.get("width", 0))))
            h = max(0.0, min(1.0 - y, float(b.get("height", 0))))
        except (TypeError, ValueError):
            continue
        if w * h < MIN_SCREEN_AREA:
            continue
        boxes.append({"label": str(b.get("label") or "").strip()[:80], "x": x, "y": y, "width": w, "height": h})
    # Drop a box that mostly sits inside one already kept (the same screen reported twice, or a
    # dialog/panel inside a screen): it would be reviewed twice and billed twice.
    kept = []
    for b in boxes:
        if not any(_overlap_share(b, k) > 0.6 for k in kept):
            kept.append(b)
    boxes = kept
    if len(boxes) < 2:
        return []
    boxes = boxes[:MAX_FOUND_SCREENS]
    # One box covering nearly the whole image means "this is one screen".
    if any(b["width"] * b["height"] > 0.8 for b in boxes):
        return []
    return boxes


def find_screens_many(analyzer, image_paths: List[str]) -> Tuple[List[List[Dict[str, Any]]], Optional[dict]]:
    """find_screens on every artifact image, several at once. Returns (boxes per image, total usage)."""
    from concurrent.futures import ThreadPoolExecutor
    try:
        from .analyzer import _sum_usage
    except ImportError:  # pragma: no cover
        from analyzer import _sum_usage
    if not image_paths:
        return [], None
    with ThreadPoolExecutor(max_workers=min(8, len(image_paths))) as ex:
        results = list(ex.map(lambda p: find_screens(analyzer, p), image_paths))
    return [r[0] for r in results], _sum_usage(*[r[1] for r in results])


def crop_box(b: Dict[str, Any], artifact: int) -> Dict[str, Any]:
    """The part of its artifact (normalized 0..1) that crop_screens cuts out for box b: the box
    plus the same small margin, clamped to the image."""
    mx, my = b["width"] * 0.03, b["height"] * 0.03
    x1 = max(0.0, b["x"] - mx); y1 = max(0.0, b["y"] - my)
    x2 = min(1.0, b["x"] + b["width"] + mx); y2 = min(1.0, b["y"] + b["height"] + my)
    return {"artifact": artifact, "x": x1, "y": y1, "width": max(0.0, x2 - x1), "height": max(0.0, y2 - y1)}


def crop_screens(image_path: str, boxes: List[Dict[str, Any]], out_dir: str) -> List[str]:
    """Cut each box out of the full-resolution image (small margin), enlarging small cut-outs so
    their text stays legible. Returns the PNG paths, in box order."""
    from PIL import Image
    paths = []
    with Image.open(image_path) as im:
        im = im.convert("RGB")
        W, H = im.size
        for i, b in enumerate(boxes):
            mx, my = b["width"] * 0.03, b["height"] * 0.03
            x1 = max(0, int((b["x"] - mx) * W)); y1 = max(0, int((b["y"] - my) * H))
            x2 = min(W, int((b["x"] + b["width"] + mx) * W)); y2 = min(H, int((b["y"] + b["height"] + my) * H))
            crop = im.crop((x1, y1, x2, y2))
            long_side = max(crop.size)
            if 0 < long_side < CROP_MIN_LONG_SIDE:
                k = min(4, max(1, round(CROP_MIN_LONG_SIDE / long_side)))
                if k > 1:
                    crop = crop.resize((crop.width * k, crop.height * k), Image.Resampling.LANCZOS)
            os.makedirs(out_dir, exist_ok=True)
            p = os.path.join(out_dir, f"screen_{i + 1:02d}.png")
            crop.save(p)
            paths.append(p)
    return paths


# ── Merging the passes into one report ────────────────────────────────────────

def _shift_regions(finding: dict, mapping) -> dict:
    """Copy of `finding` with every regions[].screen_index passed through mapping(i)."""
    f = dict(finding)
    regs = []
    for r in finding.get("regions") or []:
        if isinstance(r, dict):
            r = dict(r)
            try:
                i = int(r.get("screen_index", 0) or 0)
            except (TypeError, ValueError):
                i = 0
            r["screen_index"] = mapping(i)
            regs.append(r)
    if regs or "regions" in finding:
        f["regions"] = regs
    return f


def _collect(flow_report: dict, flow_map, group_reports: List[dict], offsets: List[int],
             sizes: Optional[List[int]] = None) -> List[dict]:
    """All findings from all passes, screen indexes made global, each tagged with where it came from.
    A group's index is kept inside that group's own screens (a pass that numbers from 1, or points
    past its last screen, must not land on the next group's screen)."""
    items = []
    sizes = sizes or [None] * len(offsets)

    def _gmap(o, s):
        return lambda i: o + (min(max(i, 0), s - 1) if s else max(i, 0))
    sources = [(flow_report, flow_map, "flow")] + [
        (rep, _gmap(o, s), f"group{n + 1}") for n, (rep, o, s) in enumerate(zip(group_reports, offsets, sizes))]
    for rep, mapping, src in sources:
        if not isinstance(rep, dict):
            continue
        for lst in ISSUE_LISTS:
            for f in rep.get(lst) or []:
                if isinstance(f, dict):
                    items.append({"list": lst, "source": src, "finding": _shift_regions(f, mapping)})
    return items


_MERGE_TOOL = {
    "name": "report_duplicates",
    "description": "Report which findings describe the same underlying problem.",
    "input_schema": {
        "type": "object",
        "properties": {
            "duplicate_sets": {
                "type": "array",
                "description": "Each set lists the ids of findings that describe the same problem. Omit findings that have no duplicate.",
                "items": {"type": "array", "items": {"type": "integer"}},
            }
        },
        "required": ["duplicate_sets"],
    },
}

_MERGE_PROMPT = (
    "Several reviewers each looked at part of the same user interface and wrote findings. Some "
    "findings describe the same underlying problem, either because two reviewers saw the same "
    "screen, or because the same problem shows up on several screens (for example the same unclear "
    "label or undersized control repeated across screens).\n"
    "Group the ids of findings that describe the SAME problem. Two findings about different "
    "elements, or different consequences for the user, are different problems even when they name "
    "the same trap. When unsure, do not group. Judge only sameness; do not judge whether findings "
    "are right.\n\nFindings:\n"
)


def _summarize_for_merge(items: List[dict]) -> str:
    lines = []
    for i, it in enumerate(items):
        f = it["finding"]
        screens = sorted({r.get("screen_index") for r in f.get("regions") or [] if isinstance(r, dict)})
        text = (f.get("headline") or f.get("observation") or f.get("problem") or "")[:300]
        where = (f.get("location") or "")[:160]
        lines.append(json.dumps({"id": i, "trap": f.get("trap_name"), "screens": screens,
                                 "where": where, "finding": text}, ensure_ascii=False))
    return "\n".join(lines)


def find_duplicates(analyzer, items: List[dict]) -> Tuple[List[List[int]], Optional[dict]]:
    """Ask a model which findings are the same problem. Returns (sets of ids, usage). On failure,
    falls back to exact repeats only (same trap and same headline)."""
    if len(items) < 2:
        return [], None
    try:
        from .analyzer import _usage_from_response
    except ImportError:  # pragma: no cover
        from analyzer import _usage_from_response
    try:
        model = getattr(analyzer, "helper_model", analyzer.model)
        resp = analyzer._create_message(
            model=model,
            max_tokens=16000,   # room for the model's thinking as well as the answer
            system="You find duplicate findings in usability reviews. Answer only with the report_duplicates tool.",
            tools=[_MERGE_TOOL],
            tool_choice={"type": "tool", "name": "report_duplicates"},
            messages=[{"role": "user", "content": _MERGE_PROMPT + _summarize_for_merge(items)}],
        )
        usage = _usage_from_response(resp, model)
        for block in getattr(resp, "content", []) or []:
            if getattr(block, "type", "") == "tool_use" and getattr(block, "name", "") == "report_duplicates":
                sets = (getattr(block, "input", None) or {}).get("duplicate_sets") or []
                return _clean_sets(sets, len(items)), usage
        return _exact_repeats(items), usage
    except Exception as e:
        logger.warning("[screens] duplicate check failed, merging exact repeats only: %s", e)
        return _exact_repeats(items), None


def _clean_sets(sets, n: int) -> List[List[int]]:
    """Valid, disjoint sets of 2+ ids."""
    seen, out = set(), []
    for s in sets if isinstance(sets, list) else []:
        if not isinstance(s, list):
            continue
        ids = []
        for i in s:
            if isinstance(i, int) and 0 <= i < n and i not in seen and i not in ids:
                ids.append(i)
        if len(ids) >= 2:
            seen.update(ids)
            out.append(ids)
    return out


def _exact_repeats(items: List[dict]) -> List[List[int]]:
    by_key: Dict[tuple, List[int]] = {}
    for i, it in enumerate(items):
        f = it["finding"]
        key = (str(f.get("trap_name") or "").strip().lower(), str(f.get("headline") or "").strip().lower())
        by_key.setdefault(key, []).append(i)
    return [ids for ids in by_key.values() if len(ids) >= 2]


def _pick_keeper(members: List[dict]) -> dict:
    """The version of a repeated finding to keep: most severe; then the whole-flow pass (it saw
    everything); then the fullest write-up."""
    return sorted(members, key=lambda it: (
        _RANK[it["list"]], 0 if it["source"] == "flow" else 1,
        -len(json.dumps(it["finding"], ensure_ascii=False))))[0]


def combine(items: List[dict], dup_sets: List[List[int]]) -> Dict[str, List[dict]]:
    """Merge each duplicate set into its keeper (regions from every member, one per screen), and
    return the findings sorted back into their severity lists."""
    in_set = {i for s in dup_sets for i in s}
    merged: List[dict] = []
    for s in dup_sets:
        members = [items[i] for i in s]
        keeper = _pick_keeper(members)
        f = dict(keeper["finding"])
        # All of the keeper's boxes, plus a box from a repeat only for a screen not yet covered.
        regs = [r for r in keeper["finding"].get("regions") or [] if isinstance(r, dict)]
        covered = {r.get("screen_index") for r in regs}
        for m in members:
            if m is keeper:
                continue
            for r in m["finding"].get("regions") or []:
                if isinstance(r, dict) and r.get("screen_index") not in covered:
                    regs.append(r)
                    covered.add(r.get("screen_index"))
        if regs:
            f["regions"] = regs
        merged.append({"list": keeper["list"], "finding": f})
    merged += [{"list": it["list"], "finding": it["finding"]} for i, it in enumerate(items) if i not in in_set]
    out = {k: [] for k in ISSUE_LISTS}
    for m in merged:
        out[m["list"]].append(m["finding"])
    return out


def _nz(s) -> str:
    return "".join(ch for ch in str(s or "").lower() if ch.isalnum())


def merge_reports(analyzer, flow_report: dict, flow_map, group_reports: List[dict],
                  offsets: List[int], sizes: Optional[List[int]] = None) -> Tuple[dict, Optional[dict]]:
    """One report from the whole-flow pass and the close-look passes. Returns (report, usage of the
    duplicate check). The whole-flow pass supplies the summary (it is the only pass that saw the
    whole flow); findings come from every pass with repeats merged; positives and issue groups are
    pooled; a trap counts as checked-and-not-found only if no pass found it."""
    items = _collect(flow_report, flow_map, group_reports, offsets, sizes)
    dup_sets, usage = find_duplicates(analyzer, items)
    lists = combine(items, dup_sets)

    report = dict(flow_report)
    report.update(lists)

    # Positive observations: pool, drop exact repeats, keep the whole-flow ones first.
    pos, seen = [], set()
    for rep in [flow_report] + list(group_reports):
        for p in (rep or {}).get("positive_observations") or []:
            k = _nz(p)
            if k and k not in seen:
                seen.add(k)
                pos.append(p)
    report["positive_observations"] = pos

    # Issue groups (synthesis substrate): pool them.
    ig = []
    for rep in [flow_report] + list(group_reports):
        g = (rep or {}).get("issue_groups")
        if isinstance(g, list):
            ig += [x for x in g if isinstance(x, dict)]
    report["issue_groups"] = ig

    # Items flagged for human review: pool from every pass, exact repeats dropped.
    fl, fseen = [], set()
    for rep in [flow_report] + list(group_reports):
        for x in (rep or {}).get("flagged_for_human_review") or []:
            k = json.dumps(x, sort_keys=True, default=str)
            if k not in fseen:
                fseen.add(k)
                fl.append(x)
    if fl or "flagged_for_human_review" in flow_report:
        report["flagged_for_human_review"] = fl

    # Coverage: a trap any pass found is no longer "checked, not found".
    found = {_nz(f.get("trap_name")) for k in ISSUE_LISTS for f in lists[k] if isinstance(f, dict)}
    tc = flow_report.get("traps_checked_not_found")
    if isinstance(tc, list):
        report["traps_checked_not_found"] = [
            t for t in tc if not (isinstance(t, dict) and _nz(t.get("trap_name")) in found)]

    report["_screen_passes"] = {
        "groups": len(group_reports),
        "findings_before_merge": len(items),
        "findings_after_merge": sum(len(v) for v in lists.values()),
        "duplicate_sets": len(dup_sets),
    }
    return report, usage
