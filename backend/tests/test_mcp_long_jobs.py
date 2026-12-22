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
        if first.get("status") == "running":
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
