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


def test_dib_to_image_bytes_decodes_prtsc_24bit_and_32bit_zero_alpha():
    import io
    from PIL import Image as PILImage
    from m_tui.clipboard import _dib_to_image_bytes, _encode_pil_image_for_clipboard

    # 1. 24-bit BMP stripped of its 14-byte BITMAPFILEHEADER -> CF_DIB payload
    src = PILImage.new("RGB", (6, 4), (40, 140, 220))
    buf = io.BytesIO()
    src.save(buf, format="BMP")
    dib24 = buf.getvalue()[14:]
    res24 = _dib_to_image_bytes(dib24)
    assert res24 is not None
    png24, mime24 = res24
    assert mime24 == "image/png"
    decoded24 = PILImage.open(io.BytesIO(png24))
    assert decoded24.size == (6, 4)
    assert decoded24.getpixel((0, 0))[:3] == (40, 140, 220)

    # 2. Classic Win32 GDI 32-bit BI_RGB screenshot where unused 4th byte is 0x00:
    # must become opaque RGB rather than a completely transparent image.
    w, h = 4, 4
    header = (
        (40).to_bytes(4, "little")
        + w.to_bytes(4, "little")
        + h.to_bytes(4, "little")
        + (1).to_bytes(2, "little")
        + (32).to_bytes(2, "little")
        + (0).to_bytes(4, "little")  # BI_RGB
        + (w * h * 4).to_bytes(4, "little")
        + b"\x00" * 16
    )
    # BGRA pixels with alpha=0
    pixels = bytes([200, 100, 50, 0]) * (w * h)
    res32 = _dib_to_image_bytes(header + pixels)
    assert res32 is not None
    png32, mime32 = res32
    assert mime32 == "image/png"
    decoded32 = PILImage.open(io.BytesIO(png32))
    assert decoded32.size == (4, 4)
    assert decoded32.mode == "RGB"
    assert decoded32.getpixel((0, 0)) == (50, 100, 200)

    # 3. Real RGBA image with partial transparency preserves alpha channel.
    rgba = PILImage.new("RGBA", (4, 4), (10, 20, 30, 128))
    enc_rgba = _encode_pil_image_for_clipboard(rgba)
    assert enc_rgba is not None
    dec_rgba = PILImage.open(io.BytesIO(enc_rgba[0]))
    assert dec_rgba.mode == "RGBA"
    assert dec_rgba.getpixel((0, 0)) == (10, 20, 30, 128)


async def test_windows_alt_v_empty_paste_and_wt_ctrl_v_fallback(monkeypatch):
    import asyncio
    import io
    from PIL import Image as PILImage
    from textual import events
    import m_tui.app as app_mod
    from m_tui.app import MessengerApp
    from m_tui.clipboard import ClipboardRunResult, MAX_CLIPBOARD_BYTES
    from m_tui.demo import DemoBackend

    img = PILImage.new("RGB", (8, 8), (180, 50, 50))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    def fake_runner(argv, *, timeout=3.0, max_bytes=MAX_CLIPBOARD_BYTES):
        key = tuple(argv)
        if key == ("wl-paste", "--list-types"):
            return ClipboardRunResult(returncode=0, stdout=b"text/plain\nimage/png\n")
        if key == ("wl-paste", "--no-newline", "--type", "text/plain"):
            return ClipboardRunResult(returncode=0, stdout=b"https://example.com/pic.png")
        if key == ("wl-paste", "--no-newline", "--type", "image/png"):
            return ClipboardRunResult(returncode=0, stdout=png_bytes)
        return ClipboardRunResult(returncode=1)

    app = MessengerApp(backend=DemoBackend())
    app._resources._clipboard_runner = fake_runner
    app._resources._clipboard_environ = {"WAYLAND_DISPLAY": "wayland-0"}
    app._resources._clipboard_which = lambda name: "/usr/bin/wl-paste" if name == "wl-paste" else None

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause(0.2)
        await pilot.press("enter")
        await pilot.pause(0.2)
        assert app._selected_id is not None

        # 1. Alt+V prefers image even when clipboard has both text + image.
        await pilot.press("alt+v")
        await pilot.pause(0.2)
        staged = app._staging.items(app._selected_id)
        assert len(staged) == 1
        assert staged[0].send_as_image is True
        assert staged[0].display_name.endswith(".png")

        # 2. Empty Paste("") on Windows triggers clipboard image paste.
        app._handle_paste_event("")
        await pilot.pause(0.2)
        assert len(app._staging.items(app._selected_id)) == 2

        # 3. Windows Terminal Ctrl+V rising-edge fallback triggers when focused
        #    and WT swallowed Ctrl+V (no Textual paste event arrived).
        monkeypatch.setattr(app_mod, "is_windows_terminal_foreground", lambda: True)
        monkeypatch.setattr(app_mod, "windows_clipboard_has_non_text_media", lambda: True)
        app._composer_state.win_ctrl_v_down = False
        app._lifecycle.app_focused = True
        monkeypatch.setattr(app_mod, "is_windows_ctrl_v_pressed", lambda: True)
        app._poll_windows_ctrl_v()
        await asyncio.sleep(0.09)
        await pilot.pause(0.2)
        assert len(app._staging.items(app._selected_id)) == 3

        # 4. Does NOT fire when tab is blurred (e.g. another WT tab).
        app._composer_state.win_ctrl_v_down = False
        app.on_app_blur(events.AppBlur())
        app._poll_windows_ctrl_v()
        await asyncio.sleep(0.09)
        await pilot.pause(0.1)
        assert len(app._staging.items(app._selected_id)) == 3

        # 5. Does NOT double-fire if Textual handled a Paste during the grace window.
        app.on_app_focus(events.AppFocus())
        app._composer_state.win_ctrl_v_down = False
        app._poll_windows_ctrl_v()
        app._handle_paste_event("hello")
        await asyncio.sleep(0.09)
        await pilot.pause(0.1)
        assert len(app._staging.items(app._selected_id)) == 3
