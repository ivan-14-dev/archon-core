"""Lightweight thread pool for parallel block encoding and decoding.

``concurrent.futures`` imports ``logging`` and ``traceback`` (about 20 ms of
interpreter startup, a large share of a short CLI run); this pool needs only
``threading`` and implements the subset ARCHON uses: ``submit``, futures with
``result``/``done``/``cancel``, and ``shutdown(wait, cancel_futures)``.

Threads start on demand, up to ``workers``. A pool that is garbage collected
without ``shutdown`` releases its idle threads, like ThreadPoolExecutor.
"""

import itertools
import threading
import weakref
from collections import deque

_PENDING, _RUNNING, _FINISHED, _CANCELLED = range(4)
_names = itertools.count(1)


class CancelledError(Exception):
    """The task was cancelled before it started."""


class Future:
    __slots__ = ("_lock", "_done", "_state", "_result", "_error")

    def __init__(self):
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._state = _PENDING
        self._result = self._error = None

    def cancel(self):
        with self._lock:
            if self._state == _PENDING:
                self._state = _CANCELLED
                self._done.set()
            return self._state == _CANCELLED

    def cancelled(self):
        return self._state == _CANCELLED

    def done(self):
        return self._done.is_set()

    def result(self, timeout=None):
        if not self._done.wait(timeout):
            raise TimeoutError
        if self._state == _CANCELLED:
            raise CancelledError
        if self._error is not None:
            raise self._error
        return self._result

    def _start(self):
        with self._lock:
            if self._state != _PENDING:
                return False
            self._state = _RUNNING
            return True

    def _finish(self, result, error):
        self._result, self._error = result, error
        self._state = _FINISHED
        self._done.set()


class _Shared:
    """State shared by the pool and its threads (which must not keep the pool alive)."""

    def __init__(self):
        self.condition = threading.Condition(threading.Lock())
        self.tasks = deque()
        self.idle = 0
        self.closed = False

    def close(self, cancel=False):
        with self.condition:
            self.closed = True
            if cancel:
                while self.tasks:
                    self.tasks.popleft()[0].cancel()
            self.condition.notify_all()

    def run(self):
        condition, tasks = self.condition, self.tasks
        while True:
            with condition:
                while not tasks and not self.closed:
                    self.idle += 1
                    condition.wait()
                    self.idle -= 1
                if not tasks:
                    return
                future, function, args = tasks.popleft()
            if future._start():
                try:
                    outcome = function(*args), None
                except BaseException as error:  # noqa: BLE001 - raised again by Future.result
                    outcome = None, error
                future._finish(*outcome)
                del outcome
            del future, function, args


class WorkerPool:
    def __init__(self, workers, *, thread_name_prefix="archon-worker"):
        if workers < 1:
            raise ValueError("workers must be at least 1")
        self._workers = workers
        self._prefix = f"{thread_name_prefix}-{next(_names)}"
        self._shared = _Shared()
        self._threads = []
        weakref.finalize(self, self._shared.close)

    def submit(self, function, *args):
        shared = self._shared
        future = Future()
        with shared.condition:
            if shared.closed:
                raise RuntimeError("cannot submit to a pool that was shut down")
            shared.tasks.append((future, function, args))
            if shared.idle < len(shared.tasks) and len(self._threads) < self._workers:
                # Thread.start waits for the thread to boot, not for this lock.
                thread = threading.Thread(target=shared.run, daemon=True,
                                          name=f"{self._prefix}_{len(self._threads)}")
                thread.start()
                self._threads.append(thread)
            shared.condition.notify()
        return future

    def shutdown(self, wait=True, *, cancel_futures=False):
        self._shared.close(cancel_futures)
        if wait:
            current = threading.current_thread()
            for thread in self._threads:
                if thread is not current:
                    thread.join()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.shutdown()
