"""Tests for attachment send/download on both backends.

Covers the DemoBackend roundtrip (send then download, byte-for-byte) and
the ProtocolBackend RPC request shapes, optional field parsing, and the
poison-on-oversize / poison-on-cancellation safety rules.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from m_tui.demo import (
    MAX_ATTACHMENT_BYTES,
    AttachmentError,
    DemoBackend,
)
from m_tui.models import (
    BackendClosedError,
    Conversation,
    Message,
)
from m_tui.protocol import (
    DEFAULT_TIMEOUT,
    MAX_RESPONSE_BYTES,
    ProtocolBackend,
    ProtocolError,
)

# -- helpers ----------------------------------------------------------------

# Minimal valid JPEG (SOI + APP0 + EOI) and PNG (signature + IHDR + IEND).
JPEG_BYTES = b"\xFF\xD8\xFF\xE0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xFF\xD9"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1F\x15\xC4\x89\x00\x00\x00\x00IEND\xAEB\x60\x82"
DOCUMENT_BYTES = "Hello, wörld! Unicode: хелло, мир, 你好。\n".encode("utf-8")


def make_binary(tmp_path: Path, body: str) -> str:
    path = tmp_path / "m-tui-protocol"
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return str(path)


def read_log(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text().splitlines()
        if line.strip()
    ]


@pytest.fixture
async def demo():
    b = DemoBackend()
    await b.start()
    yield b
    await b.close()


# -- DemoBackend roundtrip --------------------------------------------------


async def test_demo_send_image_then_download_roundtrip(demo, tmp_path):
    src = tmp_path / "photo.jpg"
    src.write_bytes(JPEG_BYTES)
    target = (await demo.conversations())[0]

    await demo.send_attachment(target.id, str(src), image=True)

    msgs = await demo.messages(target.id)
    assert msgs[-1].sender == "You"
    assert msgs[-1].attachment_id != ""
    assert "photo.jpg" in msgs[-1].text

    dest = tmp_path / "downloaded.jpg"
    await demo.download(target.id, msgs[-1].attachment_id, str(dest))

    assert dest.read_bytes() == JPEG_BYTES
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


async def test_demo_send_document_then_download_roundtrip(demo, tmp_path):
    src = tmp_path / "notes.txt"
    src.write_bytes(DOCUMENT_BYTES)
    target = (await demo.conversations())[0]

    await demo.send_attachment(target.id, str(src), image=False)

    msgs = await demo.messages(target.id)
    assert msgs[-1].attachment_id != ""
    assert "notes.txt" in msgs[-1].text

    dest = tmp_path / "downloaded.txt"
    await demo.download(target.id, msgs[-1].attachment_id, str(dest))

    assert dest.read_bytes() == DOCUMENT_BYTES
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


async def test_demo_send_png_image(demo, tmp_path):
    src = tmp_path / "image.png"
    src.write_bytes(PNG_BYTES)
    target = (await demo.conversations())[0]

    await demo.send_attachment(target.id, str(src), image=True)

    msgs = await demo.messages(target.id)
    assert msgs[-1].attachment_id != ""

    dest = tmp_path / "out.png"
    await demo.download(target.id, msgs[-1].attachment_id, str(dest))
    assert dest.read_bytes() == PNG_BYTES


async def test_demo_filename_with_spaces_and_utf8(demo, tmp_path):
    src = tmp_path / "my file with spaces Ünïcode.pdf"
    src.write_bytes(DOCUMENT_BYTES)
    target = (await demo.conversations())[0]

    await demo.send_attachment(target.id, str(src), image=False)

    msgs = await demo.messages(target.id)
    assert "my file with spaces Ünïcode.pdf" in msgs[-1].text

    dest = tmp_path / "output file Ünïcode.pdf"
    await demo.download(target.id, msgs[-1].attachment_id, str(dest))
    assert dest.read_bytes() == DOCUMENT_BYTES


async def test_demo_attachment_updates_preview(demo, tmp_path):
    src = tmp_path / "pic.jpg"
    src.write_bytes(JPEG_BYTES)
    target = (await demo.conversations())[0]

    await demo.send_attachment(target.id, str(src), image=True)

    updated = [c for c in await demo.conversations() if c.id == target.id][0]
    assert "pic.jpg" in updated.preview


async def test_demo_multiple_attachments_get_unique_ids(demo, tmp_path):
    src = tmp_path / "a.jpg"
    src.write_bytes(JPEG_BYTES)
    target = (await demo.conversations())[0]

    await demo.send_attachment(target.id, str(src), image=True)
    await demo.send_attachment(target.id, str(src), image=True)

    msgs = await demo.messages(target.id)
    ids = [m.attachment_id for m in msgs if m.attachment_id]
    assert len(ids) == 2
    assert ids[0] != ids[1]


# -- DemoBackend validation errors ------------------------------------------


async def test_demo_send_attachment_file_not_found(demo, tmp_path):
    target = (await demo.conversations())[0]
    with pytest.raises(AttachmentError, match="not found"):
        await demo.send_attachment(target.id, str(tmp_path / "nope.jpg"), image=True)


async def test_demo_send_attachment_not_a_regular_file(demo, tmp_path):
    target = (await demo.conversations())[0]
    with pytest.raises(AttachmentError, match="not a regular file"):
        await demo.send_attachment(target.id, str(tmp_path), image=False)


async def test_demo_send_attachment_too_large(demo, tmp_path):
    src = tmp_path / "big.bin"
    src.write_bytes(b"x" * (MAX_ATTACHMENT_BYTES + 1))
    target = (await demo.conversations())[0]
    with pytest.raises(AttachmentError, match="too large"):
        await demo.send_attachment(target.id, str(src), image=False)


async def test_demo_send_image_rejects_non_image(demo, tmp_path):
    src = tmp_path / "fake.jpg"
    src.write_bytes(b"this is not a real jpeg")
    target = (await demo.conversations())[0]
    with pytest.raises(AttachmentError, match="JPEG or PNG"):
        await demo.send_attachment(target.id, str(src), image=True)


async def test_demo_send_attachment_unknown_thread(demo, tmp_path):
    src = tmp_path / "a.jpg"
    src.write_bytes(JPEG_BYTES)
    with pytest.raises(KeyError, match="unknown conversation"):
        await demo.send_attachment("no-such-thread", str(src), image=True)


async def test_demo_download_unknown_thread(demo, tmp_path):
    with pytest.raises(KeyError, match="unknown conversation"):
        await demo.download("no-such-thread", "att-x", str(tmp_path / "out.bin"))


async def test_demo_download_unknown_attachment(demo, tmp_path):
    target = (await demo.conversations())[0]
    with pytest.raises(AttachmentError, match="unknown attachment"):
        await demo.download(target.id, "att-nonexistent", str(tmp_path / "out.bin"))


async def test_demo_download_target_exists(demo, tmp_path):
    src = tmp_path / "a.jpg"
    src.write_bytes(JPEG_BYTES)
    target = (await demo.conversations())[0]
    await demo.send_attachment(target.id, str(src), image=True)
    msgs = await demo.messages(target.id)
    att_id = msgs[-1].attachment_id

    dest = tmp_path / "exists.jpg"
    dest.write_bytes(b"pre-existing")
    with pytest.raises(AttachmentError, match="already exists"):
        await demo.download(target.id, att_id, str(dest))
    # Original file is untouched.
    assert dest.read_bytes() == b"pre-existing"


async def test_demo_operations_before_start_raise():
    b = DemoBackend()
    with pytest.raises(BackendClosedError):
        await b.send_attachment("alice", "/tmp/x.jpg", image=True)
    with pytest.raises(BackendClosedError):
        await b.download("alice", "att-1", "/tmp/x.jpg")


async def test_demo_close_blocks_attachments(demo, tmp_path):
    await demo.close()
    with pytest.raises(BackendClosedError):
        await demo.send_attachment("alice", str(tmp_path / "x.jpg"), image=True)
    with pytest.raises(BackendClosedError):
        await demo.download("alice", "att-1", str(tmp_path / "x.jpg"))


# -- ProtocolBackend RPC shapes ---------------------------------------------


ATTACH_RPC_BODY = '''
import json
import sys

LOG = __LOG_PATH__

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    with open(LOG, "a") as fh:
        fh.write(json.dumps(req) + "\\n")
    op = req.get("op")
    if op == "start":
        out({})
    elif op == "conversations":
        out({"conversations": [
            {"id": "c1", "title": "Alice", "preview": "hi", "encrypted": True},
            {"id": "c2", "title": "Bob", "preview": "yo"},
        ]})
    elif op == "messages":
        out({"messages": [
            {"sender": "Alice", "text": "hey"},
            {"sender": "You", "text": "Shared an image: photo.jpg", "attachment_id": "att-c1-1"},
        ]})
    elif op in ("attach", "download"):
        out({})
    else:
        out({"error": "unknown op"})
'''


@pytest.fixture
def attach_rpc(tmp_path):
    log = tmp_path / "requests.log"
    binary = make_binary(
        tmp_path, ATTACH_RPC_BODY.replace("__LOG_PATH__", json.dumps(str(log)))
    )
    return binary, log


async def test_protocol_send_attachment_rpc_shape(attach_rpc, tmp_path):
    binary, log = attach_rpc
    backend = ProtocolBackend(binary)
    await backend.start()

    src = tmp_path / "my photo.jpg"
    src.write_bytes(JPEG_BYTES)
    await backend.send_attachment("c1", str(src), image=True)
    await backend.close()

    requests = read_log(log)
    attach_reqs = [r for r in requests if r.get("op") == "attach"]
    assert len(attach_reqs) == 1
    req = attach_reqs[0]
    assert req["id"] == "c1"
    assert req["image"] is True
    assert os.path.isabs(req["path"])
    assert req["path"] == str(src.resolve())


async def test_protocol_send_attachment_image_false(attach_rpc, tmp_path):
    binary, log = attach_rpc
    backend = ProtocolBackend(binary)
    await backend.start()

    src = tmp_path / "doc.pdf"
    src.write_bytes(DOCUMENT_BYTES)
    await backend.send_attachment("c1", str(src), image=False)
    await backend.close()

    attach_reqs = [r for r in read_log(log) if r.get("op") == "attach"]
    assert attach_reqs[0]["image"] is False


async def test_protocol_download_rpc_shape(attach_rpc, tmp_path):
    binary, log = attach_rpc
    backend = ProtocolBackend(binary)
    await backend.start()

    dest = tmp_path / "downloaded file.jpg"
    await backend.download("c1", "att-c1-1", str(dest))
    await backend.close()

    dl_reqs = [r for r in read_log(log) if r.get("op") == "download"]
    assert len(dl_reqs) == 1
    req = dl_reqs[0]
    assert req["id"] == "c1"
    assert req["attachment_id"] == "att-c1-1"
    assert os.path.isabs(req["path"])
    assert req["path"] == str(dest.resolve())


async def test_protocol_send_attachment_error_response(attach_rpc, tmp_path):
    binary, _ = attach_rpc
    backend = ProtocolBackend(binary)
    await backend.start()

    # The fake binary returns {} for attach, so this succeeds.  Use a
    # binary that errors to verify error propagation.
    await backend.close()

    err_body = '''
import json
import sys

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    if req.get("op") == "start":
        out({})
    elif req.get("op") == "attach":
        out({"error": "file too large"})
    else:
        out({})
'''
    err_binary = make_binary(tmp_path, err_body)
    backend2 = ProtocolBackend(err_binary)
    await backend2.start()
    src = tmp_path / "big.jpg"
    src.write_bytes(JPEG_BYTES)
    with pytest.raises(ProtocolError, match="file too large"):
        await backend2.send_attachment("c1", str(src), image=True)
    await backend2.close()


# -- ProtocolBackend optional field parsing ---------------------------------


async def test_protocol_parses_encrypted_flag(attach_rpc):
    binary, _ = attach_rpc
    backend = ProtocolBackend(binary)
    await backend.start()

    convs = await backend.conversations()
    assert convs[0] == Conversation(id="c1", title="Alice", preview="hi", encrypted=True)
    assert convs[1] == Conversation(id="c2", title="Bob", preview="yo", encrypted=False)
    await backend.close()


async def test_protocol_parses_attachment_id(attach_rpc):
    binary, _ = attach_rpc
    backend = ProtocolBackend(binary)
    await backend.start()

    msgs = await backend.messages("c1")
    assert msgs[0] == Message(sender="Alice", text="hey", attachment_id="")
    assert msgs[1] == Message(
        sender="You", text="Shared an image: photo.jpg", attachment_id="att-c1-1"
    )
    await backend.close()


# -- ProtocolBackend safety: oversize and cancellation ----------------------


OVERSIZE_BODY = '''
import json
import sys

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    op = req.get("op")
    if op == "start":
        out({})
    elif op == "conversations":
        # Emit a single line larger than MAX_RESPONSE_BYTES.
        big = "x" * (__MAX__ + 1)
        sys.stdout.write(json.dumps({"conversations": big}) + "\\n")
        sys.stdout.flush()
    else:
        out({})
'''


async def test_protocol_oversize_response_poisons(tmp_path):
    body = OVERSIZE_BODY.replace("__MAX__", str(MAX_RESPONSE_BYTES))
    binary = make_binary(tmp_path, body)
    backend = ProtocolBackend(binary)
    await backend.start()

    with pytest.raises(ProtocolError, match="oversize"):
        await backend.conversations()

    with pytest.raises(BackendClosedError):
        await backend.conversations()
    await backend.close()


HANG_BODY = '''
import json
import sys
import time

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    op = req.get("op")
    if op == "start":
        out({})
    elif op == "messages":
        time.sleep(60)
    else:
        out({})
'''


async def test_protocol_cancellation_mid_rpc_poisons(tmp_path):
    binary = make_binary(tmp_path, HANG_BODY)
    backend = ProtocolBackend(binary, timeout=30.0)
    await backend.start()

    task = asyncio.create_task(backend.messages("c1"))
    await asyncio.sleep(0.2)  # let the request reach the binary
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The connection is poisoned: further requests are refused.
    with pytest.raises(BackendClosedError):
        await backend.conversations()
    await backend.close()


async def test_protocol_default_timeout_is_90s():
    assert DEFAULT_TIMEOUT == 90.0
