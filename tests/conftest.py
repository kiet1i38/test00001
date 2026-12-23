"""Safety and determinism defaults for the offline test suite."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _offline_media_environment(monkeypatch, tmp_path):
    """Never use the signed-in user's cache or make audible test playback."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    monkeypatch.setenv("M_TUI_INLINE_AUDIO_OUTPUT", "null")
    # Vibe's bundled libraries are not compatible with the system media tools.
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
