"""Opus for analyses, Sonnet for the screen finder/merge and for questions (Steve, 2026-12-14)."""
import os
from src.analyzer import UITrapsAnalyzer


def test_analyses_use_opus_helpers_use_sonnet(monkeypatch):
    monkeypatch.delenv("ANALYSIS_MODEL", raising=False)
    a = UITrapsAnalyzer(api_key="test")
    assert a.model == "claude-opus-5-5"
    assert a.helper_model == "claude-sonnet-5-5"


def test_analysis_model_can_be_changed_on_the_server(monkeypatch):
    monkeypatch.setenv("ANALYSIS_MODEL", "claude-sonnet-5-5")
    assert UITrapsAnalyzer(api_key="test").model == "claude-sonnet-5-5"


def test_questions_default_to_sonnet():
    import inspect
    from src import mcp_server
    import app as app_module
    assert 'os.environ.get("CHAT_AI_MODEL", "claude-sonnet-5-5")' in inspect.getsource(mcp_server)
    assert 'os.environ.get("CHAT_AI_MODEL", "claude-sonnet-5-5")' in inspect.getsource(app_module)
