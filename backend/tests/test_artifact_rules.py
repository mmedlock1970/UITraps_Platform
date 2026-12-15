"""
What one analysis takes (Steve, 2026-12-14): ONE PDF, or ONE Figma frame, or up to 20 images —
and a Figma link means the frame it points to, never the whole file.
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import app as app_module
from src import figma_analyzer as fa
from src.analyzer import MAX_FLOW_SCREENS


def _f(name, ct):
    return SimpleNamespace(filename=name, content_type=ct)


PNG, PDF = "image/png", "application/pdf"


@pytest.mark.parametrize("files,figma", [
    ([_f("a.png", PNG)], None),
    ([_f(f"{i}.png", PNG) for i in range(MAX_FLOW_SCREENS)], None),
    ([_f("doc.pdf", PDF)], None),
    ([], "https://www.figma.com/design/abc/x?node-id=1-2"),
])
def test_allowed(files, figma):
    app_module._check_artifact_rule(files, figma)


@pytest.mark.parametrize("files,figma,words", [
    ([_f("a.pdf", PDF), _f("b.pdf", PDF)], None, "one PDF at a time"),
    ([_f("a.pdf", PDF), _f("b.png", PNG)], None, "not both"),
    ([_f("a.png", PNG)], "https://www.figma.com/design/abc/x?node-id=1-2", "not both"),
    ([_f(f"{i}.png", PNG) for i in range(MAX_FLOW_SCREENS + 1)], None, f"up to {MAX_FLOW_SCREENS} screenshots"),
])
def test_refused_with_a_clear_reason(files, figma, words):
    with pytest.raises(HTTPException) as e:
        app_module._check_artifact_rule(files, figma)
    assert e.value.status_code == 400 and words in e.value.detail


# ── Figma: the linked frame only ──────────────────────────────────────────────

class _Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code = data, status

    def json(self):
        return self._d

    def raise_for_status(self):
        pass


def _figma(monkeypatch, node):
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
        calls.append((url, params))
        return _Resp({"name": "Bank app", "nodes": {"12:34": {"document": node}} if node else {}})
    monkeypatch.setattr(fa.requests, "get", fake_get)
    an = fa.FigmaAnalyzer.__new__(fa.FigmaAnalyzer)
    an.base_url, an.headers = "https://api.figma.com/v1", {}
    return an, calls


def test_node_ids_are_normalized():
    assert fa.normalize_node_id("12-34") == "12:34"
    assert fa.normalize_node_id("12%3A34") == "12:34"


def test_whole_file_link_is_refused_with_instructions(monkeypatch):
    an, calls = _figma(monkeypatch, None)
    with pytest.raises(fa.FrameLinkRequired, match="Copy link to selection"):
        an.get_linked_frame("https://www.figma.com/design/abc123/Bank-app")
    assert calls == []                      # refused before calling Figma


def test_page_link_is_refused(monkeypatch):
    an, _ = _figma(monkeypatch, {"type": "CANVAS", "name": "Page 1"})
    with pytest.raises(fa.FrameLinkRequired, match="whole page"):
        an.get_linked_frame("https://www.figma.com/design/abc123/Bank-app?node-id=12-34")


def test_frame_link_exports_just_that_frame(monkeypatch, tmp_path):
    an, calls = _figma(monkeypatch, {"type": "FRAME", "name": "Login flow",
                                     "absoluteBoundingBox": {"width": 1600, "height": 1100}})
    exported = []
    monkeypatch.setattr(an, "export_frame_as_image", lambda key, node: exported.append((key, node)) or b"png")
    res = an.analyze_figma_file("https://www.figma.com/design/abc123/Bank-app?node-id=12-34&t=x", str(tmp_path))
    assert exported == [("abc123", "12:34")]
    assert [f["name"] for f in res["frames"]] == ["Login flow"] and res["total_frames"] == 1
    assert calls[0][1]["ids"] == "12:34"


def test_connector_figma_returns_the_instructions(monkeypatch):
    from src import mcp_server
    monkeypatch.setenv("FIGMA_TOKEN", "t")

    def refuse(self, url, out_dir=None, **k):
        raise fa.FrameLinkRequired("That Figma link points to a whole file. " + fa.FRAME_LINK_HELP)
    monkeypatch.setattr(fa.FigmaAnalyzer, "__init__", lambda self: None)
    monkeypatch.setattr(fa.FigmaAnalyzer, "analyze_figma_file", refuse)
    out = mcp_server.analyze_figma("https://www.figma.com/design/abc/x", "u", "t")
    assert "Copy link to selection" in out["error"]


def test_figma_estimate_requires_sign_in():
    """The Figma cost estimate uses our Figma account: signed-in users only (Steve, 2026-12-14)."""
    from fastapi.testclient import TestClient
    import app as app_module
    r = TestClient(app_module.app).post("/estimate-figma", data={"figma_url": "https://www.figma.com/design/ABC/x?node-id=1-2"})
    assert r.status_code in (401, 403)
