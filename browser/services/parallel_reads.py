"""Independent BAM tag decoding into compact blocks on worker processes."""
from __future__ import annotations

import atexit
import itertools
import multiprocessing
import os
import queue
import tempfile
import threading
import time
from concurrent.futures import ProcessPoolExecutor

_messages = None
_cancel = None
_REAL_GET_CONTEXT = multiprocessing.get_context
# Keep spawned decode workers warm between requests so repeated deep-BAM loads
# skip macOS/Windows spawn+import startup (~2-3 s per call). Disabled during
# unit tests (tests/conftest.py) so multiprocessing.active_children() stays empty.
USE_WARM_POOL = True
WARM_POOL_IDLE_S = 120.0
_warm_lock = threading.Lock()
_warm_pool = None
_job_ids = itertools.count(1)

# Decode pools in flight: by default one at a time. A pool that names a
# ``capacity`` shares it with other such pools (a view's datasets decoded
# together), each taking its own worker count.
_pools = threading.Condition()
_pool_workers = 0
_exclusive = False
_foreground_waiters = 0


def _can_admit(workers, capacity, *, low_priority: bool) -> bool:
    if low_priority and _foreground_waiters > 0:
        return False
    if capacity is None:
        return not _exclusive and _pool_workers == 0
    return not _exclusive and (_pool_workers == 0 or _pool_workers + workers <= capacity)


def _enter_pool(workers, capacity):
    global _pool_workers, _exclusive, _foreground_waiters
    from services.background_work import checkpoint, is_low_priority_work
    low_priority = is_low_priority_work()
    with _pools:
        if _can_admit(workers, capacity, low_priority=low_priority):
            if capacity is None:
                _exclusive = True
            else:
                _pool_workers += workers
            return
    from services.server_activity import waiting_on_lock
    with waiting_on_lock("Waiting for another job…"):
        if not low_priority:
            with _pools:
                _foreground_waiters += 1
        try:
            while True:
                with _pools:
                    if _can_admit(workers, capacity, low_priority=low_priority):
                        if capacity is None:
                            _exclusive = True
                        else:
                            _pool_workers += workers
                        return
                    _pools.wait(0.05)
                checkpoint()
        finally:
            if not low_priority:
                with _pools:
                    _foreground_waiters -= 1
                    _pools.notify_all()


def _leave_pool(workers, capacity):
    global _pool_workers, _exclusive
    with _pools:
        if capacity is None:
            _exclusive = False
        else:
            _pool_workers -= workers
        _pools.notify_all()


class _FileCancelToken:
    """Per-job cancellation token for warm worker tasks: checks the pool shutdown event
    and a lightweight job-specific sentinel file without allocating per-job IPC primitives."""

    __slots__ = ("_pool_event", "_cancel_path")

    def __init__(self, pool_event, cancel_path: str):
        self._pool_event = pool_event
        self._cancel_path = cancel_path

    def is_set(self) -> bool:
        return self._pool_event.is_set() or os.path.exists(self._cancel_path)

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self.is_set():
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(0.01)


def _initialize(messages, cancel):
    global _messages, _cancel
    from services.worker_watchdog import watch_parent
    watch_parent()              # exit with the server, never linger as an orphan
    _messages, _cancel = messages, cancel
    # A cancelled consumer stops draining the pipe. Workers must be able to
    # exit without waiting for their queue feeder to flush discarded blocks.
    _messages.cancel_join_thread()
    from services.file_handles import handles
    from services.bam_handles import configure_bam_threads
    handles.resize(1)
    configure_bam_threads(1)


def _warm_initialize(messages, cancel):
    _initialize(messages, cancel)
    # Pre-import hot decode modules once per warm worker process.
    import services.bam_tags  # noqa: F401
    import services.compact_read_loader  # noqa: F401
    import services.packed_reads  # noqa: F401
    import services.signal_windows  # noqa: F401


def _stream_partition(path, chrom, start, end, options, partition, source_index=0):
    from services.packed_reads import packed_block_sink
    from services.signal_windows import signal_window_sink
    from services.background_work import cancel_scope, checkpoint
    def send(block):
        while True:
            checkpoint()
            try:
                _messages.put((source_index, block), timeout=0.05)
                return
            except queue.Full:
                pass
    sink = packed_block_sink.set(send)
    windows = []
    evidence_sink = signal_window_sink.set(windows.append)
    try:
        with cancel_scope(_cancel):
            return len(decode_bam_partition(path, chrom, start, end, options, partition)), windows
    finally:
        packed_block_sink.reset(sink)
        signal_window_sink.reset(evidence_sink)


def _stream_warm_partition(job_id, cancel_path, path, chrom, start, end, options, partition, source_index=0):
    from services.packed_reads import packed_block_sink
    from services.signal_windows import signal_window_sink
    from services.background_work import cancel_scope, checkpoint
    token = _FileCancelToken(_cancel, cancel_path)
    def send(block):
        while True:
            checkpoint()
            try:
                _messages.put((job_id, source_index, block), timeout=0.05)
                return
            except queue.Full:
                pass
    sink = packed_block_sink.set(send)
    windows = []
    evidence_sink = signal_window_sink.set(windows.append)
    try:
        with cancel_scope(token):
            return len(decode_bam_partition(path, chrom, start, end, options, partition)), windows
    finally:
        packed_block_sink.reset(sink)
        signal_window_sink.reset(evidence_sink)


class _WarmDecodePool:
    """Reusable process pool with job-tagged block routing and idle shutdown."""

    def __init__(self, max_workers: int):
        context = multiprocessing.get_context('spawn')
        messages = context.Queue(maxsize=32)
        try:
            cancel = context.Event()
        except BaseException:
            messages.close()
            raise
        cancel_dir = tempfile.mkdtemp(prefix='fb_decode_cancel_')
        try:
            executor = ProcessPoolExecutor(
                max_workers=max_workers,
                mp_context=context,
                initializer=_warm_initialize,
                initargs=(messages, cancel),
            )
        except BaseException:
            cancel.set()
            messages.close()
            try:
                os.rmdir(cancel_dir)
            except OSError:
                pass
            raise
        self.max_workers = max_workers
        self.messages = messages
        self.cancel = cancel
        self.cancel_dir = cancel_dir
        self.executor = executor
        self.closed = False
        self.broken = False
        self._jobs_lock = threading.Lock()
        self.active_jobs: dict[int, queue.Queue] = {}
        self.cancel_files: set[str] = set()
        self._idle_timer: threading.Timer | None = None
        self._router = threading.Thread(target=self._drain_messages, name='fb-decode-router', daemon=True)
        self._router.start()

    def _drain_messages(self):
        while not self.closed:
            try:
                item = self.messages.get(timeout=0.1)
            except queue.Empty:
                continue
            except (EOFError, OSError, ValueError):
                break
            if item is None:
                break
            job_id, source_index, block = item
            while not self.closed:
                with self._jobs_lock:
                    target = self.active_jobs.get(job_id)
                if target is None:
                    break
                try:
                    target.put((source_index, block), timeout=0.05)
                    break
                except queue.Full:
                    continue

    def register_job(self) -> tuple[int, queue.Queue, str]:
        job_id = next(_job_ids)
        job_q: queue.Queue = queue.Queue(maxsize=32)
        cancel_path = os.path.join(self.cancel_dir, f'c_{job_id}')
        with self._jobs_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            self.active_jobs[job_id] = job_q
        return job_id, job_q, cancel_path

    def unregister_job(self, job_id: int, *, cancel_path: str | None = None, cancelled: bool = False):
        with self._jobs_lock:
            self.active_jobs.pop(job_id, None)
            if cancelled and cancel_path:
                self.cancel_files.add(cancel_path)
            idle = not self.active_jobs and not self.closed
        if cancelled and cancel_path:
            try:
                with open(cancel_path, 'wb'):
                    pass
            except OSError:
                pass
        if idle and WARM_POOL_IDLE_S > 0:
            self._schedule_idle_shutdown()

    def release_cancel_file(self, cancel_path: str):
        with self._jobs_lock:
            self.cancel_files.discard(cancel_path)
        try:
            os.unlink(cancel_path)
        except OSError:
            pass

    def _schedule_idle_shutdown(self):
        with self._jobs_lock:
            if self.active_jobs or self.closed:
                return
            if self._idle_timer is not None:
                self._idle_timer.cancel()
            timer = threading.Timer(WARM_POOL_IDLE_S, _shutdown_if_idle, args=(self,))
            timer.daemon = True
            timer.start()
            self._idle_timer = timer

    def shutdown(self):
        with self._jobs_lock:
            if self.closed:
                return
            self.closed = True
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            self.active_jobs.clear()
            cancel_files = list(self.cancel_files)
            self.cancel_files.clear()
        try:
            self.cancel.set()
            self.executor.shutdown(wait=True, cancel_futures=True)
        finally:
            try:
                self.messages.put_nowait(None)
            except Exception:
                pass
            self._router.join(timeout=2.0)
            try:
                self.messages.close()
            except Exception:
                pass
            for path in cancel_files:
                try:
                    os.unlink(path)
                except OSError:
                    pass
            try:
                os.rmdir(self.cancel_dir)
            except OSError:
                pass


def _shutdown_if_idle(pool: _WarmDecodePool):
    global _warm_pool
    with _warm_lock:
        if _warm_pool is not pool:
            return
        with pool._jobs_lock:
            if pool.active_jobs:
                return
        _warm_pool = None
    pool.shutdown()


def _shutdown_broken_pool(pool: _WarmDecodePool):
    global _warm_pool
    pool.broken = True
    with _warm_lock:
        if _warm_pool is pool:
            _warm_pool = None
    pool.shutdown()


def shutdown_warm_pool():
    """Shut down and reap any warm decode worker pool."""
    global _warm_pool
    with _warm_lock:
        pool = _warm_pool
        _warm_pool = None
    if pool is not None:
        pool.shutdown()


atexit.register(shutdown_warm_pool)


def _acquire_warm_job(workers: int, capacity):
    """Acquire a warm decode pool and atomically register a job on it, or return None."""
    global _warm_pool
    if (not USE_WARM_POOL or multiprocessing.get_context is not _REAL_GET_CONTEXT
            or os.environ.get('FIBERBROWSER_WARM_DECODE_POOL', '1') == '0'):
        return None
    target = max(int(workers), int(capacity) if capacity else 0)
    old_pool = None
    with _warm_lock:
        pool = _warm_pool
        if pool is not None and not pool.closed and not pool.broken:
            if pool.max_workers >= workers:
                job_id, job_q, cancel_path = pool.register_job()
                return pool, job_id, job_q, cancel_path
            with pool._jobs_lock:
                busy = bool(pool.active_jobs)
            if busy:
                return None  # active job on smaller pool: run this call ephemerally
            old_pool = pool
            _warm_pool = None
        elif pool is not None:
            old_pool = pool
            _warm_pool = None
    if old_pool is not None:
        old_pool.shutdown()
    created = _WarmDecodePool(target)
    with _warm_lock:
        if _warm_pool is None:
            _warm_pool = created
            job_id, job_q, cancel_path = created.register_job()
            return created, job_id, job_q, cancel_path
        existing = _warm_pool
        if not existing.closed and not existing.broken and existing.max_workers >= workers:
            job_id, job_q, cancel_path = existing.register_job()
        else:
            existing = None
    created.shutdown()
    return (existing, job_id, job_q, cancel_path) if existing is not None else None


def decode_bam_partition(path, chrom, start, end, options, partition):
    from services.packed_reads import packed_decode, decode_partition, packed_display
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.gc_tuning import configure_gc
    from services.read_binary import binary_read_context
    from services.background_work import configure_workers, configure_worker_threads, interactive_read
    from services.signal_evidence import signal_filters_for_request
    configure_gc()
    # Each process owns one decode partition; native pools must not multiply it.
    configure_workers(1, 1)
    configure_worker_threads()
    options = dict(options)
    indexed = packed_display.set(options.pop('_packed_display', False))
    filters = options.pop('_signal_filters', None)
    binary = binary_read_context.set(options.pop('_binary_transport', False))
    interactive = bool(options.pop('_interactive_read', False))
    mol_mem = options.pop('_molecule_memory_bytes', None)
    if mol_mem is not None:
        from services.sv_molecules import configure_molecule_memory_bytes
        configure_molecule_memory_bytes(mol_mem)
    if options.pop('_lift_columns', False):
        options['lift_columns'] = True
    # Only these read names (a first paint's drawn reads, services/first_paint.py): the server's explicit scope.
    only_ids = options.pop('_only_ids', None)
    # A named load's scope (read_endpoint.named_decode_scope): its aliases, and the decode passing over other names.
    raw_aliases = options.pop('_raw_aliases', None)
    exact_ids = options.pop('_exact_ids', True)
    named = options.pop('_named_decode', False)
    # The named records' seek points from the parent's region index (services/record_offsets).
    offsets = options.pop('_named_offsets', None)
    from services.read_sampling import Sampler, sampling, named_decode
    from contextlib import nullcontext
    scope = sampling(Sampler(1, only_ids=frozenset(only_ids), raw_aliases=frozenset(raw_aliases or ()),
                             exact_ids=bool(exact_ids))) if only_ids is not None else nullcontext()
    named_token = named_decode.set(bool(named))
    from services.record_offsets import named_record_offsets
    offsets_token = named_record_offsets.set(offsets if named else None)
    compact = packed_decode.set(True)
    part = decode_partition.set(partition)
    try:
        with signal_filters_for_request(filters), scope, (interactive_read(block_background=False) if interactive else nullcontext()):
            return build_compact_reads_from_bam(path, chrom, start, end, **options)
    finally:
        from services.bam_handles import discard_bam_handle
        discard_bam_handle(path)
        binary_read_context.reset(binary)
        named_decode.reset(named_token)
        named_record_offsets.reset(offsets_token)
        decode_partition.reset(part)
        packed_decode.reset(compact)
        packed_display.reset(indexed)


def parallel_bam_reads(path, chrom, start, end, options, workers, *, capacity=None, estimated_total=None):
    """Stream bounded batches; name partitions preserve duplicate occurrences.
    ``capacity``: run alongside other pools that name it, within that many workers in all."""
    return _parallel_jobs([(path, chrom, start, end, options, (i, workers), 0)
                           for i in range(workers)], workers, capacity=capacity, estimated_total=estimated_total)


def parallel_bam_files(paths, chrom, start, end, options, workers, *, retain_packed=False, estimated_total=None):
    """Decode pooled files together, retaining file order and physical duplicates."""
    return _parallel_jobs([(path, chrom, start, end, opt, (0, 1), index)
                           for index, (path, opt) in enumerate(zip(paths, options))],
                          min(workers, len(paths)), retain_packed=retain_packed, estimated_total=estimated_total)


def _gap_rule(options) -> dict:
    """The terminal-gap membership rule resolved here (the request's, else the load's geometry): a spawned worker has no
    request context (audit 63 B-3)."""
    if options.get('terminal_gap_rule') is not None:
        return {}
    from services.compact_read_loader import effective_terminal_gap_rule
    return {'terminal_gap_rule': effective_terminal_gap_rule(options.get('hide_terminal_gaps', True),
                                                             options.get('terminal_gap_threshold', 500))}


def _finished_display_block(part, finish):
    """A worker's display block ``(block, index, size)`` with ``finish`` run on its rows, re-indexed and re-encoded
    (the added layers enter the display index's geometry, as they do for a block built in this process)."""
    from services.packed_reads import ReadDisplayIndex, _encode_block, _iter_block
    from services.byte_cache import retained_size
    reads = list(_iter_block(part[0]))
    for read in reads:
        finish(read)
    return _encode_block(reads), ReadDisplayIndex(reads), retained_size(reads)


def _parallel_jobs(jobs, workers, *, retain_packed=False, capacity=None, estimated_total=None):
    from services.background_work import checkpoint, is_interactive_read
    from services.packed_reads import _iter_block
    from services.read_stream import decoded_read_sink
    from services.read_binary import binary_read_context
    from services.signal_evidence import active_signal_filters
    from services.server_activity import current_activity
    _act = current_activity()
    _est_total = int(estimated_total) if (estimated_total is not None and int(estimated_total) > 0) else None
    if _act is not None and _est_total is not None:
        _act.set_progress(0, _est_total, unit="reads", phase="decoding reads", force=True)
    stream = decoded_read_sink.get()
    retain_packed = retain_packed and stream is None
    from services.sv_molecules import current_molecule_memory_bytes
    shared = {
        '_binary_transport': binary_read_context.get(),
        '_signal_filters': active_signal_filters(),
        '_lift_columns': True,
        '_interactive_read': is_interactive_read(),
        '_molecule_memory_bytes': current_molecule_memory_bytes(),
    }
    if retain_packed:
        shared['_packed_display'] = True
    # The in-process steps of each source's rows (services/nuc/layers.worker_row_finisher): the nucleosome layers and
    # scalars this process computed live where only this process has them, never in a spawned worker.
    from services.nuc.layers import worker_row_finisher
    finishers = {}
    for path, chrom, start, end, options, partition, source in jobs:
        if source not in finishers:
            finishers[source] = worker_row_finisher(path, start, end, **options)
    _enter_pool(workers, capacity)
    warm = None
    job_id = None
    cancel_path = None
    messages = cancel = pool = None
    futures = ()
    cancelled = False
    broken = False
    try:
        acquired = _acquire_warm_job(workers, capacity)
        if acquired is not None:
            warm, job_id, inbox, cancel_path = acquired
            futures = [
                warm.executor.submit(
                    _stream_warm_partition, job_id, cancel_path,
                    path, chrom, start, end, {**options, **shared, **_gap_rule(options)},
                    partition, source,
                )
                for path, chrom, start, end, options, partition, source in jobs
            ]
        else:
            context = multiprocessing.get_context('spawn')
            messages = context.Queue(maxsize=64)
            cancel = context.Event()
            pool = ProcessPoolExecutor(max_workers=workers, mp_context=context,
                                       initializer=_initialize, initargs=(messages, cancel))
            inbox = messages
            futures = [pool.submit(_stream_partition, path, chrom, start, end, {**options, **shared, **_gap_rule(options)},
                                   partition, source)
                       for path, chrom, start, end, options, partition, source in jobs]
        reads = []
        parts = [[] for _ in jobs] if retain_packed else None
        received = 0
        while True:
            checkpoint()
            try:
                source, block = inbox.get(timeout=0.05)
            except queue.Empty:
                if all(f.done() for f in futures):
                    completed = [f.result() for f in futures]
                    expected = sum(count for count, _ in completed)
                    if received == expected:
                        checkpoint()
                        from services.signal_windows import SignalWindow
                        part_groups = {}
                        for _, windows in completed:
                            for window in windows:
                                if getattr(window, 'partition', None) is None:
                                    window.publish()
                                else:
                                    pkey = (window.identity, window.chrom, window.start, window.end,
                                            window.regions, window.partition[1])
                                    part_groups.setdefault(pkey, []).append(window)
                        for group in part_groups.values():
                            merged = SignalWindow.merge_partitions(group)
                            if merged is not None:
                                merged.publish()
                        break
                continue
            finish = finishers.get(source)
            if retain_packed:
                if finish is not None:
                    block = _finished_display_block(block, finish)
                parts[source].append(block)
                received += len(block[1].bounds)
                if _act is not None:
                    _act.set_progress(received, _est_total if (_est_total and received <= _est_total) else None,
                                      unit="reads", phase="decoding reads")
                continue
            for read in _iter_block(block):
                if finish is not None:
                    finish(read)
                read['_fiberbrowser_source_file'] = source
                reads.append(read)
                if stream is not None:
                    stream.append(read)
                received += 1
            if _act is not None:
                _act.set_progress(received, _est_total if (_est_total and received <= _est_total) else None,
                                  unit="reads", phase="decoding reads")
        if retain_packed:
            from services.packed_reads import PackedReads
            return PackedReads.from_display_blocks(part for source in parts for part in source)
        reads.sort(key=lambda read: (read.pop('_fiberbrowser_source_file'), read.pop('_fiberbrowser_source_order')))
        return reads
    except BaseException as exc:
        from concurrent.futures.process import BrokenProcessPool
        from services.background_work import Cancelled
        if isinstance(exc, Cancelled):
            cancelled = True
        if isinstance(exc, BrokenProcessPool):
            broken = True
        raise
    finally:
        try:
            if warm is not None:
                for f in futures:
                    f.cancel()
                warm.unregister_job(job_id, cancel_path=cancel_path, cancelled=cancelled)
                if cancelled and cancel_path:
                    if not futures:
                        warm.release_cancel_file(cancel_path)
                    else:
                        rem_lock = threading.Lock()
                        remaining = [len(futures)]
                        _warm_ref = warm
                        _cpath = cancel_path

                        def _on_cancelled_future_done(_fut):
                            with rem_lock:
                                remaining[0] -= 1
                                last = remaining[0] == 0
                            if last:
                                _warm_ref.release_cancel_file(_cpath)

                        for f in futures:
                            f.add_done_callback(_on_cancelled_future_done)
                if broken:
                    _shutdown_broken_pool(warm)
                elif cancelled:
                    _shutdown_if_idle(warm)
            else:
                if cancel is not None:
                    cancel.set()
                if pool is not None:
                    pool.shutdown(wait=True, cancel_futures=True)
        finally:
            try:
                if messages is not None:
                    messages.close()
            finally:
                _leave_pool(workers, capacity)
