"""Rebuild in a clean, per-invocation Windows x64 environment."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile


def main():
    repo = Path(__file__).resolve().parents[1]
    os.chdir(repo)
    stage = Path(sys.argv[1]).resolve(strict=True)
    job = sys.argv[2].casefold()
    if sysconfig.get_platform() != "win-amd64" or sys.version_info[:3] != (3, 12, 16):
        raise SystemExit("Use the pinned CPython 3.12.16 x64 runtime from build.cmd.")
    for row in json.loads(
        Path("packaging/windows-dependencies.json").read_text(encoding="utf-8-sig")
    ):
        f = stage / row["file"]
        with f.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != row["sha256"] or f.stat().st_size != row["size"]:
            raise SystemExit("Dependency mismatch: " + f.name)
    venv = stage / "venv"
    subprocess.run(
        [sys.executable, "-I", "-m", "venv", "--copies", str(venv)], check=True
    )
    py = venv / "Scripts/python.exe"

    def run(*args):
        subprocess.run([str(py), "-B", *map(str, args)], check=True)

    run(
        "-I",
        "-m",
        "pip",
        "--isolated",
        "--disable-pip-version-check",
        "install",
        "--no-cache-dir",
        "--no-index",
        "--no-deps",
        "--only-binary=:all:",
        "--require-hashes",
        "--find-links",
        stage / "wheels",
        "-r",
        "packaging/requirements-windows.lock",
    )
    run("-I", "-m", "pip", "--disable-pip-version-check", "check")
    if job == "preview":
        run("app/native.py", "--preview")
        return
    run("tools/check_release.py")
    if job == "test":
        return
    run("tools/freeze_onefile.py", repo, stage / "frozen")
    (exe,) = (stage / "frozen").glob("freeze-*/dist/KCM-Control/KCM-Control.exe")
    target = repo / "build/KCM-Control.exe"
    shutil.copy2(exe, stage / "KCM-Control.exe")
    os.replace(stage / "KCM-Control.exe", target)
    print("Standalone app", target)
    if job == "installer":
        run("packaging/distribute.py", target, repo / "build/delivery")


if __name__ == "__main__":
    main()
