"""Explicitly approved bounded CH2 diagnostic. Never launched by the app."""
import importlib.util
import json
from pathlib import Path
import sys
import threading
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app" / "vendor"))
if sys.argv[1:] != ["--confirm-hardware"]:
    raise SystemExit("Explicit --confirm-hardware required")
spec = importlib.util.spec_from_file_location("baseline", ROOT / "analysis/evidence/protocol-baseline-oct29.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
report = {"test": "approved_single_ch2_pulse", "writes_sp": False, "trace": [], "errors": []}
origin = time.monotonic()
def stamp():
    return round(time.monotonic() - origin, 5)

class TracedController(module.SerialController):
    def _exchange(self, request):
        item = {"at": stamp(), "request": request.hex()}
        report["trace"].append(item)
        try:
            result = super()._exchange(request)
            item["payload"] = result.hex()
            return result
        except Exception as exc:
            item["error"] = str(exc)
            raise
        finally:
            item["finished"] = stamp()

device = TracedController("COM3", 9600, 1)
stop_lock = threading.Lock()
stop_done = threading.Event()
def stop_all():
    with stop_lock:
        if stop_done.is_set():
            return
        # Turn the sole test channel off first, then explicitly disable others.
        for channel in (2, 1, 3, 4):
            try:
                device.set_output_disabled(channel, True)
            except Exception as exc:
                report["errors"].append({"phase": "stop", "channel": channel, "error": str(exc)})
        try:
            report["after"] = device.read_snapshot()
            report["all_disabled"] = all(c["output_disabled"] for c in report["after"])
        except Exception as exc:
            report["errors"].append({"phase": "final_read", "error": str(exc)})
            report["all_disabled"] = False
        report["stop_finished_at"] = stamp()
        stop_done.set()

watchdog = None
try:
    report["before"] = device.connect()
    if [c["sp"] for c in report["before"]] != [50.0, 50.0, 40.0, 20.0]:
        raise RuntimeError("Targets changed since approval; pulse aborted")
    for ch in range(1, 5):
        device.set_output_disabled(ch, True)
    if not all(c["output_disabled"] for c in device.read_snapshot()):
        raise RuntimeError("Initial four-channel off state unconfirmed")
    for _ in range(10):
        device.read_snapshot()
        time.sleep(.1)
    report["pulse_started_at"] = stamp()
    watchdog = threading.Timer(2.0, stop_all)
    watchdog.start()
    device.set_output_disabled(2, False)
    while stamp() - report["pulse_started_at"] < 1.0 and not stop_done.is_set():
        sample = device.read_snapshot()
        if any(not sample[i-1]["output_disabled"] for i in (1, 3, 4)):
            raise RuntimeError("Unexpected output during pulse")
        time.sleep(.05)
except Exception as exc:
    report["errors"].append({"phase": "diagnostic", "error": str(exc), "traceback": traceback.format_exc()})
finally:
    stop_all()
    if watchdog:
        watchdog.cancel()
        watchdog.join()
    device.close()
    destination = ROOT / "analysis" / "hardware-pulse-diagnostic.json"
    destination.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({"report": str(destination), "all_disabled": report.get("all_disabled"), "errors": report["errors"], "exchanges": len(report["trace"]), "elapsed_s": stamp()}, indent=2))
