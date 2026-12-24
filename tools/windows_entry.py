"""Portable Windows launcher. Keep all application state beside the executable."""

import os
from pathlib import Path
import subprocess
import sys

from m_tui.__main__ import main
from m_tui.privacy import private_directory
from m_tui.setup import cookie_path


def configure_portable(root: Path) -> None:
    data = root / "data"
    private_directory(data)
    private_directory(data / "m-tui")
    os.environ.update(
        XDG_CONFIG_HOME=str(data),
        XDG_CACHE_HOME=str(data),
        PLAYWRIGHT_BROWSERS_PATH=str(data / "chromium"),
    )
    if os.environ.get("M_TUI_DEBUG_LOG"):
        os.environ["M_TUI_DEBUG_LOG"] = str(data / "diagnostics.log")


def login() -> int:
    driver = Path(sys._MEIPASS) / "playwright" / "driver"
    result = subprocess.run([
        str(driver / "node.exe"), str(driver / "package" / "cli.js"),
        "install", "--no-shell", "chromium",
    ])
    if result.returncode:
        print("Không cài được Chromium. Hãy kiểm tra kết nối và dung lượng ổ đĩa.")
        return result.returncode
    return main(["login"])


def menu() -> int:
    while True:
        saved = cookie_path().is_file()
        print("\n  m-tui  /  Windows\n")
        print("  Đã có phiên được lưu." if saved else "  Chưa có phiên đăng nhập.")
        print("\n  1  Đăng nhập lại" if saved else "\n  1  Đăng nhập Facebook")
        if saved:
            print("  2  Mở Messenger")
        print("  3  Dùng thử ngoại tuyến")
        if saved:
            print("  4  Khôi phục lịch sử bằng PIN")
            print("  5  Thử kết nối qua www.facebook.com")
        print("  0  Thoát")
        default = "2" if saved else "1"
        choice = input(f"\n  Chọn [{default}] > ").strip() or default
        if choice == "0":
            return 0
        if choice == "1":
            print("  Đăng nhập trong cửa sổ trình duyệt, sau đó nhập y để lưu phiên.")
            login()
        elif choice == "3":
            main(["--demo"])
        elif saved and choice == "4":
            main(["restore"])
        elif saved and choice in {"2", "5"}:
            os.environ["M_TUI_FACEBOOK_HOST"] = (
                "www.facebook.com" if choice == "5" else "web.facebook.com"
            )
            main([])
        else:
            print("  Hãy chọn một mục trong danh sách.")


def run() -> int:
    import pywintypes

    try:
        configure_portable(Path(sys.executable).resolve().parent)
        args = sys.argv[1:]
        if not args:
            return menu()
        if args == ["login"]:
            return login()
        return main([] if args == ["--chat"] else args)
    except (KeyboardInterrupt, EOFError):
        return 0
    except (OSError, pywintypes.error) as exc:
        print(f"Không thể truy cập tệp ({exc}). Hãy giải nén vào thư mục NTFS có quyền ghi.")
        if not sys.argv[1:] and sys.stdin.isatty():
            input("Nhấn Enter để thoát.")
        return 1


if __name__ == "__main__":
    sys.exit(run())
