"""Tests for clipboard reading, pasted-path parsing, and temp-file storage.

All clipboard tool invocations use fake runners or fake executables; the
real wl-paste / xclip / user clipboard are never touched.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from m_tui.actions import MAX_UPLOAD_BYTES, TransferDialog, validate_upload_path
from m_tui.clipboard import (
    CLIPBOARD_TIMEOUT_SECONDS,
    IMAGE_MIME_PREFERENCE,
    MAX_CLIPBOARD_BYTES,
    TEMP_DIR_PREFIX,
    TEMP_OWNER_FILE,
    ClipboardContent,
    ClipboardRunResult,
    ClipboardTempStore,
    cleanup_stale_temp_dirs,
    extension_for_image,
    is_f3_image_file,
    is_previewable_image_file,
    parse_pasted_file_paths,
    parse_uri_list,
    read_clipboard,
    run_clipboard_command,
    select_clipboard_backend,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x00IEND\xaeB\x60\x82"
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
GIF_BYTES = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 \x18\x00\x00\x00\x00\x2f\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"


# ---------------------------------------------------------------------------
# validate_upload_path
# ---------------------------------------------------------------------------


def test_validate_upload_path_valid_file(tmp_path: Path) -> None:
    p = tmp_path / "ok.txt"
    p.write_text("hello", encoding="utf-8")
    assert validate_upload_path(p) is None


def test_validate_upload_path_missing_file(tmp_path: Path) -> None:
    p = tmp_path / "missing.txt"
    result = validate_upload_path(p)
    assert result is not None
    assert "does not exist" in result


def test_validate_upload_path_directory(tmp_path: Path) -> None:
    result = validate_upload_path(tmp_path)
    assert result is not None
    assert "regular file" in result


def test_validate_upload_path_unreadable_file(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("running as root; chmod 0o000 is still readable")
    p = tmp_path / "unreadable.txt"
    p.write_text("secret", encoding="utf-8")
    p.chmod(0o000)
    try:
        result = validate_upload_path(p)
        assert result is not None
        assert "cannot be read" in result
    finally:
        p.chmod(0o600)


def test_validate_upload_path_empty_file(tmp_path: Path) -> None:
    p = tmp_path / "empty.txt"
    p.write_bytes(b"")
    result = validate_upload_path(p)
    assert result is not None
    assert "empty" in result


def test_validate_upload_path_at_limit_accepted(tmp_path: Path) -> None:
    p = tmp_path / "at-limit.bin"
    with p.open("wb") as stream:
        stream.truncate(MAX_UPLOAD_BYTES)
    assert validate_upload_path(p) is None


def test_validate_upload_path_over_limit_rejected(tmp_path: Path) -> None:
    p = tmp_path / "over-limit.bin"
    with p.open("wb") as stream:
        stream.truncate(MAX_UPLOAD_BYTES + 1)
    result = validate_upload_path(p)
    assert result is not None
    assert "16 MiB" in result


def test_transfer_dialog_validate_upload_delegates(tmp_path: Path) -> None:
    dialog = TransferDialog("file", "Alice")
    p = tmp_path / "ok.txt"
    p.write_text("hello", encoding="utf-8")
    assert dialog._validate_upload(p) is None

    missing = tmp_path / "missing.txt"
    assert dialog._validate_upload(missing) == validate_upload_path(missing)

    result = dialog._validate_upload(tmp_path)
    assert result is not None
    assert "regular file" in result


# ---------------------------------------------------------------------------
# select_clipboard_backend
# ---------------------------------------------------------------------------


def test_select_backend_wayland_preferred() -> None:
    env = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
    which_map = {"wl-paste": "/usr/bin/wl-paste", "xclip": "/usr/bin/xclip"}
    assert select_clipboard_backend(env, which_map.get) == "wl-paste"


def test_select_backend_x11_fallback() -> None:
    env = {"DISPLAY": ":0"}
    which_map = {"wl-paste": None, "xclip": "/usr/bin/xclip"}
    assert select_clipboard_backend(env, which_map.get) == "xclip"


def test_select_backend_unavailable_no_display() -> None:
    env: dict[str, str] = {}
    which_map = {"wl-paste": "/usr/bin/wl-paste", "xclip": "/usr/bin/xclip"}
    assert select_clipboard_backend(env, which_map.get) is None


def test_select_backend_unavailable_no_tool() -> None:
    env = {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"}
    which_map = {"wl-paste": None, "xclip": None}
    assert select_clipboard_backend(env, which_map.get) is None


# ---------------------------------------------------------------------------
# read_clipboard with fake runner
# ---------------------------------------------------------------------------


def _make_runner(responses: dict[tuple[str, ...], ClipboardRunResult]):
    calls: list[tuple[str, ...]] = []

    def runner(argv, *, timeout=CLIPBOARD_TIMEOUT_SECONDS, max_bytes=MAX_CLIPBOARD_BYTES):
        key = tuple(argv)
        calls.append(key)
        if key in responses:
            return responses[key]
        return ClipboardRunResult(returncode=1, stderr=b"unknown args")

    return runner, calls


def _wayland_env() -> dict[str, str]:
    return {"WAYLAND_DISPLAY": "wayland-0"}


def _wayland_which(name: str) -> str | None:
    return "/usr/bin/wl-paste" if name == "wl-paste" else None


def _x11_env() -> dict[str, str]:
    return {"DISPLAY": ":0"}


def _x11_which(name: str) -> str | None:
    return "/usr/bin/xclip" if name == "xclip" else None


def test_read_clipboard_wayland_invocation() -> None:
    list_key = ("wl-paste", "--list-types")
    text_key = ("wl-paste", "--no-newline", "--type", "text/plain")
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"text/plain\n"),
        text_key: ClipboardRunResult(returncode=0, stdout=b"hello world"),
    }
    runner, calls = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "text"
    assert result.text == "hello world"
    assert calls[0] == list_key
    assert calls[1] == text_key


def test_read_clipboard_x11_fallback() -> None:
    list_key = ("xclip", "-selection", "clipboard", "-t", "TARGETS", "-o")
    text_key = ("xclip", "-selection", "clipboard", "-t", "text/plain", "-o")
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"text/plain\n"),
        text_key: ClipboardRunResult(returncode=0, stdout=b"hi from x11"),
    }
    runner, calls = _make_runner(responses)
    result = read_clipboard(runner=runner, environ=_x11_env(), which=_x11_which)
    assert result.kind == "text"
    assert result.text == "hi from x11"
    assert calls[0] == list_key


def test_read_clipboard_unavailable() -> None:
    result = read_clipboard(environ={}, which=lambda name: None)
    assert result.kind == "unavailable"


def test_read_clipboard_not_found() -> None:
    list_key = ("wl-paste", "--list-types")
    responses = {list_key: ClipboardRunResult(returncode=127, not_found=True)}
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "unavailable"


def test_read_clipboard_timeout_on_list() -> None:
    list_key = ("wl-paste", "--list-types")
    responses = {list_key: ClipboardRunResult(returncode=-1, timed_out=True)}
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "error"
    assert "timed out" in result.error


def test_read_clipboard_empty_no_types() -> None:
    list_key = ("wl-paste", "--list-types")
    responses = {list_key: ClipboardRunResult(returncode=0, stdout=b"")}
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "empty"


def test_read_clipboard_empty_nonzero_returncode() -> None:
    list_key = ("wl-paste", "--list-types")
    responses = {list_key: ClipboardRunResult(returncode=1, stderr=b"error")}
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "empty"


def test_read_clipboard_uri_list_files(tmp_path: Path) -> None:
    f1 = tmp_path / "file one.txt"
    f1.write_text("a", encoding="utf-8")
    f2 = tmp_path / "file two.txt"
    f2.write_text("b", encoding="utf-8")

    uri_payload = (
        "# comment line\n"
        "https://example.com/ignored\n"
        f"file://{f1}\n"
        f"file://{f2}\n"
        "file://otherhost/rejected\n"
    ).encode("utf-8")

    list_key = ("wl-paste", "--list-types")
    read_key = ("wl-paste", "--no-newline", "--type", "text/uri-list")
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"text/uri-list\ntext/plain\n"),
        read_key: ClipboardRunResult(returncode=0, stdout=uri_payload),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "files"
    assert len(result.paths) == 2
    assert f1 in result.paths
    assert f2 in result.paths


def test_read_clipboard_uri_list_percent_decoding(tmp_path: Path) -> None:
    f1 = tmp_path / "my file with spaces.txt"
    f1.write_text("a", encoding="utf-8")
    encoded = str(f1).replace(" ", "%20")
    uri_payload = f"file://{encoded}\n".encode("utf-8")

    list_key = ("wl-paste", "--list-types")
    read_key = ("wl-paste", "--no-newline", "--type", "text/uri-list")
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"text/uri-list\n"),
        read_key: ClipboardRunResult(returncode=0, stdout=uri_payload),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "files"
    assert result.paths == (f1,)


def test_read_clipboard_gnome_copied_files(tmp_path: Path) -> None:
    f1 = tmp_path / "gnome file.txt"
    f1.write_text("a", encoding="utf-8")
    encoded = str(f1).replace(" ", "%20")

    for header in ("copy", "cut"):
        payload = f"{header}\nfile://{encoded}\n".encode("utf-8")
        list_key = ("wl-paste", "--list-types")
        read_key = (
            "wl-paste", "--no-newline", "--type", "x-special/gnome-copied-files"
        )
        responses = {
            list_key: ClipboardRunResult(
                returncode=0, stdout=b"x-special/gnome-copied-files\n"
            ),
            read_key: ClipboardRunResult(returncode=0, stdout=payload),
        }
        runner, _ = _make_runner(responses)
        result = read_clipboard(
            runner=runner, environ=_wayland_env(), which=_wayland_which
        )
        assert result.kind == "files", f"header={header}"
        assert result.paths == (f1,), f"header={header}"


def test_read_clipboard_gnome_preferred_over_uri_list(tmp_path: Path) -> None:
    f_gnome = tmp_path / "gnome.txt"
    f_gnome.write_text("g", encoding="utf-8")
    f_uri = tmp_path / "uri.txt"
    f_uri.write_text("u", encoding="utf-8")

    list_key = ("wl-paste", "--list-types")
    gnome_key = ("wl-paste", "--no-newline", "--type", "x-special/gnome-copied-files")
    uri_key = ("wl-paste", "--no-newline", "--type", "text/uri-list")
    responses = {
        list_key: ClipboardRunResult(
            returncode=0,
            stdout=b"x-special/gnome-copied-files\ntext/uri-list\n",
        ),
        gnome_key: ClipboardRunResult(
            returncode=0, stdout=f"copy\nfile://{f_gnome}\n".encode()
        ),
        uri_key: ClipboardRunResult(
            returncode=0, stdout=f"file://{f_uri}\n".encode()
        ),
    }
    runner, calls = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "files"
    assert result.paths == (f_gnome,)
    # gnome was tried first and succeeded, so uri-list was never read
    assert uri_key not in calls


def test_read_clipboard_falls_back_to_uri_list_when_gnome_empty(tmp_path: Path) -> None:
    f_uri = tmp_path / "uri.txt"
    f_uri.write_text("u", encoding="utf-8")

    list_key = ("wl-paste", "--list-types")
    gnome_key = ("wl-paste", "--no-newline", "--type", "x-special/gnome-copied-files")
    uri_key = ("wl-paste", "--no-newline", "--type", "text/uri-list")
    responses = {
        list_key: ClipboardRunResult(
            returncode=0,
            stdout=b"x-special/gnome-copied-files\ntext/uri-list\n",
        ),
        gnome_key: ClipboardRunResult(returncode=0, stdout=b"copy\n"),
        uri_key: ClipboardRunResult(
            returncode=0, stdout=f"file://{f_uri}\n".encode()
        ),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "files"
    assert result.paths == (f_uri,)


def test_read_clipboard_files_preferred_over_text(tmp_path: Path) -> None:
    f1 = tmp_path / "doc.txt"
    f1.write_text("content", encoding="utf-8")

    list_key = ("wl-paste", "--list-types")
    uri_key = ("wl-paste", "--no-newline", "--type", "text/uri-list")
    responses = {
        list_key: ClipboardRunResult(
            returncode=0, stdout=b"text/uri-list\ntext/plain\n"
        ),
        uri_key: ClipboardRunResult(
            returncode=0, stdout=f"file://{f1}\n".encode()
        ),
    }
    runner, calls = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "files"
    assert result.paths == (f1,)


def test_read_clipboard_browser_html_plus_image_takes_image() -> None:
    list_key = ("wl-paste", "--list-types")
    image_key = ("wl-paste", "--no-newline", "--type", "image/png")
    responses = {
        list_key: ClipboardRunResult(
            returncode=0, stdout=b"text/html\nimage/png\n"
        ),
        image_key: ClipboardRunResult(returncode=0, stdout=PNG_BYTES),
    }
    runner, calls = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "image"
    assert result.image_bytes == PNG_BYTES
    assert result.mime_type == "image/png"


def test_read_clipboard_office_text_plus_image_takes_text() -> None:
    list_key = ("wl-paste", "--list-types")
    text_key = ("wl-paste", "--no-newline", "--type", "text/plain")
    image_key = ("wl-paste", "--no-newline", "--type", "image/png")
    responses = {
        list_key: ClipboardRunResult(
            returncode=0, stdout=b"text/plain\nimage/png\n"
        ),
        text_key: ClipboardRunResult(returncode=0, stdout=b"office text"),
        image_key: ClipboardRunResult(returncode=0, stdout=PNG_BYTES),
    }
    runner, calls = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "text"
    assert result.text == "office text"
    # text was read first; image should not have been read
    assert image_key not in calls


def test_read_clipboard_office_empty_text_falls_through_to_image() -> None:
    list_key = ("wl-paste", "--list-types")
    text_key = ("wl-paste", "--no-newline", "--type", "text/plain")
    image_key = ("wl-paste", "--no-newline", "--type", "image/png")
    responses = {
        list_key: ClipboardRunResult(
            returncode=0, stdout=b"text/plain\nimage/png\n"
        ),
        text_key: ClipboardRunResult(returncode=0, stdout=b""),
        image_key: ClipboardRunResult(returncode=0, stdout=PNG_BYTES),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "image"
    assert result.image_bytes == PNG_BYTES


def test_read_clipboard_image_preference_order() -> None:
    # When multiple image MIMEs are offered, IMAGE_MIME_PREFERENCE order wins.
    list_key = ("wl-paste", "--list-types")
    gif_key = ("wl-paste", "--no-newline", "--type", "image/gif")
    png_key = ("wl-paste", "--no-newline", "--type", "image/png")
    responses = {
        list_key: ClipboardRunResult(
            returncode=0, stdout=b"image/gif\nimage/png\n"
        ),
        png_key: ClipboardRunResult(returncode=0, stdout=PNG_BYTES),
        gif_key: ClipboardRunResult(returncode=0, stdout=GIF_BYTES),
    }
    runner, calls = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "image"
    assert result.mime_type == "image/png"
    assert result.image_bytes == PNG_BYTES


def test_read_clipboard_image_jpg_alias() -> None:
    list_key = ("wl-paste", "--list-types")
    jpg_key = ("wl-paste", "--no-newline", "--type", "image/jpg")
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"image/jpg\n"),
        jpg_key: ClipboardRunResult(returncode=0, stdout=JPEG_BYTES),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "image"
    assert result.mime_type == "image/jpeg"
    assert result.image_bytes == JPEG_BYTES


def test_read_clipboard_image_truncated() -> None:
    list_key = ("wl-paste", "--list-types")
    image_key = ("wl-paste", "--no-newline", "--type", "image/png")
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"image/png\n"),
        image_key: ClipboardRunResult(returncode=0, truncated=True),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "error"
    assert "16 MiB" in result.error


def test_read_clipboard_image_too_large() -> None:
    list_key = ("wl-paste", "--list-types")
    image_key = ("wl-paste", "--no-newline", "--type", "image/png")
    big = b"x" * (MAX_UPLOAD_BYTES + 1)
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"image/png\n"),
        image_key: ClipboardRunResult(returncode=0, stdout=big),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "error"
    assert "16 MiB" in result.error


def test_read_clipboard_image_timeout() -> None:
    list_key = ("wl-paste", "--list-types")
    image_key = ("wl-paste", "--no-newline", "--type", "image/png")
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"image/png\n"),
        image_key: ClipboardRunResult(returncode=-1, timed_out=True),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "error"
    assert "timed out" in result.error


def test_read_clipboard_plain_text_fallback() -> None:
    list_key = ("wl-paste", "--list-types")
    text_key = ("wl-paste", "--no-newline", "--type", "text/plain;charset=utf-8")
    responses = {
        list_key: ClipboardRunResult(
            returncode=0, stdout=b"text/plain;charset=utf-8\n"
        ),
        text_key: ClipboardRunResult(returncode=0, stdout=b"plain text here"),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "text"
    assert result.text == "plain text here"


def test_read_clipboard_utf8_string_fallback() -> None:
    list_key = ("wl-paste", "--list-types")
    text_key = ("wl-paste", "--no-newline", "--type", "UTF8_STRING")
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"UTF8_STRING\n"),
        text_key: ClipboardRunResult(returncode=0, stdout=b"utf8 text"),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "text"
    assert result.text == "utf8 text"


def test_read_clipboard_text_empty_result() -> None:
    list_key = ("wl-paste", "--list-types")
    text_key = ("wl-paste", "--no-newline", "--type", "text/plain")
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"text/plain\n"),
        text_key: ClipboardRunResult(returncode=0, stdout=b""),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "empty"


def test_read_clipboard_html_only_is_empty() -> None:
    list_key = ("wl-paste", "--list-types")
    responses = {
        list_key: ClipboardRunResult(returncode=0, stdout=b"text/html\n"),
    }
    runner, _ = _make_runner(responses)
    result = read_clipboard(
        runner=runner, environ=_wayland_env(), which=_wayland_which
    )
    assert result.kind == "empty"


# ---------------------------------------------------------------------------
# run_clipboard_command with fake executables
# ---------------------------------------------------------------------------


def _make_script(tmp_path: Path, body: str, name: str = "fake-clip") -> Path:
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_run_clipboard_command_normal_stdout(tmp_path: Path) -> None:
    script = _make_script(
        tmp_path,
        "import sys\nsys.stdout.write('hello clipboard')\nsys.stdout.flush()\n",
    )
    result = run_clipboard_command([str(script)])
    assert result.returncode == 0
    assert result.stdout == b"hello clipboard"
    assert not result.timed_out
    assert not result.not_found
    assert not result.truncated


def test_run_clipboard_command_timeout(tmp_path: Path) -> None:
    script = _make_script(
        tmp_path,
        "import time\ntime.sleep(30)\n",
    )
    start = time.monotonic()
    result = run_clipboard_command([str(script)], timeout=0.5)
    elapsed = time.monotonic() - start
    assert result.timed_out
    assert result.returncode == -1
    assert elapsed < 10.0  # killed well before the 30s sleep ends


def test_run_clipboard_command_max_bytes_cap(tmp_path: Path) -> None:
    script = _make_script(
        tmp_path,
        "import sys\nsys.stdout.write('x' * 100000)\nsys.stdout.flush()\n",
    )
    result = run_clipboard_command([str(script)], max_bytes=1024)
    assert result.truncated
    assert result.stdout == b""


def test_run_clipboard_command_not_found(tmp_path: Path) -> None:
    result = run_clipboard_command([str(tmp_path / "nonexistent-binary")])
    assert result.not_found
    assert result.returncode == 127


def test_run_clipboard_command_nonzero_returncode(tmp_path: Path) -> None:
    script = _make_script(
        tmp_path,
        "import sys\nsys.stderr.write('some error')\nsys.exit(3)\n",
    )
    result = run_clipboard_command([str(script)])
    assert result.returncode == 3
    assert b"some error" in result.stderr


# ---------------------------------------------------------------------------
# parse_uri_list
# ---------------------------------------------------------------------------


def test_parse_uri_list_basic(tmp_path: Path) -> None:
    f1 = tmp_path / "a.txt"
    raw = f"file://{f1}\n".encode()
    assert parse_uri_list(raw) == [f1]


def test_parse_uri_list_ignores_comments_and_non_file() -> None:
    raw = b"# comment\nhttps://example.com/x\nfile:///tmp/yes\n"
    result = parse_uri_list(raw)
    assert result == [Path("/tmp/yes")]


def test_parse_uri_list_rejects_remote_host() -> None:
    raw = b"file://otherhost/tmp/x\nfile://localhost/tmp/y\n"
    result = parse_uri_list(raw)
    assert result == [Path("/tmp/y")]


def test_parse_uri_list_percent_decoding() -> None:
    raw = b"file:///tmp/my%20file%20%C3%A9.txt\n"
    result = parse_uri_list(raw)
    assert result == [Path("/tmp/my file \u00e9.txt")]


def test_parse_uri_list_gnome_format_copy() -> None:
    raw = b"copy\nfile:///tmp/a.txt\nfile:///tmp/b.txt\n"
    result = parse_uri_list(raw, gnome_format=True)
    assert result == [Path("/tmp/a.txt"), Path("/tmp/b.txt")]


def test_parse_uri_list_gnome_format_cut() -> None:
    raw = b"cut\nfile:///tmp/a.txt\n"
    result = parse_uri_list(raw, gnome_format=True)
    assert result == [Path("/tmp/a.txt")]


def test_parse_uri_list_rejects_nul_and_relative() -> None:
    raw = b"file:///tmp/ok\nfile://relative/path\n"
    result = parse_uri_list(raw)
    assert result == [Path("/tmp/ok")]


# ---------------------------------------------------------------------------
# parse_pasted_file_paths
# ---------------------------------------------------------------------------


def test_parse_pasted_single_absolute_path(tmp_path: Path) -> None:
    f = tmp_path / "file.txt"
    f.write_text("x", encoding="utf-8")
    assert parse_pasted_file_paths(str(f)) == [f]


def test_parse_pasted_single_path_with_spaces_unquoted(tmp_path: Path) -> None:
    f = tmp_path / "my file.txt"
    f.write_text("x", encoding="utf-8")
    assert parse_pasted_file_paths(str(f)) == [f]


def test_parse_pasted_single_path_single_quoted(tmp_path: Path) -> None:
    f = tmp_path / "my file.txt"
    f.write_text("x", encoding="utf-8")
    assert parse_pasted_file_paths(f"'{f}'") == [f]


def test_parse_pasted_single_path_double_quoted(tmp_path: Path) -> None:
    f = tmp_path / "my file.txt"
    f.write_text("x", encoding="utf-8")
    assert parse_pasted_file_paths(f'"{f}"') == [f]


def test_parse_pasted_single_path_backslash_escaped(tmp_path: Path) -> None:
    f = tmp_path / "my file.txt"
    f.write_text("x", encoding="utf-8")
    escaped = str(f).replace(" ", "\\ ")
    assert parse_pasted_file_paths(escaped) == [f]


def test_parse_pasted_tilde_path(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    f = home / "doc.txt"
    f.write_text("x", encoding="utf-8")
    assert parse_pasted_file_paths("~/doc.txt", home=home) == [f]


def test_parse_pasted_file_uri_percent_decoded(tmp_path: Path) -> None:
    f = tmp_path / "unicode \u00e9 file.txt"
    f.write_text("x", encoding="utf-8")
    encoded = str(f).replace(" ", "%20").replace("\u00e9", "%C3%A9")
    assert parse_pasted_file_paths(f"file://{encoded}") == [f]


def test_parse_pasted_file_uri_localhost(tmp_path: Path) -> None:
    f = tmp_path / "local.txt"
    f.write_text("x", encoding="utf-8")
    assert parse_pasted_file_paths(f"file://localhost{f}") == [f]


def test_parse_pasted_multiple_one_per_line(tmp_path: Path) -> None:
    f1 = tmp_path / "a.txt"
    f1.write_text("a", encoding="utf-8")
    f2 = tmp_path / "b.txt"
    f2.write_text("b", encoding="utf-8")
    text = f"{f1}\n{f2}\n"
    assert parse_pasted_file_paths(text) == [f1, f2]


def test_parse_pasted_multiple_space_separated(tmp_path: Path) -> None:
    f1 = tmp_path / "a.txt"
    f1.write_text("a", encoding="utf-8")
    f2 = tmp_path / "b.txt"
    f2.write_text("b", encoding="utf-8")
    assert parse_pasted_file_paths(f"{f1} {f2}") == [f1, f2]


def test_parse_pasted_multiple_quoted(tmp_path: Path) -> None:
    f1 = tmp_path / "file one.txt"
    f1.write_text("a", encoding="utf-8")
    f2 = tmp_path / "file two.txt"
    f2.write_text("b", encoding="utf-8")
    text = f"'{f1}' \"{f2}\""
    assert parse_pasted_file_paths(text) == [f1, f2]


def test_parse_pasted_path_in_sentence_returns_none(tmp_path: Path) -> None:
    f = tmp_path / "file.txt"
    f.write_text("x", encoding="utf-8")
    assert parse_pasted_file_paths(f"please look at {f} thanks") is None


def test_parse_pasted_relative_path_returns_none(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    f = tmp_path / "relative.txt"
    f.write_text("x", encoding="utf-8")
    assert parse_pasted_file_paths("relative.txt") is None
    assert parse_pasted_file_paths("./relative.txt") is None


def test_parse_pasted_nonexistent_returns_none(tmp_path: Path) -> None:
    assert parse_pasted_file_paths(str(tmp_path / "nope.txt")) is None


def test_parse_pasted_directory_returns_none(tmp_path: Path) -> None:
    assert parse_pasted_file_paths(str(tmp_path)) is None


def test_parse_pasted_empty_returns_none() -> None:
    assert parse_pasted_file_paths("") is None
    assert parse_pasted_file_paths("   \n  ") is None


def test_parse_pasted_https_url_returns_none() -> None:
    assert parse_pasted_file_paths("https://example.com/file.txt") is None


def test_parse_pasted_mixed_valid_and_invalid_returns_none(tmp_path: Path) -> None:
    f1 = tmp_path / "a.txt"
    f1.write_text("a", encoding="utf-8")
    text = f"{f1}\n/tmp/nonexistent-xyz\n"
    assert parse_pasted_file_paths(text) is None


# ---------------------------------------------------------------------------
# Image magic-byte helpers
# ---------------------------------------------------------------------------


def test_is_f3_image_file_jpeg(tmp_path: Path) -> None:
    p = tmp_path / "a.jpg"
    p.write_bytes(JPEG_BYTES)
    assert is_f3_image_file(p)


def test_is_f3_image_file_png(tmp_path: Path) -> None:
    p = tmp_path / "a.png"
    p.write_bytes(PNG_BYTES)
    assert is_f3_image_file(p)


def test_is_f3_image_file_gif_rejected(tmp_path: Path) -> None:
    p = tmp_path / "a.gif"
    p.write_bytes(GIF_BYTES)
    assert not is_f3_image_file(p)


def test_is_f3_image_file_missing(tmp_path: Path) -> None:
    assert not is_f3_image_file(tmp_path / "nope.png")


def test_is_previewable_image_file_all_formats(tmp_path: Path) -> None:
    for name, data in (
        ("a.jpg", JPEG_BYTES),
        ("a.png", PNG_BYTES),
        ("a.gif", GIF_BYTES),
        ("a.webp", WEBP_BYTES),
    ):
        p = tmp_path / name
        p.write_bytes(data)
        assert is_previewable_image_file(p), name


def test_is_previewable_image_file_rejects_text(tmp_path: Path) -> None:
    p = tmp_path / "a.txt"
    p.write_bytes(b"hello world")
    assert not is_previewable_image_file(p)


def test_extension_for_image_magic_bytes() -> None:
    assert extension_for_image("image/png", JPEG_BYTES) == ".jpg"
    assert extension_for_image("image/jpeg", PNG_BYTES) == ".png"
    assert extension_for_image("", GIF_BYTES) == ".gif"
    assert extension_for_image("", WEBP_BYTES) == ".webp"


def test_extension_for_image_mime_fallback() -> None:
    assert extension_for_image("image/png") == ".png"
    assert extension_for_image("image/jpeg") == ".jpg"
    assert extension_for_image("image/jpg") == ".jpg"
    assert extension_for_image("image/webp") == ".webp"
    assert extension_for_image("image/gif") == ".gif"
    assert extension_for_image("application/octet-stream") == ".png"
    assert extension_for_image("") == ".png"


# ---------------------------------------------------------------------------
# ClipboardTempStore
# ---------------------------------------------------------------------------


def test_temp_store_dir_and_file_permissions(tmp_path: Path) -> None:
    store = ClipboardTempStore(base_dir=tmp_path)
    p1 = store.write_image(PNG_BYTES, "image/png")
    p2 = store.write_image(JPEG_BYTES, "image/jpeg")

    assert p1.name == "pasted-1.png"
    assert p2.name == "pasted-2.jpg"

    dir_mode = stat.S_IMODE(p1.parent.stat().st_mode)
    assert dir_mode == 0o700

    for p in (p1, p2):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        assert p.read_bytes() in (PNG_BYTES, JPEG_BYTES)

    owner = p1.parent / TEMP_OWNER_FILE
    assert owner.exists()
    assert stat.S_IMODE(owner.stat().st_mode) == 0o600
    assert owner.read_text().strip() == str(os.getpid())

    store.cleanup()


def test_temp_store_owns_and_delete_file(tmp_path: Path) -> None:
    store = ClipboardTempStore(base_dir=tmp_path)
    p = store.write_image(PNG_BYTES, "image/png")
    assert store.owns(p)

    store.delete_file(p)
    assert not p.exists()
    assert not store.owns(p)
    store.cleanup()


def test_temp_store_delete_refuses_external_file(tmp_path: Path) -> None:
    store = ClipboardTempStore(base_dir=tmp_path)
    store.write_image(PNG_BYTES, "image/png")

    external = tmp_path / "external.txt"
    external.write_text("do not delete", encoding="utf-8")
    store.delete_file(external)
    assert external.exists()
    assert external.read_text() == "do not delete"
    store.cleanup()


def test_temp_store_cleanup_removes_everything(tmp_path: Path) -> None:
    store = ClipboardTempStore(base_dir=tmp_path)
    p1 = store.write_image(PNG_BYTES, "image/png")
    p2 = store.write_image(JPEG_BYTES, "image/jpeg")
    d = p1.parent
    assert d.exists()

    store.cleanup()
    assert not p1.exists()
    assert not p2.exists()
    assert not d.exists()

    # Safe to call again.
    store.cleanup()


def test_temp_store_extension_from_magic_bytes(tmp_path: Path) -> None:
    store = ClipboardTempStore(base_dir=tmp_path)
    # MIME says png but bytes are JPEG -> .jpg wins.
    p = store.write_image(JPEG_BYTES, "image/png")
    assert p.name == "pasted-1.jpg"
    store.cleanup()


# ---------------------------------------------------------------------------
# cleanup_stale_temp_dirs
# ---------------------------------------------------------------------------


def _make_fake_temp_dir(
    base: Path, pid: int, *, name_suffix: str = ""
) -> Path:
    d = Path(
        __import__("tempfile").mkdtemp(
            prefix=TEMP_DIR_PREFIX, suffix=name_suffix, dir=base
        )
    )
    os.chmod(d, 0o700)
    owner = d / TEMP_OWNER_FILE
    owner.write_text(f"{pid}\n", encoding="ascii")
    os.chmod(owner, 0o600)
    (d / "pasted-1.png").write_bytes(PNG_BYTES)
    return d


def test_cleanup_stale_removes_dead_pid(tmp_path: Path) -> None:
    dead_pid = 999999  # almost certainly not running
    d = _make_fake_temp_dir(tmp_path, dead_pid)
    assert d.exists()

    removed = cleanup_stale_temp_dirs(
        tmp_path, is_pid_alive=lambda pid: False
    )
    assert removed == 1
    assert not d.exists()


def test_cleanup_stale_leaves_live_pid(tmp_path: Path) -> None:
    d = _make_fake_temp_dir(tmp_path, os.getpid())
    removed = cleanup_stale_temp_dirs(
        tmp_path, is_pid_alive=lambda pid: True
    )
    assert removed == 0
    assert d.exists()
    # Clean up manually.
    import shutil as _shutil
    _shutil.rmtree(d)


def test_cleanup_stale_leaves_own_pid(tmp_path: Path) -> None:
    d = _make_fake_temp_dir(tmp_path, os.getpid())
    removed = cleanup_stale_temp_dirs(
        tmp_path, is_pid_alive=lambda pid: False
    )
    assert removed == 0
    assert d.exists()
    import shutil as _shutil
    _shutil.rmtree(d)


def test_cleanup_stale_leaves_unrelated_dir(tmp_path: Path) -> None:
    unrelated = tmp_path / "other-directory"
    unrelated.mkdir()
    (unrelated / "file.txt").write_text("x")

    removed = cleanup_stale_temp_dirs(
        tmp_path, is_pid_alive=lambda pid: False
    )
    assert removed == 0
    assert unrelated.exists()


def test_cleanup_stale_leaves_symlink_untouched(tmp_path: Path) -> None:
    target = _make_fake_temp_dir(tmp_path, 999999, name_suffix="-target")
    link = tmp_path / f"{TEMP_DIR_PREFIX}link"
    link.symlink_to(target)

    removed = cleanup_stale_temp_dirs(
        tmp_path, is_pid_alive=lambda pid: False
    )
    # The symlink is not a real directory (lstat shows lnk), so it is skipped.
    # The real target dir IS removed because it has a dead PID.
    assert link.is_symlink()
    assert removed == 1
    assert not target.exists()


def test_cleanup_stale_leaves_dir_without_owner_file(tmp_path: Path) -> None:
    d = Path(
        __import__("tempfile").mkdtemp(prefix=TEMP_DIR_PREFIX, dir=tmp_path)
    )
    (d / "pasted-1.png").write_bytes(PNG_BYTES)
    removed = cleanup_stale_temp_dirs(
        tmp_path, is_pid_alive=lambda pid: False
    )
    assert removed == 0
    assert d.exists()
    import shutil as _shutil
    _shutil.rmtree(d)


def test_cleanup_stale_leaves_dir_with_subdirectory(tmp_path: Path) -> None:
    d = _make_fake_temp_dir(tmp_path, 999999)
    subdir = d / "subdir"
    subdir.mkdir()
    removed = cleanup_stale_temp_dirs(
        tmp_path, is_pid_alive=lambda pid: False
    )
    # Subdirectory present -> skip removal for safety.
    assert removed == 0
    assert d.exists()
    import shutil as _shutil
    _shutil.rmtree(d)


# ---------------------------------------------------------------------------
# Constants sanity
# ---------------------------------------------------------------------------


def test_constants() -> None:
    assert CLIPBOARD_TIMEOUT_SECONDS == 3.0
    assert MAX_CLIPBOARD_BYTES == MAX_UPLOAD_BYTES + 4096
    assert TEMP_DIR_PREFIX == "m-tui-paste-"
    assert TEMP_OWNER_FILE == ".m-tui-paste-owner"
    assert IMAGE_MIME_PREFERENCE == (
        "image/png", "image/jpeg", "image/webp", "image/gif"
    )
