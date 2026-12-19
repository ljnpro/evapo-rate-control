"""Offline release checks with isolated Qt lifetimes. No hardware or port discovery."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SUITES = (
    "archive_plot_data archive_plot_image archive_plot_states operator_export reporting "
    "native buffer_readout control_notices dashboard control_profile profile_restore protocol protocol_off_recovery "
    "discovery discovery_link_settings sensor_scope storage recovery pulse_stop_priority "
    "parameter_write_quiet compressor_policy timebase feedback_timing_qml feedback_timing_settings"
).split()


def main():
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
               QT_QPA_FONTDIR=str(ROOT / "app" / "assets" / "fonts"),
               QML_DISABLE_DISK_CACHE="1", PYTHONDONTWRITEBYTECODE="1",
               PYTHONPATH=os.pathsep.join(str(ROOT / x) for x in ("app", "tests")))
    # Run the export dialog with a dedicated Qt event loop. Windows file shell
    # notifications can outlive a rejected file dialog under the offscreen plugin.
    command = [sys.executable, "-B", "-X", "faulthandler"]
    groups = [[name] for name in ("native", "reporting", "buffer_readout", "control_notices")]
    groups.append([n for n in SUITES if [n] not in groups])
    for group in groups:
        args = command + ["-m", "unittest", "-v"] + ["test_" + name for name in group]
        if group == ["native"]:
            args = command + ["tools/check_native.py"]
        subprocess.run(args, env=env, cwd=ROOT, timeout=300, check=True)


if __name__ == "__main__":
    main()
