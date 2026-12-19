"""Build offline Windows setup and a three-file handoff from a verified AMD64 program."""

import argparse
import hashlib
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED
from tempfile import TemporaryDirectory
import struct
import os
from build_installer import build, RELEASE_ROOT

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GUIDE = "Evapo-Rate Software Guide.pdf"
BOOK = "Evapo-Rate Product Manual.pdf"


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def check_exe(exe):
    with exe.open("rb") as file:
        if file.read(2) != b"MZ":
            raise ValueError("Missing PE header")
        file.seek(60)
        file.seek(struct.unpack("<I", file.read(4))[0])
        if file.read(6) != b"PE\0\0\x64\x86":
            raise ValueError("Only an AMD64 program may be packaged")


def pack(exe, out):
    check_exe(exe)
    files = {
        "KCM-Control.exe": exe,
        "Open Demo.cmd": HERE / "Open Demo.cmd",
        "Example/Chamber test - drying steps.csv": ROOT
        / "Example/Chamber test - drying steps.csv",
        "Licenses/Third-party notices.md": HERE / "THIRD-PARTY.md",
        "Start here.txt": HERE / "Start here.txt",
        BOOK: ROOT / "docs" / BOOK,
        GUIDE: ROOT / "docs" / GUIDE,
    }
    for folder, dest in (("licenses", "Licenses"), ("Drivers", "Drivers")):
        base = HERE / folder
        for p in sorted(base.rglob("*")):
            if p.is_file() and not p.name.startswith("."):
                if p.is_symlink():
                    raise ValueError("Symlink in payload")
                files[dest + "/" + p.relative_to(base).as_posix()] = p
    out.mkdir(parents=True, exist_ok=True)
    installer = out / "Evapo-Rate Setup.exe"
    with TemporaryDirectory(dir=out) as wd:
        payload = Path(wd) / "payload.zip"
        with ZipFile(payload, "w", compression=ZIP_STORED) as z:
            for name, path in sorted(files.items()):
                z.write(path, RELEASE_ROOT + "/" + name)
        build(payload, installer)
    final = out / "Evapo-Rate R51.2 - Windows x64.zip"
    items = {installer.name: installer, GUIDE: files[GUIDE], BOOK: files[BOOK]}
    with ZipFile(final.with_suffix(".tmp"), "w", compression=ZIP_DEFLATED) as z:
        for name, path in items.items():
            z.write(path, name)
    with ZipFile(final.with_suffix(".tmp")) as z:
        if z.testzip() or len(z.namelist()) != 3:
            raise ValueError("Handoff integrity")
        for name, path in items.items():
            with z.open(name) as member:
                if hashlib.file_digest(member, "sha256").hexdigest() != digest(path):
                    raise ValueError(name)
    os.replace(final.with_suffix(".tmp"), final)
    print(digest(final), final)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("exe", type=Path)
    cli.add_argument("out", type=Path)
    args = cli.parse_args()
    pack(args.exe.resolve(), args.out.resolve())
