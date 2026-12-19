"""/api/chat-with-files: the chat looks at attached screenshots and bills the screens found
(1 credit per 1-10), never the question itself."""

import asyncio
import io
import json

import pytest
from fastapi import HTTPException
from PIL import Image
from starlette.datastructures import Headers, UploadFile

import app as app_module
from src import billing, screen_groups


@pytest.fixture(autouse=True)
def _billing_on(monkeypatch):
    monkeypatch.setenv("DEV_MODE", "false")


class _NoDbSession:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _png(name="shot.png"):
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(buf, format="PNG")
    buf.seek(0)
    return UploadFile(file=buf, filename=name, headers=Headers({"content-type": "image/png"}))


class _FakeChat:
    def __init__(self, degraded=False):
        self.calls = []
        self.degraded = degraded

    def handle_chat(self, message, history=None, images=None):
        self.calls.append({"message": message, "history": history, "images": images})
        return {"response": "Looks like an Invisible Element.", "sources": [], "usage": {},
                "mode": "chat", "degraded": self.degraded}


class _FakeAnalyzer:
    def _load_image(self, path):
        return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "x"}}


@pytest.fixture
def env(monkeypatch):
    chat = _FakeChat()
    seen = {"charged": [], "logged": [], "questions": [], "boxes": [[]]}
    monkeypatch.setattr(app_module, "get_chat_service", lambda: chat)
    monkeypatch.setattr(app_module, "get_analyzer", lambda: _FakeAnalyzer())
    monkeypatch.setattr(screen_groups, "find_screens_many", lambda a, paths: (seen["boxes"][:len(paths)], None))
    monkeypatch.setattr(app_module, "Session", _NoDbSession)
    monkeypatch.setattr(billing, "is_exempt", lambda uid: False)
    monkeypatch.setattr(billing, "precheck", lambda s, uid, n: (True, 9, "ok"))
    monkeypatch.setattr(billing, "charge", lambda s, uid, n: seen["charged"].append(n) or (n, 9 - n))
    monkeypatch.setattr(billing, "remaining_analyses", lambda s, uid: 9)
    monkeypatch.setattr(app_module, "log_analysis", lambda *a, **k: seen["logged"].append(a))
    monkeypatch.setattr(app_module, "_record_question", lambda *a, **k: seen["questions"].append(a))
    seen["chat"] = chat
    return seen


def _call(files, message="Which Trap is this?", history="[]", user=None):
    return asyncio.run(app_module.api_chat_with_files(
        message=message, conversationHistory=history, files=files, user=user or {"id": "106"}))


def test_one_screen_costs_one_credit_and_the_question_is_free(env):
    out = _call([_png()])
    assert out["response"].startswith("Looks like")
    assert out["screens_found"] == 1 and out["credits_used"] == 1 and out["credits_remaining"] == 8
    assert env["charged"] == [1]
    assert env["questions"] == []                       # not counted as a question
    call = env["chat"].calls[0]
    assert call["images"] and call["images"][0]["type"] == "image"
    assert call["message"] == "Which Trap is this?"


def test_billed_by_screens_found_one_credit_per_ten(env):
    """One screenshot showing 12 screens: 2 credits."""
    env["boxes"] = [[{"x": 0}] * 12]
    out = _call([_png()])
    assert out["screens_found"] == 12 and env["charged"] == [2]


def test_turned_away_before_answering_when_out_of_credits(env, monkeypatch):
    monkeypatch.setattr(billing, "precheck", lambda s, uid, n: (False, 0, "You're out of credits"))
    with pytest.raises(HTTPException) as ei:
        _call([_png()])
    assert ei.value.status_code == 402
    assert env["chat"].calls == [] and env["charged"] == []


def test_no_answer_no_charge(env):
    env["chat"].degraded = True
    out = _call([_png()])
    assert env["charged"] == [] and "credits_used" not in out


def test_smoke_test_accounts_not_charged(env, monkeypatch):
    monkeypatch.setattr(billing, "is_exempt", lambda uid: True)
    out = _call([_png()])
    assert env["charged"] == [] and out["credits_used"] == 0


def test_empty_message_gets_a_default_question(env):
    _call([_png()], message="  ")
    assert "UI Traps" in env["chat"].calls[0]["message"]


def test_history_passed_through_and_bad_turns_dropped(env):
    hist = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
            {"role": "system", "content": "x"}, "junk"]
    _call([_png()], history=json.dumps(hist))
    assert env["chat"].calls[0]["history"] == hist[:2]


def test_rejects_other_file_types(env):
    bad = UploadFile(file=io.BytesIO(b"hello"), filename="notes.txt",
                     headers=Headers({"content-type": "text/plain"}))
    with pytest.raises(HTTPException) as ei:
        _call([bad])
    assert ei.value.status_code == 400


def test_text_only_chat_route_unchanged():
    import inspect
    params = inspect.signature(app_module.api_chat).parameters
    assert list(params) == ["request", "user"]
