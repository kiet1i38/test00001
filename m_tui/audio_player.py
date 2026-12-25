"""Inline audio playback state for one chat message.

Wraps the audio-only mpv child (AudioClock) with the app-facing state:
which message it belongs to, its duration, label and pause flag.  The
player dies with the parent process and never suspends the terminal.
"""

from __future__ import annotations

from pathlib import Path

from .inline_video import AudioClock


class AudioPlayer:
    """One playing or paused audio attachment in the chat log."""

    def __init__(
        self,
        *,
        thread_id: str,
        message_id: str,
        cache_key: str,
        widget_key: tuple[str, str, int],
        path: Path,
        duration: float,
        label: str,
        audio_output: str | None = None,
        parent_death_signal: bool = True,
    ) -> None:
        self.thread_id = str(thread_id)
        self.message_id = str(message_id)
        self.cache_key = str(cache_key)
        self.widget_key = widget_key
        self.path = Path(path)
        self.duration = max(0.0, float(duration))
        self.label = str(label)
        self.paused = False
        self.stopped = False
        self.clock = AudioClock(
            self.path,
            audio_output=audio_output,
            parent_death_signal=parent_death_signal,
            duration=self.duration,
        )

    def matches(self, thread_id: str, message_id: str, cache_key: str) -> bool:
        return (
            self.thread_id == str(thread_id)
            and self.message_id == str(message_id)
            and self.cache_key == str(cache_key)
        )

    def start(self) -> None:
        self.clock.start()

    def stop(self) -> None:
        self.stopped = True
        self.clock.stop()

    def toggle_pause(self) -> None:
        self.paused = not self.paused
        self.clock.set_paused(self.paused)

    def position(self) -> float:
        return self.clock.position()

    def seek(self, delta: float) -> float:
        """Seek relative seconds (clamped at 0); returns the new position."""
        return self.clock.seek(delta)

    def seek_to(self, position: float) -> float:
        """Seek to an absolute position; returns the clamped target."""
        return self.clock.seek_to(position)
