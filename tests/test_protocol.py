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


NOTICE_BODY = '''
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
    elif req.get("op") == "messages":
        out({"messages": [], "notices": ["Message sent, but Meta AI could not be asked."]})
    else:
        out({})
'''


async def test_notices_ride_on_the_next_response(tmp_path):
    backend = ProtocolBackend(make_binary(tmp_path, NOTICE_BODY))
    await backend.start()
    assert backend.take_notices() == []

    assert await backend.messages("c1") == []
    assert backend.take_notices() == ["Message sent, but Meta AI could not be asked."]
    # Drained: the same notice is never shown twice.
    assert backend.take_notices() == []

    await backend.messages("c1")
    assert backend.take_notices() == ["Message sent, but Meta AI could not be asked."]
    await backend.close()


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


def test_message_parser_reads_reply_to_id() -> None:
    backend = ProtocolBackend("unused")
    message = backend._parse_message(
        {
            "sender": "You",
            "text": "reply",
            "reply_to": {"sender": "Alice", "text": "original", "id": "m1"},
        }
    )
    assert message.reply_to == ReplyTo(sender="Alice", text="original", id="m1")


def test_message_parser_reply_to_without_id_parses_as_empty() -> None:
    backend = ProtocolBackend("unused")
    message = backend._parse_message(
        {
            "sender": "You",
            "text": "reply",
            "reply_to": {"sender": "Alice", "text": "original"},
        }
    )
    assert message.reply_to is not None
    assert message.reply_to.id == ""


@pytest.mark.parametrize("bad_id", [7, None, ["m1"]])
def test_message_parser_rejects_non_string_reply_to_id(bad_id) -> None:
    backend = ProtocolBackend("unused")
    item = {
        "sender": "Alice",
        "text": "hello",
        "reply_to": {"sender": "Alice", "text": "quoted", "id": bad_id},
    }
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


def test_message_parser_reads_view_once_state() -> None:
    backend = ProtocolBackend("unused")
    for state in ("available", "opened"):
        message = backend._parse_message(
            {"sender": "Ann", "text": "label", "view_once": state}
        )
        assert message.view_once == state
    absent = backend._parse_message({"sender": "Ann", "text": "label"})
    assert absent.view_once == ""
    # An unknown string is not an error: the photo simply cannot be opened.
    unknown = backend._parse_message(
        {"sender": "Ann", "text": "label", "view_once": "pending"}
    )
    assert unknown.view_once == ""
    for bad in (5, None, True, ["available"]):
        with pytest.raises(ProtocolError, match="desync"):
            backend._parse_message(
                {"sender": "Ann", "text": "label", "view_once": bad}
            )


VIEW_ONCE_SECRET = b"\x89PNG\r\n\x1a\nVIEWONCE-PICTURE-MARKER"

VIEW_ONCE_BODY = '''
import base64
import json
import sys
import time

LOG = __LOG_PATH__
IMAGE = __IMAGE__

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
    elif op == "messages":
        out({"messages": [
            {"sender": "Ann", "text": "plain"},
            {"sender": "Ann", "text": "[View-once photo: open in Messenger]",
             "id": "m1", "view_once": "available"},
            {"sender": "Ann", "text": "[View-once photo: opened]",
             "id": "m2", "view_once": "opened"},
        ]})
    elif op == "open_view_once":
        target = req.get("message_id")
        if target == "ok":
            out({"image": IMAGE, "mime": "image/png", "replays_left": 1})
        elif target == "badbase64":
            out({"image": "!!!not-base64!!!", "mime": "image/png", "replays_left": 0})
        elif target == "wrongmime":
            out({"image": IMAGE, "mime": "image/gif", "replays_left": 0})
        elif target == "helperror":
            out({"error": "Could not download the photo. No notice was sent; try again."})
        elif target == "empty":
            out({"image": "", "mime": "image/png", "replays_left": 0})
        else:
            time.sleep(60)
    else:
        out({})
'''


@pytest.fixture
def view_once_binary(tmp_path):
    import base64

    log = tmp_path / "requests.log"
    body = VIEW_ONCE_BODY.replace("__LOG_PATH__", json.dumps(str(log)))
    body = body.replace(
        "__IMAGE__", json.dumps(base64.b64encode(VIEW_ONCE_SECRET).decode())
    )
    return make_binary(tmp_path, body), log


async def test_open_view_once_returns_the_picture_once(view_once_binary):
    binary, log = view_once_binary
    backend = ProtocolBackend(binary)
    await backend.start()

    result = await backend.open_view_once("c1", "ok")

    assert result.image == VIEW_ONCE_SECRET
    assert result.mime == "image/png"
    assert result.replays_left == 1
    await backend.close()
    assert read_log(log)[-1] == {
        "op": "open_view_once", "id": "c1", "message_id": "ok",
    }


async def test_messages_parse_view_once_for_the_app(view_once_binary):
    binary, _log = view_once_binary
    backend = ProtocolBackend(binary)
    await backend.start()
    messages = await backend.messages("c1")
    await backend.close()
    assert [message.view_once for message in messages] == ["", "available", "opened"]


def test_view_once_uses_the_download_timeout() -> None:
    backend = ProtocolBackend("unused")
    assert backend._timeout_for_op("open_view_once") == backend._timeout_for_op(
        "download"
    )


def test_view_once_line_limit_accepts_the_helper_maximum() -> None:
    from m_tui.protocol import MAX_RESPONSE_BYTES, STREAM_LIMIT

    # The helper caps its response at MAX_RESPONSE_BYTES; the reader must be
    # able to hold that line plus its newline.
    assert MAX_RESPONSE_BYTES == 32 * 1024 * 1024
    assert STREAM_LIMIT > MAX_RESPONSE_BYTES + 1


async def test_open_view_once_rejects_bad_base64(view_once_binary):
    binary, _log = view_once_binary
    backend = ProtocolBackend(binary)
    await backend.start()
    with pytest.raises(ProtocolError, match="not valid base64") as caught:
        await backend.open_view_once("c1", "badbase64")
    assert "not-base64" not in str(caught.value)
    assert "VIEWONCE" not in str(caught.value)
    await backend.close()


async def test_open_view_once_rejects_an_unsupported_mime(view_once_binary):
    binary, _log = view_once_binary
    backend = ProtocolBackend(binary)
    await backend.start()
    with pytest.raises(ProtocolError, match="mime") as caught:
        await backend.open_view_once("c1", "wrongmime")
    assert "VIEWONCE" not in str(caught.value)
    await backend.close()


async def test_open_view_once_rejects_an_empty_picture(view_once_binary):
    binary, _log = view_once_binary
    backend = ProtocolBackend(binary)
    await backend.start()
    with pytest.raises(ProtocolError, match="missing its image"):
        await backend.open_view_once("c1", "empty")
    await backend.close()


async def test_open_view_once_reports_helper_errors_without_retry(
    view_once_binary,
):
    binary, log = view_once_binary
    backend = ProtocolBackend(binary)
    await backend.start()
    with pytest.raises(ProtocolError, match="Could not download the photo") as caught:
        await backend.open_view_once("c1", "helperror")
    assert caught.value.backend_message == (
        "Could not download the photo. No notice was sent; try again."
    )
    await backend.close()
    opened = [entry for entry in read_log(log) if entry.get("op") == "open_view_once"]
    assert len(opened) == 1


async def test_open_view_once_timeout_is_never_retried(view_once_binary):
    binary, log = view_once_binary
    backend = ProtocolBackend(binary, timeout=0.2, close_timeout=0.2)
    await backend.start()
    with pytest.raises(ProtocolError) as caught:
        await backend.open_view_once("c1", "hang")
    assert caught.value.timed_out
    assert "open_view_once" in str(caught.value)
    # The connection is poisoned on timeout, so no second request can be made
    # with a stale picture and the failed open is not retried automatically.
    with pytest.raises(BackendClosedError):
        await backend.open_view_once("c1", "hang")
    await backend.close()
    opened = [entry for entry in read_log(log) if entry.get("op") == "open_view_once"]
    assert len(opened) == 1


def test_view_once_image_hides_the_bytes_from_repr() -> None:
    from m_tui.models import ViewOnceImage

    result = ViewOnceImage(image=VIEW_ONCE_SECRET, mime="image/png", replays_left=1)
    assert "VIEWONCE" not in repr(result)
    assert "VIEWONCE" not in str(result)
    assert result.image == VIEW_ONCE_SECRET
