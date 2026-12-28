import os
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

from frappe_otel import stuck_requests
from frappe_otel.stuck_requests import StuckRequestLog

ENVIRON = {"HTTP_HOST": "estate.example", "REQUEST_METHOD": "POST", "PATH_INFO": "/api/method/x", "QUERY_STRING": "key=secret"}


def wait_in_app(release):
    release.wait(5)
    return [b"ok"]


class ThreadRequests(unittest.TestCase):
    def setUp(self):
        self.records = []
        self.release = threading.Event()
        self.log = StuckRequestLog(
            lambda environ, start_response: wait_in_app(self.release),
            threshold=0.2,
            interval=0.05,
            write=self.records.append,
        )

    def tearDown(self):
        self.release.set()

    def serve_in_thread(self):
        t = threading.Thread(target=self.log, args=(dict(ENVIRON), None), daemon=True)
        t.start()
        return t

    def test_stuck_request_is_logged_once_with_its_stack_then_its_end(self):
        t = self.serve_in_thread()
        time.sleep(0.6)
        stuck = [r for r in self.records if r["evt"] == "stuck_request"]
        self.assertEqual(len(stuck), 1, self.records)
        self.assertEqual(
            (stuck[0]["site"], stuck[0]["method"], stuck[0]["path"]), ("estate.example", "POST", "/api/method/x")
        )
        self.assertNotIn("secret", str(stuck[0]))
        self.assertTrue(any("wait_in_app" in line for line in stuck[0]["stack"]), stuck[0]["stack"])
        self.assertGreaterEqual(stuck[0]["age_s"], 0.2)

        self.release.set()
        t.join(2)
        self.assertEqual([r["evt"] for r in self.records], ["stuck_request", "stuck_request_ended"])
        self.assertEqual(self.log.in_flight, {})

    def test_fast_request_logs_nothing(self):
        self.release.set()
        self.log(dict(ENVIRON), None)
        time.sleep(0.3)
        self.assertEqual(self.records, [])
        self.assertEqual(self.log.in_flight, {})

    def test_request_that_raises_leaves_no_entry(self):
        def failing(environ, start_response):
            raise RuntimeError("boom")

        log = StuckRequestLog(failing, threshold=0.2, interval=0.05, write=self.records.append)
        with self.assertRaises(RuntimeError):
            log(dict(ENVIRON), None)
        self.assertEqual(log.in_flight, {})

    def test_checker_runs_at_its_interval_and_starts_once_per_process(self):
        self.release.set()
        with mock.patch.object(stuck_requests.threading, "Thread", wraps=threading.Thread) as thread:
            for _ in range(5):
                self.log(dict(ENVIRON), None)
            self.assertEqual(thread.call_count, 1)
            start = self.log.checks
            time.sleep(1.0)
            ran = self.log.checks - start
            # 1.0 s at 0.05 s: about 20 checks; a hot loop would be thousands.
            self.assertTrue(15 <= ran <= 21, ran)

            with mock.patch.object(stuck_requests.os, "getpid", return_value=os.getpid() + 1):
                self.log(dict(ENVIRON), None)
            self.assertEqual(thread.call_count, 2)


class Settings(unittest.TestCase):
    def test_environment_sets_threshold_and_interval(self):
        with mock.patch.dict(os.environ, {"STUCK_REQUEST_SECONDS": "300", "STUCK_REQUEST_CHECK_SECONDS": "10"}):
            log = StuckRequestLog(None, write=lambda r: None)
        self.assertEqual((log.threshold, log.interval), (300.0, 10.0))

    def test_unset_or_bad_values_use_the_defaults(self):
        with mock.patch.dict(os.environ, {"STUCK_REQUEST_SECONDS": "abc", "STUCK_REQUEST_CHECK_SECONDS": "-1"}):
            log = StuckRequestLog(None, write=lambda r: None)
        self.assertEqual(
            (log.threshold, log.interval),
            (stuck_requests.DEFAULT_THRESHOLD_SECONDS, stuck_requests.DEFAULT_CHECK_SECONDS),
        )


GEVENT_SCRIPT = r"""
from gevent import monkey; monkey.patch_all()
import json, gevent, gevent.event
from frappe_otel.stuck_requests import StuckRequestLog
records, release = [], gevent.event.Event()
def app(environ, start_response):
    if environ["PATH_INFO"] == "/fast":
        return [b"ok"]
    release.wait(5)  # stands in for a request blocked on a socket, a lock or a queue
    return [b"ok"]
log = StuckRequestLog(app, threshold=0.2, interval=0.05, write=records.append)
env = {"HTTP_HOST": "estate.example", "REQUEST_METHOD": "GET", "PATH_INFO": "/api/method/y"}
g1 = gevent.spawn(log, dict(env), None)
g2 = gevent.spawn(log, dict(env, PATH_INFO="/fast"), None)
gevent.sleep(0.6)
release.set(); gevent.joinall([g1, g2], timeout=2)
print(json.dumps([(r["evt"], r["path"], any("in app" in s for s in r.get("stack", []))) for r in records]))
"""


class GeventRequests(unittest.TestCase):
    def test_stuck_greenlet_is_logged_with_its_own_stack(self):
        try:
            import gevent  # noqa: F401
        except ImportError:
            self.skipTest("gevent not installed")
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        out = subprocess.run(
            [sys.executable, "-c", GEVENT_SCRIPT], cwd=root, capture_output=True, text=True, timeout=30
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(
            out.stdout.strip(),
            '[["stuck_request", "/api/method/y", true], ["stuck_request_ended", "/api/method/y", false]]',
        )


if __name__ == "__main__":
    unittest.main()
