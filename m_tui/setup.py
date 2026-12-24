"""Interactive, local-only Facebook cookie setup for m-tui."""

from __future__ import annotations

import getpass
import json
import os
from collections.abc import Callable, Mapping
from pathlib import Path
import re
import sys
import tempfile

from .privacy import private_directory


Prompt = Callable[[str], str]


def cookie_path(environ: Mapping[str, str] | None = None) -> Path:
    """Return the credential path without creating any files."""
    env = os.environ if environ is None else environ
    config_home = env.get("XDG_CONFIG_HOME") or (env.get("LOCALAPPDATA") if os.name == "nt" else None)
    base = Path(config_home).expanduser() if config_home else Path.home() / ".config"
    return base / "m-tui" / "cookies.json"


def _validate_cookies(cookies: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(cookies, Mapping):
        raise ValueError("cookies must be an object of string names and values")

    validated: dict[str, str] = {}
    for name, value in cookies.items():
        if (
            not isinstance(name, str)
            or not name
            or not isinstance(value, str)
            or not value
        ):
            raise ValueError(
                "cookies must be an object of non-empty string names and values"
            )
        if any(character in name for character in "=;,\r\n\t "):
            raise ValueError("cookies contain an invalid cookie name")
        if any(character in value for character in ";\r\n\x00"):
            raise ValueError("cookies contain an invalid cookie value")
        validated[name] = value

    for name in ("c_user", "xs", "datr"):
        value = validated.get(name)
        if value is None or not value.strip():
            raise ValueError(f"{name} is required and must not be empty")

    c_user = validated["c_user"]
    if re.fullmatch(r"[0-9]+", c_user) is None:
        raise ValueError("c_user must contain only digits and identify a positive user ID")
    try:
        user_id = int(c_user, 10)
    except ValueError:
        raise ValueError(
            "c_user must contain only digits and identify a positive user ID"
        ) from None
    if not 0 < user_id <= (1 << 63) - 1:
        raise ValueError("c_user must contain only digits and identify a positive user ID")

    return validated


def _parse_header(text: str) -> dict[str, str]:
    if any(character in text for character in "\r\n\x00"):
        raise ValueError("invalid cookie header")
    text = text.strip()
    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()

    cookies: dict[str, str] = {}
    for part in text.split(";"):
        part = part.strip()
        if not part:
            continue
        name, separator, value = part.partition("=")
        name = name.strip()
        if not separator or not name:
            raise ValueError("invalid cookie header")
        if name in cookies:
            raise ValueError("duplicate cookie names are not allowed")
        cookies[name] = value.strip()

    if not cookies:
        raise ValueError("invalid cookie header")
    return cookies


def parse_cookies(raw: str) -> dict[str, str]:
    """Parse and validate a cookie header or JSON string map."""
    text = raw.strip()
    if not text:
        raise ValueError("enter a cookie header or JSON object")

    if text.startswith(("{", "[")):
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            raise ValueError("invalid JSON cookie object") from None
        if not isinstance(decoded, dict):
            raise ValueError("cookies must be a JSON object of string names and values")
        return _validate_cookies(decoded)

    return _validate_cookies(_parse_header(raw))


def save_cookies(
    path: Path, cookies: Mapping[str, str], *, replace: bool = False
) -> None:
    """Validate and atomically save cookies with owner-only permissions."""
    validated = _validate_cookies(cookies)
    path = Path(path)
    directory = path.parent

    if not replace and os.path.lexists(path):
        raise FileExistsError("cookie file already exists; confirmation is required")

    private_directory(directory)

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=".cookies-", suffix=".tmp", dir=directory
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            if os.name != "nt":
                os.fchmod(stream.fileno(), 0o600)
            json.dump(
                validated,
                stream,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())

        if not replace and os.path.lexists(path):
            raise FileExistsError("cookie file already exists; confirmation is required")
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def _has_real_tty() -> bool:
    """Return whether default hidden input has a terminal to control."""
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def main(
    *,
    prompt: Prompt | None = None,
    confirm: Prompt | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Run the interactive setup; injected prompts keep tests offline."""
    hidden_prompt = getpass.getpass if prompt is None else prompt
    confirmation_prompt = input if confirm is None else confirm
    path = cookie_path(environ)
    replace = os.path.lexists(path)

    try:
        if replace:
            answer = confirmation_prompt(
                f"Replace existing credentials at {path}? [y/N] "
            )
            if answer.strip().lower() not in {"y", "yes"}:
                print("No changes made.")
                return 0

        if prompt is None and not _has_real_tty():
            print(
                "Setup error: hidden cookie entry requires an interactive TTY; "
                "no changes were made.",
                file=sys.stderr,
            )
            return 1
        raw = hidden_prompt(
            "Paste your own facebook.com cookie header or JSON object (hidden): "
        )
        cookies = parse_cookies(raw)
        save_cookies(path, cookies, replace=replace)
    except ValueError as error:
        print(f"Setup error: {error}", file=sys.stderr)
        return 2
    except FileExistsError:
        print(
            "Setup error: credentials already exist; rerun and confirm replacement.",
            file=sys.stderr,
        )
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nNo changes made.", file=sys.stderr)
        return 1
    except OSError as error:
        detail = error.strerror or "I/O error"
        print(f"Setup error: could not write credentials: {detail}", file=sys.stderr)
        return 1

    print(f"Saved private credentials to {path} (directory 0700, file 0600).")
    return 0


def _cli() -> int:
    if len(sys.argv) > 1:
        print(
            "Usage: python -m m_tui.setup (command-line arguments are not accepted)",
            file=sys.stderr,
        )
        return 2
    return main()


if __name__ == "__main__":
    raise SystemExit(_cli())
