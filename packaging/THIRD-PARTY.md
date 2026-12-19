# Third-party software and source references

The Windows toolchain archive contains CPython and pinned wheels. The [manifest](windows-dependencies.json) records the original downloads, byte counts and SHA-256 values. The installer also carries the component notices and optional WCH driver files. The application ships its font licenses in app/assets/fonts.

| Component | Version in Windows developer kit | Purpose and source |
| --- | --- | --- |
| CPython | 3.12.16 | Interpreter and standard library. [CPython source](https://github.com/python/cpython/tree/v3.12.16) · [Astral build release](https://github.com/astral-sh/python-build-standalone/releases/tag/20261201) |
| PySide6 Essentials, Shiboken6 and Qt | 6.12.0 | Python bindings, Qt Quick, QML, platform plugins, image formats and windowing. [Qt for Python source archive](https://download.qt.io/official_releases/QtForPython/pyside6/PySide6-6.12.0-src/) · [Qt framework source archives](https://download.qt.io/archive/qt/6.12/6.12.0/submodules/) |
| pySerial | 3.5 | Serial transport and OS port discovery. BSD license in `licenses/pyserial-BSD.txt`. [pySerial source](https://github.com/pyserial/pyserial/tree/v3.5) |
| PyInstaller | 6.20.0 | Windows executable packager and launcher. See the GPL bootloader exception in the distributed license. [Source and release files](https://pypi.org/project/pyinstaller/6.20.0/) |
| pyinstaller-hooks-contrib | 2026.9 | Third-party import hooks during freezing. [Source and release files](https://pypi.org/project/pyinstaller-hooks-contrib/2026.9/) |
| altgraph | 0.17.5 | Build graph. [Source and release files](https://pypi.org/project/altgraph/0.17.5/) |
| pefile | 2024.8.26 | Windows PE binary analysis. [Source and release files](https://pypi.org/project/pefile/2024.8.26/) |
| packaging | 26.3 | Package/version metadata. [Source and release files](https://pypi.org/project/packaging/26.3/) |
| pywin32-ctypes | 0.2.3 | Windows build APIs. [Source and release files](https://pypi.org/project/pywin32-ctypes/0.2.3/) |
| setuptools | 84.2.1 | Packaging/build support. [Source and release files](https://pypi.org/project/setuptools/84.2.1/) |

## License materials

`licenses/` includes the CPython license, the third-party license directory from the matching Astral full Windows build, pySerial's BSD license, the Qt GPL/LGPL texts and the notices from each wheel's top-level distribution metadata. The authors' additional notices inside the wheels are preserved verbatim. Fonts and their notices travel together under `source/app/assets/fonts/` and in the Windows bundle's assets.

Qt for Python publishes several licensing options. The upstream licensing guide and module catalog identify the terms attached to individual modules, tools and embedded libraries. Qt remains dynamically linked in the shipped Windows bundle. Rebuilding with a modified, compatible Qt distribution requires changing the wheel manifest/lock, supplying the matching libraries, regenerating the bundle and repeating the tests. [Qt licensing](https://doc.qt.io/qt-6/licensing.html) · [Third-party components in Qt](https://doc.qt.io/qt-6/licenses-used-in-qt.html) · [Qt for Python licensing](https://doc.qt.io/qtforpython-6/licenses.html)

For a dependency update, obtain original vendor artifacts, identify their supported OS/CPU and CPython ABI, record the actual upstream URL, SHA-256, size and version, then update both the JSON and the hash-locked requirements. Re-run a fresh Setup, source tests, native smoke, build and extracted-binary smoke. Preserve the matching license texts with the new release.
