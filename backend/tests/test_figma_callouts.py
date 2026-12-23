"""analyze_figma also returns call-outs for the Figma canvas (Steve, 2026-12-22): each finding with
its trap, Tenet colour and place on the frame, plus how to draw it. Presentation only."""
from src import figma_callouts as fc
from src import screen_groups

FRAME = {"id": "12:34", "name": "Checkout", "width": 1000, "height": 2000}


def _f(trap, tenet, sev="High", regions=None, **k):
    return {"trap_name": trap, "tenet": tenet, "severity_label": sev, "confidence": "Medium",
            "headline": f"{trap} headline", "problem": "What goes wrong.", "recommendation": "Try this.",
            "regions": regions if regions is not None else [], **k}


def test_single_screen_boxes_become_frame_pixels():
    report = {"critical_issues": [_f("Invisible Element", "UNDERSTANDABLE",
                                     regions=[{"screen_index": 0, "x": 0.1, "y": 0.5, "width": 0.2, "height": 0.05}])]}
    out = fc.build_callouts(report, FRAME)
    f = out["findings"][0]
    assert out["frame"]["node_id"] == "12:34"
    assert f["locations"] == [{"x": 100, "y": 1000, "width": 200, "height": 100}]
    assert f["trap_name"] == "INVISIBLE ELEMENT" and f["tenet"] == "Understandable"
    assert f["tenet_color"] == "#2B4C6F"          # the report's Tenet colour
    assert f["severity"] == "High" and f["confidence"] == "Medium" and f["trap_number"] == 1


def test_split_screens_map_back_onto_the_frame():
    # Two screens side by side in one frame; a finding on the second screen.
    boxes = [screen_groups.crop_box({"x": 0.0, "y": 0.0, "width": 0.5, "height": 1.0}, 0),
             screen_groups.crop_box({"x": 0.5, "y": 0.0, "width": 0.5, "height": 1.0}, 0)]
    meta = {"screen_map": {"screens": boxes, "artifacts_after_screens": 1}}
    report = {"moderate_issues": [_f("Distraction", "UNDERSTANDABLE", "Medium",
                                     regions=[{"screen_index": 1, "x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}])],
              "minor_issues": [_f("Poor Grouping", "UNDERSTANDABLE", "Low",
                                  regions=[{"screen_index": 2, "x": 0.5, "y": 0.5, "width": 0.1, "height": 0.1}])]}
    out = fc.build_callouts(report, FRAME, meta)
    second = out["findings"][0]["locations"][0]
    assert 470 <= second["x"] <= 500 and second["width"] >= 500   # right half of the frame (+ margin)
    whole = out["findings"][1]["locations"][0]                     # index past the screens = whole frame
    assert whole == {"x": 500, "y": 1000, "width": 100, "height": 200}


def test_bad_or_missing_regions_are_skipped_not_fatal():
    report = {"minor_issues": [_f("Distraction", "UNDERSTANDABLE", "Low",
                                  regions=[{"screen_index": 7, "x": 0.1, "y": 0.1, "width": 0.1, "height": 0.1},
                                           {"screen_index": 0, "x": "?", "y": 0, "width": 1, "height": 1}]),
                               _f("Memory Challenge", "NOT A TENET", "Low")]}
    out = fc.build_callouts(report, FRAME)
    assert [f["locations"] for f in out["findings"]] == [[], []]
    assert out["findings"][1]["tenet_color"] == "#4A4744"


def test_instructions_use_tenet_coloured_annotations():
    """Figma's AI may only add review feedback as native annotations (2026-12-22)."""
    t = fc.DISPLAY_INSTRUCTIONS
    assert "native annotation" in t and "category_color" in t and "label_markdown" in t


def test_annotation_has_tenet_category_and_bold_trap_name():
    report = {"moderate_issues": [_f("Distraction", "COMFORTABLE", "Medium", headline="DISTRACTION headline")]}
    a = fc.build_callouts(report, FRAME)["findings"][0]["annotation"]
    assert a["category"] == "Distraction" and a["category_color"] == "red"     # trap name, Tenet colour
    assert a["label_markdown"] == ("DISTRACTION headline\n"
                                   "Medium severity · Medium confidence\n**Fix:** Try this.")
    assert len(set(fc.TENET_ANNOTATION_COLORS[t] for t in
                   ("UNDERSTANDABLE", "COMFORTABLE", "RESPONSIVE", "EFFICIENT", "ACCURATE",
                    "PROTECTIVE", "HABITUATING", "BEAUTIFUL"))) == 8


def test_fix_is_one_short_sentence():
    assert fc._first_sentence("Consider a bolder style. It may also help to add a label.") == "Consider a bolder style."
    assert len(fc._first_sentence("word " * 100)) <= fc.SHORT
    assert len(set(fc.TENET_ANNOTATION_COLORS[t] for t in
                   ("UNDERSTANDABLE", "COMFORTABLE", "RESPONSIVE", "EFFICIENT", "ACCURATE",
                    "PROTECTIVE", "HABITUATING", "BEAUTIFUL"))) == 8


def test_analyze_figma_returns_callouts(monkeypatch, tmp_path):
    seen = []
    from src import mcp_server, figma_analyzer as fa, analyzer as an
    from PIL import Image
    png = tmp_path / "f.png"; Image.new("RGB", (100, 200), "white").save(png)
    monkeypatch.setenv("FIGMA_TOKEN", "t")
    monkeypatch.setattr(fa.FigmaAnalyzer, "__init__", lambda self: None)
    monkeypatch.setattr(fa.FigmaAnalyzer, "analyze_figma_file", lambda self, url, d=None, **k: {
        "frames": [{**FRAME, "image_path": str(png)}], "file_info": {"name": "Shop"}})
    report = {"critical_issues": [_f("Invisible Element", "UNDERSTANDABLE",
                                     regions=[{"screen_index": 0, "x": 0.5, "y": 0.5, "width": 0.1, "height": 0.1}])]}
    monkeypatch.setattr(an.UITrapsAnalyzer, "__init__", lambda self: None)
    monkeypatch.setattr(an.UITrapsAnalyzer, "analyze_flow_diagram",
                        lambda self, frames, user_context, verbosity="standard": seen.append(verbosity) or
                        {"report": report, "metadata": {}, "html": "<p>r</p>", "markdown": "m"})
    monkeypatch.setattr(mcp_server, "_precheck", lambda *a: (True, None))
    monkeypatch.setattr(mcp_server, "_commit", lambda *a: {"credits_used": 1})
    out = mcp_server.analyze_figma("https://www.figma.com/design/abc/x?node-id=12-34", "u", "t")
    assert "report_html" not in out and "report_markdown" not in out   # compact by default
    assert out["figma_callouts"]["findings"][0]["locations"] == [{"x": 500, "y": 1000, "width": 100, "height": 200}]
    assert "annotation" in out["figma_display_instructions"] and "figma_draw_scripts" not in out
    assert seen == ["brief"] and out["timing"]["write_up"] == "brief"   # Figma: brief write-ups
    f0 = out["figma_callouts"]["findings"][0]
    assert not {"tenet", "trap_number"} & set(f0)        # not shown, not sent
    assert {"description", "recommendation"} <= set(f0)  # brief text kept for users who choose the chat
    assert "model" not in out["timing"] and "steps" not in out["timing"]   # internal: log only
    assert "Leave every other annotation alone" in out["figma_display_instructions"]


def test_full_report_on_request(monkeypatch, tmp_path):
    seen = []
    from src import mcp_server, figma_analyzer as fa, analyzer as an
    from PIL import Image
    png = tmp_path / "f.png"; Image.new("RGB", (100, 200), "white").save(png)
    monkeypatch.setenv("FIGMA_TOKEN", "t")
    monkeypatch.setattr(fa.FigmaAnalyzer, "__init__", lambda self: None)
    monkeypatch.setattr(fa.FigmaAnalyzer, "analyze_figma_file", lambda self, url, d=None, **k: {
        "frames": [{**FRAME, "image_path": str(png)}], "file_info": {"name": "Shop"}})
    monkeypatch.setattr(an.UITrapsAnalyzer, "__init__", lambda self: None)
    monkeypatch.setattr(an.UITrapsAnalyzer, "analyze_flow_diagram",
                        lambda self, frames, user_context, verbosity="standard": seen.append(verbosity) or
                        {"report": {}, "metadata": {}, "html": "<p>r</p>", "markdown": "m"})
    monkeypatch.setattr(mcp_server, "_precheck", lambda *a: (True, None))
    monkeypatch.setattr(mcp_server, "_commit", lambda *a: {"credits_used": 1})
    out = mcp_server.analyze_figma("https://www.figma.com/design/abc/x?node-id=12-34", "u", "t",
                                   include_full_report=True)
    assert out["report_html"] == "<p>r</p>" and out["report_markdown"] == "m"
    assert list(out)[-1] == "report_html"
    assert seen == ["standard"]                                          # full report: full write-up


def test_draw_scripts_embed_the_callouts_and_stay_short():
    from src.figma_draw_script import build_draw_scripts, MAX_CHARS
    long = "A sentence about the problem that runs on. " * 8
    report = {"minor_issues": [_f(f"Trap {i}", "UNDERSTANDABLE", "Low", problem=long, recommendation=long,
                                  regions=[{"screen_index": 0, "x": 0.1, "y": 0.05 * i, "width": 0.2, "height": 0.05}])
                               for i in range(16)]}
    scripts = build_draw_scripts(fc.build_callouts(report, FRAME))
    assert len(scripts) > 1 and all(len(s) <= MAX_CHARS for s in scripts)
    assert '"first":true' in scripts[0] and all('"first":false' in s for s in scripts[1:])
    assert all('"id":"12:34"' in s and "#2B4C6F" in s for s in scripts)
    assert sum(s.count('"n":"') for s in scripts) == 16


def test_worth_a_closer_look_reaches_figma():
    from src.figma_callouts import build_callouts
    rep = {"potential_issues": [{"trap_name": "INVISIBLE ELEMENT", "why_it_matters": "Users may miss the save link.",
                                 "check": "Click through the prototype."}]}
    out = build_callouts(rep, {"id": "1:2", "name": "F", "width": 100, "height": 100})
    assert out["worth_a_closer_look"] == [{"trap_name": "Invisible Element", "question": "Users may miss the save link.",
                                           "check": "Click through the prototype."}]
