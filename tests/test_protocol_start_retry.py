"""Offline tests for start failure memory, backoff, and child reaping."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time

import pytest

from m_tui.models import BackendUnavailableError
from m_tui.protocol import ProtocolBackend


AUTH_MESSAGE = "Facebook ended this sign-in. Quit and run 'm-tui login' to sign in again."
NETWORK_MESSAGE = "Messenger bootstrap failed; check the network and retry"


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def launch_count(path: Path) -> int:
    if not path.exists():
        return 0
    return len(path.read_text(encoding="utf-8").splitlines())


def make_start_binary(tmp_path: Path, mode: str) -> tuple[str, Path]:
    count = tmp_path / "launches.log"
    binary = tmp_path / "fake-protocol-helper"
    body = f'''\
import json
import sys
import time

COUNT = {json.dumps(str(count))}
MODE = {json.dumps(mode)}
AUTH = {json.dumps(AUTH_MESSAGE)}
NETWORK = {json.dumps(NETWORK_MESSAGE)}


def out(value):
    sys.stdout.write(json.dumps(value) + "\\n")
    sys.stdout.flush()


with open(COUNT, "a", encoding="utf-8") as stream:
    stream.write("launch\\n")
with open(COUNT, encoding="utf-8") as stream:
    launch = sum(1 for _ in stream)

for line in sys.stdin:
    request = json.loads(line)
    op = request.get("op")
    if op == "start":
        if MODE == "auth_then_ok" and launch == 1:
            out({{"error": AUTH, "code": "auth"}})
        elif MODE == "auth_always":
            out({{"error": AUTH, "code": "auth"}})
        elif MODE == "network":
            out({{"error": NETWORK}})
        elif MODE == "timeout":
            time.sleep(60)
        elif MODE == "cancel_then_ok" and launch == 1:
            time.sleep(60)
        elif MODE == "bad_protocol":
            sys.stdout.write("not-json\\n")
            sys.stdout.flush()
        else:
            out({{}})
    elif op == "conversations":
        out({{"conversations": []}})
    else:
        out({{}})
'''
    binary.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    binary.chmod(0o755)
    return str(binary), count


def make_cookie_file(tmp_path: Path) -> Path:
    path = tmp_path / "config" / "m-tui" / "cookies.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps({"c_user": "12345", "xs": "fake-xs", "datr": "fake-datr"}),
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


@pytest.fixture
def tracked_processes(monkeypatch):
    processes = []
    real_create = asyncio.create_subprocess_exec

    async def create_and_track(*args, **kwargs):
        process = await real_create(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_and_track)
    return processes


def assert_reaped(processes) -> None:
    assert processes
    assert all(process.returncode is not None for process in processes)


async def wait_for_launches(path: Path, wanted: int) -> None:
    deadline = asyncio.get_running_loop().time() + 2
    while launch_count(path) < wanted:
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("fake helper did not launch")
        await asyncio.sleep(0.01)


def assert_safe_start_message(message: str, binary: str) -> None:
    assert binary not in message
    assert "did not start cleanly" not in message
    assert "Rebuild or reinstall" not in message


async def test_auth_failure_is_remembered_until_cookie_file_changes(
    tmp_path, tracked_processes
):
    binary, launches = make_start_binary(tmp_path, "auth_then_ok")
    cookie = make_cookie_file(tmp_path)
    backend = ProtocolBackend(
        binary, cookie_file=cookie, close_timeout=0.2
    )

    for _ in range(5):
        with pytest.raises(BackendUnavailableError) as caught:
            await backend.start()
        assert str(caught.value) == AUTH_MESSAGE
        assert_safe_start_message(str(caught.value), binary)
    assert launch_count(launches) == 1
    assert_reaped(tracked_processes)

    # Atomic replacement changes the inode as well as the file contents.
    replacement = cookie.with_suffix(".new")
    replacement.write_text(
        json.dumps({"c_user": "12345", "xs": "fake-xs-new", "datr": "fake-datr"}),
        encoding="utf-8",
    )
    replacement.chmod(0o600)
    os.replace(replacement, cookie)

    await backend.start()
    assert launch_count(launches) == 2
    assert await backend.conversations() == []
    await backend.start()
    assert launch_count(launches) == 2
    await backend.close()
    assert_reaped(tracked_processes)


async def test_network_failure_backoff_uses_fake_clock_and_preserves_message(
    tmp_path, tracked_processes
):
    binary, launches = make_start_binary(tmp_path, "network")
    cookie = make_cookie_file(tmp_path)
    clock = FakeClock()
    backend = ProtocolBackend(
        binary, cookie_file=cookie, clock=clock, close_timeout=0.2
    )

    for attempt, delay in enumerate((5, 15, 30, 60), start=1):
        with pytest.raises(BackendUnavailableError) as caught:
            await backend.start()
        assert str(caught.value) == NETWORK_MESSAGE
        assert_safe_start_message(str(caught.value), binary)
        assert launch_count(launches) == attempt
        assert_reaped(tracked_processes)

        for _ in range(2):
            with pytest.raises(BackendUnavailableError) as cached:
                await backend.start()
            assert str(cached.value) == NETWORK_MESSAGE
            assert launch_count(launches) == attempt
        clock.advance(delay)

    # The fourth failure has a 60 s delay; this is the next real attempt.
    with pytest.raises(BackendUnavailableError) as caught:
        await backend.start()
    assert str(caught.value) == NETWORK_MESSAGE
    assert launch_count(launches) == 5
    assert_reaped(tracked_processes)
    await backend.close()


async def test_timeout_is_retryable_with_backoff_and_reaps_child(
    tmp_path, tracked_processes
):
    binary, launches = make_start_binary(tmp_path, "timeout")
    cookie = make_cookie_file(tmp_path)
    clock = FakeClock()
    backend = ProtocolBackend(
        binary,
        cookie_file=cookie,
        clock=clock,
        timeout=0.5 if os.name == "nt" else 0.05,
        close_timeout=0.05,
    )

    with pytest.raises(BackendUnavailableError) as first:
        await backend.start()
    expected = f"timed out after {backend._timeout}s waiting for the 'start' response"
    assert str(first.value) == expected
    assert_safe_start_message(str(first.value), binary)
    assert launch_count(launches) == 1
    assert_reaped(tracked_processes)

    with pytest.raises(BackendUnavailableError) as cached:
        await backend.start()
    assert str(cached.value) == expected
    assert launch_count(launches) == 1
    clock.advance(5)
    with pytest.raises(BackendUnavailableError) as second:
        await backend.start()
    assert str(second.value) == expected
    assert launch_count(launches) == 2
    assert_reaped(tracked_processes)
    await backend.close()


async def test_cancellation_reaps_failed_start_and_allows_fresh_attempt(
    tmp_path, tracked_processes
):
    binary, launches = make_start_binary(tmp_path, "cancel_then_ok")
    cookie = make_cookie_file(tmp_path)
    backend = ProtocolBackend(
        binary, cookie_file=cookie, close_timeout=0.05
    )
    task = asyncio.create_task(backend.start())
    await wait_for_launches(launches, 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert_reaped(tracked_processes)

    await backend.start()
    assert launch_count(launches) == 2
    assert await backend.conversations() == []
    await backend.close()
    assert_reaped(tracked_processes)


async def test_wrong_protocol_keeps_installation_diagnostic(
    tmp_path, tracked_processes
):
    binary, launches = make_start_binary(tmp_path, "bad_protocol")
    cookie = make_cookie_file(tmp_path)
    backend = ProtocolBackend(binary, cookie_file=cookie, close_timeout=0.2)

    with pytest.raises(BackendUnavailableError) as caught:
        await backend.start()
    message = str(caught.value)
    assert binary in message
    assert "did not start cleanly" in message
    assert "Rebuild or reinstall" in message
    assert launch_count(launches) == 1
    assert_reaped(tracked_processes)
    await backend.close()
