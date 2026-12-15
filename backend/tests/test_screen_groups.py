"""
Attention that scales with the number of screens (src/screen_groups.py).

Guards Steve's quality rule (2026-12-14): more screens get MORE attention — a whole-flow pass plus
close looks in groups of about 3, merged into one report — whatever form the screens arrive in, and
subscribers are billed for the screens found.
"""
import asyncio
import contextvars
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PIL import Image

from src import screen_groups as sg
from src.analyzer import UITrapsAnalyzer


# ── Groups ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("n,sizes", [
    (1, [1]), (3, [3]), (4, [2, 2]), (5, [3, 2]), (7, [3, 2, 2]), (8, [3, 3, 2]), (12, [3, 3, 3, 3]),
])
def test_plan_groups_balanced_and_covering(n, sizes):
    g = sg.plan_groups(n)
    assert [b - a for a, b in g] == sizes
    assert g[0][0] == 0 and g[-1][1] == n
    assert all(g[i][1] == g[i + 1][0] for i in range(len(g) - 1))


# ── Finding screens in one image ──────────────────────────────────────────────

def _box(x, y, w=0.1, h=0.25, label="s"):
    return {"label": label, "x": x, "y": y, "width": w, "height": h}


def test_clean_boxes_needs_two_real_screens():
    assert sg._clean_boxes(None) == []
    assert sg._clean_boxes([_box(0.1, 0.1)]) == []                       # one screen
    assert sg._clean_boxes([_box(0, 0, 0.95, 0.95), _box(0.1, 0.1)]) == []  # "whole image is a screen"
    assert sg._clean_boxes([_box(0.1, 0.1), _box(0.5, 0.1, 0.01, 0.01)]) == []  # speck dropped → one left
    two = sg._clean_boxes([_box(0.1, 0.1), _box(0.5, 0.1), "junk"])
    assert len(two) == 2
    many = sg._clean_boxes([_box((i % 8) / 8, (i // 8) / 8, 0.12, 0.12) for i in range(64)])
    assert len(many) == sg.MAX_FOUND_SCREENS             # an image of many screens is not reduced to one


def test_crop_screens_cuts_and_enlarges_small_screens(tmp_path):
    p = tmp_path / "diagram.png"
    Image.new("RGB", (1600, 1100), "white").save(p)
    paths = sg.crop_screens(str(p), [_box(0.02, 0.26, 0.09, 0.28), _box(0.3, 0.05, 0.09, 0.28)], str(tmp_path))
    assert len(paths) == 2
    with Image.open(paths[0]) as im:
        assert max(im.size) >= 900          # ~150 px wide phone enlarged so its text stays legible


# ── Merging ───────────────────────────────────────────────────────────────────

def _f(trap, headline, screens, **kw):
    return {"trap_name": trap, "headline": headline, "location": "x",
            "regions": [{"screen_index": s, "x": 0.1, "y": 0.1, "width": 0.2, "height": 0.2} for s in screens], **kw}


def _rep(**lists):
    base = {"summary_headline": "H", "summary_narrative": "N", "critical_issues": [], "moderate_issues": [],
            "minor_issues": [], "potential_issues": [], "positive_observations": [], "traps_checked_not_found": []}
    base.update(lists)
    return base


def test_collect_maps_group_screens_to_flow_positions():
    flow = _rep(minor_issues=[_f("A", "flow a", [0, 5])])
    g2 = _rep(minor_issues=[_f("B", "group b", [1])])
    items = sg._collect(flow, lambda i: i, [_rep(), g2], [0, 3])
    by = {it["finding"]["trap_name"]: it for it in items}
    assert [r["screen_index"] for r in by["A"]["finding"]["regions"]] == [0, 5]
    assert [r["screen_index"] for r in by["B"]["finding"]["regions"]] == [4]   # group starting at screen 3


def test_flow_pass_on_a_diagram_points_at_the_diagram():
    items = sg._collect(_rep(minor_issues=[_f("A", "a", [0])]), lambda i: 8, [], [])
    assert items[0]["finding"]["regions"][0]["screen_index"] == 8


def test_combine_keeps_most_severe_and_unions_screens():
    items = [
        {"list": "minor_issues", "source": "group1", "finding": _f("PHYSICAL CHALLENGE", "small fields", [0])},
        {"list": "moderate_issues", "source": "group2", "finding": _f("PHYSICAL CHALLENGE", "fields small", [4])},
        {"list": "minor_issues", "source": "flow", "finding": _f("PHYSICAL CHALLENGE", "tap targets", [4])},
        {"list": "minor_issues", "source": "group1", "finding": _f("OTHER", "different", [1])},
    ]
    out = sg.combine(items, [[0, 1, 2]])
    assert len(out["moderate_issues"]) == 1 and len(out["minor_issues"]) == 1
    kept = out["moderate_issues"][0]
    assert kept["headline"] == "fields small"
    assert sorted(r["screen_index"] for r in kept["regions"]) == [0, 4]     # one box per screen
    assert out["minor_issues"][0]["trap_name"] == "OTHER"


def test_clean_sets_drops_bad_ids_and_overlaps():
    assert sg._clean_sets([[0, 1], [1, 2], [3], [9, 4], "x"], 5) == [[0, 1]]


def test_exact_repeats_fallback():
    items = [{"finding": _f("A", "Same", [0])}, {"finding": _f("a", "same ", [1])}, {"finding": _f("A", "other", [2])}]
    assert sg._exact_repeats(items) == [[0, 1]]


def test_merge_reports_coverage_positives_and_summary(monkeypatch):
    monkeypatch.setattr(sg, "find_duplicates", lambda an, items: ([], None))
    flow = _rep(summary_headline="whole flow", positive_observations=["Short path."],
                traps_checked_not_found=[{"trap_name": "DATA LOSS", "coverage_status": "not_present"},
                                         {"trap_name": "DISTRACTION", "coverage_status": "not_present"}],
                issue_groups=[{"traps": []}])
    g = _rep(minor_issues=[_f("DATA LOSS", "email cleared", [0])], positive_observations=["short path.", "Clean form."],
             issue_groups=[{"traps": []}])
    merged, _ = sg.merge_reports(None, flow, lambda i: i, [g, None], [0, 3])
    assert merged["summary_headline"] == "whole flow"
    assert [t["trap_name"] for t in merged["traps_checked_not_found"]] == ["DISTRACTION"]  # found by a group
    assert merged["positive_observations"] == ["Short path.", "Clean form."]
    assert len(merged["issue_groups"]) == 2
    assert merged["_screen_passes"]["findings_after_merge"] == 1


# ── End to end through analyze_design (Anthropic client mocked) ───────────────

_REPORT = _rep(minor_issues=[_f("UNCOMPREHENDED ELEMENT", "Go is vague", [0])])


def _analyzer(boxes):
    calls = []

    def cap(**kw):
        calls.append(kw)
        tool = (kw.get("tools") or [{}])[0].get("name")
        if tool == "report_screens":
            payload = {"screens": boxes}
        elif tool == "report_duplicates":
            payload = {"duplicate_sets": []}
        else:
            payload = _REPORT
        block = Mock(type="tool_use", input=payload)
        block.name = tool
        m = Mock(content=[block], stop_reason="tool_use")
        m.usage = Mock(input_tokens=100, output_tokens=50, cache_creation_input_tokens=0, cache_read_input_tokens=0)
        return m

    a = UITrapsAnalyzer.__new__(UITrapsAnalyzer)
    a.client = Mock()
    a.client.messages.create.side_effect = cap
    a.model, a.enrich_model, a.use_caching = "m", "e", True
    return a, calls


_UC = {"users": "bank customers", "tasks": "log in", "format": "wireframes", "content_type": "mobile app"}


def _img(tmp_path, name="d.png", size=(1600, 1100)):
    p = tmp_path / name
    Image.new("RGB", size, "#eee").save(p)
    return str(p)


def test_one_image_with_eight_screens_gets_whole_image_plus_groups(tmp_path):
    boxes = [_box(0.02 + 0.12 * i, 0.3, 0.09, 0.28, f"Screen {i}") for i in range(8)]
    a, calls = _analyzer(boxes)
    r = a.analyze_design(design_file=_img(tmp_path), user_context=_UC, kb_version="v2")
    assert r["status"] == "success"
    assert r["metadata"]["screens_found"] == 8
    tools = [kw["tools"][0]["name"] for kw in calls if kw.get("tools")]
    assert tools.count("report_screens") == 1 and tools.count("report_duplicates") == 1
    reports = [kw for kw in calls if kw.get("tools") and kw["tools"][0]["name"] not in ("report_screens", "report_duplicates")]
    n_images = sorted(sum(1 for b in kw["messages"][0]["content"] if isinstance(b, dict) and b.get("type") == "image")
                      for kw in reports)
    assert n_images == [1, 2, 3, 3]          # the whole diagram, then groups 3+3+2
    # The whole-flow pass goes first, so the group passes reuse its cached knowledge base.
    first = reports[0]["messages"][0]["content"]
    assert sum(1 for b in first if isinstance(b, dict) and b.get("type") == "image") == 1
    group_text = " ".join(b.get("text", "") for kw in reports for b in kw["messages"][0]["content"]
                          if isinstance(b, dict) and b.get("type") == "text")
    assert "of a larger 8-screen user flow" in group_text and "Screen 3" in group_text
    assert r["metadata"]["screen_passes"]["groups"] == 3


def test_ordinary_screenshot_is_one_pass(tmp_path):
    a, calls = _analyzer([_box(0, 0, 1, 1)])
    r = a.analyze_design(design_file=_img(tmp_path, size=(800, 1400)), user_context=_UC, kb_version="v2")
    assert r["metadata"]["screens_found"] == 1
    tools = [kw["tools"][0]["name"] for kw in calls if kw.get("tools")]
    assert tools.count("report_screens") == 1 and "report_duplicates" not in tools
    assert len(tools) == 2


def test_three_screenshots_one_screen_each_stay_one_pass(tmp_path):
    a, calls = _analyzer([])
    files = [_img(tmp_path, f"s{i}.png", (400, 800)) for i in range(3)]
    r = a.analyze_design(design_file=files[0], additional_design_files=files[1:], user_context=_UC, kb_version="v2")
    assert r["metadata"]["screens_found"] == 3
    tools = [kw["tools"][0]["name"] for kw in calls if kw.get("tools")]
    assert tools.count("report_screens") == 3            # every artifact is checked for screens
    assert len(tools) == 3 + 1                           # then one pass over all three


def test_several_images_one_of_them_a_diagram(tmp_path):
    """3 artifacts: two plain screenshots and a diagram showing 4 screens → 6 screens. The
    whole-flow pass sees the 3 artifacts as submitted; close looks see the 6 screens."""
    diagram_boxes = [_box(0.02 + 0.24 * i, 0.3, 0.2, 0.4, f"D{i}") for i in range(4)]
    calls = []
    a, _ = _analyzer([])
    orig = a.client.messages.create.side_effect

    def per_image(**kw):
        tool = (kw.get("tools") or [{}])[0].get("name")
        if tool == "report_screens":
            img = kw["messages"][0]["content"][0]
            import base64, io
            with Image.open(io.BytesIO(base64.b64decode(img["source"]["data"]))) as im:
                wide = im.size[0] > im.size[1]
            block = Mock(type="tool_use", input={"screens": diagram_boxes if wide else []})
            block.name = tool
            m = Mock(content=[block], stop_reason="tool_use")
            m.usage = Mock(input_tokens=1, output_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=0)
            calls.append(kw)
            return m
        calls.append(kw)
        return orig(**kw)
    a.client.messages.create.side_effect = per_image
    files = [_img(tmp_path, "a.png", (400, 800)), _img(tmp_path, "diagram.png", (1600, 800)),
             _img(tmp_path, "c.png", (400, 800))]
    r = a.analyze_design(design_file=files[0], additional_design_files=files[1:], user_context=_UC, kb_version="v2")
    assert r["metadata"]["screens_found"] == 6
    reports = [kw for kw in calls if kw.get("tools") and kw["tools"][0]["name"] not in ("report_screens", "report_duplicates")]
    n_images = sorted(sum(1 for b in kw["messages"][0]["content"] if isinstance(b, dict) and b.get("type") == "image")
                      for kw in reports)
    assert n_images == [3, 3, 3]          # whole flow over the 3 artifacts; close looks 3 + 3 screens


def test_finder_failure_falls_back_to_one_screen(tmp_path):
    # The finder raises → the image is treated as one screen; the analysis itself runs normally.
    a2, calls2 = _analyzer([])
    orig = a2.client.messages.create.side_effect

    def flaky(**kw):
        if (kw.get("tools") or [{}])[0].get("name") == "report_screens":
            raise RuntimeError("finder down")
        return orig(**kw)
    a2.client.messages.create.side_effect = flaky
    r = a2.analyze_design(design_file=_img(tmp_path), user_context=_UC, kb_version="v2")
    assert r["status"] == "success" and r["metadata"]["screens_found"] == 1


def test_failed_group_is_left_out_but_report_still_arrives(tmp_path):
    a, calls = _analyzer([])
    orig = a.client.messages.create.side_effect
    seen = {"n": 0}

    def flaky(**kw):
        content = (kw.get("messages") or [{}])[0].get("content")
        if isinstance(content, list) and any("of a larger" in (b.get("text", "") if isinstance(b, dict) else "")
                                             for b in content):
            seen["n"] += 1
            if seen["n"] == 1:
                raise RuntimeError("group down")
        return orig(**kw)
    a.client.messages.create.side_effect = flaky
    files = [_img(tmp_path, f"s{i}.png", (400, 800)) for i in range(6)]
    r = a.analyze_design(design_file=files[0], additional_design_files=files[1:], user_context=_UC, kb_version="v2")
    assert r["status"] == "success"
    assert r["metadata"]["screen_passes"]["groups_failed"] == 1


# ── Billing follows the screens found ─────────────────────────────────────────

def test_give_back_some_returns_purchased_first(monkeypatch):
    import app as app_module
    given = []
    monkeypatch.setattr(app_module.billing, "give_back", lambda s, uid, alloc: given.append(alloc))
    allocs = [{"monthly": 1, "purchased": 1}]
    assert app_module._give_back_some(None, "7", allocs, 1) == 1
    assert given == [{"monthly": 0, "purchased": 1}]
    assert allocs == [{"monthly": 1, "purchased": 0}]


def test_worker_threads_can_report_screens_found():
    import app as app_module

    async def run():
        state = {"screens": None}
        token = app_module._ask_billing.set(state)
        try:
            await app_module._in_thread(lambda: app_module._note_result_screens({"metadata": {"screens_found": 8}}))
        finally:
            app_module._ask_billing.reset(token)
        return state["screens"]
    assert asyncio.run(run()) == 8


def test_settle_gives_back_when_fewer_screens_found(monkeypatch):
    import app as app_module
    given, charged = [], []
    monkeypatch.setattr(app_module.billing, "give_back", lambda s, uid, alloc: given.append(alloc))
    monkeypatch.setattr(app_module.billing, "charge", lambda s, uid, n: charged.append(n) or (n, 3))
    monkeypatch.setattr(app_module.billing, "remaining_analyses", lambda s, uid: 3)

    class _S:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(app_module, "Session", _S)

    @app_module._refund_ask_on_failure
    async def fake_route():
        st = app_module._ask_billing.get()
        st.update(user_id="7", credits=2, screens=14, allocations=[{"monthly": 2, "purchased": 0}])
        app_module._note_ask_screens(8)          # the analysis found 8 screens → 1 credit
        return {}
    out = asyncio.run(fake_route())
    assert given == [{"monthly": 1, "purchased": 0}] and charged == []
    assert out["credits_used"] == 1


def test_connector_bills_screens_found():
    from src import mcp_server
    assert mcp_server._screens_found({"metadata": {"screens_found": 8}}, 1) == 8
    assert mcp_server._screens_found({}, 3) == 3


def test_big_flow_whole_pass_uses_smaller_copies_groups_full_detail(tmp_path):
    import base64, io
    from src.analyzer import FLOW_PASS_FULL_DETAIL_MAX, FLOW_PASS_REDUCED_SIDE
    a, calls = _analyzer([])
    files = [_img(tmp_path, f"s{i}.png", (1400, 1400)) for i in range(FLOW_PASS_FULL_DETAIL_MAX + 2)]
    a.analyze_design(design_file=files[0], additional_design_files=files[1:], user_context=_UC, kb_version="v2")
    reports = [kw for kw in calls if kw.get("tools") and kw["tools"][0]["name"] not in ("report_screens", "report_duplicates")]

    def sizes(kw):
        out = []
        for b in kw["messages"][0]["content"]:
            if isinstance(b, dict) and b.get("type") == "image":
                with Image.open(io.BytesIO(base64.b64decode(b["source"]["data"]))) as im:
                    out.append((max(im.size), b["source"]["media_type"]))
        return out
    whole = max(reports, key=lambda kw: len(sizes(kw)))
    assert all(side <= FLOW_PASS_REDUCED_SIDE and mt == "image/jpeg" for side, mt in sizes(whole))
    group = min(reports, key=lambda kw: len(sizes(kw)))
    assert all(side == 1400 for side, _ in sizes(group))      # close looks keep full detail


def test_skipped_notice_wording():
    from src.analyzer import skipped_notice
    assert skipped_notice(20, 20, "page") is None and skipped_notice(5, None) is None
    assert skipped_notice(20, 23, "page") == "Analyzed 20 of 23 pages in this file; 3 pages were not analyzed."
    assert skipped_notice(10, 11, "frame").endswith("1 frame was not analyzed.")
