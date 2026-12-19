import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from server import Dashboard, Handler, ThreadingHTTPServer


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.app = Dashboard(self.temp.name)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.app = self.app
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.thread.join(2)
        self.app.close()
        self.httpd.server_close()
        self.temp.cleanup()

    def request(self, path, data=None, **headers):
        if data is not None:
            headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(self.url + path, data=None if data is None else json.dumps(data).encode(), headers=headers)
        return urllib.request.urlopen(request, timeout=5)

    def test_real_http_simulation_lifecycle_and_exports(self):
        with self.request("/api/state") as r:
            self.assertEqual(json.load(r)["mode"], "simulation")
        with self.request("/api/start", dict(setpoints=[25, 25, 50, 50], bindings=dict(temperature=True, humidity=True))) as r:
            state = json.load(r)
        run_id = state["run"]["id"]
        with self.request("/api/stop", {}) as r:
            self.assertTrue(json.load(r)["safety"]["stop_confirmed"])
        with self.request(f"/api/runs/{run_id}/csv") as r:
            content = r.read().decode("utf-8-sig")
            self.assertIn("pv1,pv2,pv3,pv4", content)
            self.assertIn("attachment", r.headers["Content-Disposition"])
        with self.request(f"/api/runs/{run_id}/json") as r:
            self.assertEqual(json.load(r)["metadata"]["status"], "stopped")

    def test_cross_origin_and_rebinding_commands_are_rejected(self):
        for headers in ({"Origin": "https://example.com"}, {"Host": "attacker.test"}, {"Content-Type": "text/plain"}):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.request("/api/emergency-stop", {}, **headers)
            self.assertIn(caught.exception.code, (403, 415))
        self.assertFalse(self.app.emergency.is_set())

    def test_static_assets_and_paths(self):
        for path, content_type in (("/", "text/html"), ("/app.js", "text/javascript"), ("/style.css", "text/css")):
            with self.request(path) as r:
                self.assertTrue(r.headers["Content-Type"].startswith(content_type))
                self.assertGreater(len(r.read()), 100)
        with self.assertRaises(urllib.error.HTTPError):
            self.request("/../server.py")


if __name__ == "__main__":
    unittest.main()
