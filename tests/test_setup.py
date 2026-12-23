import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from m_tui import setup


VALID_COOKIES = {
    "c_user": "12345",
    "xs": "secret-xs",
    "datr": "private-datr",
}


class ParseCookiesTests(unittest.TestCase):
    def test_parses_header_with_optional_cookie_prefix(self):
        raw = "Cookie: c_user=12345; xs=secret-xs; datr=private-datr"
        self.assertEqual(setup.parse_cookies(raw), VALID_COOKIES)

    def test_parses_json_string_map(self):
        self.assertEqual(setup.parse_cookies(json.dumps(VALID_COOKIES)), VALID_COOKIES)

    def test_rejects_missing_or_invalid_required_cookies(self):
        invalid_inputs = [
            "",
            "c_user=12345",
            "c_user=abc; xs=secret-xs",
            "c_user=12345; xs=   ",
            '{"c_user": 12345, "xs": "secret-xs"}',
            '{"c_user": "12345", "xs": false}',
            '["c_user", "xs"]',
            "not a cookie",
            "c_user=1; c_user=2; xs=secret-xs",
        ]
        for raw in invalid_inputs:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                setup.parse_cookies(raw)

    def test_validation_error_does_not_echo_secret(self):
        with self.assertRaises(ValueError) as caught:
            setup.parse_cookies("c_user=invalid; xs=do-not-print")
        self.assertNotIn("do-not-print", str(caught.exception))
        self.assertNotIn("invalid", str(caught.exception))


class SaveCookiesTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.path = self.root / "config" / "m-tui" / "cookies.json"

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_creates_private_directory_and_atomic_json_file(self):
        setup.save_cookies(self.path, VALID_COOKIES)

        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), VALID_COOKIES)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_existing_directory_is_tightened_to_0700(self):
        self.path.parent.mkdir(parents=True)
        os.chmod(self.path.parent, 0o755)
        setup.save_cookies(self.path, VALID_COOKIES)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    def test_refuses_to_replace_without_confirmation(self):
        setup.save_cookies(self.path, VALID_COOKIES)
        original = self.path.read_bytes()

        with self.assertRaises(FileExistsError):
            setup.save_cookies(
                self.path, {"c_user": "67890", "xs": "replacement"}, replace=False
            )

        self.assertEqual(self.path.read_bytes(), original)

    def test_confirmed_replace_uses_a_new_file_and_restores_permissions(self):
        setup.save_cookies(self.path, VALID_COOKIES)
        original_inode = self.path.stat().st_ino
        os.chmod(self.path, 0o644)
        replacement = {"c_user": "67890", "xs": "replacement-xs"}

        setup.save_cookies(self.path, replacement, replace=True)

        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), replacement)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertNotEqual(self.path.stat().st_ino, original_inode)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_xdg_config_home_controls_path(self):
        path = setup.cookie_path({"XDG_CONFIG_HOME": "/tmp/example-config"})
        self.assertEqual(path, Path("/tmp/example-config/m-tui/cookies.json"))

    def test_empty_xdg_config_home_uses_default(self):
        expected = Path.home() / ".config" / "m-tui" / "cookies.json"
        self.assertEqual(setup.cookie_path({"XDG_CONFIG_HOME": ""}), expected)


class MainTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.environ = {"XDG_CONFIG_HOME": str(self.root)}
        self.path = self.root / "m-tui" / "cookies.json"

    def tearDown(self):
        self.temporary_directory.cleanup()

    def run_main(self, **kwargs):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = setup.main(environ=self.environ, **kwargs)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_default_secret_prompt_is_getpass_and_output_does_not_leak(self):
        with mock.patch.object(
            setup.getpass, "getpass", return_value=json.dumps(VALID_COOKIES)
        ) as hidden_prompt:
            result, stdout, stderr = self.run_main()

        self.assertEqual(result, 0)
        hidden_prompt.assert_called_once()
        self.assertTrue(self.path.exists())
        self.assertNotIn("secret-xs", stdout + stderr)
        self.assertNotIn("private-datr", stdout + stderr)

    def test_declining_replace_preserves_file_without_asking_for_secret(self):
        setup.save_cookies(self.path, VALID_COOKIES)
        original = self.path.read_bytes()
        hidden_prompt = mock.Mock(return_value='{"c_user":"67890","xs":"new-secret"}')
        confirmation = mock.Mock(return_value="n")

        result, _, _ = self.run_main(prompt=hidden_prompt, confirm=confirmation)

        self.assertEqual(result, 0)
        confirmation.assert_called_once()
        hidden_prompt.assert_not_called()
        self.assertEqual(self.path.read_bytes(), original)

    def test_accepting_replace_saves_new_credentials(self):
        setup.save_cookies(self.path, VALID_COOKIES)
        replacement = {"c_user": "67890", "xs": "new-secret"}
        hidden_prompt = mock.Mock(return_value=json.dumps(replacement))
        confirmation = mock.Mock(return_value="yes")

        result, _, _ = self.run_main(prompt=hidden_prompt, confirm=confirmation)

        self.assertEqual(result, 0)
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), replacement)

    def test_invalid_input_creates_nothing_and_does_not_leak(self):
        result, stdout, stderr = self.run_main(
            prompt=mock.Mock(return_value="c_user=bad; xs=do-not-print")
        )

        self.assertEqual(result, 2)
        self.assertFalse(self.path.exists())
        self.assertNotIn("do-not-print", stdout + stderr)

    def test_cli_rejects_arguments_without_echoing_them(self):
        stderr = io.StringIO()
        with (
            mock.patch.object(setup.sys, "argv", ["setup", "xs=do-not-print"]),
            mock.patch.object(setup, "main") as main,
            redirect_stderr(stderr),
        ):
            result = setup._cli()

        self.assertEqual(result, 2)
        main.assert_not_called()
        self.assertNotIn("do-not-print", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
