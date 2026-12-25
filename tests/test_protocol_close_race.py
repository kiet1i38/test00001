"""Offline regression tests for closing during native helper startup."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import sys
import time

import pytest

from m_tui.models import BackendClosedError
from m_tui.protocol import ProtocolBackend


def make_hanging_helper(tmp_path: Path, mode: str = "hang") -> tuple[str, Path, Path]:
    binary = tmp_path / f"helper-{mode}.py"
    requests = tmp_path / f"requests-{mode}.log"
    pids = tmp_path / f"pids-{mode}.json"
    body = f'''\
import json
import os
import subprocess
import sys
import time

MODE = {json.dumps(mode)}
REQUESTS = {json.dumps(str(requests))}
PIDS = {json.dumps(str(pids))}
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
with open(PIDS, "w", encoding="utf-8") as stream:
    json.dump({{"parent": os.getpid(), "child": child.pid}}, stream)
for line in sys.stdin:
    request = json.loads(line)
    if request.get("op") != "start":
        continue
    with open(REQUESTS, "a", encoding="utf-8") as stream:
        stream.write("start\\n")
    if MODE == "error_then_hang":
        sys.stdout.write("not-json\\n")
        sys.stdout.flush()
    time.sleep(30)
'''
    binary.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    binary.chmod(0o755)
    return str(binary), requests, pids


def make_slow_eof_helper(tmp_path: Path) -> tuple[str, Path]:
    binary = tmp_path / "helper-slow-eof.py"
    exited = tmp_path / "slow-eof-exited"
    body = f'''\
import json
import sys
import time

for line in sys.stdin:
    request = json.loads(line)
    if request.get("op") == "start":
        sys.stdout.write(json.dumps({{}}) + "\\n")
        sys.stdout.flush()
time.sleep(0.7)
with open({json.dumps(str(exited))}, "w", encoding="utf-8") as stream:
    stream.write("clean")
'''
    binary.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    binary.chmod(0o755)
    return str(binary), exited


async def wait_for_path(path: Path) -> None:
    async def poll() -> None:
        while not path.exists():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 2)


def process_running(pid: int) -> bool:
    if os.name == "nt":
        import win32process

        return pid in win32process.EnumProcesses()
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(")", 1)[1].strip().split()[0] != "Z"


async def assert_reaped(processes: list[asyncio.subprocess.Process], pids: Path) -> None:
    assert processes
    assert all(process.returncode is not None for process in processes)
    recorded = json.loads(pids.read_text(encoding="utf-8"))

    async def poll() -> None:
        while any(process_running(pid) for pid in recorded.values()):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), 1)


@pytest.fixture
async def tracked_processes(monkeypatch):
    processes: list[asyncio.subprocess.Process] = []
    real_create = asyncio.create_subprocess_exec

    async def create_and_track(*args, **kwargs):
        process = await real_create(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", create_and_track)
    yield processes
    for process in processes:
        with suppress(OSError):
            ProtocolBackend._kill_process(process)
        if process.returncode is None:
            await process.wait()


def assert_no_start_failure(backend: ProtocolBackend) -> None:
    assert backend._proc is None
    assert backend._start_failure is None
    assert backend._network_failure_count == 0
    assert backend._last_network_failure_at is None
    assert not backend._start_in_flight


async def test_close_interrupts_hanging_start_without_retry_state(
    tmp_path, tracked_processes
):
    binary, requests, pids = make_hanging_helper(tmp_path)
    backend = ProtocolBackend(binary, close_timeout=5)
    start_task = asyncio.create_task(backend.start())
    await wait_for_path(requests)

    started = time.monotonic()
    await asyncio.wait_for(backend.close(), 1)
    elapsed = time.monotonic() - started
    assert elapsed < 1
    with pytest.raises(BackendClosedError):
        await asyncio.wait_for(start_task, 1)
    assert_no_start_failure(backend)
    await assert_reaped(tracked_processes, pids)

    with pytest.raises(BackendClosedError):
        await backend.start()
    assert len(tracked_processes) == 1
    await backend.close()


async def test_messenger_app_quit_interrupts_hanging_start(
    tmp_path, tracked_processes
):
    from m_tui.app import MessengerApp

    binary, requests, pids = make_hanging_helper(tmp_path, "app")
    backend = ProtocolBackend(binary, close_timeout=5)
    app = MessengerApp(backend)
    async with app.run_test(size=(100, 30)) as pilot:
        await wait_for_path(requests)
        started = time.monotonic()
        await pilot.press("ctrl+q")
    elapsed = time.monotonic() - started

    assert elapsed < 1
    assert app.close_error is None
    assert_no_start_failure(backend)
    await assert_reaped(tracked_processes, pids)


async def test_close_during_subprocess_creation_reaps_late_process(tmp_path):
    binary, _, pids = make_hanging_helper(tmp_path, "creation")
    processes: list[asyncio.subprocess.Process] = []
    creation_started = asyncio.Event()
    release_creation = asyncio.Event()
    real_create = asyncio.create_subprocess_exec

    async def delayed_create(*args, **kwargs):
        creation_started.set()
        await release_creation.wait()
        process = await real_create(*args, **kwargs)
        processes.append(process)
        return process

    asyncio.create_subprocess_exec = delayed_create
    backend = ProtocolBackend(binary, close_timeout=5)
    start_task = asyncio.create_task(backend.start())
    try:
        await asyncio.wait_for(creation_started.wait(), 1)
        await asyncio.wait_for(
            asyncio.gather(backend.close(), backend.close()), 1
        )
        assert not start_task.done()
        assert processes == []

        release_creation.set()
        with pytest.raises(BackendClosedError):
            await asyncio.wait_for(start_task, 1.5)
        assert len(processes) == 1
        assert_no_start_failure(backend)
        await assert_reaped(processes, pids)
        with pytest.raises(BackendClosedError):
            await backend.start()
        assert len(processes) == 1
    finally:
        release_creation.set()
        asyncio.create_subprocess_exec = real_create
        if not start_task.done():
            start_task.cancel()
            with suppress(BaseException):
                await start_task
        for process in processes:
            with suppress(OSError):
                ProtocolBackend._kill_process(process)
            if process.returncode is None:
                await process.wait()


async def test_concurrent_close_joins_start_reaping(tmp_path, tracked_processes, monkeypatch):
    binary, requests, pids = make_hanging_helper(tmp_path, "error_then_hang")
    backend = ProtocolBackend(binary, close_timeout=5)
    reaping_started = asyncio.Event()
    reap_calls = 0
    real_reap = backend._reap_process

    async def observed_reap(proc, timeout=None):
        nonlocal reap_calls
        reap_calls += 1
        reaping_started.set()
        await real_reap(proc, timeout)

    monkeypatch.setattr(backend, "_reap_process", observed_reap)
    start_task = asyncio.create_task(backend.start())
    await wait_for_path(requests)
    await asyncio.wait_for(reaping_started.wait(), 1)

    await asyncio.wait_for(
        asyncio.gather(backend.close(), backend.close()), 1
    )
    with pytest.raises(BackendClosedError):
        await asyncio.wait_for(start_task, 1)
    assert reap_calls >= 2
    assert_no_start_failure(backend)
    await assert_reaped(tracked_processes, pids)
    await backend.close()


async def test_started_helper_keeps_normal_close_timeout(tmp_path, tracked_processes):
    binary, clean_exit = make_slow_eof_helper(tmp_path)
    backend = ProtocolBackend(binary, close_timeout=1)
    await backend.start()

    started = time.monotonic()
    await asyncio.wait_for(backend.close(), 1.5)
    elapsed = time.monotonic() - started

    assert elapsed >= 0.6
    assert clean_exit.read_text(encoding="utf-8") == "clean"
    assert tracked_processes[0].returncode == 0
    assert backend._proc is None
