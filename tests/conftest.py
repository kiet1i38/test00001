"""Safety and determinism defaults for the offline test suite."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys

import pytest


@pytest.fixture(autouse=True)
def _offline_media_environment(monkeypatch, tmp_path):
    """Never use the signed-in user's cache or make audible test playback."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    monkeypatch.setenv("M_TUI_INLINE_AUDIO_OUTPUT", "null")
    # Vibe's bundled libraries are not compatible with the system media tools.
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)


@pytest.fixture(autouse=True)
def _windows_test_helpers(monkeypatch, tmp_path):
    """Windows cannot execute the fake helpers via their Python shebang."""
    if os.name != "nt":
        return
    create = asyncio.create_subprocess_exec
    monkeypatch.setenv("PYTHONUTF8", "1")

    async def launch(program, *args, **kwargs):
        path = Path(program)
        if path.is_relative_to(tmp_path) and path.is_file():
            with path.open("rb") as stream:
                if stream.read(2) == b"#!":
                    return await create(sys._base_executable, "-S", program, *args, **kwargs)
        return await create(program, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
