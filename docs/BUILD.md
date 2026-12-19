# Building the Windows app

If you only want to run the chamber, use the installer. The steps below are for someone changing the software or making a new lab copy.

## What you need

Use a 64-bit Windows 10 or 11 PC with an Intel or AMD processor, a short writable folder such as `C:\Work\Evapo`, and room for the unpacked toolchain. The build uses Windows Command Prompt, PowerShell, curl and tar. The first three commands below need no system Python. Building the installer also requires [NSIS 3](https://nsis.sourceforge.io/Download) with Modern UI 2. Install NSIS in its usual location or put `makensis.exe` on PATH.

## Build from a clean checkout

```bat
git clone https://github.com/ljnpro/evapo-rate-control.git
cd evapo-rate-control
build.cmd
```

| Command | What it does |
| --- | --- |
| `build.cmd preview` | Opens the Qt dashboard with hardware disabled. |
| `build.cmd test` | Runs the selected offline checks. See [Testing](TESTING.md) for scope and limitations. |
| `build.cmd` | Tests and freezes one x64 executable in `build\KCM-Control.exe`. |
| `build.cmd installer` | Builds the program, installer and ZIP under `build\delivery`. |

Each invocation uses its own directory under `build\stage-*`. The program you run from that directory in preview can read and write its own practice runs. Close it before deleting a build folder. Keep any needed logs and test output elsewhere.

**Run in preview first.** After building, enter `build\KCM-Control.exe --preview`. Running the EXE without that flag starts controller discovery. The installed Example Plot shortcut also works offline. It passes `--example` and uses the CSV shipped with setup.

## Offline builds and dependency changes

The first build caches [Evapo-Rate-Windows-Toolchain.zip](https://github.com/ljnpro/evapo-rate-control/releases/download/toolchain-v1/Evapo-Rate-Windows-Toolchain.zip) in `offline\`. For a PC without internet, put that ZIP there in advance. Keep it compressed. The entry point checks [the archive digest](../packaging/toolchain.sha256) before extraction. The build then checks every file in [the dependency manifest](../packaging/windows-dependencies.json) and installs only the [locked wheels](../packaging/requirements-windows.lock).

The kit contains CPython 3.12.16 for Windows AMD64, PySide6 Essentials and Shiboken 6.12.0, pySerial 3.5, PyInstaller 6.20.0 and their build dependencies. It includes no credentials. The manifest records the upstream URLs and hashes. When changing dependencies, publish a new version of the kit, update the URL and hashes, then rebuild and retest in a fresh directory. Retain [the notices](../packaging/THIRD-PARTY.md).

## What goes into setup

[freeze_onefile.py](../tools/freeze_onefile.py) includes the QML modules, fonts, application icon, chamber views and time-zone resource. Keep the Qt hook beside the build tools. The Windows binary embeds its runtime and extracts components into a temporary directory at launch.

[distribute.py](../packaging/distribute.py) checks the program architecture, collects the two PDFs, example, notices and optional adapter driver files, then calls [the installer builder](../packaging/build_installer.py). The installer script uses the same per-user install path and ownership marker as the earlier R51 release. Driver files are available locally for a matching adapter. Setup leaves Windows driver selection to the operator.

You can package an existing AMD64 build on a machine with Python 3.12+ and NSIS, including macOS:

```sh
python3 packaging/distribute.py /path/to/KCM-Control.exe build/delivery
```

The two PDFs in this checkout are the inputs to setup. To revise the short guide, see [its generator](source/software_guide.py). Keep the full manual’s embedded drawings, CSV example, internal links and page references intact. Test the installed PDF copies against the source files.

## Release check

Close the software on a test PC. Install as the current user. Try Example Plot and Demo one at a time. Save and reopen a simulated run, confirm its figure, and compare the exported CSV to the raw recording. Then test removal without deleting any recordings. The installer is unsigned. Document the exact build and host used for verification. Rebuilding from the same source is supported, but a different build path, timestamps or compiler version may change the executable hash.
