"""Log web requests that run past a threshold, with the stack they are waiting in.

A request that stops between two statements keeps its database transaction open until MariaDB's wait_timeout
(8 h). Between 24 Nov and 28 Dec 2026 the gunicorn web worker held such a transaction at least six times and
nothing recorded which request it was. Each request older than the threshold is logged once as `stuck_request`
(site, method, path, age, stack), and again as `stuck_request_ended` when it finishes.

It sees requests that wait (on a socket, lock or queue), which is how these appear: the database shows the
connection idle. The checker is itself a greenlet, so a request that blocks the whole gevent hub stops it too;
gevent's own monitor thread reports that case (GEVENT_MONITOR_THREAD_ENABLE, set on client-sites-v13).

Settings, from the environment:
    STUCK_REQUEST_SECONDS        age at which a request is logged (default 120)
    STUCK_REQUEST_CHECK_SECONDS  how often in-flight requests are checked (default 30)
A request is logged between STUCK_REQUEST_SECONDS and their sum after it starts.
"""

import json
import os
import sys
import threading
import time
import traceback
import weakref

try:
    import greenlet
except ImportError:  # gthread/sync workers: requests run in threads only.
    greenlet = None

# Matches gunicorn's --timeout. Under gevent that bounds the worker's heartbeat, not a request, so a waiting
# request is never ended by it; 120 s is still far past any normal request here.
DEFAULT_THRESHOLD_SECONDS = 120.0
DEFAULT_CHECK_SECONDS = 30.0
# Innermost frames kept: enough to reach from the waiting call back through Frappe to the endpoint.
MAX_STACK_FRAMES = 80
# Paths that keep their endpoint name ("/api/method/<dotted.path>", "/api/resource/<DocType>"); every other path
# keeps its first segment only, since the rest can be a record or file name (a User is named by its e-mail).
NAMED_ENDPOINT_PREFIXES = ("/api/method/", "/api/resource/")


def _env_seconds(name, default):
    value = os.environ.get(name)
    if not value:
        return default
    try:
        seconds = float(value)
    except ValueError:
        _warn("%s=%r is not a number, using %s" % (name, value, default))
        return default
    return seconds if seconds > 0 else default


def _current_runner():
    """The greenlet running this request under gevent, else the thread."""
    if greenlet is not None:
        current = greenlet.getcurrent()
        if current.parent is not None:  # not the thread's main greenlet, so gevent spawned it
            return current
    return threading.current_thread()


def _route(path):
    keep = 4 if path.startswith(NAMED_ENDPOINT_PREFIXES) else 2  # split("/") of "/a/b" is ["", "a", "b"]
    segments = path.split("/")
    if len(segments) <= keep:
        return path
    return "/".join(segments[:keep]) + "/..."


def _warn(message):
    try:
        sys.stderr.write("frappe_otel.stuck_requests: %s\n" % message)
    except Exception:  # stderr is the last place to report to; a request must not fail over it
        pass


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
        self.site = environ.get("HTTP_HOST") or ""
        self.method = environ.get("REQUEST_METHOD") or ""
        # No query string: it can carry keys or tokens.
        self.path = _route(environ.get("PATH_INFO") or "")
        self.reported = False


class StuckRequestLog:
    """WSGI middleware; the checker thread starts in each worker process on its first request (gunicorn --preload
    imports this in the master, and a thread does not survive the fork)."""

    def __init__(self, app, threshold=None, interval=None, write=None):
        self.app = app
        if threshold is None:
            threshold = _env_seconds("STUCK_REQUEST_SECONDS", DEFAULT_THRESHOLD_SECONDS)
        if interval is None:
            interval = _env_seconds("STUCK_REQUEST_CHECK_SECONDS", DEFAULT_CHECK_SECONDS)
        self.threshold = threshold
        self.interval = interval
        self.write = write or _write_stdout
        self.in_flight = {}
        self.checks = 0
        self._checker_pid = None
        # Guards in_flight and each request's `reported` (threaded workers: a request can end mid-check) and the
        # checker start (Thread.start() yields under gevent, so a second request can arrive before it is recorded).
        self._lock = threading.Lock()
        if hasattr(os, "register_at_fork"):
            # Through a weak reference: the hook lives as long as the process, a middleware need not.
            ref = weakref.ref(self)

            def after_in_child():
                log = ref()
                if log is not None:
                    log._after_fork()

            os.register_at_fork(after_in_child=after_in_child)

    def _after_fork(self):
        # The child has none of the parent's requests or threads; a lock held by a parent thread would stay held.
        self._lock = threading.Lock()
        self.in_flight.clear()
        self._checker_pid = None

    def __call__(self, environ, start_response):
        self._ensure_checker()
        request = _Request(_current_runner(), environ)
        key = id(request)
        with self._lock:
            self.in_flight[key] = request
        try:
            body = self.app(environ, start_response)
        except BaseException:
            self._finish(key, request)
            raise
        # The request stays in flight until the server closes the body, as a streamed response can still block.
        return _ClosingBody(body, lambda: self._finish(key, request))

    def _finish(self, key, request):
        with self._lock:
            removed = self.in_flight.pop(key, None) is not None
            reported = request.reported
        if not (removed and reported):
            return
        try:
            self._log("stuck_request_ended", request)
        except Exception as e:  # a failed log line must not replace the response or the app's own error
            _warn("could not log the end of a request: %r" % (e,))

    def _ensure_checker(self):
        pid = os.getpid()
        if self._checker_pid == pid:
            return
        with self._lock:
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
                _warn("check failed: %r" % (e,))

    def check(self):
        self.checks += 1
        now = time.monotonic()
        with self._lock:
            due = [r for r in self.in_flight.values() if not r.reported and now - r.started >= self.threshold]
            for request in due:
                request.reported = True
        # Logged outside the lock: a request that ends meanwhile still gets its end line, as reported is set.
        for request in due:
            try:
                self._log("stuck_request", request, stack=_stack_of(request.runner))
            except Exception as e:  # one bad line must not cost the other stuck requests theirs
                _warn("could not log a stuck request: %r" % (e,))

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


class _ClosingBody:
    """The app's response body, with a callback run when the server closes it (PEP 3333 requires the close)."""

    def __init__(self, body, on_close):
        self._body = body
        self._iterator = None
        self._on_close = on_close
        self._closed = False

    # Its own iterator, so a caller that closes what iter() returned still reaches close() below.
    def __iter__(self):
        return self

    def __next__(self):
        if self._iterator is None:
            self._iterator = iter(self._body)
        return next(self._iterator)

    def close(self):
        if self._closed:  # the app's body is closed once, however often the server or a middleware closes this
            return
        self._closed = True
        try:
            close = getattr(self._body, "close", None)
            if close is not None:
                close()
        finally:
            self._on_close()


def _write_stdout(record):
    # One JSON line on stdout, like the other structured lines Loki already parses from this container.
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()
