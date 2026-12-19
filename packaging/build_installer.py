"""Compile a per-user installer from the already assembled Windows release ZIP."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
WORK = ROOT / "build"
ICON = ROOT / "app/assets/kcm.ico"
RELEASE_ROOT = "Evapo-Rate Windows x64"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def quote(value):
    """Quote literal filenames in NSIS source, including users' dollar signs."""
    return str(value).replace("$", "$$").replace('"', '$\\"')


def prepare(package, temporary):
    payload = temporary / "payload"
    files = []
    folded = set()
    with ZipFile(package) as archive:
        for item in archive.infolist():
            path = PurePosixPath(item.filename)
            if item.is_dir():
                continue
            if (
                len(path.parts) < 2
                or path.parts[0] != RELEASE_ROOT
                or any(
                    bit in ("", ".", "..") or any(c in bit for c in "\\:\r\n")
                    for bit in path.parts
                )
            ):
                raise ValueError(f"Unexpected ZIP entry {item.filename!r}")
            relative = Path(*path.parts[1:])
            key = relative.as_posix().casefold()
            if key in folded:
                raise ValueError(f"Duplicate Windows pathname {relative}")
            folded.add(key)
            destination = payload / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as source, destination.open("wb") as target:
                shutil.copyfileobj(source, target)
            files.append(relative)
    for name in (
        "Evapo-Rate Software Guide.pdf",
        "KCM-Control.exe",
        "Open Demo.cmd",
        "Evapo-Rate Product Manual.pdf",
        "Example/Chamber test - drying steps.csv",
        "Drivers/CH341/CH341SER.INF",
    ):
        if not (payload / name).is_file():
            raise ValueError(f"Missing required payload file {name}")
    return payload, sorted(files)


def make_lists(payload, files, temporary):
    installation, removal, directories = [], [], set()
    previous = None
    for relative in files:
        folder = (
            ""
            if relative.parent == Path(".")
            else "\\" + str(relative.parent).replace("/", "\\")
        )
        if previous != folder:
            installation.append(f'SetOutPath "$INSTDIR{quote(folder)}"')
            previous = folder
        installation.append(f'File "{quote((payload / relative).as_posix())}"')
        win_name = str(relative).replace("/", "\\")
        removal.append(f'Delete "$INSTDIR\\{quote(win_name)}"')
        directories.update(relative.parents)
    for folder in sorted(
        directories, key=lambda path: (-len(path.parts), path.as_posix())
    ):
        if folder != Path("."):
            name = str(folder).replace("/", "\\")
            removal.append(f'RMDir "$INSTDIR\\{quote(name)}"')
    names = []
    for name, lines in (("install", installation), ("uninstall", removal)):
        dest = temporary / (name + ".nsh")
        dest.write_text("\n".join(lines) + "\n", encoding="utf-8")
        names.append(dest)
    return names


def build(package, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    compiler = shutil.which("makensis")
    if not compiler:
        compiler = next(
            (
                str(p)
                for key in ("ProgramFiles(x86)", "ProgramFiles")
                if key in os.environ
                and (p := Path(os.environ[key]) / "NSIS" / "makensis.exe").is_file()
            ),
            None,
        )
    if not compiler:
        raise RuntimeError(
            "Install the official NSIS compiler to build this installer."
        )
    switch = "/" if os.name == "nt" else "-"
    version = subprocess.check_output([compiler, switch + "VERSION"], text=True).strip()
    with tempfile.TemporaryDirectory(prefix="nsis-", dir=output.parent) as scratch:
        temporary = Path(scratch)
        payload, files = prepare(package, temporary)
        installation, removal = make_lists(payload, files, temporary)
        candidate = temporary / output.name
        size_kb = math.ceil(
            sum((payload / path).stat().st_size for path in files) / 1024
        )
        command = [
            compiler,
            "-V3",
            "-WX",
            "-INPUTCHARSET",
            "UTF8",
            f"-DSETUP_EXE={candidate}",
            f"-DAPP_ICON={ICON}",
            f"-DINSTALL_LIST={installation}",
            f"-DUNINSTALL_LIST={removal}",
            f"-DESTIMATED_SIZE={size_kb}",
            str(HERE / "evapo-rate.nsi"),
        ]
        if os.name == "nt":
            command = [
                compiler,
                *["/" + option[1:] for option in command[1:-1]],
                command[-1],
            ]
        completed = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        (output.parent / "compile.log").write_text(completed.stdout)
        if completed.returncode:
            raise RuntimeError(completed.stdout)
        os.replace(candidate, output)
        receipt = {
            "compiler": version,
            "payload_files": len(files),
            "source_zip": package.name,
            "source_zip_sha256": digest(package),
            "installed_exe_sha256": digest(payload / "KCM-Control.exe"),
            "setup": output.name,
            "setup_bytes": output.stat().st_size,
            "setup_sha256": digest(output),
        }
        (output.parent / "installer-build.json").write_text(
            json.dumps(receipt, indent=2) + "\n"
        )
        print(json.dumps(receipt, indent=2), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--package", type=Path, default=WORK / "package/Evapo-Rate Windows x64.zip"
    )
    p.add_argument(
        "--output", type=Path, default=WORK / "installer/Evapo-Rate Setup.exe"
    )
    args = p.parse_args()
    build(args.package.resolve(), args.output.resolve())
