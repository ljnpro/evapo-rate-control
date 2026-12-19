"""Windowless desktop launcher for the local KCM dashboard.

Closing the browser leaves this service running so acquisition can continue.
Use the dashboard's shutdown control or KCM-Control.exe --stop to exit cleanly.
Every fresh service starts in simulation; this launcher never connects hardware.
"""
from __future__ import annotations

import argparse
import ctypes
import http.client
import json
import logging
from pathlib import Path
import socket
import sys
import threading
import time
import webbrowser

import server


class LocalHTTPServer(server.ThreadingHTTPServer):
    # Windows SO_REUSEADDR can let two processes bind the same local port.
    # Require exclusive ownership; an existing service may only be reused.
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def project_directory() -> Path:
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parents[1]
    exe_dir = Path(sys.executable).resolve().parent
    # Normal build is <project>/dist/KCM-Control.exe; portable copies use
    # a data folder beside their executable, never the onefile temp directory.
    for candidate in (exe_dir, *list(exe_dir.parents)[:3]):
        if (candidate / "app" / "server.py").is_file():
            return candidate
    return exe_dir


def service_state(port: int) -> dict | None:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        # The service is always loopback; do not use OS/browser proxy settings.
        connection.request("GET", "/api/state")
        response = connection.getresponse()
        if response.status != 200 or not (response.getheader("Server") or "").startswith("KCMControl/"):
            return None
        body = json.loads(response.read())
        if body.get("mode") in ("simulation", "serial") and len(body.get("channels", [])) == 4:
            return body
    except (OSError, ValueError, http.client.HTTPException) as exc:
        logging.debug("Local service probe failed: %s", exc)
        return None
    finally:
        connection.close()
    return None


def open_dashboard(port: int) -> None:
    webbrowser.open(f"http://127.0.0.1:{port}/", new=0, autoraise=True)


def stop_service(port: int) -> None:
    if service_state(port) is None:
        raise RuntimeError(f"No KCM Control service is running on port {port}.")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request("POST", "/api/shutdown", body=b"{}", headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        body = json.loads(response.read())
        if response.status != 200:
            raise RuntimeError(body.get("error", "Unable to shut down. Check the dashboard."))
    finally:
        connection.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--stop", action="store_true", help="Safely shut down the existing dashboard service")
    args = parser.parse_args(argv)
    if not 1024 <= args.port <= 65535:
        raise ValueError("The HTTP port must be between 1024 and 65535.")
    project = project_directory()
    logs = project / "data" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=logs / "launcher.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = (logs / "desktop-output.log").open("a", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = sys.stdout
    if args.stop:
        stop_service(args.port)
        logging.info("Requested clean shutdown of dashboard at port %s", args.port)
        return 0
    if service_state(args.port) is not None:
        logging.info("Reusing existing KCM service at port %s", args.port)
        if not args.no_browser:
            open_dashboard(args.port)
        return 0
    try:
        # Bind before constructing Dashboard: a second launch must never
        # mark the first process's active recording as interrupted.
        httpd = LocalHTTPServer(("127.0.0.1", args.port), server.Handler)
    except OSError as exc:
        for _ in range(8):
            time.sleep(.25)
            if service_state(args.port) is not None:
                if not args.no_browser:
                    open_dashboard(args.port)
                return 0
        raise RuntimeError(f"Local port {args.port} is occupied by another application. Close that application or select another port.") from exc
    app = None
    try:
        app = server.Dashboard(args.data_dir or (project / "data" / "runs"))
        httpd.app = app
        httpd.daemon_threads = True
        worker = threading.Thread(target=app.loop, name="kcm-sampling", daemon=True)
        worker.start()
        logging.info("Started simulation dashboard on 127.0.0.1:%s; persistent data=%s", args.port, app.data_dir)
        if not args.no_browser:
            threading.Timer(.3, open_dashboard, args=(args.port,)).start()
        httpd.serve_forever(poll_interval=.3)
        return 0
    finally:
        if app is not None:
            app.close()
        httpd.server_close()
        logging.info("Dashboard service closed")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        logging.exception("KCM desktop startup/shutdown failed")
        if "--no-browser" not in sys.argv:
            ctypes.windll.user32.MessageBoxW(None, str(exc), "KCM Control", 0x10)
        raise SystemExit(1)
