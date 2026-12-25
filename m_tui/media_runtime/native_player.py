from __future__ import annotations

import asyncio
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from m_tui.media import build_mpv_args, write_mpv_input_conf
from m_tui.runtime import RuntimeResources
from m_tui.state.playback import PlaybackState
from m_tui.ui.ports import TextualPorts

if TYPE_CHECKING:
    from m_tui.ui.status import StatusController


@dataclass(kw_only=True, eq=False, repr=False)
class NativePlayerController:
    playback_state: PlaybackState
    resources: RuntimeResources
    status: StatusController = field(init=False)
    ui: TextualPorts

    def _use_win_gdi_player(self) -> bool:
        """Use the ultra-lightweight Win32 GDI 30fps player on interactive Windows."""
        return (
            os.name == "nt"
            and not self.ui.is_headless()
            and not self.playback_state.kitty_graphics
            and self.ui.ffmpeg_available()
        )

    def _stop_win_gdi_player(self) -> None:
        player = self.resources._win_gdi_player
        self.resources._win_gdi_player = None
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass

    def _launch_win_gdi_player(
        self,
        path: Path,
        metadata,
        *,
        loop: bool,
        start_position: float = 0.0,
    ) -> None:
        from m_tui.win_gdi_player import WinGDIPlayer

        self._stop_native_mpv()
        self._stop_win_gdi_player()
        player = WinGDIPlayer(
            path,
            metadata,
            loop=loop,
            start_position=start_position,
            audio_output=self.resources._inline_audio_output,
            audio_available=self.ui.mpv_available(),
        )
        self.resources._win_gdi_player = player
        try:
            player.start()
        except Exception as exc:
            self.resources._win_gdi_player = None
            self.status._set_status(
                f"Could not open video window: {exc}",
                tone="error",
                priority=2,
                force=True,
            )
            return
        label = "GIF" if loop else "video"
        self.status._set_status(
            f"Playing {label}; Space pauses, Left/Right seek, q or Esc closes.",
            priority=1,
            force=True,
        )

    def _use_native_video_window(self) -> bool:
        """Use a native GPU mpv window for video/GIF on interactive Windows."""
        return (
            os.name == "nt"
            and not self.ui.is_headless()
            and not self.playback_state.kitty_graphics
            and self.ui.mpv_available()
        )

    def _cleanup_native_mpv_dir(self, conf_dir: Path | None) -> None:
        if conf_dir is None:
            return
        try:
            (conf_dir / "mpv-input.conf").unlink(missing_ok=True)
            conf_dir.rmdir()
        except OSError:
            pass

    def _stop_native_mpv(self) -> None:
        task = self.resources._native_mpv_task
        self.resources._native_mpv_task = None
        if task is not None and not task.done():
            task.cancel()
        proc = self.resources._native_mpv_proc
        self.resources._native_mpv_proc = None
        conf_dir = self.resources._native_mpv_conf_dir
        self.resources._native_mpv_conf_dir = None
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except OSError:
                pass
        self._cleanup_native_mpv_dir(conf_dir)

    def _launch_native_mpv(
        self,
        path: Path,
        *,
        loop: bool,
        start_position: float = 0.0,
    ) -> None:
        """Open video/GIF in a smooth hardware-accelerated floating mpv window."""
        import tempfile

        self._stop_native_mpv()
        conf_dir = Path(tempfile.mkdtemp(prefix="m-tui-mpv-"))
        input_conf = write_mpv_input_conf(conf_dir)
        args = build_mpv_args(
            path,
            loop=loop,
            kitty_graphics=False,
            input_conf_path=input_conf,
            start_position=start_position,
            native_window=True,
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(  # noqa: S603 - argument list, never a shell
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                creationflags=creationflags,
            )
        except OSError as exc:
            self._cleanup_native_mpv_dir(conf_dir)
            self.status._set_status(
                f"Could not launch mpv: {exc}",
                tone="error",
                priority=2,
                force=True,
            )
            return
        self.resources._native_mpv_proc = proc
        self.resources._native_mpv_conf_dir = conf_dir
        label = "GIF" if loop else "video"
        self.status._set_status(
            f"Playing {label} in mpv window; Space pauses, Left/Right seek, q or Esc closes.",
            priority=1,
            force=True,
        )

        async def _watch() -> None:
            try:
                await asyncio.to_thread(proc.wait)
            except asyncio.CancelledError:
                return
            finally:
                if self.resources._native_mpv_proc is proc:
                    self.resources._native_mpv_proc = None
                if self.resources._native_mpv_conf_dir is conf_dir:
                    self.resources._native_mpv_conf_dir = None
                self._cleanup_native_mpv_dir(conf_dir)

        try:
            self.resources._native_mpv_task = asyncio.create_task(_watch())
        except RuntimeError:
            self.resources._native_mpv_task = None
