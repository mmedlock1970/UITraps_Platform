"""An expired Figma access key (ours) must not be reported as "this file is private" (both are 403)."""
import pytest
from types import SimpleNamespace

from src.figma_analyzer import FigmaTokenExpired, _raise_for_figma_status


def _resp(code, err):
    import requests
    r = requests.Response()
    r.status_code = code
    r._content = ('{"status": %d, "err": "%s"}' % (code, err)).encode()
    r.url = "https://api.figma.com/v1/files/x"
    return r


def test_expired_token_403_is_ours():
    with pytest.raises(FigmaTokenExpired):
        _raise_for_figma_status(_resp(403, "Token expired"))
    with pytest.raises(FigmaTokenExpired):
        _raise_for_figma_status(_resp(403, "Invalid token"))
    with pytest.raises(FigmaTokenExpired):
        _raise_for_figma_status(_resp(401, "Token has expired"))


def test_a_genuinely_private_file_is_still_a_403():
    import requests
    with pytest.raises(requests.HTTPError):
        _raise_for_figma_status(_resp(403, "Forbidden"))


def test_ok_passes():
    _raise_for_figma_status(_resp(200, ""))


def test_app_answers_503_with_our_side_message(monkeypatch):
    from fastapi.testclient import TestClient
    import app as app_module

    def boom(*a, **k):
        raise FigmaTokenExpired("Token expired")
    monkeypatch.setattr(app_module.FigmaAnalyzer, "analyze_figma_file", boom)
    monkeypatch.setattr(app_module, "is_figma_available", lambda: True)
    app_module.app.dependency_overrides[app_module.get_current_user] = lambda: {"id": "500"}
    try:
        r = TestClient(app_module.app).post("/api/count-screens", data={"figma_url": "https://www.figma.com/design/k/n?node-id=1-2"})
    finally:
        app_module.app.dependency_overrides.pop(app_module.get_current_user, None)
    assert r.status_code == 503 and "not with your file" in r.json()["detail"]
