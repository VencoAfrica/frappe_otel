"""Log web requests that run past a threshold, with the stack they are waiting in.

A request that stops between two statements keeps its database transaction open until MariaDB's wait_timeout
(8 h). Between 24 Nov and 28 Dec 2026 the gunicorn web worker held such a transaction at least six times and
nothing recorded which request it was. Each request older than the threshold is logged once as `stuck_request`
(site, method, path, age, stack), and again as `stuck_request_ended` when it finishes.

Settings, from the environment:
    STUCK_REQUEST_SECONDS        age at which a request is logged (default 120, gunicorn's --timeout)
    STUCK_REQUEST_CHECK_SECONDS  how often in-flight requests are checked (default 30)
"""

import json
import os
import sys
import threading
import time
import traceback

try:
    import greenlet
except ImportError:  # gthread/sync workers: requests run in threads only.
    greenlet = None

DEFAULT_THRESHOLD_SECONDS = 120.0
DEFAULT_CHECK_SECONDS = 30.0
# Enough to reach from the blocking call back into the app code; the full gevent hub stack is noise.
MAX_STACK_FRAMES = 40


def _env_seconds(name, default):
    value = os.environ.get(name)
    if not value:
        return default
    try:
        seconds = float(value)
    except ValueError:
        sys.stderr.write("frappe_otel.stuck_requests: %s=%r is not a number, using %s\n" % (name, value, default))
        return default
    return seconds if seconds > 0 else default


def _current_runner():
    """The greenlet running this request under gevent, else the thread."""
    if greenlet is not None:
        current = greenlet.getcurrent()
        if current.parent is not None:  # not the thread's main greenlet, so gevent spawned it
            return current
    return threading.current_thread()


def _stack_of(runner):
    if greenlet is not None and isinstance(runner, greenlet.greenlet):
        frame = runner.gr_frame
    else:
        frame = sys._current_frames().get(runner.ident)
    if frame is None:
        return []
    return [line.rstrip("\n") for line in traceback.format_stack(frame, limit=MAX_STACK_FRAMES)]


class _Request:
    __slots__ = ("runner", "started", "site", "method", "path", "reported")

    def __init__(self, runner, environ):
        self.runner = runner
        self.started = time.monotonic()
        self.site = environ.get("HTTP_HOST", "")
        self.method = environ.get("REQUEST_METHOD", "")
        # PATH_INFO only: a query string can carry keys or tokens.
        self.path = environ.get("PATH_INFO", "")
        self.reported = False


class StuckRequestLog:
    """WSGI middleware; the checker thread starts in each worker process on its first request (gunicorn --preload
    imports this in the master, and a thread does not survive the fork)."""

    def __init__(self, app, threshold=None, interval=None, write=None):
        self.app = app
        self.threshold = threshold or _env_seconds("STUCK_REQUEST_SECONDS", DEFAULT_THRESHOLD_SECONDS)
        self.interval = interval or _env_seconds("STUCK_REQUEST_CHECK_SECONDS", DEFAULT_CHECK_SECONDS)
        self.write = write or _write_stdout
        self.in_flight = {}
        self.checks = 0
        self._checker_pid = None
        self._start_lock = threading.Lock()

    def __call__(self, environ, start_response):
        self._ensure_checker()
        request = _Request(_current_runner(), environ)
        key = id(request)
        self.in_flight[key] = request
        try:
            return self.app(environ, start_response)
        finally:
            del self.in_flight[key]
            if request.reported:
                self._log("stuck_request_ended", request)

    def _ensure_checker(self):
        pid = os.getpid()
        if self._checker_pid == pid:
            return
        with self._start_lock:
            if self._checker_pid == pid:
                return
            threading.Thread(target=self._check_forever, name="stuck-request-log", daemon=True).start()
            self._checker_pid = pid

    def _check_forever(self):
        while True:
            time.sleep(self.interval)
            try:
                self.check()
            except Exception as e:  # the checker must outlive a bad entry; say so rather than stop
                sys.stderr.write("frappe_otel.stuck_requests: check failed: %r\n" % (e,))

    def check(self):
        self.checks += 1
        now = time.monotonic()
        for request in list(self.in_flight.values()):
            if not request.reported and now - request.started >= self.threshold:
                request.reported = True
                self._log("stuck_request", request, stack=_stack_of(request.runner))

    def _log(self, evt, request, stack=None):
        record = {
            "evt": evt,
            "site": request.site,
            "method": request.method,
            "path": request.path,
            "age_s": round(time.monotonic() - request.started, 1),
            "pid": os.getpid(),
            "in_flight": len(self.in_flight),
        }
        if stack is not None:
            record["stack"] = stack
        self.write(record)


def _write_stdout(record):
    # One JSON line on stdout, like the other structured lines Loki already parses from this container.
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()
