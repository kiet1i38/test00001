"""Tests for ProtocolBackend, driving fake native binaries on disk.

Each fake is a small Python script made executable in tmp_path; it speaks
the same newline-delimited JSON RPC as the real m-tui-protocol binary.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from m_tui.models import (
    BackendClosedError,
    BackendUnavailableError,
    Conversation,
    Message,
    Reaction,
    ReplyTo,
)
from m_tui.protocol import ProtocolBackend, ProtocolError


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


NORMAL_BODY = '''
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
            {"id": "c1", "title": "Alice", "preview": "see you at 5"},
            {"id": "c2", "title": "Bob", "preview": "lgmt"},
        ]})
    elif op == "messages":
        out({"messages": [
            {"sender": "Alice", "text": "hey"},
            {"sender": "You", "text": "hi"},
        ]})
    elif op == "send":
        out({})
    else:
        out({"error": "unknown op"})
'''

ERROR_THEN_OK_BODY = '''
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
        out({"error": "boom: database unavailable"})
    elif op == "messages":
        out({"messages": [{"sender": "Alice", "text": "hey"}]})
    else:
        out({})
'''

SECRET_STDERR_BODY = '''
import json
import sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    if req.get("op") == "start":
        sys.stdout.write(json.dumps({}) + "\\n")
        sys.stdout.flush()
    else:
        sys.stderr.write("TOP SECRET TOKEN abc123\\n")
        sys.stderr.flush()
        sys.stdout.write(json.dumps({"error": "request failed"}) + "\\n")
        sys.stdout.flush()
'''

EXIT_AFTER_START_BODY = '''
import json
import sys

for line in sys.stdin:
    req = json.loads(line)
    if req.get("op") == "start":
        sys.stdout.write(json.dumps({}) + "\\n")
        sys.stdout.flush()
        sys.exit(0)
'''

EXIT_IMMEDIATELY_BODY = '''
import sys
sys.exit(1)
'''

HANG_ON_SEND_BODY = '''
import json
import sys
import time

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
    if op == "send":
        time.sleep(60)  # accepts the request, never responds
    elif op == "start":
        out({})
    elif op == "conversations":
        out({"conversations": []})
    else:
        out({})
'''

DESYNC_BODY = '''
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
        sys.stdout.write("this is not json\\n")
        sys.stdout.flush()
    else:
        out({"messages": []})
'''

BAD_SHAPE_BODY = '''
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
    else:
        out({"unexpected": True})
'''


@pytest.fixture
def normal(tmp_path):
    log = tmp_path / "requests.log"
    binary = make_binary(
        tmp_path, NORMAL_BODY.replace("__LOG_PATH__", json.dumps(str(log)))
    )
    return binary, log


async def test_happy_path_and_request_shapes(normal):
    binary, log = normal
    backend = ProtocolBackend(binary)
    await backend.start()
    await backend.start()  # idempotent: no second handshake

    convs = await backend.conversations()
    assert convs == [
        Conversation(id="c1", title="Alice", preview="see you at 5"),
        Conversation(id="c2", title="Bob", preview="lgmt"),
    ]

    msgs = await backend.messages("c1")
    assert msgs == [
        Message(sender="Alice", text="hey"),
        Message(sender="You", text="hi"),
    ]

    await backend.send("c1", "hello there")
    await backend.close()

    assert read_log(log) == [
        {"op": "start"},
        {"op": "conversations"},
        {"op": "messages", "id": "c1"},
        {"op": "send", "id": "c1", "text": "hello there"},
    ]


async def test_error_response_raises_without_poisoning(tmp_path):
    binary = make_binary(tmp_path, ERROR_THEN_OK_BODY)
    backend = ProtocolBackend(binary)
    await backend.start()

    with pytest.raises(ProtocolError, match="boom"):
        await backend.conversations()

    # A well-formed error response keeps the stream in sync.
    msgs = await backend.messages("c1")
    assert msgs == [Message(sender="Alice", text="hey")]
    await backend.close()


async def test_stderr_secrets_are_never_surfaced(tmp_path):
    binary = make_binary(tmp_path, SECRET_STDERR_BODY)
    backend = ProtocolBackend(binary)
    await backend.start()

    with pytest.raises(ProtocolError) as excinfo:
        await backend.conversations()

    assert "TOP SECRET" not in str(excinfo.value)
    assert "abc123" not in str(excinfo.value)
    await backend.close()


async def test_eof_after_start_raises_closed(tmp_path):
    binary = make_binary(tmp_path, EXIT_AFTER_START_BODY)
    backend = ProtocolBackend(binary)
    await backend.start()

    with pytest.raises(BackendClosedError):
        await backend.conversations()
    await backend.close()


async def test_immediate_exit_fails_start_with_friendly_error(tmp_path):
    binary = make_binary(tmp_path, EXIT_IMMEDIATELY_BODY)
    backend = ProtocolBackend(binary)

    with pytest.raises(BackendUnavailableError) as excinfo:
        await backend.start()

    msg = str(excinfo.value)
    assert "m-tui-protocol" in msg
    assert "--demo" in msg


async def test_missing_binary_gives_friendly_error(tmp_path):
    backend = ProtocolBackend(str(tmp_path / "does-not-exist"))

    with pytest.raises(BackendUnavailableError) as excinfo:
        await backend.start()

    msg = str(excinfo.value)
    assert "m-tui-protocol" in msg
    assert "--demo" in msg


async def test_send_timeout_is_not_retried_and_poisons_connection(tmp_path):
    log = tmp_path / "requests.log"
    binary = make_binary(
        tmp_path, HANG_ON_SEND_BODY.replace("__LOG_PATH__", json.dumps(str(log)))
    )
    backend = ProtocolBackend(binary, timeout=0.3, close_timeout=0.2)
    await backend.start()

    with pytest.raises(ProtocolError, match="timed out"):
        await backend.send("c1", "hello")

    sends = [r for r in read_log(log) if r.get("op") == "send"]
    assert sends == [{"op": "send", "id": "c1", "text": "hello"}]  # no retry

    # The poisoned connection refuses further requests.
    with pytest.raises(BackendClosedError):
        await backend.conversations()

    await backend.close()


async def test_desync_poisons_connection(tmp_path):
    binary = make_binary(tmp_path, DESYNC_BODY)
    backend = ProtocolBackend(binary)
    await backend.start()

    with pytest.raises(ProtocolError, match="desync"):
        await backend.conversations()

    with pytest.raises(BackendClosedError):
        await backend.messages("c1")
    await backend.close()


async def test_missing_response_list_poisons_connection(tmp_path):
    binary = make_binary(tmp_path, BAD_SHAPE_BODY)
    backend = ProtocolBackend(binary)
    await backend.start()

    with pytest.raises(ProtocolError, match="desync"):
        await backend.conversations()

    with pytest.raises(BackendClosedError):
        await backend.conversations()
    await backend.close()


async def test_close_is_idempotent_and_blocks_operations(normal):
    binary, _ = normal
    backend = ProtocolBackend(binary)
    await backend.start()
    await backend.close()
    await backend.close()

    with pytest.raises(BackendClosedError):
        await backend.conversations()


async def test_operations_before_start_raise_without_spawning(normal):
    binary, log = normal
    backend = ProtocolBackend(binary)

    with pytest.raises(BackendClosedError):
        await backend.conversations()

    assert read_log(log) == []  # no subprocess was spawned


def test_conversation_parser_tolerates_optional_thread_key():
    backend = ProtocolBackend("unused")
    conversation = backend._parse_conversation(
        {
            "id": "1000002",
            "title": "Example",
            "preview": "Preview",
            "encrypted": True,
            "thread_key": "1000001",
        }
    )
    assert conversation == Conversation(
        id="1000002", title="Example", preview="Preview", encrypted=True
    )


def test_message_parser_reads_optional_action_metadata() -> None:
    backend = ProtocolBackend("unused")
    message = backend._parse_message(
        {
            "sender": "You",
            "text": "Message unsent",
            "id": "message-1",
            "from_me": True,
            "reply_to": {"sender": "Alice", "text": "quoted text"},
            "reactions": [{"emoji": "👍", "count": 2, "mine": True}],
            "unsent": True,
        }
    )
    assert message == Message(
        sender="You",
        text="Message unsent",
        id="message-1",
        from_me=True,
        reply_to=ReplyTo(sender="Alice", text="quoted text"),
        reactions=[Reaction(emoji="👍", count=2, mine=True)],
        unsent=True,
    )


@pytest.mark.parametrize(
    "override",
    [
        {"id": 7},
        {"from_me": "yes"},
        {"unsent": 1},
        {"reply_to": None},
        {"reply_to": {"sender": "Alice"}},
        {"reply_to": {"sender": "Alice", "text": "x" * 121}},
        {"reactions": {}},
        {"reactions": [{"emoji": "👍", "count": True, "mine": False}]},
        {"reactions": [{"emoji": "👍", "count": 1}]},
    ],
)
def test_message_parser_rejects_malformed_action_metadata(override) -> None:
    backend = ProtocolBackend("unused")
    item = {"sender": "Alice", "text": "hello", **override}
    with pytest.raises(ProtocolError, match="desync"):
        backend._parse_message(item)


ACTION_BODY = '''
import json
import sys

LOG = __LOG_PATH__

def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    req = json.loads(line)
    with open(LOG, "a") as fh:
        fh.write(json.dumps(req) + "\\n")
    op = req.get("op")
    if op == "start":
        out({})
    elif op == "messages":
        out({"messages": [{
            "sender": "You", "text": "reply", "id": "m2", "from_me": True,
            "reply_to": {"sender": "Alice", "text": "original"},
            "reactions": [{"emoji": "👍", "count": 1, "mine": True}],
        }]})
    elif op in {"reply", "react", "unsend"}:
        out({})
    else:
        out({"error": "unknown op"})
'''


async def test_message_action_request_shapes(tmp_path):
    log = tmp_path / "requests.log"
    binary = make_binary(
        tmp_path, ACTION_BODY.replace("__LOG_PATH__", json.dumps(str(log)))
    )
    backend = ProtocolBackend(binary)
    await backend.start()

    messages = await backend.messages("thread-1")
    assert messages[0].id == "m2"
    assert messages[0].reply_to == ReplyTo(sender="Alice", text="original")
    assert messages[0].reactions == [Reaction(emoji="👍", count=1, mine=True)]
    await backend.reply("thread-1", "m1", "reply text")
    await backend.react("thread-1", "m1", "👍")
    await backend.react("thread-1", "m1", "")
    await backend.unsend("thread-1", "m2")
    await backend.close()

    assert read_log(log)[1:] == [
        {"op": "messages", "id": "thread-1"},
        {"op": "reply", "id": "thread-1", "message_id": "m1", "text": "reply text"},
        {"op": "react", "id": "thread-1", "message_id": "m1", "text": "👍"},
        {"op": "react", "id": "thread-1", "message_id": "m1", "text": ""},
        {"op": "unsend", "id": "thread-1", "message_id": "m2"},
    ]


async def test_message_action_timeout_is_unconfirmed_and_not_retried(tmp_path):
    log = tmp_path / "requests.log"
    body = HANG_ON_SEND_BODY.replace(
        'if op == "send":', 'if op in {"send", "reply"}:'
    )
    binary = make_binary(
        tmp_path, body.replace("__LOG_PATH__", json.dumps(str(log)))
    )
    backend = ProtocolBackend(binary, timeout=0.3, close_timeout=0.2)
    await backend.start()

    with pytest.raises(ProtocolError, match="Delivery is unconfirmed") as excinfo:
        await backend.reply("thread-1", "m1", "hello")
    assert excinfo.value.unconfirmed
    assert "No automatic retry" in str(excinfo.value)
    assert [r for r in read_log(log) if r.get("op") == "reply"] == [
        {"op": "reply", "id": "thread-1", "message_id": "m1", "text": "hello"}
    ]
    await backend.close()


# -- attachment_kind / attachment_size parsing (D) ---------------------------


def test_message_parser_reads_attachment_kind_and_size() -> None:
    backend = ProtocolBackend("unused")
    message = backend._parse_message(
        {
            "sender": "Alice",
            "text": "Shared a photo",
            "attachment_id": "att-1",
            "attachment_kind": "image",
            "attachment_size": 12345,
        }
    )
    assert message.attachment_kind == "image"
    assert message.attachment_size == 12345


def test_message_parser_tolerates_absent_attachment_fields() -> None:
    backend = ProtocolBackend("unused")
    message = backend._parse_message({"sender": "Alice", "text": "hi"})
    assert message.attachment_kind == ""
    assert message.attachment_size == 0


def test_message_parser_treats_empty_kind_as_file() -> None:
    backend = ProtocolBackend("unused")
    message = backend._parse_message(
        {"sender": "Alice", "text": "hi", "attachment_id": "att-1"}
    )
    assert message.attachment_kind == ""
    # Empty kind is treated as "file" by the UI.


@pytest.mark.parametrize(
    "kind",
    ["image", "video", "audio", "file", ""],
)
def test_message_parser_accepts_valid_attachment_kinds(kind: str) -> None:
    backend = ProtocolBackend("unused")
    message = backend._parse_message(
        {"sender": "Alice", "text": "hi", "attachment_kind": kind}
    )
    assert message.attachment_kind == kind


@pytest.mark.parametrize(
    "override",
    [
        {"attachment_kind": 123},
        {"attachment_kind": "invalid"},
        {"attachment_kind": "IMAGE"},
        {"attachment_size": "large"},
        {"attachment_size": -1},
        {"attachment_size": 1.5},
        {"attachment_size": True},
    ],
)
def test_message_parser_rejects_malformed_attachment_fields(override) -> None:
    backend = ProtocolBackend("unused")
    item = {"sender": "Alice", "text": "hello", **override}
    with pytest.raises(ProtocolError, match="desync"):
        backend._parse_message(item)


def test_message_parser_reads_timestamp_ms() -> None:
    backend = ProtocolBackend("unused")
    message = backend._parse_message(
        {"sender": "Alice", "text": "hi", "timestamp_ms": 1700000000123}
    )
    assert message.timestamp_ms == 1700000000123
    absent = backend._parse_message({"sender": "Alice", "text": "hi"})
    assert absent.timestamp_ms == 0
    for bad in ("1700000000123", -1, 1.5, True):
        with pytest.raises(ProtocolError, match="desync"):
            backend._parse_message(
                {"sender": "Alice", "text": "hi", "timestamp_ms": bad}
            )
