"""Freeze a self-contained Windows x64 executable using the pinned R51 Qt and hooks."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import PySide6
import shiboken6


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output_parent", type=Path)
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    app = source / "app"
    tools = source / "tools"
    args.output_parent.mkdir(parents=True, exist_ok=True)
    output = Path(tempfile.mkdtemp(prefix="freeze-", dir=args.output_parent)).resolve()
    # Deliberately create a new build directory so an in-use bundle can coexist.
    env = dict(os.environ)
    windows = Path(os.environ["SystemRoot"])
    env["PATH"] = os.pathsep.join(str(p) for p in (
        Path(PySide6.__file__).parent, Path(shiboken6.__file__).parent,
        Path(sys.executable).parent, Path(sys.base_prefix), windows / "System32", windows,
    ))
    env.pop("PYTHONPATH", None)
    env["PYINSTALLER_CONFIG_DIR"] = str(output / "cache")
    subprocess.run([sys.executable, str(tools / "make-icon.py")], check=True, cwd=source, env=env)
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm",
        "--onefile", "--windowed", "--name", "KCM-Control",
        "--distpath", str(output / "dist"), "--workpath", str(output / "work"),
        "--specpath", str(output), "--paths", str(app),
        "--add-data", f"{app / 'qml'};qml", "--add-data", f"{app / 'assets'};assets",
        "--icon", str(app / "assets" / "kcm.ico"),
        "--additional-hooks-dir", str(tools / "pyinstaller-hooks"),
        "--hidden-import", "serial", "--hidden-import", "serial.tools.list_ports_windows",
        # Essentials supplies the same PySide6 package namespace without the
        # WebEngine metapackage; explicitly retain its enum compatibility helper.
        "--hidden-import", "PySide6.support.deprecated",
        "--exclude-module", "PySide6.QtWebEngineCore",
        "--exclude-module", "PySide6.QtWebEngineQuick",
        "--exclude-module", "PySide6.QtWebEngineWidgets",
        "--exclude-module", "PySide6.QtWebView",
        str(app / "native.py"),
    ], check=True, cwd=source, env=env)
    executable = output / "dist" / "KCM-Control.exe"
    release_directory = output / "dist" / "KCM-Control"
    release_directory.mkdir()
    destination = release_directory / executable.name
    executable.replace(destination)
    if list(release_directory.iterdir()) != [destination]:
        raise RuntimeError("The operator distribution must contain only its executable")
    print(destination)


if __name__ == "__main__":
    main()
