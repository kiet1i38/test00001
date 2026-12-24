"""Offline checks for the actual Windows helper and Python storage."""
import os
from pathlib import Path

import pytest

from m_tui.models import BackendUnavailableError
from m_tui.protocol import ProtocolBackend, _default_binary_path
from m_tui.setup import cookie_path, save_cookies

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows integration")


@pytest.mark.parametrize("override", [False, True])
async def test_windows_cookie_location_and_acl(tmp_path, monkeypatch, override):
    helper = Path(__file__).resolve().parents[1] / "bin" / "m-tui-protocol.exe"
    if not helper.exists():
        pytest.skip("Build the Windows helper for integration tests")
    assert Path(_default_binary_path()) == helper
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    base = tmp_path
    if override:
        base = tmp_path / "custom path"
        monkeypatch.setenv("XDG_CONFIG_HOME", str(base))
    path = cookie_path()
    assert path == base / "m-tui" / "cookies.json"
    save_cookies(path, {"c_user": "1", "datr": "fixture", "xs": "fixture"})
    # Invalid JSON forces a deterministic failure before any network access.
    path.write_bytes(b"{")
    backend = ProtocolBackend()
    try:
        with pytest.raises(BackendUnavailableError, match="one JSON object"):
            await backend.start()
    finally:
        await backend.close()


def test_portable_menu_and_storage(tmp_path, monkeypatch):
    from m_tui import login
    from m_tui.media import media_cache_dir
    from tools import windows_entry as launcher

    for key in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "PLAYWRIGHT_BROWSERS_PATH",
                "M_TUI_FACEBOOK_HOST", "M_TUI_DEBUG_LOG"):
        monkeypatch.setenv(key, "unused")
    root = tmp_path / "portable app"
    launcher.configure_portable(root)
    assert cookie_path() == root / "data" / "m-tui" / "cookies.json"
    assert media_cache_dir() == root / "data" / "m-tui" / "media"
    assert Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]) == root / "data" / "chromium"
    assert Path(os.environ["M_TUI_DEBUG_LOG"]).parent == root / "data"

    def fake_login():
        return login.main(
            confirm=lambda _: "y",
            session_factory=lambda: {"c_user": "1", "xs": "fixture", "datr": "fixture"},
        )

    calls = []
    monkeypatch.setattr(launcher, "login", fake_login)
    monkeypatch.setattr(launcher, "main", lambda args: calls.append(
        (args, os.environ["M_TUI_FACEBOOK_HOST"])
    ))
    choices = iter(["2", "", "", "5", "2", "5", "4", "3", "0"])
    monkeypatch.setattr("builtins.input", lambda _: next(choices))
    assert launcher.menu() == 0
    assert cookie_path().is_file()
    assert calls[:-1] == [
        ([], "www.facebook.com"),
        ([], "web.facebook.com"),
        ([], "www.facebook.com"),
        ([], "web.facebook.com"),
        (["restore"], "www.facebook.com"),
    ]
    assert calls[-1][0] == ["--demo"]


def test_portable_cli_default_host(tmp_path, monkeypatch):
    from tools import windows_entry as launcher

    for key in ("M_TUI_FACEBOOK_HOST", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
                "PLAYWRIGHT_BROWSERS_PATH", "M_TUI_DEBUG_LOG"):
        monkeypatch.delenv(key, raising=False)
    launcher.configure_portable(tmp_path)
    assert os.environ["M_TUI_FACEBOOK_HOST"] == "www.facebook.com"
    monkeypatch.setenv("M_TUI_FACEBOOK_HOST", "web.facebook.com")
    launcher.configure_portable(tmp_path)
    assert os.environ["M_TUI_FACEBOOK_HOST"] == "web.facebook.com"
