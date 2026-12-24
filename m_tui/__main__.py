"""Console entry point for messaging, offline demo, login, and restore."""

from __future__ import annotations

import argparse
import subprocess
import sys

from .models import BackendError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="m-tui", description="Terminal messenger client"
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="run offline with seeded demo chats instead of the native backend",
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=("login", "restore"),
        help="run one-time login or encrypted-device restore instead of starting the messenger",
    )
    args = parser.parse_args(argv)

    if args.command == "login":
        if args.demo:
            parser.error("--demo cannot be combined with login")
        from .login import main as login_main

        return login_main()

    if args.command == "restore":
        if args.demo:
            parser.error("--demo cannot be combined with restore")
        from .protocol import _default_binary_path

        try:
            # The native helper prompts for the PIN directly on the inherited
            # terminal; this wrapper never accepts or forwards a PIN.
            completed = subprocess.run(
                [_default_binary_path(), "--restore"],
                shell=False,
                check=False,
            )
        except (BackendError, OSError) as exc:
            print(f"m-tui: {exc}", file=sys.stderr)
            return 1
        return completed.returncode

    if args.demo:
        from .demo import DemoBackend

        backend = DemoBackend()
    else:
        from .protocol import ProtocolBackend

        backend = ProtocolBackend()

    if sys.platform == "win32":
        # ConPTY may not answer the graphics query. textual-image already
        # falls back to half blocks, so keep its timeout off the chat screen.
        import logging

        logging.getLogger("textual_image._terminal").setLevel(logging.ERROR)

    try:
        from .app import MessengerApp
    except ImportError:
        print(
            "m-tui: the UI module m_tui/app.py (MessengerApp) is missing; "
            "cannot start the interface.",
            file=sys.stderr,
        )
        return 2

    app = MessengerApp(backend, demo=args.demo)
    try:
        app.run()
    except BackendError as exc:
        print(f"m-tui: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
