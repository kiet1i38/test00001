"""One-time, visible Facebook login using an ephemeral browser context.

Playwright is imported only when this module's collector is called. The
collector uses navigation, URL, window state, and cookie APIs only: it never
reads page content, automates input, or loads an existing browser profile.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlsplit

from .setup import cookie_path, save_cookies


LOGIN_URL = "https://www.facebook.com/login/"
ALLOWED_COOKIE_NAMES = frozenset({"c_user", "xs", "datr", "fr", "sb"})
REQUIRED_COOKIE_NAMES = frozenset({"c_user", "xs", "datr"})
DEFAULT_TIMEOUT_SECONDS = 600.0
DEFAULT_POLL_SECONDS = 0.25
NAVIGATION_TIMEOUT_MS = 30_000
INSTALL_CHROMIUM_COMMAND = "uv run playwright install chromium"

MISSING_BROWSER_MESSAGE = (
    f"headed Chromium is not installed; run `{INSTALL_CHROMIUM_COMMAND}` "
    "and then retry `uv run m-tui login`"
)
MISSING_PLAYWRIGHT_MESSAGE = (
    "Playwright is not installed; run `uv sync` and "
    f"`{INSTALL_CHROMIUM_COMMAND}` before retrying"
)
WINDOW_CLOSED_MESSAGE = "the login window was closed before sign-in completed"
TIMEOUT_MESSAGE = (
    "login timed out before a fresh authenticated session was confirmed; "
    "complete any MFA/checkpoint and try again"
)

Prompt = Callable[[str], str]
SessionFactory = Callable[[], Mapping[str, str]]


class LoginError(Exception):
    """A safe, user-facing login failure that never contains cookie values."""


def _playwright_api() -> tuple[Any, type[Exception], type[Exception]]:
    """Import Playwright lazily so messaging never imports or starts it."""
    try:
        from playwright.sync_api import Error, TimeoutError, sync_playwright
    except ImportError:
        raise LoginError(MISSING_PLAYWRIGHT_MESSAGE) from None
    return sync_playwright, Error, TimeoutError


def _safe_playwright_error(error: Exception) -> LoginError:
    """Translate driver errors without echoing driver output or cookie data."""
    detail = str(error).lower()
    if (
        "executable doesn't exist" in detail
        or "executable does not exist" in detail
        or ("playwright install" in detail and "chromium" in detail)
    ):
        return LoginError(MISSING_BROWSER_MESSAGE)
    if (
        "target page, context or browser has been closed" in detail
        or "target closed" in detail
        or "browser has been closed" in detail
    ):
        return LoginError(WINDOW_CLOSED_MESSAGE)
    return LoginError(
        "The browser could not complete the Facebook login; "
        "check the network and try again"
    )


def _is_facebook_home(url: str) -> bool:
    """Return true only for a logged-in Facebook home URL, not a checkpoint."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and parts.hostname in {"facebook.com", "www.facebook.com", "web.facebook.com"}
        and parts.path in {"", "/", "/home.php"}
        and port in {None, 443}
    )


def _is_facebook_session_cookie(cookie: Mapping[str, Any]) -> bool:
    domain = cookie.get("domain")
    if not isinstance(domain, str):
        return False
    normalized = domain.lower().rstrip(".").removeprefix(".")
    return (
        cookie.get("secure") is True
        and cookie.get("path") == "/"
        and (
            normalized == "facebook.com"
            or normalized.endswith(".facebook.com")
        )
    )


def _extract_session_cookies(cookies: object) -> dict[str, str]:
    """Filter driver cookies to essential, secure, site-wide Facebook ones."""
    if not isinstance(cookies, (list, tuple)):
        raise LoginError("Chromium returned an invalid cookie response")

    selected: dict[str, str] = {}
    for cookie in cookies:
        if not isinstance(cookie, Mapping):
            continue
        name = cookie.get("name")
        if name not in ALLOWED_COOKIE_NAMES or not _is_facebook_session_cookie(cookie):
            continue
        value = cookie.get("value")
        if not isinstance(value, str) or not value:
            continue
        if name in selected and selected[name] != value:
            raise LoginError(
                "conflicting Facebook session cookies were found; "
                "close other Facebook tabs and try again"
            )
        selected[name] = value
    return selected


def _validate_session_cookies(cookies: Mapping[str, str]) -> dict[str, str]:
    """Validate the exact minimal mapping accepted for private storage."""
    if not isinstance(cookies, Mapping):
        raise LoginError("Chromium returned an invalid session cookie mapping")
    if any(name not in ALLOWED_COOKIE_NAMES for name in cookies):
        raise LoginError("the fresh session contained non-essential cookies")

    validated: dict[str, str] = {}
    for name, value in cookies.items():
        if not isinstance(value, str) or not value:
            raise LoginError("the fresh session contained an invalid cookie")
        if any(character in value for character in ";\r\n\x00"):
            raise LoginError("the fresh session contained unsupported characters")
        validated[name] = value

    missing = REQUIRED_COOKIE_NAMES - validated.keys()
    if missing:
        raise LoginError(
            "the fresh session is missing required cookies: "
            + ", ".join(sorted(missing))
        )
    c_user = validated["c_user"]
    if re.fullmatch(r"[0-9]+", c_user) is None or int(c_user) <= 0:
        raise LoginError("the fresh session has an invalid c_user cookie")
    if any(not validated[name].strip() for name in REQUIRED_COOKIE_NAMES):
        raise LoginError("the fresh session has an empty required cookie")
    return validated


def _wait_for_session(
    page: Any,
    context: Any,
    *,
    timeout: float,
    poll_interval: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
) -> dict[str, str]:
    deadline = clock() + timeout
    while True:
        if page.is_closed():
            raise LoginError(WINDOW_CLOSED_MESSAGE)

        if _is_facebook_home(page.url):
            cookies = _extract_session_cookies(context.cookies())
            if REQUIRED_COOKIE_NAMES <= cookies.keys():
                if page.is_closed():
                    raise LoginError(WINDOW_CLOSED_MESSAGE)
                return cookies

        remaining = deadline - clock()
        if remaining <= 0:
            raise LoginError(TIMEOUT_MESSAGE)
        sleep(min(poll_interval, remaining))


def _install_chromium() -> None:
    if getattr(sys, "frozen", False):
        driver = Path(sys._MEIPASS) / "playwright" / "driver"
        command = [str(driver / "node.exe"), str(driver / "package" / "cli.js")]
    else:
        command = [sys.executable, "-m", "playwright"]
    print("Chrome and Edge were not found. Installing Chromium...")
    try:
        subprocess.run([*command, "install", "--no-shell", "chromium"], check=True)
    except (OSError, subprocess.CalledProcessError):
        raise LoginError("Could not install Chromium. Check the connection and disk space.") from None


def _launch_browser(chromium: Any, error_type: type[Exception]) -> Any:
    if sys.platform != "win32":
        return chromium.launch(headless=False)

    # launch() creates a temporary profile. Never attach to an existing browser.
    launch_failed = False
    for channel, label in (("chrome", "Google Chrome"), ("msedge", "Microsoft Edge")):
        try:
            browser = chromium.launch(channel=channel, headless=False)
        except error_type as error:
            if f"distribution '{channel}' is not found" not in str(error).lower():
                launch_failed = True
            continue
        print(f"Using {label} with a temporary profile.")
        return browser

    if not Path(chromium.executable_path).is_file():
        if launch_failed:
            raise LoginError("An installed browser could not start. Check Chrome or Edge and retry.")
        _install_chromium()
    print("Using Chromium with a temporary profile.")
    return chromium.launch(headless=False)


def collect_session_cookies(
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    poll_interval: float = DEFAULT_POLL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, str]:
    """Open a visible browser, wait for manual login, and close it before return."""
    if timeout <= 0 or poll_interval <= 0:
        raise ValueError("timeout and poll interval must be positive")

    sync_playwright, error_type, timeout_type = _playwright_api()
    try:
        with sync_playwright() as playwright:
            browser = _launch_browser(playwright.chromium, error_type)
            try:
                # No storage_state or persistent profile: this is a fresh,
                # isolated context whose cookies exist only for this login.
                context = browser.new_context()
                page = context.new_page()
                page.goto(
                    LOGIN_URL,
                    wait_until="commit",
                    timeout=NAVIGATION_TIMEOUT_MS,
                )
                print(
                    "Sign in only to your own personal Facebook account in the "
                    "browser window, including any MFA or checkpoint. When "
                    "finished, leave the logged-in Facebook home page open for "
                    "detection (https://www.facebook.com/ or "
                    "https://web.facebook.com/).\n"
                    "m-tui does not read or enter your password. Closing the "
                    "window cancels login."
                )
                cookies = _wait_for_session(
                    page,
                    context,
                    timeout=timeout,
                    poll_interval=poll_interval,
                    clock=clock,
                    sleep=(lambda seconds: page.wait_for_timeout(seconds * 1000)) if sleep is time.sleep else sleep,
                )
                return _validate_session_cookies(cookies)
            finally:
                try:
                    browser.close()
                except error_type:
                    pass
    except LoginError:
        raise
    except timeout_type:
        raise LoginError(
            "the Facebook login timed out; check your network and try again"
        ) from None
    except error_type as error:
        raise _safe_playwright_error(error) from None


def _no_changes_message(replace: bool) -> str:
    if replace:
        return "No changes made; existing credentials were preserved."
    return "No changes made; no cookies were saved."


def main(
    *,
    confirm: Prompt | None = None,
    environ: Mapping[str, str] | None = None,
    session_factory: SessionFactory | None = None,
) -> int:
    """Run one manual login and save only after explicit terminal consent."""
    confirmation_prompt = input if confirm is None else confirm
    collect = collect_session_cookies if session_factory is None else session_factory
    path = cookie_path(environ)
    replace = os.path.lexists(path)

    try:
        cookies = _validate_session_cookies(collect())
    except LoginError as error:
        print(f"Login error: {error}", file=sys.stderr)
        print(_no_changes_message(replace), file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print(f"\n{_no_changes_message(replace)}", file=sys.stderr)
        return 1
    except OSError as error:
        detail = error.strerror or "I/O error"
        print(f"Login error: could not run the browser: {detail}", file=sys.stderr)
        print(_no_changes_message(replace), file=sys.stderr)
        return 1

    action = "Replace existing credentials at" if replace else "Save fresh session to"
    try:
        answer = confirmation_prompt(f"{action} {path}? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print(f"\n{_no_changes_message(replace)}", file=sys.stderr)
        return 1

    if answer.strip().lower() not in {"y", "yes"}:
        print(_no_changes_message(replace))
        return 0

    try:
        save_cookies(path, cookies, replace=replace)
    except FileExistsError:
        print(
            "Login error: credentials appeared during login; "
            "no changes were made.",
            file=sys.stderr,
        )
        return 1
    except ValueError:
        print(
            "Login error: the fresh session cookies were invalid; "
            "no changes were made.",
            file=sys.stderr,
        )
        return 2
    except OSError as error:
        detail = error.strerror or "I/O error"
        print(f"Login error: could not write credentials: {detail}", file=sys.stderr)
        return 1

    protection = "Windows ACL" if os.name == "nt" else "directory 0700, file 0600"
    print(f"Saved private Facebook session to {path} ({protection}).")
    return 0


def _cli() -> int:
    if len(sys.argv) > 1:
        print("Usage: uv run m-tui login", file=sys.stderr)
        return 2
    return main()


__all__ = ["LoginError", "collect_session_cookies", "main"]


if __name__ == "__main__":
    raise SystemExit(_cli())
