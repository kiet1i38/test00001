"""Bundle only the frozen distribution, excluding the checkout and user data."""

from pathlib import Path
import shutil
from zipfile import ZIP_DEFLATED, ZipFile


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    dist = root / "dist"
    app = root / "build" / "windows-dist" / "m-tui"
    dist.mkdir(exist_ok=True)
    for name in (
        "m-tui.exe",
        "_internal/bin/m-tui-protocol.exe",
        "_internal/playwright/driver/node.exe",
        "_internal/playwright/driver/package/cli.js",
    ):
        if not (app / name).is_file():
            raise FileNotFoundError(name)
    (app / "README.md").write_bytes((root / "README.md").read_bytes())
    # Only publish clean build products. The installed copy can contain a
    # private session, history, Chromium and cache under data/.
    files = [app / "m-tui.exe", app / "README.md"]
    files.extend(sorted((app / "_internal").rglob("*")))
    with ZipFile(dist / "m-tui-windows-x64.zip", "w", ZIP_DEFLATED) as archive:
        for path in files:
            if path.is_file():
                if path.name == "cookies.json" or path.suffix in {".db", ".sqlite", ".session"}:
                    raise ValueError("Unexpected private data in build")
                archive.write(path, path.relative_to(app.parent))

    installed = dist / "m-tui"
    installed.mkdir(exist_ok=True)
    shutil.copytree(app / "_internal", installed / "_internal", dirs_exist_ok=True)
    for name in ("m-tui.exe", "README.md"):
        shutil.copy2(app / name, installed / name)


if __name__ == "__main__":
    main()
