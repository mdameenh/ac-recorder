"""Package the tray application into dist/ACRecorder.exe (one file, no console window).

    python scripts/build_exe.py                 run the tests, then build dist/ACRecorder.exe
    python scripts/build_exe.py --skip-tests    build only
    python scripts/build_exe.py --onedir        a folder (dist/ACRecorder/) instead of one file:
                                                starts faster and is flagged by antivirus less often

PyInstaller builds for the system it runs on, so run this on Windows to get a Windows .exe.
Needs the development environment (`. .\\scripts\\dev.ps1`).
"""

from __future__ import annotations

import argparse
import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "ACRecorder"
BUILD = ROOT / "build"
DIST = ROOT / "dist"


def make_icon(path: Path) -> None:
    """Write a multi-size .ico of the 'recording' status light."""
    sys.path.insert(0, str(ROOT))
    from recorder.service import RECORDING
    from recorder.tray import make_icon_image

    path.parent.mkdir(parents=True, exist_ok=True)
    make_icon_image(RECORDING, 256).save(path, sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])


def pyinstaller_command(*, onedir: bool, icon: Path) -> list[str]:
    cmd = [
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--noconsole",
        "--name", NAME,
        "--distpath", str(DIST), "--workpath", str(BUILD / "pyinstaller"), "--specpath", str(BUILD),
        "--paths", str(ROOT),
        "--icon", str(icon),
        "--hidden-import", "pystray._win32",  # chosen at run time, so PyInstaller cannot see it
        "--onedir" if onedir else "--onefile",
        str(ROOT / "tray_app.py"),
    ]
    return cmd


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--skip-tests", action="store_true", help="do not run the tests first")
    parser.add_argument("--onedir", action="store_true", help="build a folder instead of a single file")
    args = parser.parse_args(argv)

    missing = [m for m in ("PyInstaller", "PIL", "pystray", "pytest") if importlib.util.find_spec(m) is None]
    if missing:
        print(f"Missing {', '.join(missing)}. Run: . .\\scripts\\dev.ps1   (or: pip install -r requirements-dev.txt)", file=sys.stderr)
        return 1
    if sys.platform != "win32":
        print(f"Note: running on {sys.platform}; this builds a program for this system, not a Windows .exe.")

    if not args.skip_tests:
        print("Running the tests ...")
        if subprocess.call([sys.executable, "-m", "pytest", "-q"], cwd=ROOT) != 0:
            print("Tests failed: not building.", file=sys.stderr)
            return 1

    icon = BUILD / "icon.ico"
    make_icon(icon)
    print("Building ...")
    if subprocess.call(pyinstaller_command(onedir=args.onedir, icon=icon), cwd=ROOT) != 0:
        print("PyInstaller failed.", file=sys.stderr)
        return 1

    shutil.copy2(ROOT / "ac-recorder.example.json", DIST / "ac-recorder.example.json")
    suffix = ".exe" if sys.platform == "win32" else ""
    result = DIST / NAME / f"{NAME}{suffix}" if args.onedir else DIST / f"{NAME}{suffix}"
    size = result.stat().st_size / 1e6 if result.exists() else 0
    print(f"\nBuilt {result} ({size:.1f} MB)")
    print("Data and logs are written next to the program. Copy ac-recorder.example.json to "
          "ac-recorder.json (same folder) to change settings.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
