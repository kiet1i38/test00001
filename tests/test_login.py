from __future__ import annotations

import io
import json
from private_storage import assert_private
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

import pytest

from m_tui import login
from m_tui.__main__ import main as cli_main
from m_tui.setup import save_cookies


VALID_COOKIES = {
    "c_user": "12345",
    "xs": "secret-xs",
    "datr": "private-datr",
    "fr": "private-fr",
    "sb": "private-sb",
}
ORIGINAL_COOKIES = {
    "c_user": "67890",
    "xs": "original-xs",
    "datr": "original-datr",
}


def driver_cookie(
    name: str,
    value: str,
    *,
    domain: str = ".facebook.com",
    path: str = "/",
    secure: bool = True,
) -> dict[str, object]:
    return {
        "name": name,
        "value": value,
        "domain": domain,
        "path": path,
        "secure": secure,
    }


def valid_driver_cookies() -> list[dict[str, object]]:
    return [driver_cookie(name, value) for name, value in VALID_COOKIES.items()]


class FakePlaywrightError(Exception):
    pass


class FakePlaywrightTimeout(FakePlaywrightError):
    pass


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakePage:
    def __init__(self, url: str, *, closed: bool = False) -> None:
        self.url = url
        self.closed = closed
        self.goto_calls: list[tuple[str, dict[str, object]]] = []

    def goto(self, url: str, **kwargs: object) -> None:
        self.goto_calls.append((url, kwargs))

    def is_closed(self) -> bool:
        return self.closed


class FakeContext:
    def __init__(self, page: FakePage, cookies: list[dict[str, object]]) -> None:
        self.page = page
        self.cookie_items = cookies
        self.cookie_calls = 0

    def new_page(self) -> FakePage:
        return self.page

    def cookies(self) -> list[dict[str, object]]:
        self.cookie_calls += 1
        return list(self.cookie_items)


class FakeBrowser:
    def __init__(self, context: FakeContext) -> None:
        self.context = context
        self.context_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        self.closed = False

    def new_context(self, *args: object, **kwargs: object) -> FakeContext:
        self.context_calls.append((args, kwargs))
        return self.context

    def close(self) -> None:
        self.closed = True


class FakeChromium:
    def __init__(
        self, browser: FakeBrowser, *, launch_error: Exception | None = None
    ) -> None:
        self.browser = browser
        self.launch_error = launch_error
        self.launch_calls: list[dict[str, object]] = []

    def launch(self, **kwargs: object) -> FakeBrowser:
        self.launch_calls.append(kwargs)
        if self.launch_error is not None:
            raise self.launch_error
        return self.browser


class FakePlaywrightManager:
    def __init__(self, chromium: FakeChromium) -> None:
        self.chromium = chromium
        self.exited = False

    def __enter__(self) -> SimpleNamespace:
        return SimpleNamespace(chromium=self.chromium)

    def __exit__(self, *args: object) -> None:
        self.exited = True


def make_browser(
    url: str = "https://www.facebook.com/",
    cookies: list[dict[str, object]] | None = None,
    *,
    closed: bool = False,
) -> tuple[FakeBrowser, FakePage, FakeContext]:
    page = FakePage(url, closed=closed)
    context = FakeContext(page, valid_driver_cookies() if cookies is None else cookies)
    return FakeBrowser(context), page, context


def patch_playwright(
    monkeypatch: pytest.MonkeyPatch,
    browser: FakeBrowser,
    *,
    launch_error: Exception | None = None,
) -> tuple[FakeChromium, FakePlaywrightManager]:
    chromium = FakeChromium(browser, launch_error=launch_error)
    manager = FakePlaywrightManager(chromium)
    monkeypatch.setattr(
        login,
        "_playwright_api",
        lambda: (lambda: manager, FakePlaywrightError, FakePlaywrightTimeout),
    )
    return chromium, manager


def run_main(**kwargs: object) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        result = login.main(**kwargs)  # type: ignore[arg-type]
    return result, stdout.getvalue(), stderr.getvalue()


def test_collector_uses_headed_fresh_context_and_closes_before_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cookies = valid_driver_cookies() + [
        driver_cookie("not-allowed", "do-not-save"),
        driver_cookie("c_user", "999", secure=False),
        driver_cookie("xs", "wrong-domain", domain=".example.test"),
    ]
    browser, page, context = make_browser(cookies=cookies)
    chromium, manager = patch_playwright(monkeypatch, browser)
    clock = FakeClock()
    stdout = io.StringIO()

    with redirect_stdout(stdout):
        result = login.collect_session_cookies(clock=clock, sleep=clock.sleep)

    assert result == VALID_COOKIES
    expected = {"headless": False}
    if login.sys.platform == "win32":
        expected["channel"] = "chrome"
    assert chromium.launch_calls == [expected]
    assert browser.context_calls == [((), {})]
    assert page.goto_calls == [
        (
            login.LOGIN_URL,
            {"wait_until": "commit", "timeout": login.NAVIGATION_TIMEOUT_MS},
        )
    ]
    assert context.cookie_calls == 1
    assert browser.closed
    assert manager.exited
    assert "MFA or checkpoint" in stdout.getvalue()
    assert "secret-xs" not in stdout.getvalue()


def test_collector_accepts_web_facebook_regional_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser, _, context = make_browser("https://web.facebook.com/")
    patch_playwright(monkeypatch, browser)
    clock = FakeClock()
    stdout = io.StringIO()

    with redirect_stdout(stdout):
        result = login.collect_session_cookies(clock=clock, sleep=clock.sleep)

    assert result == VALID_COOKIES
    assert context.cookie_calls == 1
    assert browser.closed
    assert "https://web.facebook.com/" in stdout.getvalue()


@pytest.mark.parametrize(
    "url",
    [
        "https://web.facebook.com.evil.test/",
        "https://web.facebook.com@evil.test/",
    ],
)
def test_facebook_home_rejects_lookalike_hostnames(url: str) -> None:
    assert not login._is_facebook_home(url)


def test_cookie_filter_rejects_lookalike_domains_and_non_root_paths() -> None:
    cookies = [
        driver_cookie("c_user", "12345", domain=".facebook.com.evil.test"),
        driver_cookie("xs", "secret-xs", domain="facebook.com", path="/login"),
        driver_cookie("datr", "private-datr", domain=".facebook.com", secure=False),
        driver_cookie("fr", "private-fr", domain="WWW.FACEBOOK.COM."),
    ]

    assert login._extract_session_cookies(cookies) == {"fr": "private-fr"}


def test_conflicting_facebook_cookie_values_are_rejected() -> None:
    cookies = [
        driver_cookie("c_user", "12345"),
        driver_cookie("c_user", "99999", domain="www.facebook.com"),
    ]

    with pytest.raises(login.LoginError) as caught:
        login._extract_session_cookies(cookies)

    assert "12345" not in str(caught.value)
    assert "99999" not in str(caught.value)


@pytest.mark.parametrize(
    "cookies",
    [
        {"c_user": "12345", "xs": "secret-xs"},
        {"c_user": "not-numeric", "xs": "secret-xs", "datr": "private-datr"},
        {"c_user": "12345", "xs": " ", "datr": "private-datr"},
        {"c_user": "12345", "xs": "secret-xs", "datr": "private-datr", "xx": "x"},
    ],
)
def test_validation_rejects_incomplete_or_unsafe_sessions(
    cookies: dict[str, str],
) -> None:
    with pytest.raises(login.LoginError) as caught:
        login._validate_session_cookies(cookies)

    assert "secret-xs" not in str(caught.value)
    assert "private-datr" not in str(caught.value)


def test_checkpoint_timeout_preserves_existing_and_never_asks_to_save(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    path = tmp_path / "m-tui" / "cookies.json"
    save_cookies(path, ORIGINAL_COOKIES)
    original = path.read_bytes()
    browser, _, _ = make_browser("https://www.facebook.com/checkpoint/")
    patch_playwright(monkeypatch, browser)
    clock = FakeClock()
    confirm = mock.Mock(return_value="yes")

    result, stdout, stderr = run_main(
        environ={"XDG_CONFIG_HOME": str(tmp_path)},
        confirm=confirm,
        session_factory=lambda: login.collect_session_cookies(
            timeout=1.0,
            poll_interval=0.25,
            clock=clock,
            sleep=clock.sleep,
        ),
    )

    assert result == 1
    assert clock.now == 1.0
    confirm.assert_not_called()
    assert path.read_bytes() == original
    assert browser.closed
    assert "timed out" in stderr
    assert "existing credentials were preserved" in stderr
    assert "secret-xs" not in stdout + stderr


def test_window_close_cancels_without_consent_or_replacing(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    path = tmp_path / "m-tui" / "cookies.json"
    save_cookies(path, ORIGINAL_COOKIES)
    original = path.read_bytes()
    browser, _, _ = make_browser(closed=True)
    patch_playwright(monkeypatch, browser)
    confirm = mock.Mock(return_value="yes")

    result, _, stderr = run_main(
        environ={"XDG_CONFIG_HOME": str(tmp_path)},
        confirm=confirm,
        session_factory=login.collect_session_cookies,
    )

    assert result == 1
    confirm.assert_not_called()
    assert path.read_bytes() == original
    assert browser.closed
    assert "window was closed" in stderr


def test_explicit_decline_preserves_existing_session(tmp_path) -> None:
    path = tmp_path / "m-tui" / "cookies.json"
    save_cookies(path, ORIGINAL_COOKIES)
    original = path.read_bytes()

    result, stdout, _ = run_main(
        environ={"XDG_CONFIG_HOME": str(tmp_path)},
        confirm=mock.Mock(return_value="n"),
        session_factory=lambda: VALID_COOKIES,
    )

    assert result == 0
    assert path.read_bytes() == original
    assert "existing credentials were preserved" in stdout


def test_explicit_consent_saves_private_allowlisted_session(tmp_path) -> None:
    path = tmp_path / "m-tui" / "cookies.json"
    confirm = mock.Mock(return_value="yes")

    result, stdout, stderr = run_main(
        environ={"XDG_CONFIG_HOME": str(tmp_path)},
        confirm=confirm,
        session_factory=lambda: VALID_COOKIES,
    )

    assert result == 0
    assert stderr == ""
    confirm.assert_called_once()
    assert str(path) in confirm.call_args.args[0]
    assert json.loads(path.read_text(encoding="utf-8")) == VALID_COOKIES
    assert_private(path, 0o600)
    assert_private(path.parent, 0o700)
    assert "secret-xs" not in stdout


def test_invalid_session_is_not_saved_or_echoed(tmp_path) -> None:
    confirm = mock.Mock(return_value="yes")
    invalid = {"c_user": "bad", "xs": "do-not-print", "datr": "private-datr"}

    result, stdout, stderr = run_main(
        environ={"XDG_CONFIG_HOME": str(tmp_path)},
        confirm=confirm,
        session_factory=lambda: invalid,
    )

    assert result == 1
    confirm.assert_not_called()
    assert not (tmp_path / "m-tui" / "cookies.json").exists()
    assert "do-not-print" not in stdout + stderr
    assert "private-datr" not in stdout + stderr


def test_missing_browser_has_clear_command_and_safe_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setattr(login.sys, "platform", "linux")
    browser, _, _ = make_browser()
    patch_playwright(
        monkeypatch,
        browser,
        launch_error=FakePlaywrightError(
            "Executable doesn't exist at /private/driver-path; do-not-print"
        ),
    )
    confirm = mock.Mock(return_value="yes")

    result, stdout, stderr = run_main(
        environ={"XDG_CONFIG_HOME": str(tmp_path)},
        confirm=confirm,
        session_factory=login.collect_session_cookies,
    )

    assert result == 1
    confirm.assert_not_called()
    assert login.INSTALL_CHROMIUM_COMMAND in stderr
    assert "/private/driver-path" not in stdout + stderr
    assert "do-not-print" not in stdout + stderr


def test_cli_login_dispatches_without_constructing_messaging_backend() -> None:
    with (
        mock.patch("m_tui.login.main", return_value=0) as login_main,
        mock.patch("m_tui.protocol.ProtocolBackend") as backend,
    ):
        assert cli_main(["login"]) == 0

    login_main.assert_called_once_with()
    backend.assert_not_called()


def test_cli_demo_does_not_call_login() -> None:
    app = mock.Mock()
    with (
        mock.patch("m_tui.demo.DemoBackend"),
        mock.patch("m_tui.app.MessengerApp", return_value=app),
        mock.patch("m_tui.login.main") as login_main,
    ):
        assert cli_main(["--demo"]) == 0

    login_main.assert_not_called()
    app.run.assert_called_once_with()


@pytest.mark.parametrize(
    "available,cached,expected,downloads",
    [
        ({"chrome", "msedge"}, False, ["chrome"], 0),
        ({"msedge"}, False, ["chrome", "msedge"], 0),
        (set(), True, ["chrome", "msedge", None], 0),
        (set(), False, ["chrome", "msedge", None], 1),
    ],
)
def test_windows_browser_order(monkeypatch, tmp_path, available, cached, expected, downloads):
    monkeypatch.setattr(login.sys, "platform", "win32")
    executable = tmp_path / "chromium.exe"
    if cached:
        executable.touch()
    installer = mock.Mock(side_effect=executable.touch)
    monkeypatch.setattr(login, "_install_chromium", installer)
    calls = []
    browser, _, _ = make_browser()

    def launch(*, channel=None, headless):
        assert not headless
        calls.append(channel)
        if channel and channel not in available:
            raise FakePlaywrightError(f"Chromium distribution '{channel}' is not found")
        assert channel or executable.exists()
        return browser

    driver = SimpleNamespace(executable_path=str(executable), launch=launch)
    assert login._launch_browser(driver, FakePlaywrightError) is browser
    assert calls == expected
    assert installer.call_count == downloads


def test_browser_launch_error_does_not_download(monkeypatch, tmp_path):
    monkeypatch.setattr(login.sys, "platform", "win32")
    installer = mock.Mock()
    monkeypatch.setattr(login, "_install_chromium", installer)
    driver = SimpleNamespace(
        executable_path=str(tmp_path / "missing.exe"),
        launch=mock.Mock(side_effect=FakePlaywrightError("failed to start")),
    )
    with pytest.raises(login.LoginError, match="could not start"):
        login._launch_browser(driver, FakePlaywrightError)
    installer.assert_not_called()
