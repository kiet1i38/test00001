"""Console entry point for messaging, offline demo, and one-time login."""

from __future__ import annotations

import argparse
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
        choices=("login",),
        help="run one visible Facebook login instead of starting the messenger",
    )
    args = parser.parse_args(argv)

    if args.command == "login":
        if args.demo:
            parser.error("--demo cannot be combined with login")
        from .login import main as login_main

        return login_main()

    if args.demo:
        from .demo import DemoBackend

        backend = DemoBackend()
    else:
        from .protocol import ProtocolBackend

        backend = ProtocolBackend()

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
