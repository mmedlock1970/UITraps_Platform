"""
Live findings: findings shown while an analysis runs (src/live_findings.py).
"""
import asyncio
import json
import random
from types import SimpleNamespace

import pytest

import app as app_module
from src import live_findings
from src.analyzer import UITrapsAnalyzer

PID = "a1b2c3d4-e5f6-4711-8899-aabbccddeeff"

ANSWER = {
    "summary_headline": "Several issues {appear} to slow \"sign-up\".",
    "summary_narrative": "x",
    "critical_issues": [
        {"trap_name": "IRREVERSIBLE ACTION", "headline": "Submit has no undo }]{[",
         "problem": "p", "regions": [{"screen_index": 1, "x": 0, "y": 0, "width": 1, "height": 1}]},
    ],
    "moderate_issues": [
        {"trap_name": "FORCED SYNTAX", "headline": "Phone field rejects \\\"dashes\\\"", "problem": "p",
         "regions": [{"screen_index": 0, "x": 0, "y": 0, "width": 1, "height": 1}]},
        {"trap_name": "INVISIBLE ELEMENT", "headline": "Rules hidden", "problem": "p"},
    ],
    "minor_issues": [],
    "traps_checked_not_found": [{"trap_name": "DATA LOSS", "headline": "not a finding"}],
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("LIVE_FINDINGS", raising=False)
    live_findings._reset_for_tests()
    yield
    live_findings._reset_for_tests()


def _chunks(text, seed=0):
    rnd = random.Random(seed)
    i = 0
    while i < len(text):
        n = rnd.randint(1, 9)
        yield text[i:i + n]
        i += n


@pytest.mark.parametrize("seed", range(5))
def test_parser_finds_each_finding_once_whatever_the_chunking(seed):
    p = live_findings.FindingsStreamParser()
    got = []
    for c in _chunks(json.dumps(ANSWER), seed):
        got += p.feed(c)
    assert [(b, o["trap_name"]) for b, o in got] == [
        ("critical_issues", "IRREVERSIBLE ACTION"),
        ("moderate_issues", "FORCED SYNTAX"),
        ("moderate_issues", "INVISIBLE ELEMENT"),
    ]
    assert got[0][1]["headline"] == "Submit has no undo }]{["


def test_store_records_dedupes_and_maps_screens():
    assert live_findings.start(PID, "500")
    assert not live_findings.start(PID, "500")            # an id can't be reused
    item = ANSWER["critical_issues"][0]
    live_findings.add_finding(PID, "critical_issues", item, screen_offset=3)
    live_findings.add_finding(PID, "critical_issues", item, screen_offset=3)   # a retry repeats it
    live_findings.add_finding(PID, "minor_issues", {"trap_name": "X"})        # no headline: skipped
    snap = live_findings.snapshot(PID)
    assert snap["findings"] == [{"severity": "critical", "trap_name": "IRREVERSIBLE ACTION",
                                 "headline": "Submit has no undo }]{[", "screen_index": 4}]


def test_off_switch_and_bad_ids(monkeypatch):
    assert not live_findings.start("short", "500")
    monkeypatch.setenv("LIVE_FINDINGS", "off")
    assert not live_findings.start(PID, "500")
    assert live_findings.snapshot(PID) is None


# ── The analyzer's streamed call feeds live findings ─────────────────────────

class _FakeStream:
    def __init__(self, events, final):
        self.events, self.final = events, final

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        return iter(self.events)

    def get_final_message(self):
        return self.final


def _events(text):
    ev = [SimpleNamespace(type="message_start"),
          SimpleNamespace(type="content_block_start", content_block=SimpleNamespace(type="thinking")),
          SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="thinking_delta", thinking="{")),
          SimpleNamespace(type="content_block_start", content_block=SimpleNamespace(type="tool_use"))]
    ev += [SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="input_json_delta", partial_json=c))
           for c in _chunks(text, 7)]
    return ev


def _analyzer(stream):
    a = UITrapsAnalyzer.__new__(UITrapsAnalyzer)
    a.client = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: stream,
                                                        create=lambda **kw: pytest.fail("should stream")))
    return a


def test_streamed_pass_records_findings_and_returns_the_same_message():
    final = object()
    a = _analyzer(_FakeStream(_events(json.dumps(ANSWER)), final))
    live_findings.start(PID, None)
    tok = live_findings.LIVE_TARGET.set((PID, 0))
    try:
        assert a._create_message(model="claude-opus-5-5", max_tokens=20000, messages=[]) is final
    finally:
        live_findings.LIVE_TARGET.reset(tok)
    assert [f["trap_name"] for f in live_findings.snapshot(PID)["findings"]] == [
        "IRREVERSIBLE ACTION", "FORCED SYNTAX", "INVISIBLE ELEMENT"]


def test_pass_without_live_target_records_nothing():
    final = object()
    a = _analyzer(_FakeStream(_events(json.dumps(ANSWER)), final))
    live_findings.start(PID, None)
    assert a._create_message(model="claude-opus-5-5", max_tokens=20000, messages=[]) is final
    assert live_findings.snapshot(PID)["findings"] == []


# ── /api/ask hook and /api/live ───────────────────────────────────────────────

def test_ask_accepts_progress_id_form_field():
    route = next(r for r in app_module.app.routes if getattr(r, "path", "") == "/api/ask")
    assert "progress_id" in [p.name for p in route.dependant.body_params]


def test_tracking_marks_done_or_failed():
    async def ok(**kw):
        assert live_findings.CURRENT_ID.get() == PID
        return {"report_html": "<p/>"}

    async def boom(**kw):
        raise RuntimeError("x")

    asyncio.run(app_module._track_live_findings(ok)(user={"id": 500}, progress_id=PID))
    assert live_findings.snapshot(PID)["phase"] == "done"
    pid2 = PID.replace("a1", "b2")
    with pytest.raises(RuntimeError):
        asyncio.run(app_module._track_live_findings(boom)(user={"id": 500}, progress_id=pid2))
    assert live_findings.snapshot(pid2)["phase"] == "failed"


def test_live_endpoint_only_for_the_owner(monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("DEV_MODE", "false")
    monkeypatch.setattr(app_module, "verify_wordpress_token", lambda t: {"tok500": "500"}.get(t))
    live_findings.start(PID, "500")
    live_findings.add_finding(PID, "minor_issues", {"trap_name": "POOR GROUPING", "headline": "h"})
    c = TestClient(app_module.app)
    assert c.get(f"/api/live/{PID}").status_code == 404
    assert c.get(f"/api/live/{PID}", headers={"Authorization": "Bearer other"}).status_code == 404
    r = c.get(f"/api/live/{PID}", headers={"Authorization": "Bearer tok500"})
    assert r.status_code == 200
    body = r.json()
    assert "user_id" not in body and body["findings"][0]["trap_name"] == "POOR GROUPING"


def test_analysis_cache_ttl(monkeypatch):
    from src.prompts import analysis_cache_control
    assert analysis_cache_control() == {"type": "ephemeral", "ttl": "1h"}
    monkeypatch.setenv("ANALYSIS_CACHE_TTL", "5m")
    assert analysis_cache_control() == {"type": "ephemeral"}


def test_one_hour_cache_writes_cost_twice_input():
    from src.analyzer import _usage_from_response
    u = SimpleNamespace(input_tokens=0, output_tokens=0, cache_read_input_tokens=0,
                        cache_creation_input_tokens=1_000_000,
                        cache_creation=SimpleNamespace(ephemeral_1h_input_tokens=1_000_000))
    assert _usage_from_response(SimpleNamespace(usage=u), "claude-opus-5-5")["cost"] == pytest.approx(8.0)
