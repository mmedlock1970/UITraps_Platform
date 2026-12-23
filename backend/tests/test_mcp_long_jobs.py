"""Long analyses answer in time with a job_id and finish in the background (Figma's agent timed
out waiting, 2026-12-22). Fast ones still return the result directly."""
import time
from src import mcp_server as ms
from src.mcp_context import mcp_api_key


def _tool(delay, seen=None):
    def analyze_thing(x: int) -> dict:
        if seen is not None:
            seen.append(mcp_api_key.get())        # the caller's key reaches the worker (billing)
        time.sleep(delay)
        return {"report_html": f"r{x}"}
    return ms._ticketed(analyze_thing)


def test_fast_analysis_returns_result_directly(monkeypatch):
    monkeypatch.setattr(ms, "INLINE_WAIT", 2)
    assert _tool(0)(x=1) == {"report_html": "r1"}


def test_slow_analysis_gives_job_id_then_result(monkeypatch):
    monkeypatch.setattr(ms, "INLINE_WAIT", 0.2)
    seen = []
    tok = mcp_api_key.set("key-A")
    try:
        out = _tool(0.6, seen)(x=7)
        assert out["status"] == "running" and out["job_id"]
        first = ms.get_analysis_result(out["job_id"])
        for _ in range(20):                       # each call waits up to INLINE_WAIT
            if first.get("status") != "running":
                break
            first = ms.get_analysis_result(out["job_id"])
        assert first == {"report_html": "r7"}
        assert ms.get_analysis_result(out["job_id"]) == {"report_html": "r7"}   # can collect again
    finally:
        mcp_api_key.reset(tok)
    assert seen == ["key-A"]


def test_someone_else_cannot_collect(monkeypatch):
    monkeypatch.setattr(ms, "INLINE_WAIT", 0.1)
    tok = mcp_api_key.set("key-A")
    try:
        job = _tool(0.3)(x=2)["job_id"]
    finally:
        mcp_api_key.reset(tok)
    tok = mcp_api_key.set("key-B")
    try:
        assert "error" in ms.get_analysis_result(job)
    finally:
        mcp_api_key.reset(tok)


def test_unknown_job():
    assert "error" in ms.get_analysis_result("nope")


def test_failed_job_reports_error(monkeypatch):
    monkeypatch.setattr(ms, "INLINE_WAIT", 0.1)

    def analyze_boom() -> dict:
        time.sleep(0.3)
        raise RuntimeError("bad")
    job = ms._ticketed(analyze_boom)()["job_id"]
    time.sleep(0.4)
    assert "bad" in ms.get_analysis_result(job)["error"]


def test_server_instructions_forbid_lookalike_findings():
    text = ms.mcp.instructions
    assert "get_analysis_result" in text and "don't substitute your own trap analysis" in text


def test_compact_parts_come_before_the_big_html(monkeypatch):
    """Figma's agent cut the result short before the findings: report_html (images, 100s of KB)
    must come last, call-outs and markdown first."""
    monkeypatch.setattr(ms, "INLINE_WAIT", 2)

    def analyze_x() -> dict:
        return {"report_html": "<big>", "report_markdown": "md", "credits_used": 1,
                "figma_callouts": {"findings": []}, "figma_display_instructions": "draw"}
    keys = list(ms._ticketed(analyze_x)().keys())
    assert keys[:3] == ["completion_note", "figma_display_instructions", "figma_callouts"]
    assert keys[-1] == "report_html" and set(keys) == {"report_html", "report_markdown", "credits_used",
                                                       "figma_callouts", "figma_display_instructions",
                                                       "completion_note"}


def test_users_are_told_an_analysis_takes_a_minute_or_two():
    assert "1–2 minutes" in ms.mcp.instructions
    assert "1–2 minutes" in (ms.analyze_figma.__doc__ or "")
    assert "still working" in ms._still_running("j")["message"]


def test_figma_results_are_put_on_the_canvas_not_only_summarized():
    assert "canvas" in ms.mcp.instructions and "in the chat, or both" in ms.mcp.instructions
    assert "figma_display_instructions" in (ms.get_analysis_result.__doc__ or "")
    from src.figma_callouts import DISPLAY_INSTRUCTIONS
    assert "chat only, skip this" in DISPLAY_INSTRUCTIONS


def test_completion_note_reports_time_and_credits():
    out = ms._with_completion_note({"screens_found": 14, "credits_used": 2, "credits_remaining": 47}, 98.4)
    assert out["completion_note"] == "Analysis time: 1 min 38 s (14 screens). Credits used: 2 · Credits remaining: 47."
    assert "completion_note" not in ms._with_completion_note({"error": "x"}, 5)
    assert ms._with_completion_note({"credits_used": 1}, 12)["completion_note"] == "Analysis time: 12 s. Credits used: 1."
    assert list(ms._compact_first({"report_html": "h", "completion_note": "n", "status": "s"}))[:2] == ["status", "completion_note"]


def test_a_tool_that_raises_timeouterror_is_an_error_not_still_running(monkeypatch):
    monkeypatch.setattr(ms, "INLINE_WAIT", 2)

    def analyze_x() -> dict:
        raise TimeoutError("socket timed out")
    import pytest
    with pytest.raises(TimeoutError):
        ms._ticketed(analyze_x)()
