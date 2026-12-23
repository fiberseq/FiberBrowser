"""Independent BAM tag decoding into compact blocks on worker processes."""
from __future__ import annotations

import multiprocessing
import queue
import threading
from concurrent.futures import ProcessPoolExecutor

_messages = None
_cancel = None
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


def decode_bam_partition(path, chrom, start, end, options, partition):
    from services.packed_reads import packed_decode, decode_partition, packed_display
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.gc_tuning import configure_gc
    from services.read_binary import binary_read_context
    from services.background_work import configure_workers, configure_worker_threads
    from services.signal_evidence import signal_filters_for_request
    configure_gc()
    # Each process owns one decode partition; native pools must not multiply it.
    configure_workers(1, 1)
    configure_worker_threads()
    options = dict(options)
    indexed = packed_display.set(options.pop('_packed_display', False))
    filters = options.pop('_signal_filters', None)
    binary = binary_read_context.set(options.pop('_binary_transport', False))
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
        with signal_filters_for_request(filters), scope:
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
    from services.background_work import checkpoint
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
    shared = {'_binary_transport': binary_read_context.get(), '_signal_filters': active_signal_filters()}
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
    messages = cancel = pool = None
    try:
        context = multiprocessing.get_context('spawn')
        messages = context.Queue(maxsize=4)
        cancel = context.Event()
        pool = ProcessPoolExecutor(max_workers=workers, mp_context=context,
                                   initializer=_initialize, initargs=(messages, cancel))
        futures = [pool.submit(_stream_partition, path, chrom, start, end, {**options, **shared, **_gap_rule(options)},
                               partition, source)
                   for path, chrom, start, end, options, partition, source in jobs]
        reads = []
        parts = [[] for _ in jobs] if retain_packed else None
        received = 0
        while True:
            checkpoint()
            try:
                source, block = messages.get(timeout=0.05)
            except queue.Empty:
                if all(f.done() for f in futures):
                    completed = [f.result() for f in futures]
                    expected = sum(count for count, _ in completed)
                    if received == expected:
                        checkpoint()
                        is_partitioned_single_file = len(jobs) > 1 and all(
                            j[5] is not None and j[5][1] == len(jobs) for j in jobs
                        )
                        if is_partitioned_single_file:
                            if all(len(windows) == 1 for _, windows in completed):
                                signal_parts = [windows[0] for _, windows in completed]
                                from services.signal_windows import SignalWindow
                                merged = SignalWindow.combine(signal_parts)
                                if merged is not None:
                                    merged.publish()
                        else:
                            for _, windows in completed:
                                for window in windows:
                                    window.publish()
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
    finally:
        try:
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
