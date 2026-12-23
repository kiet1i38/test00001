from __future__ import annotations

import io
import subprocess
from contextlib import redirect_stderr
from unittest import mock

import pytest

from m_tui.__main__ import main as cli_main
from m_tui.models import BackendUnavailableError


BINARY_PATH = "/mock/project/bin/m-tui-protocol"


@pytest.mark.parametrize("returncode", [0, 1, 7])
def test_restore_launches_native_helper_with_only_restore_and_inherited_terminal(
    returncode: int,
) -> None:
    completed = subprocess.CompletedProcess(
        args=[BINARY_PATH, "--restore"], returncode=returncode
    )
    with (
        mock.patch(
            "m_tui.protocol._default_binary_path", return_value=BINARY_PATH
        ) as default_binary_path,
        mock.patch(
            "m_tui.__main__.subprocess.run", return_value=completed
        ) as run,
        mock.patch("m_tui.protocol.ProtocolBackend") as backend,
        mock.patch("m_tui.app.MessengerApp") as app,
    ):
        assert cli_main(["restore"]) == returncode

    default_binary_path.assert_called_once_with()
    run.assert_called_once_with(
        [BINARY_PATH, "--restore"], shell=False, check=False
    )
    inherited_or_secret_kwargs = {
        "stdin",
        "stdout",
        "stderr",
        "input",
        "capture_output",
        "env",
    }
    assert inherited_or_secret_kwargs.isdisjoint(run.call_args.kwargs)
    backend.assert_not_called()
    app.assert_not_called()


@pytest.mark.parametrize("argv", [["--demo", "restore"], ["restore", "--demo"]])
def test_restore_rejects_demo_without_launching(argv: list[str]) -> None:
    stderr = io.StringIO()
    with (
        mock.patch("m_tui.protocol._default_binary_path") as default_binary_path,
        mock.patch("m_tui.__main__.subprocess.run") as run,
        redirect_stderr(stderr),
        pytest.raises(SystemExit) as caught,
    ):
        cli_main(argv)

    assert caught.value.code == 2
    assert "--demo cannot be combined with restore" in stderr.getvalue()
    default_binary_path.assert_not_called()
    run.assert_not_called()


def test_restore_reports_missing_binary_without_launching() -> None:
    stderr = io.StringIO()
    with (
        mock.patch(
            "m_tui.protocol._default_binary_path",
            side_effect=BackendUnavailableError("mock binary is unavailable"),
        ),
        mock.patch("m_tui.__main__.subprocess.run") as run,
        redirect_stderr(stderr),
    ):
        assert cli_main(["restore"]) == 1

    assert "mock binary is unavailable" in stderr.getvalue()
    run.assert_not_called()


def test_restore_reports_launch_error() -> None:
    stderr = io.StringIO()
    with (
        mock.patch("m_tui.protocol._default_binary_path", return_value=BINARY_PATH),
        mock.patch(
            "m_tui.__main__.subprocess.run",
            side_effect=OSError("mock launch failed"),
        ),
        redirect_stderr(stderr),
    ):
        assert cli_main(["restore"]) == 1

    assert "mock launch failed" in stderr.getvalue()
