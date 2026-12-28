import json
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


def serve(log, environ):
    """What gunicorn does with a WSGI app: call it, read the body, close it."""
    body = log(dict(environ), None)
    try:
        return b"".join(body)
    finally:
        body.close()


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

    def test_stuck_request_is_logged_once_with_its_stack_then_its_end(self):
        t = threading.Thread(target=serve, args=(self.log, ENVIRON), daemon=True)
        t.start()
        time.sleep(0.6)
        stuck = [r for r in self.records if r["evt"] == "stuck_request"]
        self.assertEqual(len(stuck), 1, self.records)
        self.assertEqual(
            (stuck[0]["site"], stuck[0]["method"], stuck[0]["path"]), ("estate.example", "POST", "/api/method/x")
        )
        self.assertNotIn("secret", json.dumps(stuck[0]))
        self.assertTrue(any("wait_in_app" in line for line in stuck[0]["stack"]), stuck[0]["stack"])
        self.assertGreaterEqual(stuck[0]["age_s"], 0.2)

        self.release.set()
        t.join(2)
        self.assertEqual([r["evt"] for r in self.records], ["stuck_request", "stuck_request_ended"])
        self.assertEqual(self.records[1]["in_flight"], 0)  # counted after its own removal
        self.assertEqual(self.log.in_flight, {})

    def test_fast_request_logs_nothing(self):
        self.release.set()
        self.assertEqual(serve(self.log, ENVIRON), b"ok")
        time.sleep(0.3)
        self.assertEqual(self.records, [])
        self.assertEqual(self.log.in_flight, {})

    def test_request_stays_in_flight_until_its_body_is_closed(self):
        self.release.set()
        body = self.log(dict(ENVIRON), None)
        self.assertEqual(len(self.log.in_flight), 1)
        time.sleep(0.4)  # a body still being sent counts as the request still running
        self.assertEqual([r["evt"] for r in self.records], ["stuck_request"])
        body.close()
        body.close()  # a second close (server and middleware both closing) logs nothing more
        self.assertEqual(self.log.in_flight, {})
        self.assertEqual([r["evt"] for r in self.records], ["stuck_request", "stuck_request_ended"])

    def test_request_ending_while_its_stuck_line_is_written_still_gets_its_end_line(self):
        # A threaded worker can finish a request after check() marks it, while the stuck line is being written.
        self.release.set()
        body = self.log(dict(ENVIRON), None)
        time.sleep(0.3)
        written = []

        def write_then_finish(record):
            written.append(record["evt"])
            if record["evt"] == "stuck_request":
                body.close()

        self.log.write = write_then_finish
        (request,) = self.log.in_flight.values()
        request.reported = False
        written.clear()
        self.log.check()
        self.assertEqual(written, ["stuck_request", "stuck_request_ended"])

    def test_body_is_its_own_iterator(self):
        def generate():
            yield b"a"
            yield b"b"

        log = StuckRequestLog(lambda e, s: generate(), threshold=1, interval=1, write=self.records.append)
        body = log(dict(ENVIRON), None)
        iterator = iter(body)
        self.assertIs(iterator, body)
        self.assertEqual(list(iterator), [b"a", b"b"])
        iterator.close()  # closing what iter() returned still ends the request
        self.assertEqual(log.in_flight, {})

    def test_app_body_close_is_called(self):
        closed = []

        class Body(list):
            def close(self):
                closed.append(True)

        log = StuckRequestLog(lambda e, s: Body([b"ok"]), threshold=1, interval=1, write=self.records.append)
        body = log(dict(ENVIRON), None)
        body.close()
        body.close()
        self.assertEqual(closed, [True])

    def test_missing_or_none_environ_values(self):
        log = StuckRequestLog(lambda e, s: [b"ok"], threshold=1, interval=1, write=self.records.append)
        body = log({"PATH_INFO": None, "HTTP_HOST": None}, None)
        (request,) = log.in_flight.values()
        self.assertEqual((request.site, request.method, request.path), ("", "", ""))
        body.close()

    def test_request_that_raises_leaves_no_entry(self):
        def failing(environ, start_response):
            raise RuntimeError("boom")

        log = StuckRequestLog(failing, threshold=0.2, interval=0.05, write=self.records.append)
        with self.assertRaises(RuntimeError):
            log(dict(ENVIRON), None)
        self.assertEqual(log.in_flight, {})

    def test_failing_log_write_does_not_break_the_request(self):
        def broken_write(record):
            raise BrokenPipeError("log pipe closed")

        self.log.write = broken_write
        t = threading.Thread(target=lambda: self.results.append(serve(self.log, ENVIRON)), daemon=True)
        self.results = []
        t.start()
        time.sleep(0.4)
        self.release.set()
        t.join(2)
        self.assertEqual(self.results, [b"ok"])
        self.assertEqual(self.log.in_flight, {})

    def test_one_failing_stuck_line_does_not_cost_the_others_theirs(self):
        log = StuckRequestLog(lambda e, s: [b"ok"], threshold=0.01, interval=60, write=None)
        written = []

        def write(record):
            if not written:
                written.append("failed")
                raise BrokenPipeError("log pipe closed")
            written.append(record["evt"])

        log.write = write
        bodies = [log(dict(ENVIRON), None) for _ in range(2)]
        time.sleep(0.05)
        log.check()
        self.assertEqual(written, ["failed", "stuck_request"])
        for body in bodies:
            body.close()

    def test_path_is_cut_after_the_endpoint(self):
        log = StuckRequestLog(lambda e, s: [b"ok"], threshold=1, interval=1, write=self.records.append)
        cases = {
            "/api/method/estate_manager.api.x": "/api/method/estate_manager.api.x",
            "/api/resource/User/someone@example.com": "/api/resource/User/...",
            "/api/resource/User": "/api/resource/User",
            "/files/someone@example.com": "/files/...",
            "/private/files/a/b.pdf": "/private/...",
            "/app/property-unit/A1": "/app/...",
            "/api/method": "/api/...",
            "/login": "/login",
            "": "",
        }
        for path, logged in cases.items():
            body = log(dict(ENVIRON, PATH_INFO=path), None)
            (request,) = log.in_flight.values()
            self.assertEqual(request.path, logged)
            body.close()

    def test_checker_does_not_run_away_and_starts_once_per_process(self):
        self.release.set()
        with mock.patch.object(stuck_requests.threading, "Thread", wraps=threading.Thread) as thread:
            for _ in range(5):
                serve(self.log, ENVIRON)
            self.assertEqual(thread.call_count, 1)
            start = self.log.checks
            time.sleep(1.0)
            ran = self.log.checks - start
            # 1.0 s at 0.05 s is at most about 20 checks; a loop that forgot to sleep would be thousands.
            self.assertTrue(1 <= ran <= 21, ran)

            with mock.patch.object(stuck_requests.os, "getpid", return_value=os.getpid() + 1):
                serve(self.log, ENVIRON)
            self.assertEqual(thread.call_count, 2)


class Lifetime(unittest.TestCase):
    def test_fork_hook_does_not_keep_the_middleware_alive(self):
        import gc
        import weakref

        ref = weakref.ref(StuckRequestLog(lambda e, s: [b"ok"], threshold=1, interval=1, write=lambda r: None))
        gc.collect()
        self.assertIsNone(ref())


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


ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def run_script(script):
    out = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=30)
    return out.returncode, out.stdout.strip(), out.stderr


# Like gunicorn --preload: the middleware is built (and a request served) in the parent, the child is forked.
FORK_SCRIPT = r"""
import json, os, threading, time
from frappe_otel.stuck_requests import StuckRequestLog
records, release = [], threading.Event()
def app(environ, start_response):
    if environ["PATH_INFO"].startswith("/slow"):
        release.wait(5)
    return [b"ok"]
log = StuckRequestLog(app, threshold=0.2, interval=0.05, write=records.append)
def serve(path):
    body = log({"HTTP_HOST": "h", "REQUEST_METHOD": "GET", "PATH_INFO": path}, None); b"".join(body); body.close()
serve("/fast")
parent = threading.Thread(target=serve, args=("/slow/in-parent",), daemon=True); parent.start()
time.sleep(0.05)  # in flight in the parent at the fork; the child must not report it
r, w = os.pipe()
pid = os.fork()
if pid == 0:
    del records[:]
    t = threading.Thread(target=serve, args=("/slow",), daemon=True); t.start()
    time.sleep(0.6); release.set(); t.join(2)
    os.write(w, json.dumps([[x["evt"], x["path"]] for x in records]).encode()); os._exit(0)
release.set()
os.close(w); os.waitpid(pid, 0)
print(os.read(r, 4096).decode())
"""

GEVENT_SCRIPT = r"""
from gevent import monkey; monkey.patch_all()
import json, gevent, gevent.event
from frappe_otel.stuck_requests import StuckRequestLog
records, release = [], gevent.event.Event()
def app(environ, start_response):
    if environ["PATH_INFO"] == "/fast":
        return [b"ok"]
    release.wait(5)  # stands in for a request waiting on a socket, a lock or a queue
    return [b"ok"]
log = StuckRequestLog(app, threshold=0.2, interval=0.05, write=records.append)
def serve(path):
    body = log({"HTTP_HOST": "estate.example", "REQUEST_METHOD": "GET", "PATH_INFO": path}, None)
    b"".join(body); body.close()
g1 = gevent.spawn(serve, "/api/method/y")
g2 = gevent.spawn(serve, "/fast")
gevent.sleep(0.6)
release.set(); gevent.joinall([g1, g2], timeout=2)
print(json.dumps([(r["evt"], r["path"], any("in app" in s for s in r.get("stack", []))) for r in records]))
"""


class Processes(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, "fork"), "needs os.fork")
    def test_forked_worker_starts_its_own_checker(self):
        code, out, err = run_script(FORK_SCRIPT)
        self.assertEqual(code, 0, err)
        self.assertEqual(out, '[["stuck_request", "/slow"], ["stuck_request_ended", "/slow"]]')

    def test_stuck_greenlet_is_logged_with_its_own_stack(self):
        try:
            import gevent  # noqa: F401
        except ImportError:
            self.skipTest("gevent not installed")
        code, out, err = run_script(GEVENT_SCRIPT)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out, '[["stuck_request", "/api/method/y", true], ["stuck_request_ended", "/api/method/y", false]]'
        )


if __name__ == "__main__":
    unittest.main()
