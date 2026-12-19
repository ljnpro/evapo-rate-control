"""Read the frozen archive without importing or launching application code."""
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "build-deps"))
from PyInstaller.archive.readers import CArchiveReader

bundle = Path(sys.argv[1]).resolve()
archive = CArchiveReader(str(bundle / "KCM-Control.exe"))
if "native" not in archive.toc:
    raise RuntimeError("Native application entry script is missing")
if not archive.extract("native"):
    raise RuntimeError("Native application entry script is empty")
pyz = archive.open_embedded_archive("PYZ.pyz")
required = ("server", "protocol", "interlock", "control", "control_profile", "timebase",
            "discovery", "feedback_settings", "native_startup", "native_pair_runtime",
            "control_bridge", "native_bundle", "serial", "serial.tools.list_ports_windows")
for name in required:
    if name not in pyz.toc or pyz.extract(name) is None:
        raise RuntimeError(f"Frozen module is missing or unreadable: {name}")
print(json.dumps({"native_script": "native", "verified_modules": list(required),
                  "pyz_module_count": len(pyz.toc), "application_code_executed": False}))
