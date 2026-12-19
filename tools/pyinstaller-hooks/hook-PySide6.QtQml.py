"""Package native QML UI modules without unused WebEngine/WebView plugins."""
from pathlib import Path, PurePath
from PyInstaller.utils.hooks.qt import add_qt6_dependencies, pyside6_library_info

hiddenimports, binaries, datas = add_qt6_dependencies(__file__)
qml_root = Path(pyside6_library_info.location["QmlImportsPath"])
destination_root = PurePath(pyside6_library_info.qt_rel_dir) / "qml"

# Select before processing plugins, so unused WebEngine and experimental Qt
# modules cannot contribute transitive native libraries or missing-DLL errors.
for module in ("QtQml", "QtQuick", "Qt5Compat"):
    for qmldir in sorted((qml_root / module).rglob("qmldir")):
        plugin_binaries, plugin_data = pyside6_library_info._process_qml_plugin(qmldir)
        for sources, destination in ((plugin_binaries, binaries), (plugin_data, datas)):
            for source in sources:
                relative = source.relative_to(qml_root)
                target = relative if source.is_dir() else relative.parent
                destination.append((str(source), str(destination_root / target)))
