"""
Screens counted when a design is added, and that count as the price (Steve, 2026-12-19).

Guards:
- The finder asks the model once per image per hour (count first, analysis reuses it).
- POST /api/count-screens returns screens, credits and a count_id, for signed-in users.
- /api/ask with that count_id, same user, same design: charged exactly the credits shown, even if
  the analysis then finds a different number. Another user, another file or no id: normal rule.
- /analyze-pdf (chat-style input) bills the screens found, not one per page by size.
"""
import asyncio
import io
from types import SimpleNamespace

import pytest

import app as app_module
from src import billing, screen_counts, screen_groups


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setenv("DEV_MODE", "false")
    screen_counts._reset_for_tests()
    screen_groups._finder_cache.clear()
    yield
    screen_counts._reset_for_tests()
    screen_groups._finder_cache.clear()


def _boxes(n):
    return [{"label": f"S{i}", "x": (i % 4) * 0.25, "y": (i // 4) * 0.3, "width": 0.2, "height": 0.25}
            for i in range(n)]


# ── Finder cache ──────────────────────────────────────────────────────────────

class _FakeAnalyzer:
    model = helper_model = "m"

    def __init__(self, n):
        self.calls = 0
        self.n = n

    def _load_image(self, path):
        return {"type": "text", "text": "img"}

    def _create_message(self, **kw):
        self.calls += 1
        block = SimpleNamespace(type="tool_use", name="report_screens", input={"screens": _boxes(self.n)})
        return SimpleNamespace(content=[block], usage=None)


def test_finder_answers_the_same_image_once(tmp_path, monkeypatch):
    monkeypatch.setattr("src.analyzer._usage_from_response", lambda r, m: None)
    img = tmp_path / "page.png"
    img.write_bytes(b"same bytes")
    fa = _FakeAnalyzer(11)
    first, _ = screen_groups.find_screens(fa, str(img))
    copy = tmp_path / "copy.png"
    copy.write_bytes(b"same bytes")          # rendered again under another name: same content
    second, usage = screen_groups.find_screens(fa, str(copy))
    assert fa.calls == 1 and len(first) == len(second) == 11 and usage is None


def test_finder_failure_is_not_cached(tmp_path):
    img = tmp_path / "page.png"
    img.write_bytes(b"x")

    class Broken(_FakeAnalyzer):
        def _create_message(self, **kw):
            self.calls += 1
            raise RuntimeError("overloaded")

    b = Broken(0)
    assert screen_groups.find_screens(b, str(img)) == ([], None)
    screen_groups.find_screens(b, str(img))
    assert b.calls == 2


def test_screens_from_found_matches_the_analyzer_rule():
    assert screen_groups.screens_from_found([_boxes(11)]) == 11
    assert screen_groups.screens_from_found([[], [], []]) == 3          # three single-screen pages
    assert screen_groups.screens_from_found([_boxes(30), _boxes(30)]) == screen_groups.MAX_CLOSE_LOOK_SCREENS
    assert screen_groups.screens_from_found([]) == 1


# ── Count records ─────────────────────────────────────────────────────────────

def test_count_only_matches_same_user_and_design():
    cid = screen_counts.record("500", screen_counts.pdf_key(b"pdf"), 11)
    assert screen_counts.screens_for(cid, "500", screen_counts.pdf_key(b"pdf")) == 11
    assert screen_counts.screens_for(cid, "501", screen_counts.pdf_key(b"pdf")) is None
    assert screen_counts.screens_for(cid, "500", screen_counts.pdf_key(b"other")) is None
    assert screen_counts.screens_for("nope", "500", screen_counts.pdf_key(b"pdf")) is None
    assert screen_counts.screens_for(None, "500", screen_counts.pdf_key(b"pdf")) is None


def test_counts_are_rate_limited_per_user():
    for _ in range(screen_counts.COUNTS_PER_USER_PER_HOUR):
        assert screen_counts.allow("500")
    assert not screen_counts.allow("500")
    assert screen_counts.allow("501")


# ── The endpoint ──────────────────────────────────────────────────────────────

def _pdf_bytes():
    fitz = pytest.importorskip("fitz")
    doc = fitz.open()
    doc.new_page(width=1584, height=1224)
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient
    app_module.app.dependency_overrides[app_module.get_current_user] = lambda: {"id": "500"}
    monkeypatch.setattr(screen_groups, "find_screens_many", lambda a, paths: ([_boxes(11)], None))
    monkeypatch.setattr(app_module, "get_analyzer", lambda: object())
    yield TestClient(app_module.app)
    app_module.app.dependency_overrides.pop(app_module.get_current_user, None)


def test_count_endpoint_counts_a_pdf(client):
    data = _pdf_bytes()
    r = client.post("/api/count-screens", files={"file": ("flow.pdf", data, "application/pdf")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["screens"] == 11 and body["credits"] == 2 and body["pages"] == 1
    assert screen_counts.screens_for(body["count_id"], "500", screen_counts.pdf_key(data)) == 11


def test_count_endpoint_refuses_screenshots_and_nothing(client):
    r = client.post("/api/count-screens", files={"file": ("a.png", b"png", "image/png")})
    assert r.status_code == 400
    assert client.post("/api/count-screens", data={}).status_code == 400


def test_count_endpoint_needs_sign_in():
    from fastapi.testclient import TestClient
    r = TestClient(app_module.app).post("/api/count-screens", data={"figma_url": "https://figma.com/x"})
    assert r.status_code in (401, 403)


def test_ask_accepts_screen_count_id():
    import inspect
    assert "screen_count_id" in inspect.signature(app_module.unified_ask).parameters


# ── /api/ask honours the count ────────────────────────────────────────────────

class _Upload:
    def __init__(self, data, name="flow.pdf", ct="application/pdf"):
        self._f = io.BytesIO(data)
        self.filename, self.content_type = name, ct

    async def read(self):
        return self._f.read()

    async def seek(self, n):
        self._f.seek(n)


def test_counted_screens_matches_only_the_counted_design():
    cid = screen_counts.record("500", screen_counts.pdf_key(b"pdf"), 11)
    fig = screen_counts.record("500", screen_counts.figma_key("https://figma.com/f?node-id=1"), 4)
    run = asyncio.run
    assert run(app_module._counted_screens(cid, "500", [_Upload(b"pdf")], None)) == 11
    assert run(app_module._counted_screens(cid, "500", [_Upload(b"changed")], None)) is None
    assert run(app_module._counted_screens(cid, "501", [_Upload(b"pdf")], None)) is None
    assert run(app_module._counted_screens(None, "500", [_Upload(b"pdf")], None)) is None
    assert run(app_module._counted_screens(fig, "500", [], " https://figma.com/f?node-id=1 ")) == 4


class _NoDbSession:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_shown_price_is_final(monkeypatch):
    """Counted 11 (2 credits, taken up front); the analysis then finds 25: still 2 credits."""
    extra, back = [], []
    monkeypatch.setattr(app_module, "Session", _NoDbSession)
    monkeypatch.setattr(billing, "charge", lambda s, uid, n: extra.append(n) or (n, 3))
    monkeypatch.setattr(billing, "give_back", lambda s, uid, a: back.append(a))
    monkeypatch.setattr(billing, "remaining_analyses", lambda s, uid: 3)

    @app_module._refund_ask_on_failure
    async def ok():
        state = app_module._ask_billing.get()
        state.update(user_id="500", screens=11, fixed=True)
        state["allocations"].append({"monthly": 2})
        state["credits"] += 2
        app_module._note_ask_screens(25)
        return {"success": True}

    out = asyncio.run(ok())
    assert extra == [] and back == []
    assert out["credits_used"] == 2 and out["screens_found"] == 25


def test_without_a_count_the_bill_still_settles_to_screens_found(monkeypatch):
    extra = []
    monkeypatch.setattr(app_module, "Session", _NoDbSession)
    monkeypatch.setattr(billing, "charge", lambda s, uid, n: extra.append(n) or (n, 3))
    monkeypatch.setattr(billing, "remaining_analyses", lambda s, uid: 3)

    @app_module._refund_ask_on_failure
    async def ok():
        state = app_module._ask_billing.get()
        state.update(user_id="500", screens=1)
        state["allocations"].append({"monthly": 1})
        state["credits"] += 1
        app_module._note_ask_screens(11)
        return {"success": True}

    assert asyncio.run(ok())["credits_used"] == 2 and extra == [1]


def test_screens_in_result_prefers_screens_found():
    assert app_module._screens_in_result({"metadata": {"screens_found": 11}}, 1) == 11
    assert app_module._screens_in_result({}, 1) == 1
