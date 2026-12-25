"""``@Meta AI`` in the composer: Tab completion and the Enter hint.

Sending is not decided here, and nothing here touches the wire.  A message that
opens with the mention is sent by the helper, which then asks Meta AI about it
and shares the message with Meta, so the TUI only completes the mention and
says what Enter will do; Tab never sends.
"""

from __future__ import annotations

# What Tab writes.  The trailing space ends the mention so the question can
# carry on straight after it.
MENTION = "@Meta AI "

# The same mention without the inner space, accepted while typing.
COMPACT_MENTION = "@MetaAI "

# Leading spellings of a prompt, as the helper's own prefix check spells them:
# no trailing space, because any whitespace may separate the question.
_MENTION_PREFIXES = ("@Meta AI", "@MetaAI")

COMPLETION_HINT = "Tab completes @Meta AI"
QUESTION_HINT = "Enter asks Meta AI and shares this message with Meta"

_SPELLINGS = (MENTION, COMPACT_MENTION)


def completion(value: str) -> str:
    """The text Tab writes for ``value``, or ``""`` when Tab must not complete.

    Only a leading partial mention completes: ``@``, ``@Met``, ``@Meta AI``
    and ``@MetaAI `` all become ``@Meta AI ``.  A complete mention, a mention
    with a question after it, or any other text keeps Tab's ordinary meaning.
    """
    if not value.startswith("@"):
        return ""
    lowered = value.casefold()
    for spelling in _SPELLINGS:
        folded = spelling.casefold()
        if lowered == folded:
            # Typed out in full: only the compact spelling still changes.
            return "" if value == MENTION else MENTION
        if folded.startswith(lowered):
            return MENTION
    return ""


def has_question(value: str) -> bool:
    """True when ``value`` opens with the mention, whitespace and a question.

    This mirrors the helper's prefix check, because that is what decides
    whether the prompt is shared with Meta AI: leading whitespace is ignored,
    the mention must be the whole leading token (so ``@Meta AIX`` is not one),
    any whitespace may separate it from the question, and the question itself
    must not be empty.
    """
    rest = value.lstrip()
    for prefix in _MENTION_PREFIXES:
        if len(rest) < len(prefix):
            continue
        if rest[: len(prefix)].casefold() != prefix.casefold():
            continue
        after = rest[len(prefix) :]
        if not after or not after[0].isspace() or not after.strip():
            continue
        return True
    return False


def composer_hint(value: str) -> str:
    """The visible composer hint for ``value``, or ``""`` when there is none."""
    if completion(value):
        return COMPLETION_HINT
    if has_question(value):
        return QUESTION_HINT
    return ""


__all__ = [
    "COMPACT_MENTION",
    "COMPLETION_HINT",
    "MENTION",
    "QUESTION_HINT",
    "completion",
    "composer_hint",
    "has_question",
]
