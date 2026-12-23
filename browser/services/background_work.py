"""Background analytics off the read path: bounded, deduplicated, cancellable.

The view's reads (``/api/reads/compact``) are what the user waits for. The
analyses that follow a view around (quality-filter counts, auto-scanned peaks,
insertions in view, the best-covered windows) used to run on the same thread
pool, every one to completion, however many views had gone by: on a busy
machine they piled up and starved the reads.

Here they run on a small pool of their own (``FIBERBROWSER_BACKGROUND_WORKERS``,
default 2), and

- **reads first**: a job waits (bounded) while any read load is in flight
  (``interactive_read`` marks one), and so reuses the reads it loaded;
- **one per question**: identical requests in flight share one computation
  (``key``), and a finished result can be kept in a ``ResultCache``;
- **cancellable**: when every client waiting for a job has gone (an aborted
  fetch closes its connection), the job's cancel event is set. A job not
  started yet never starts; a running one stops at its next ``checkpoint()``
  (the BAM loops call it) by raising ``Cancelled``.

The cancel token is thread-local: ``checkpoint()`` is a no-op outside a
background job, so shared loaders can call it freely.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import os
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Hashable, Optional

# Longest a background job waits for read loads to finish before it starts anyway.
READ_PRIORITY_MAX_WAIT_S = 30.0
_low_priority_work: contextvars.ContextVar[bool] = contextvars.ContextVar("low_priority_work", default=False)


def is_low_priority_work() -> bool:
    """True while running inside a low-priority background job (e.g. post-first-paint full-set fills)."""
    return _low_priority_work.get()


class Cancelled(BaseException):
    """Every client waiting for this background job has gone: it stopped.

    A BaseException, like KeyboardInterrupt: the loaders' ``except Exception``
    handlers (log a file's error and go on with the reads so far) must never
    catch it, or a cancelled load could be cached as a partial read set."""


_local = threading.local()


def _token() -> Optional[threading.Event]:
    return getattr(_local, "cancel", None)


def is_cancelled() -> bool:
    token = _token()
    return token is not None and token.is_set()


def checkpoint(*, allow_pause=True) -> None:
    """Raise ``Cancelled`` if this thread's background job was cancelled (else nothing)."""
    token = _token()
    if token is not None and token.is_set():
        raise Cancelled()
    if allow_pause and is_speculative_read():
        # Keep useful decode progress while foreground work runs. Navigation
        # used to cancel and restart the entire neighborhood at this point.
        while _reads_in_flight > 0 or _active_jobs > 0:
            if token is not None and token.wait(0.02):
                raise Cancelled()
            if token is None:
                time.sleep(0.02)


@contextmanager
def speculative_read():
    previous = getattr(_local, 'prefetch', False)
    _local.prefetch = True
    try:
        yield
    finally:
        _local.prefetch = previous


def is_speculative_read():
    return getattr(_local, 'prefetch', False)


@contextmanager
def cancel_scope(event: Optional[threading.Event]):
    """Run the block with ``event`` as this thread's cancel token."""
    previous = _token()
    _local.cancel = event
    try:
        yield
    finally:
        _local.cancel = previous


# ---------------------------------------------------------------------------
# Read priority

_reads_cond = threading.Condition()
_reads_in_flight = 0


def is_interactive_read() -> bool:
    """Whether this worker is loading a visible view."""
    return getattr(_local, 'interactive', False)


@contextmanager
def interactive_read(*, block_background: bool = True):
    """Mark a display read load in flight.

    ``block_background=True`` (default, foreground loads / first paint): increments
    ``_reads_in_flight`` so background analyses wait in ``yield_to_reads`` until the
    view paints. ``block_background=False`` (post-first-paint background full-set fill):
    still marks this thread as interactive (preserving ``prefetch_multiplier=1`` and
    interactive memory caps) without starving user-triggered analyses like peak scans
    or clustering behind a long full-set decode.
    """
    global _reads_in_flight
    if block_background:
        with _reads_cond:
            _reads_in_flight += 1
    previous = is_interactive_read()
    _local.interactive = True
    try:
        configure_worker_threads(1)
        yield
    finally:
        _local.interactive = previous
        if block_background:
            with _reads_cond:
                _reads_in_flight -= 1
                if _reads_in_flight <= 0:
                    _reads_in_flight = 0
                    _reads_cond.notify_all()


def reads_in_flight() -> int:
    with _reads_cond:
        return _reads_in_flight


def yield_to_reads(max_wait_s: float = READ_PRIORITY_MAX_WAIT_S) -> None:
    """Wait while reads are loading (at most ``max_wait_s``), stopping if cancelled."""
    deadline = time.monotonic() + max(0.0, max_wait_s)
    with _reads_cond:
        if _reads_in_flight > 0:
            from services.server_activity import waiting_on_lock
            with waiting_on_lock("Waiting for reads to finish…"):
                while _reads_in_flight > 0:
                    if is_cancelled():
                        raise Cancelled()
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    _reads_cond.wait(min(0.1, left))
    checkpoint()


# ---------------------------------------------------------------------------
# Results


_MISS = object()


class ResultCache:
    """A small thread-safe LRU of finished results, each kept ``ttl_s`` seconds."""

    def __init__(self, max_entries: int = 64, ttl_s: float = 600.0, max_bytes=None):
        self.max_entries = max(1, int(max_entries))
        self.ttl_s = float(ttl_s)
        from services.byte_cache import shared_cache
        self._items = shared_cache()
        if max_bytes is not None:
            self._items.resize(max_bytes)
        self._lock = threading.Lock()

    def get(self, key: Hashable, default: Any = _MISS) -> Any:
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return default
            stored, value = item
            if time.monotonic() - stored > self.ttl_s:
                del self._items[key]
                return default
            self._items.move_to_end(key)
            return value

    def put(self, key: Hashable, value: Any) -> None:
        with self._lock:
            self._items[key] = (time.monotonic(), value)
            self._items.move_to_end(key)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


# ---------------------------------------------------------------------------
# The pool


def _worker_count() -> int:
    try:
        return max(1, int(os.environ.get("FIBERBROWSER_BACKGROUND_WORKERS", "2")))
    except ValueError:
        return 2


_executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
_low_priority_executor: Optional[concurrent.futures.ThreadPoolExecutor] = None
_low_priority_executor_workers: int = 0
_executor_lock = threading.Lock()
_runtime_workers = None
_numeric_threads = 1
_numeric_limit = None
_slots = threading.Condition()
_active_jobs = 0
_active_low_priority_jobs = 0


def configure_workers(workers, numeric_threads):
    """New jobs use the new limits; existing jobs can finish without interruption."""
    global _runtime_workers, _numeric_threads, _executor, _low_priority_executor, _low_priority_executor_workers, _numeric_limit
    with _executor_lock:
        changed = _runtime_workers != workers
        _runtime_workers, _numeric_threads = workers, numeric_threads
        if changed and _executor is not None:
            _executor.shutdown(wait=False)
            _executor = None
        if changed and _low_priority_executor is not None:
            _low_priority_executor.shutdown(wait=False)
            _low_priority_executor = None
            _low_priority_executor_workers = 0
    with _slots:
        _slots.notify_all()
    try:
        from threadpoolctl import threadpool_limits
        _numeric_limit = threadpool_limits(limits=numeric_threads)
    except ImportError:
        pass


@contextmanager
def worker_slot(*, low_priority: bool = False):
    global _active_jobs, _active_low_priority_jobs
    with _slots:
        def _can_enter() -> bool:
            limit = _effective_workers()
            low_cap = max(1, limit - 1) if limit >= 2 else 1
            return _active_jobs < limit and (not low_priority or _active_low_priority_jobs < low_cap)

        if not _can_enter():
            from services.server_activity import waiting_on_lock
            with waiting_on_lock("Waiting for another job…"):
                while not _can_enter():
                    checkpoint()
                    _slots.wait(0.05)
        _active_jobs += 1
        if low_priority:
            _active_low_priority_jobs += 1
    low_tok = _low_priority_work.set(True) if low_priority else None
    try:
        configure_worker_threads()
        yield
    finally:
        if low_tok is not None:
            _low_priority_work.reset(low_tok)
        with _slots:
            _active_jobs -= 1
            if low_priority:
                _active_low_priority_jobs -= 1
            _slots.notify_all()


def configure_worker_threads(threads=None):
    """Numba's thread mask is per calling thread, including persistent job pools."""
    try:
        import numba
        numba.set_num_threads(min(_numeric_threads if threads is None else threads, numba.config.NUMBA_NUM_THREADS))
    except (ImportError, ValueError):
        pass


def _effective_workers():
    count = _runtime_workers or _worker_count()
    return min(count, _worker_count()) if 'FIBERBROWSER_BACKGROUND_WORKERS' in os.environ else count


def auxiliary_worker_count(limit=8):
    """Bound alignment and external-tool pools without multiplying Low's work."""
    if _runtime_workers == 1 and _numeric_threads == 1:
        return 1
    return max(1, min(limit, os.cpu_count() or 1))


def _pool() -> concurrent.futures.ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=_effective_workers(), thread_name_prefix="fiberbrowser-background")
        return _executor


def _low_priority_pool() -> concurrent.futures.ThreadPoolExecutor:
    """Dedicated executor for low-priority background work (post-first-paint full-set fills).

    Runs at most ``max(1, _effective_workers() - 1)`` threads so background full-set loads
    never exhaust the main analysis pool's threads while ``worker_slot(low_priority=True)``
    still enforces the overall ``_effective_workers()`` concurrency budget.
    """
    global _low_priority_executor, _low_priority_executor_workers
    want = max(1, _effective_workers() - 1)
    with _executor_lock:
        if _low_priority_executor is None or _low_priority_executor_workers != want:
            if _low_priority_executor is not None:
                _low_priority_executor.shutdown(wait=False)
            _low_priority_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=want, thread_name_prefix="fiberbrowser-fullset")
            _low_priority_executor_workers = want
        return _low_priority_executor


def _submit_to_pool(low_priority: bool, fn, *args):
    """Select (or lazily construct) the target executor and submit under ``_executor_lock`` so a
    concurrent ``configure_workers()`` call cannot shut down the executor between selection and submit."""
    global _executor, _low_priority_executor, _low_priority_executor_workers
    with _executor_lock:
        if low_priority:
            want = max(1, _effective_workers() - 1)
            if _low_priority_executor is None or _low_priority_executor_workers != want:
                if _low_priority_executor is not None:
                    _low_priority_executor.shutdown(wait=False)
                _low_priority_executor = concurrent.futures.ThreadPoolExecutor(
                    max_workers=want, thread_name_prefix="fiberbrowser-fullset")
                _low_priority_executor_workers = want
            return _low_priority_executor.submit(fn, *args)
        if _executor is None:
            _executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=_effective_workers(), thread_name_prefix="fiberbrowser-background")
        return _executor.submit(fn, *args)


class _Flight:
    __slots__ = ("future", "cancel", "waiters", "activity_handle")

    def __init__(self, activity_handle=None):
        self.future: concurrent.futures.Future = concurrent.futures.Future()
        self.cancel = threading.Event()
        self.waiters = 0
        self.activity_handle = activity_handle


_flights: dict = {}
_flights_lock = threading.Lock()

# Counters for tests and diagnostics.
stats = {"started": 0, "shared": 0, "cached": 0, "cancelled": 0, "skipped": 0}


def _run(flight: _Flight, key, fn: Callable, args, kwargs, cache: Optional[ResultCache], wait_for_reads: bool,
         low_priority: bool = False):
    from services.server_activity import adopt_activity
    if not flight.future.set_running_or_notify_cancel():
        if flight.activity_handle is not None:
            flight.activity_handle.end()
        return
    try:
        with adopt_activity(flight.activity_handle), cancel_scope(flight.cancel):
            if flight.cancel.is_set():
                stats["skipped"] += 1
                raise Cancelled()
            if wait_for_reads:
                yield_to_reads()
            with worker_slot(low_priority=low_priority):
                result = fn(*args, **kwargs)
            # Cancelled while it ran, but it ran to the end: the result is still good.
    except BaseException as error:  # noqa: BLE001 - handed to every waiter
        if isinstance(error, Cancelled):
            stats["cancelled"] += 1
        flight.future.set_exception(error)
    else:
        if cache is not None:
            cache.put(key, result)
        flight.future.set_result(result)
    finally:
        with _flights_lock:
            # A finished job a hold still keeps (started before any client asked: start_held) stays joinable
            # until its holds are released, so the request it was started for gets this result.
            if _flights.get(key) is flight and not _holds.get(key):
                del _flights[key]


def yield_to_foreground():
    """Speculative cache fills wait for both visible reads and analysis jobs."""
    while True:
        checkpoint()
        yield_to_reads()
        with _flights_lock:
            # finished jobs kept joinable for their holds (start_held) are not work in progress
            busy = any(not f.future.done() for f in _flights.values())
        if not busy and not reads_in_flight():
            return
        time.sleep(0.05)


def in_flight(key) -> bool:
    with _flights_lock:
        return key in _flights


def _join(key, fn, args, kwargs, cache, wait_for_reads, hold: bool = False, low_priority: bool = False,
          activity: Optional[dict] = None):
    """The flight of ``key`` (joined, or started). ``hold``: also register a Hold for it under the same lock
    (returns (flight, hold)), so a job that finishes at once is still held."""
    with _flights_lock:
        flight = _flights.get(key)
        if flight is None or flight.cancel.is_set():
            handle = None
            if activity is not None:
                from services.server_activity import get_registry
                handle = get_registry().begin(**activity)
            flight = _Flight(activity_handle=handle)
            _flights[key] = flight
            stats["started"] += 1
            # In the request's context (as asyncio.to_thread did): its sandbox, workspace, lab user and
            # remote-access scope (services/runtime.py, services/remote_access.py) hold in the job too.
            # A request that joins a flight shares the first one's result (same key: same data and settings).
            try:
                _submit_to_pool(
                    low_priority,
                    contextvars.copy_context().run,
                    _run,
                    flight,
                    key,
                    fn,
                    args,
                    kwargs,
                    cache,
                    wait_for_reads,
                    low_priority,
                )
            except BaseException as exc:
                flight.cancel.set()
                if _flights.get(key) is flight:
                    del _flights[key]
                if handle is not None:
                    handle.end()
                if not flight.future.done():
                    flight.future.set_exception(exc)
                raise
        else:
            stats["shared"] += 1
        flight.waiters += 1
        if hold:
            h = Hold(key, flight)
            _holds.setdefault(key, []).append(h)
            return flight, h
    return flight


def _leave(key, flight: _Flight) -> None:
    with _flights_lock:
        flight.waiters -= 1
        if flight.waiters <= 0 and not flight.future.done():
            flight.cancel.set()
            if flight.future.cancel() and flight.activity_handle is not None:
                flight.activity_handle.end()
            if _flights.get(key) is flight:
                del _flights[key]  # a new request for it starts afresh


async def _client_gone(request) -> None:
    from services.client_disconnect import wait_for_disconnect
    try:
        await wait_for_disconnect(request)
    except Exception:  # noqa: BLE001 - no way to tell: assume it stays
        await asyncio.Event().wait()


def _job_key(key):
    """A job's identity with the request's read rules: the signal filters and Min footprints' "All reads,
    including uncalled" (hide_uncalled=false) never share a job with the default."""
    from services.signal_evidence import read_policy_key, request_hide_uncalled, signal_filter_key
    filters = signal_filter_key()
    key = (key, "signal", filters) if any(filters) else key
    key = key if request_hide_uncalled() else (key, "uncalled", "shown")
    # Min footprints' threshold and Spanning reads only (older keys unchanged at the defaults: 5, off).
    from services.signal_evidence import DEFAULT_MIN_FOOTPRINTS, given_min_footprints, request_spanning
    mf = given_min_footprints()
    key = key if mf is None or mf == DEFAULT_MIN_FOOTPRINTS else (key, "min_footprints", mf)
    key = (key, "spanning") if request_spanning() else key
    # The duplicate / QC-fail toggles (query parameters on the dense, DAF-C, autozoom and lift paths).
    policy = read_policy_key()
    return (key, "policy", policy) if policy else key


class Hold:
    """A started job's placeholder waiter: it keeps the job running until a client
    joins it with ``run_background`` (which takes the hold over) or it is released."""

    __slots__ = ("key", "flight", "released")

    def __init__(self, key, flight: _Flight):
        self.key, self.flight, self.released = key, flight, False

    def release(self) -> None:
        with _flights_lock:
            if self.released:
                return
            self.released = True
            holds = _holds.get(self.key)
            if holds and self in holds:
                holds.remove(self)
                if not holds:
                    del _holds[self.key]
            if (self.flight.future.done() and not _holds.get(self.key)
                    and _flights.get(self.key) is self.flight):
                del _flights[self.key]     # a finished job kept for its holds: nobody is coming any more
        _leave(self.key, self.flight)


_holds: dict = {}


def start_held(key: Hashable, fn: Callable, *args, wait_for_reads: bool = True, low_priority: bool = False,
               activity: Optional[dict] = None, **kwargs) -> Hold:
    """Start ``fn(*args, **kwargs)`` on the background pool before any client asks for it
    (a view's full set while its first paint is decoded). The returned hold keeps it
    going; a ``run_background`` call with the same ``key`` joins it and releases the hold.
    Release it when no client will come (the request that started it was cancelled, or
    a short grace after it answered): with no waiter left the job is cancelled."""
    key = _job_key(key)
    _flight, hold = _join(key, fn, args, kwargs, None, wait_for_reads, hold=True,
                          low_priority=low_priority, activity=activity)
    return hold


class HoldGroup:
    """The holds a request starts (``start_held``) while its workers run. Once the request is done with them
    (``close``), a worker still running after the request left (a cancelled request does not wait for its threads)
    starts no new held job: it would never be released, and its finished flight would stay registered."""

    def __init__(self):
        self._lock = threading.Lock()
        self._holds: list = []
        self._closed = False

    def add(self, start: Callable[[], "Hold"]) -> Optional["Hold"]:
        """``start()`` (a ``start_held`` call) unless the group is closed; None when closed."""
        with self._lock:
            if self._closed:
                return None
            hold = start()
            self._holds.append(hold)
            return hold

    def close(self) -> list:
        """No more holds; returns the ones started (the caller releases them, now or after a grace)."""
        with self._lock:
            self._closed = True
            out, self._holds = self._holds, []
        return out

    def release(self) -> None:
        for hold in self.close():
            hold.release()


def _linger(key, flight: _Flight, seconds: float) -> None:
    """Keep ``flight`` alive ``seconds`` more with a hold (a later run_background takes it over)."""
    with _flights_lock:
        if flight.future.done() or flight.cancel.is_set():
            return
        flight.waiters += 1
        hold = Hold(key, flight)
        _holds.setdefault(key, []).append(hold)
    timer = threading.Timer(seconds, hold.release)
    timer.daemon = True
    timer.start()


def _adopt_holds(key) -> None:
    with _flights_lock:
        holds = list(_holds.get(key) or ())
    for hold in holds:
        hold.release()


async def run_background(request, key: Hashable, fn: Callable, *args,
                         cache: Optional[ResultCache] = None, wait_for_reads: bool = True,
                         linger_s: float = 0.0, low_priority: bool = False,
                         activity: Optional[dict] = None, **kwargs):
    """``fn(*args, **kwargs)`` on the background pool, shared by identical ``key`` s.

    Returns its result, or raises ``Cancelled`` when this client went away
    (``request``: the route's Request; None never watches). With ``cache``,
    a finished result is reused for the same key. A job started with
    ``start_held`` is joined, and its hold released. ``linger_s``: when this
    client goes, the job keeps running that long for a client asking again
    (a panel that re-renders and re-asks at once). ``activity``: optional
    ``ServerActivityRegistry.begin`` kwargs registered before read-priority
    and worker-pool waits so queued jobs are visible immediately.
    """
    key = _job_key(key)
    if cache is not None:
        hit = cache.get(key)
        if hit is not _MISS:
            stats["cached"] += 1
            return hit
    flight = _join(key, fn, args, kwargs, cache, wait_for_reads, low_priority=low_priority, activity=activity)
    _adopt_holds(key)
    work = asyncio.wrap_future(flight.future)
    watcher = asyncio.ensure_future(_client_gone(request)) if request is not None else None
    try:
        if watcher is None:
            return await asyncio.shield(work)
        done, _pending = await asyncio.wait({work, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return work.result()
        raise Cancelled()
    finally:
        if watcher is not None:
            watcher.cancel()
        if linger_s > 0 and not work.done():
            _linger(key, flight, linger_s)
        _leave(key, flight)
        if not work.done():
            # Nobody awaits it here any more; keep its exception from being reported as unretrieved.
            work.add_done_callback(lambda f: f.cancelled() or f.exception())


_warm_executor: Optional[concurrent.futures.ThreadPoolExecutor] = None


def _warm_pool() -> concurrent.futures.ThreadPoolExecutor:
    global _warm_executor
    with _executor_lock:
        if _warm_executor is None:
            _warm_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="fiberbrowser-warm")
        return _warm_executor


async def run_speculative(request, fn: Callable, *args, **kwargs):
    """``fn(*args, **kwargs)`` as a cache warm-up (3.1.5: the first sort after a refill pass): on a one-thread
    pool of its own, never a worker slot. It starts once no read load or background job is in flight, and as a
    speculative prefetch it pauses at every checkpoint while one is; a foreground load never waits for its
    in-flight loads (``is_prefetch`` keys them apart). It stops when its client goes (``Cancelled``), and with
    the other prefetches on a resource-policy change. Only its caches are kept; the caller drops the result."""
    from services.read_stream import prefetch_scope
    cancel = threading.Event()

    def job():
        with cancel_scope(cancel), prefetch_scope(cancel):
            yield_to_foreground()
            return fn(*args, **kwargs)

    loop = asyncio.get_running_loop()
    work = loop.run_in_executor(_warm_pool(), contextvars.copy_context().run, job)
    watcher = asyncio.ensure_future(_client_gone(request)) if request is not None else None
    try:
        if watcher is None:
            return await work
        done, _pending = await asyncio.wait({work, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return work.result()
        raise Cancelled()
    finally:
        if watcher is not None:
            watcher.cancel()
        if not work.done():
            cancel.set()
            work.add_done_callback(lambda f: f.cancelled() or f.exception())


def cancelled_response():
    """What a route returns for a client that has gone (nobody reads it)."""
    from utils.responses import ORJSONResponse
    return ORJSONResponse({"success": False, "cancelled": True, "error": "Cancelled"}, status_code=499)


def file_identity(paths) -> tuple:
    """(path, mtime_ns, size) per local file; a remote one by its path."""
    out = []
    for path in paths or ():
        path = str(path)
        try:
            st = os.stat(path)
            out.append((path, st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((path, None, None))
    return tuple(out)


def dataset_identity(state, dataset_ids) -> tuple:
    """Each dataset's files and generation: a new file or a reload is a new key."""
    from services.dataset_generation import dataset_generation
    out = []
    for dataset_id in dataset_ids or ():
        dataset = state.get_dataset(dataset_id) if hasattr(state, "get_dataset") else None
        from collections.abc import Mapping as _Mapping
        pool = getattr(dataset, "read_pool", None) if dataset is not None else None
        if isinstance(pool, dict) and hasattr(dataset, "logical_paths"):
            paths = list(pool.get("source_paths") or dataset.logical_paths())
            pool_sig = (pool.get("membership_digest"), pool.get("generation"))
        else:
            paths = list(getattr(dataset, "paths", None) or ([getattr(dataset, "path", None)] if getattr(dataset, "path", None) else []))
            pool_sig = ()
        from services.lift.reads import lift_identity
        mg_raw = getattr(dataset, "molecule_groups", None) or ()
        if isinstance(mg_raw, _Mapping):
            mg_id = tuple(sorted((str(k), str(v)) for k, v in mg_raw.items()))
        else:
            mg_id = tuple(tuple(p) if isinstance(p, (list, tuple)) else (str(p),) for p in mg_raw)
        out.append((str(dataset_id), dataset_generation(state, dataset_id), file_identity(paths),
                    *lift_identity(dataset), mg_id,
                    getattr(dataset, "joint_dedup", "off"), *pool_sig))
    return tuple(out)
