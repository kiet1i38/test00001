"""Downloads-folder suggestions and never-overwrite save behavior."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from textual.widgets import Input, Static

from m_tui.actions import (
    TransferDialog,
    display_path,
    downloads_folder,
    next_free_path,
)
from m_tui.app import MessengerApp
from m_tui.demo import DemoBackend
from m_tui.media import media_cache_key
from m_tui.models import Message
from test_actions import running_screen, set_path, static_text


def _home_env(monkeypatch, home: Path) -> None:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.delenv("XDG_DOWNLOAD_DIR", raising=False)


def test_downloads_folder_default_and_missing_fallback(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _home_env(monkeypatch, home)
    assert downloads_folder() == home

    downloads = home / "Downloads"
    downloads.mkdir()
    assert downloads_folder() == downloads
    assert display_path(downloads / "photo.jpg") == "~/Downloads/photo.jpg"
    assert display_path(home) == "~"


def test_downloads_folder_environment_and_config_variants(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _home_env(monkeypatch, home)

    absolute = home / "absolute-downloads"
    absolute.mkdir()
    monkeypatch.setenv("XDG_DOWNLOAD_DIR", str(absolute))
    assert downloads_folder() == absolute

    environmental = home / "environment-downloads"
    environmental.mkdir()
    monkeypatch.setenv("XDG_DOWNLOAD_DIR", "$HOME/environment-downloads")
    assert downloads_folder() == environmental

    configured = home / "configured-downloads"
    configured.mkdir()
    config = home / "config"
    config.mkdir()
    (config / "user-dirs.dirs").write_text(
        'XDG_DOWNLOAD_DIR="$HOME/configured-downloads"\n', encoding="utf-8"
    )
    monkeypatch.setenv("XDG_DOWNLOAD_DIR", "relative/is/not/allowed")
    assert downloads_folder() == configured

    monkeypatch.delenv("XDG_DOWNLOAD_DIR")
    (config / "user-dirs.dirs").write_text(
        f"XDG_DOWNLOAD_DIR={configured}\n", encoding="utf-8"
    )
    assert downloads_folder() == configured

    # A missing selected folder falls back to home, not to another candidate.
    (config / "user-dirs.dirs").write_text(
        'XDG_DOWNLOAD_DIR="$HOME/missing"\n', encoding="utf-8"
    )
    assert downloads_folder() == home


def test_downloads_config_never_evaluates_shell(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    _home_env(monkeypatch, home)
    config = home / "config"
    config.mkdir()
    marker = home / "must-not-exist"
    (config / "user-dirs.dirs").write_text(
        f'XDG_DOWNLOAD_DIR="$HOME/Downloads"; touch {marker}\n',
        encoding="utf-8",
    )
    assert downloads_folder() == downloads
    assert not marker.exists()


def test_next_free_path_compound_unicode_and_dangling_symlink(tmp_path) -> None:
    photo = tmp_path / "photo.jpg"
    photo.touch()
    (tmp_path / "photo (2).jpg").touch()
    assert next_free_path(photo).name == "photo (3).jpg"

    archive = tmp_path / "archive.tar.gz"
    archive.touch()
    assert next_free_path(archive).name == "archive (2).tar.gz"

    plain = tmp_path / "README"
    plain.touch()
    assert next_free_path(plain).name == "README (2)"

    vietnamese = tmp_path / "Ảnh đại diện.jpg"
    vietnamese.touch()
    assert next_free_path(vietnamese).name == "Ảnh đại diện (2).jpg"

    dangling = tmp_path / "dangling.jpg"
    dangling.symlink_to(tmp_path / "missing-target")
    assert next_free_path(dangling).name == "dangling (2).jpg"


async def test_dialog_default_suggestion_bare_name_and_send_unchanged(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    _home_env(monkeypatch, home)

    dialog = TransferDialog(
        "save", "Synthetic", suggested_name="photo.jpg", downloads_dir=downloads
    )
    async with running_screen(dialog) as (app, pilot):
        path_input = app.screen.query_one("#path", Input)
        assert path_input.value == "~/Downloads/photo.jpg"
        assert "Downloads" in path_input.placeholder
        await set_path(app, pilot, "bare.jpg")
        await pilot.press("enter")
        await pilot.pause()
        assert app.result == str(downloads / "bare.jpg")
        assert not (downloads / "bare.jpg").exists()

    send_dialog = TransferDialog("file", "Synthetic", suggested_name="photo.jpg")
    async with running_screen(send_dialog) as (app, pilot):
        path_input = app.screen.query_one("#path", Input)
        assert path_input.value == "~/photo.jpg"
        assert path_input.placeholder == "~/attachment.txt"


async def test_dialog_taken_race_changes_field_and_requires_next_enter(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    _home_env(monkeypatch, home)
    dialog = TransferDialog(
        "save",
        "Synthetic",
        suggested_path="~/Downloads/photo.jpg",
        downloads_dir=downloads,
    )
    async with running_screen(dialog) as (app, pilot):
        # Both names become taken while the dialog is open.
        (downloads / "photo.jpg").touch()
        (downloads / "photo (2).jpg").touch()
        await pilot.press("enter")
        await pilot.pause()
        assert not app.result_received
        assert app.screen.query_one("#path", Input).value == (
            "~/Downloads/photo (3).jpg"
        )
        assert static_text(app, "#transfer-error") == (
            "That name is taken; press Enter to save as photo (3).jpg"
        )
        await pilot.press("enter")
        await pilot.pause()
        assert app.result == str(downloads / "photo (3).jpg")


async def test_dialog_explicit_paths_resolve_as_typed_not_in_downloads(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    _home_env(monkeypatch, home)
    monkeypatch.chdir(tmp_path)

    absolute = tmp_path / "absolute.jpg"
    dialog = TransferDialog("save", "Synthetic", downloads_dir=downloads)
    async with running_screen(dialog) as (app, pilot):
        await set_path(app, pilot, str(absolute))
        await pilot.press("enter")
        await pilot.pause()
        assert app.result == str(absolute)

    dialog = TransferDialog("save", "Synthetic", downloads_dir=downloads)
    async with running_screen(dialog) as (app, pilot):
        await set_path(app, pilot, "~/tilde.jpg")
        await pilot.press("enter")
        await pilot.pause()
        assert app.result == str(home / "tilde.jpg")

    dialog = TransferDialog("save", "Synthetic", downloads_dir=downloads)
    async with running_screen(dialog) as (app, pilot):
        await set_path(app, pilot, "./relative.jpg")
        await pilot.press("enter")
        await pilot.pause()
        assert app.result == str(tmp_path / "relative.jpg")

    sub = tmp_path / "sub"
    sub.mkdir()
    dialog = TransferDialog("save", "Synthetic", downloads_dir=downloads)
    async with running_screen(dialog) as (app, pilot):
        await set_path(app, pilot, "sub/nested.jpg")
        await pilot.press("enter")
        await pilot.pause()
        assert app.result == str(sub / "nested.jpg")

    # None of the explicit paths were placed in the downloads folder.
    assert list(downloads.iterdir()) == []


async def test_dialog_folder_inputs_show_folder_error_and_keep_field(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    _home_env(monkeypatch, home)
    monkeypatch.chdir(tmp_path)

    for typed in ("~/Downloads", "~/Downloads/", "~", ".", ".."):
        dialog = TransferDialog("save", "Synthetic", downloads_dir=downloads)
        async with running_screen(dialog) as (app, pilot):
            await set_path(app, pilot, typed)
            await pilot.press("enter")
            await pilot.pause()
            assert not app.result_received, typed
            assert app.screen.query_one("#path", Input).value == typed
            assert static_text(app, "#transfer-error") == (
                "That is a folder; add a file name."
            ), typed


async def test_dialog_taken_bare_name_renumbers_without_overwrite(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    _home_env(monkeypatch, home)
    original = downloads / "photo.jpg"
    original.write_bytes(b"original bytes")

    dialog = TransferDialog("save", "Synthetic", downloads_dir=downloads)
    async with running_screen(dialog) as (app, pilot):
        await set_path(app, pilot, "photo.jpg")
        await pilot.press("enter")
        await pilot.pause()
        assert not app.result_received
        assert app.screen.query_one("#path", Input).value == (
            "~/Downloads/photo (2).jpg"
        )
        assert static_text(app, "#transfer-error") == (
            "That name is taken; press Enter to save as photo (2).jpg"
        )
        await pilot.press("enter")
        await pilot.pause()
        assert app.result == str(downloads / "photo (2).jpg")

    assert original.read_bytes() == b"original bytes"
    assert not (downloads / "photo (2).jpg").exists()


async def test_dialog_send_kind_unaffected_by_save_folder_rules(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    _home_env(monkeypatch, home)
    target = tmp_path / "real.txt"
    target.write_text("data", encoding="utf-8")

    dialog = TransferDialog("file", "Synthetic")
    async with running_screen(dialog) as (app, pilot):
        # A directory is still rejected as an upload, with the upload error.
        await set_path(app, pilot, "~")
        await pilot.press("enter")
        await pilot.pause()
        assert not app.result_received
        assert "regular file" in static_text(app, "#transfer-error")
        assert app.screen.query_one("#path", Input).value == "~"

        await set_path(app, pilot, str(target))
        await pilot.press("enter")
        await pilot.pause()
        assert app.result == str(target)


class _EmptyBackend:
    async def start(self) -> None:
        pass

    async def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("kind", "detected", "data", "expected"),
    [
        ("image", "image", b"\xff\xd8\xff\xe0" + b"\x00" * 28, "photo.jpg"),
        ("image", "image", b"\x89PNG\r\n\x1a\n" + b"\x00" * 24, "photo.png"),
        ("image", "image", b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 20, "photo.webp"),
        ("image", "gif", b"GIF89a" + b"\x00" * 26, "animation.gif"),
        ("video", "video", b"\x00\x00\x00\x00ftypisom" + b"\x00" * 20, "video.mp4"),
        ("audio", "audio", b"\x00\x00\x00\x00ftypM4A " + b"\x00" * 20, "voice.m4a"),
        ("file", "", b"plain bytes" + b"\x00" * 21, "attachment"),
    ],
)
async def test_unknown_name_uses_cached_type(
    tmp_path, kind, detected, data, expected
) -> None:
    path = tmp_path / "cached-media"
    path.write_bytes(data)
    message = Message(
        sender="Synthetic",
        text="caption without a generated file name",
        id="message",
        attachment_id="attachment",
        attachment_kind=kind,
    )
    app = MessengerApp(_EmptyBackend(), demo=True, inline_audio_output="null")
    app._current_messages = [message]
    key = media_cache_key("thread", "attachment")
    app._media_state.media_detected[key] = detected
    app._media_state.media_ready[key] = path
    assert await app._controllers.attachments._save_suggestion("thread", "attachment", message) == expected


async def test_backend_collision_reopens_numbered_dialog_without_overwrite(
    tmp_path, monkeypatch
) -> None:
    home = tmp_path / "home"
    downloads = home / "Downloads"
    downloads.mkdir(parents=True)
    _home_env(monkeypatch, home)
    backend = DemoBackend()
    app = MessengerApp(backend, demo=True, inline_audio_output="null")
    app.AUTO_REFRESH_SECONDS = 60.0

    async with app.run_test(size=(100, 32)) as pilot:
        await app._open_conversation("design")
        async with asyncio.timeout(5):
            while app._conversation_state.rendered_thread_id != "design":
                await pilot.pause(0.02)
        message = next(
            item for item in app._current_messages if item.attachment_id
        )
        attachment_id = str(message.attachment_id)
        key = media_cache_key("design", attachment_id)
        async with asyncio.timeout(10):
            while (
                key not in app._media_state.media_ready
                or app._downloads.media_loading
                or app._downloads.media_worker_running
            ):
                await pilot.pause(0.02)

        await app._controllers.attachments._open_save_destination("design", attachment_id)
        async with asyncio.timeout(3):
            while not isinstance(app.screen, TransferDialog):
                await pilot.pause(0.02)
        app.screen.query_one("#path", Input).value = "race.jpg"
        await pilot.pause()

        original_download = backend.download

        async def create_race(thread_id, attachment_id, path):
            Path(path).write_bytes(b"do not overwrite")
            await original_download(thread_id, attachment_id, path)

        backend.download = create_race
        await pilot.press("enter")
        async with asyncio.timeout(5):
            while True:
                if isinstance(app.screen, TransferDialog):
                    error = app.screen.query_one("#transfer-error", Static).content
                    if "That name is taken" in getattr(error, "plain", str(error)):
                        break
                await pilot.pause(0.02)

        taken = downloads / "race.jpg"
        assert taken.read_bytes() == b"do not overwrite"
        assert app.screen.query_one("#path", Input).value == (
            "~/Downloads/race (2).jpg"
        )
        backend.download = original_download
        await pilot.press("enter")
        numbered = downloads / "race (2).jpg"
        async with asyncio.timeout(5):
            while not numbered.exists() or app._composer_state.transferring:
                await pilot.pause(0.02)
        assert numbered.read_bytes() == backend._threads["design"].attachments[
            attachment_id
        ]
        assert taken.read_bytes() == b"do not overwrite"
