"""Lossless, bounded-block storage for completed read cohorts."""
from __future__ import annotations

import array
import pickle
import zlib
from bisect import bisect_right
from collections.abc import Sequence
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import threading
import numpy as np
from services.background_work import checkpoint
from services.read_columns import IntColumn
from contextlib import contextmanager
from contextvars import ContextVar

packed_decode = ContextVar('packed_decode', default=False)
decode_partition = ContextVar('decode_partition', default=None)
packed_block_sink = ContextVar('packed_block_sink', default=None)
packed_display = ContextVar('packed_display', default=False)
bounded_analysis = ContextVar('bounded_analysis', default=False)


# Keep 256-row worker messages while decoding selected rows in smaller frames.
_READ_CHUNK_ROWS = 16
# Uncompressed pickle sentinel for local worker IPC when blocks are unpacked immediately (not retained).
_RAW_BLOCK_TAG = "__fb_raw_block__"
_METADATA_KEYS = (
    'id', 'analysis_id', 'library_id', 'record_sha256', 'alignment_occurrence',
    'live_lift', 'reference_start', 'reference_end', 'alignment_spans', 'sv',
    'sv_evidence', 'aligned_blocks', 'sv_segments', 'sequence_span', 'sv_alignments', 'supplementary',
    'file_chrom', 'meta', 'source_id',
)


def _encode_block(reads):
    return tuple(zlib.compress(pickle.dumps(reads[i:i + _READ_CHUNK_ROWS], protocol=5), 1)
                 for i in range(0, len(reads), _READ_CHUNK_ROWS))


def _encode_blocks_parallel(reads, block_size: int):
    """Encode blocks, overlapping GIL-releasing zlib compression across threads for large cohorts."""
    n = len(reads)
    if n < block_size * 8:
        blocks = []
        for i in range(0, n, block_size):
            checkpoint()
            blocks.append(_encode_block(reads[i:i + block_size]))
        return tuple(blocks)
    compress = zlib.compress

    def _compress_block(raw_parts):
        return tuple(compress(part, 1) for part in raw_parts)

    # Overlap GIL-releasing zlib compression with main-thread pickling using a bounded
    # in-flight window so cancellation stops promptly without draining queued blocks.
    from collections import deque
    from concurrent.futures import TimeoutError as FuturesTimeoutError

    max_workers = 4
    max_in_flight = max_workers + 2
    blocks = []
    in_flight = deque()
    pool = ThreadPoolExecutor(max_workers=max_workers)

    def _drain_one():
        fut = in_flight.popleft()
        while True:
            checkpoint()
            try:
                blocks.append(fut.result(timeout=0.05))
                return
            except FuturesTimeoutError:
                continue

    try:
        for i in range(0, n, block_size):
            checkpoint()
            while len(in_flight) >= max_in_flight:
                _drain_one()
            chunk_end = min(i + block_size, n)
            raw_parts = tuple(
                pickle.dumps(reads[j:min(j + _READ_CHUNK_ROWS, chunk_end)], protocol=5)
                for j in range(i, chunk_end, _READ_CHUNK_ROWS)
            )
            in_flight.append(pool.submit(_compress_block, raw_parts))
        while in_flight:
            _drain_one()
    except BaseException:
        for fut in in_flight:
            fut.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)
    return tuple(blocks)


def _iter_block(block):
    if isinstance(block, tuple) and len(block) == 2 and block[0] == _RAW_BLOCK_TAG:
        yield from pickle.loads(block[1])
        return
    for part in block if isinstance(block, tuple) else (block,):
        yield from pickle.loads(zlib.decompress(part))


def _block_bytes(block):
    return (sum(len(part) + 64 for part in block) + 64
            if isinstance(block, tuple) else len(block) + 64)


def read_geometry_groups(read):
    """A compact read's geometry by group: its own intervals, its FIRE calls and each annotation layer's."""
    yield 'intervals', read.get('intervals') or []
    yield 'fire', read.get('fire') or []
    if 'live_lift' in read:
        # A live-lift row's body segments and badges (services/lift/reads.geometry_intervals).
        from services.lift.reads import geometry_intervals
        yield 'live_lift', geometry_intervals(read)
    for name, layer in (read.get('layers') or {}).items():
        yield name, (layer.get('intervals') or []) if isinstance(layer, dict) else []


def compact_read_bounds(read, viewport_start=None, viewport_end=None, include=None):
    """Extent of the stored geometry, including layer-only molecules.

    ``include`` (group name -> bool, see read_geometry_groups): only the groups a request shows count. A broad
    load cached for more layers (FIRE, MSPs) is reused for fewer; its reads must not be longer there than in a
    load of just those layers, or the display picks another sample of the same view (3.0.0 audit LOW-2).
    """
    lo = hi = None
    for name, group in read_geometry_groups(read):
        if include is not None and not include(name):
            continue
        if not group:
            continue
        if type(group) is IntColumn and group.width is not None and group.width >= 2:
            # Read row format 2: the same extent from the column's array.
            arr = group.array
            starts, ends = arr[:, 0], arr[:, 1]
            a, b = int(starts.min()), int(ends.max())
            if viewport_start is not None:
                if b <= viewport_start or a >= viewport_end:
                    continue
                if a < viewport_start or b > viewport_end:
                    keep = (ends > viewport_start) & (starts < viewport_end)
                    if not keep.any():
                        continue
                    a, b = int(starts[keep].min()), int(ends[keep].max())
            if lo is None or a < lo:
                lo = a
            if hi is None or b > hi:
                hi = b
            continue
        if viewport_start is None:
            for interval in group:
                if len(interval) < 2:
                    continue
                start = interval[0]
                end = interval[1]
                if type(start) is not int:
                    start = int(start)
                if type(end) is not int:
                    end = int(end)
                if lo is None or start < lo:
                    lo = start
                if hi is None or end > hi:
                    hi = end
        else:
            for interval in group:
                if len(interval) < 2:
                    continue
                start = interval[0]
                end = interval[1]
                if type(start) is not int:
                    start = int(start)
                if type(end) is not int:
                    end = int(end)
                if end <= viewport_start or start >= viewport_end:
                    continue
                if lo is None or start < lo:
                    lo = start
                if hi is None or end > hi:
                    hi = end
    return None if lo is None else (lo, hi)


def _positive_spans(group):
    """``(start, end)`` of a group's non-empty intervals, sorted."""
    if type(group) is IntColumn and group.width is not None and group.width >= 2:
        arr = group.array
        keep = arr[:, 1] > arr[:, 0]
        starts, ends = arr[keep, 0], arr[keep, 1]
        order = np.lexsort((ends, starts))
        return list(zip(starts[order].tolist(), ends[order].tolist()))
    return sorted((int(iv[0]), int(iv[1])) for iv in group if len(iv) >= 2 and iv[1] > iv[0])


def _merge_sorted(intervals):
    merged = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _merge_group_spans(group):
    """Merged ``(start, end)`` spans of one geometry group's positive intervals, or None if empty.

    Uses a single-pass inline merge when the group is already sorted by start (the standard loader output),
    falling back to ``sorted`` + ``_merge_sorted`` for unsorted inputs or ``IntColumn`` arrays."""
    if not group:
        return None
    if type(group) is IntColumn and group.width is not None and group.width >= 2:
        arr = group.array
        n = arr.shape[0]
        if n == 0:
            return None
        if n == 1:
            s0 = int(arr[0, 0])
            e0 = int(arr[0, 1])
            return ((s0, e0),) if e0 > s0 else None
        merged = None
        prev_s = None
        cur_s = cur_e = 0
        for s, e in arr[:, :2].tolist():
            if e <= s:
                continue
            if prev_s is None:
                prev_s = cur_s = s
                cur_e = e
            elif s >= prev_s:
                prev_s = s
                if s <= cur_e:
                    if e > cur_e:
                        cur_e = e
                else:
                    if merged is None:
                        merged = [(cur_s, cur_e)]
                    else:
                        merged.append((cur_s, cur_e))
                    cur_s, cur_e = s, e
            else:
                own = _positive_spans(group)
                return tuple((a, b) for a, b in _merge_sorted(own)) if own else None
        if prev_s is None:
            return None
        if merged is None:
            return ((cur_s, cur_e),)
        merged.append((cur_s, cur_e))
        return tuple(merged)
    merged = None
    prev_s = None
    cur_s = cur_e = 0
    for iv in group:
        if len(iv) < 2:
            continue
        s = iv[0]
        e = iv[1]
        if type(s) is not int:
            s = int(s)
        if type(e) is not int:
            e = int(e)
        if e <= s:
            continue
        if prev_s is None:
            prev_s = cur_s = s
            cur_e = e
        elif s >= prev_s:
            prev_s = s
            if s <= cur_e:
                if e > cur_e:
                    cur_e = e
            else:
                if merged is None:
                    merged = [(cur_s, cur_e)]
                else:
                    merged.append((cur_s, cur_e))
                cur_s, cur_e = s, e
        else:
            own = _positive_spans(group)
            return tuple((a, b) for a, b in _merge_sorted(own)) if own else None
    if prev_s is None:
        return None
    if merged is None:
        return ((cur_s, cur_e),)
    merged.append((cur_s, cur_e))
    return merged


def _read_bounds_array(reads):
    # An empty row never overlaps, including windows with negative offsets.
    empty = (np.iinfo(np.int64).max, np.iinfo(np.int64).min)
    bounds = []
    for index, read in enumerate(reads):
        if not index & 255:
            checkpoint()
        bounds.append(compact_read_bounds(read) or empty)
    return np.asarray(bounds, dtype=np.int64).reshape(-1, 2)


@contextmanager
def bounded_read_analysis():
    """Keep decoded evidence in blocks throughout an uncapped analysis load."""
    mode = bounded_analysis.set(True)
    decode = packed_decode.set(True)
    try:
        yield
    finally:
        packed_decode.reset(decode)
        bounded_analysis.reset(mode)


class PackedReads(Sequence):
    """Keep evidence in compressed blocks; expand only blocks being visited.

    These bytes are made and consumed inside the process, never from a file or
    a request. All metadata and numeric precision survive cache round trips.
    """
    block_size = 256
    selection_bytes = 64 * 1024 ** 2

    def __init__(self, reads, *, display_index=True, parallel=True):
        self._length = len(reads)
        # Index while these dictionaries are already decoded. A pan must not
        # decompress the entire neighborhood to discover its overlapping rows.
        self._display_index = ReadDisplayIndex(reads) if display_index else None
        self._bounds = self._display_index.bounds if display_index else _read_bounds_array(reads)
        self._read_ids = None if display_index else tuple(str(r.get("analysis_id") or r.get("id", "")) for r in reads)
        self._qnames = None if display_index else tuple(str(r.get("id", "")) for r in reads)
        if parallel:
            self._blocks = _encode_blocks_parallel(reads, self.block_size)
        else:
            self._blocks = tuple(
                _encode_block(reads[i:i + self.block_size])
                for i in range(0, len(reads), self.block_size)
            )
        self._lock = threading.RLock()
        self._decoded = OrderedDict()
        from services.byte_cache import ByteCache, retained_size
        self._selection_budget = min(self.selection_bytes, retained_size(reads) // 8) if display_index else 0
        self._selected = ByteCache(self._selection_budget)
        self.retained_bytes = sum(_block_bytes(block) for block in self._blocks) + self._bounds.nbytes + 256
        from services.byte_cache import retained_size
        # A decoded block's retention, from at most five evenly spaced blocks:
        # each estimate already samples 64 rows, and walking every block cost
        # as much as encoding them.
        block_starts = range(0, len(reads), self.block_size)
        if len(block_starts) > 5:
            block_starts = sorted({block_starts[k * (len(block_starts) - 1) // 4] for k in range(5)})
        self.retained_bytes += max((retained_size(reads[i:i + self.block_size])
                                   for i in block_starts), default=0)
        if self._display_index is not None:
            self.retained_bytes += self._display_index.retained_bytes
        self.retained_bytes += self._selection_budget + retained_size((self._read_ids, self._qnames))
        # Sampled loads also carry the extents of unparsed alignments.
        for name in ('sample_level', 'sampling_estimated', 'skipped_starts', 'skipped_ends', 'kept_starts', 'kept_ends'):
            if hasattr(reads, name):
                value = getattr(reads, name)
                setattr(self, name, value)
                self.retained_bytes += getattr(value, 'nbytes', 32)

    def __len__(self):
        return self._length

    @classmethod
    def from_display_blocks(cls, parts):
        """Retain complete, ordered worker blocks without expanding their reads.

        File boundaries can leave short blocks, so offsets are explicit. The
        display index and expansion reserve were built beside the decoded rows
        in the worker, before those rows were released.
        """
        blocks, ends, indexes = [], [], []
        total = expanded = reserve = 0
        for block, index, size in parts:
            checkpoint()
            total += len(index.bounds)
            ends.append(total)
            blocks.append(block)
            indexes.append(index)
            expanded += size
            reserve = max(reserve, size)
        index = ReadDisplayIndex.combine(indexes)
        budget = min(cls.selection_bytes, expanded // 8)
        offsets = np.asarray(ends, dtype=np.int64)
        result = cls.__new__(cls)
        result.__setstate__({'_blocks': tuple(blocks), '_block_ends': offsets,
            '_length': total, '_display_index': index, '_bounds': index.bounds,
            '_selection_budget': budget,
            'retained_bytes': sum(_block_bytes(block) for block in blocks) + offsets.nbytes
                + index.bounds.nbytes + index.retained_bytes + reserve + budget + 256})
        return result

    def _block_offset(self, index):
        ends = getattr(self, '_block_ends', None)
        if ends is None:
            return divmod(index, self.block_size)
        block = bisect_right(ends, index)
        return block, index - (int(ends[block - 1]) if block else 0)

    def __getstate__(self):
        return {k: v for k, v in vars(self).items() if k not in ('_lock', '_decoded', '_selected')}

    def __setstate__(self, state):
        vars(self).update(state)
        self._lock = threading.RLock()
        self._decoded = OrderedDict()
        from services.byte_cache import ByteCache
        self._selected = ByteCache(getattr(self, '_selection_budget', 0))

    def __iter__(self):
        for block in self._blocks:
            checkpoint()
            yield from _iter_block(block)

    def read_ids(self):
        index = getattr(self, '_display_index', None)
        if index is not None:
            return (str(row.get('analysis_id') or row.get('id', '')) for row in index.metadata)
        ids = getattr(self, '_read_ids', None)
        # Legacy in-process objects without metadata still remain readable.
        return iter(ids) if ids is not None else (str(r.get('analysis_id') or r.get('id', '')) for r in self)

    def selected(self, ids, *, aliases=False):
        """Expand selected frames only, keeping every physical duplicate in order."""
        from services.read_selection import base_read_id, ordinary_filter_aliases, read_id_keys
        wanted = set(ids)
        raw_aliases = ordinary_filter_aliases(wanted) if aliases else set()
        index = getattr(self, '_display_index', None)
        qnames = getattr(self, '_qnames', None)
        if index is not None:
            identities = (read_id_keys(row) for row in index.metadata)
        elif qnames is not None:
            from services.lift.cohort import record_key
            identities = ({cohort, name} | ({rk} if (rk := record_key(cohort)) else set()) for cohort, name in zip(self.read_ids(), qnames))
        else:
            # Older in-process objects have only one indexed identity.
            identities = (read_id_keys(row) for row in self)
        indices = []
        for i, keys in enumerate(identities):
            if not i & 255:
                checkpoint()
            if (
                any(key in wanted or key in raw_aliases or base_read_id(key) in wanted for key in keys)
                if aliases else bool(keys & wanted)
            ):
                indices.append(i)
        return self.take(indices).values()

    def overlapping(self, start, end):
        """Decode only intersecting blocks, preserving original molecule order."""
        bounds = getattr(self, '_bounds', None)
        if bounds is None:
            # Compatibility with an older in-process packed cohort.
            with self._lock:
                if getattr(self, '_bounds', None) is None:
                    self._bounds = _read_bounds_array(self)
                    self.retained_bytes += self._bounds.nbytes
                bounds = self._bounds
        indices = np.flatnonzero((bounds[:, 0] < end) & (bounds[:, 1] > start))
        block_index, block = -1, None
        for index in indices:
            index = int(index)
            next_block, offset = self._block_offset(index)
            if next_block != block_index:
                checkpoint()
                block_index = next_block
                block = self._get_block(block_index)
            yield index, block[offset], int(bounds[index, 0]), int(bounds[index, 1])

    def _get_block(self, block_index):
        with self._lock:
            block = self._decoded.get(block_index)
            if block is None:
                block = list(_iter_block(self._blocks[block_index]))
                self._decoded.clear()
                self._decoded[block_index] = block
            return block

    def _get_chunk(self, block_index, offset):
        encoded = self._blocks[block_index]
        if not isinstance(encoded, tuple):
            return self._get_block(block_index), offset
        chunk_index, inner = divmod(offset, _READ_CHUNK_ROWS)
        key = (block_index, chunk_index)
        checkpoint()
        with self._lock:
            if block_index in self._decoded:
                return self._decoded[block_index], offset
            chunk = self._decoded.get(key)
            if chunk is None:
                chunk = pickle.loads(zlib.decompress(encoded[chunk_index]))
                self._decoded.clear()
                self._decoded[key] = chunk
            return chunk, inner

    def seed_selected(self, raw_reads, indices) -> None:
        """Pre-populate the bounded selection cache from raw rows before releasing them."""
        if not self._selection_budget or not indices:
            return
        n = len(raw_reads)
        with self._lock:
            for idx in indices:
                if 0 <= idx < n:
                    self._selected[idx] = raw_reads[idx]

    def take(self, indices):
        """Expand only frames containing selected rows and retain those rows."""
        result = {}
        for index in sorted(set(indices)):
            retained = self._selected.get(index)
            if retained is not None:
                self._selected.move_to_end(index)
                result[index] = retained
                continue
            block_index, offset = self._block_offset(index)
            chunk, inner = self._get_chunk(block_index, offset)
            result[index] = chunk[inner]
            self._selected[index] = chunk[inner]
        return result

    def __getitem__(self, index):
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(self._length))]
        if index < 0:
            index += self._length
        if not 0 <= index < self._length:
            raise IndexError(index)
        block_index, offset = self._block_offset(index)
        chunk, inner = self._get_chunk(block_index, offset)
        return chunk[inner]


def pack_reads(reads, *, display_index=True, parallel=True):
    """Small samples stay as objects; deep completed cohorts use compact blocks."""
    if isinstance(reads, PackedReads) or len(reads) < 4096:
        return reads
    return PackedReads(reads, display_index=display_index, parallel=parallel)


class ReadDisplayIndex:
    """Retain visible extents and SV evidence without expanding annotation blocks.

    Disjoint extents stay disjoint: a deletion or a distant annotation must not
    create a row in an empty view. Merging touching intervals preserves clipped
    coverage and spanning, the only geometry used to choose display rows.
    """
    def __init__(self, reads):
        seg_buf = array.array('q')
        gseg_buf = array.array('q')
        bounds_buf = array.array('q')
        metadata = []
        group_names: dict[str, int] = {}
        split_off_anchor = []
        has_nested_primary = False
        has_signal = False
        empty_lo = int(np.iinfo(np.int64).max)
        empty_hi = int(np.iinfo(np.int64).min)
        seg_append = seg_buf.append
        gseg_append = gseg_buf.append
        bounds_append = bounds_buf.append
        meta_append = metadata.append
        gnames_setdefault = group_names.setdefault
        for index, read in enumerate(reads):
            if not index & 255:
                checkpoint()
            raw_primary = read.get('intervals') or []
            if not has_nested_primary and len(raw_primary) > 1:
                if type(raw_primary) is IntColumn and raw_primary.width is not None and raw_primary.width >= 2:
                    arr = raw_primary.array
                    pos_ends = arr[arr[:, 1] > arr[:, 0], 1]
                    if len(pos_ends) > 1 and bool(np.any(pos_ends[1:] < pos_ends[:-1])):
                        has_nested_primary = True
                else:
                    prev_end = None
                    for iv in raw_primary:
                        if len(iv) >= 2 and iv[1] > iv[0]:
                            end_val = int(iv[1])
                            if prev_end is not None and end_val < prev_end:
                                has_nested_primary = True
                                break
                            prev_end = end_val
            if "signal" in read:
                has_signal = True
            cover_s = cover_e = None
            extra = None
            has_any = False
            for name, group in read_geometry_groups(read):
                g_merged = _merge_group_spans(group)
                if not g_merged:
                    continue
                gid = gnames_setdefault(name, len(group_names))
                for start, end in g_merged:
                    gseg_append(index)
                    gseg_append(start)
                    gseg_append(end)
                    gseg_append(gid)
                if not has_any:
                    has_any = True
                    if len(g_merged) == 1:
                        cover_s, cover_e = g_merged[0]
                    else:
                        extra = list(g_merged)
                elif extra is not None:
                    extra.extend(g_merged)
                else:
                    for start, end in g_merged:
                        if extra is not None:
                            extra.append((start, end))
                        elif start >= cover_s and end <= cover_e:
                            continue
                        elif start <= cover_e and end >= cover_s:
                            if start < cover_s:
                                cover_s = start
                            if end > cover_e:
                                cover_e = end
                        else:
                            extra = [(cover_s, cover_e), (start, end)]
            if not has_any:
                bounds_append(empty_lo)
                bounds_append(empty_hi)
            elif extra is None:
                seg_append(index)
                seg_append(cover_s)
                seg_append(cover_e)
                bounds_append(cover_s)
                bounds_append(cover_e)
            else:
                extra.sort()
                merged = _merge_sorted(extra)
                for start, end in merged:
                    seg_append(index)
                    seg_append(start)
                    seg_append(end)
                bounds_append(merged[0][0])
                bounds_append(merged[-1][1])
            sv_alns = read.get('sv_alignments') or ()
            if len(sv_alns) > 1:
                rs, re_ = read.get('reference_start'), read.get('reference_end')
                for aln in sv_alns:
                    as_, ae_ = aln.get('reference_start'), aln.get('reference_end')
                    if isinstance(as_, int) and isinstance(ae_, int) and ae_ > as_:
                        if not (isinstance(rs, int) and isinstance(re_, int) and as_ == rs and ae_ == re_):
                            split_off_anchor.append((index, as_, ae_))
            meta_append({key: read[key] for key in _METADATA_KEYS if key in read})
        self.segments = np.frombuffer(seg_buf, dtype=np.int64).reshape(-1, 3).copy()
        # The same geometry per group (merged within it), for a request showing only some (see overlapping).
        self.group_segments = np.frombuffer(gseg_buf, dtype=np.int64).reshape(-1, 4).copy()
        self.group_names = group_names
        self.bounds = np.frombuffer(bounds_buf, dtype=np.int64).reshape(-1, 2).copy()
        self.metadata = metadata
        self.has_nested_primary = has_nested_primary
        self.split_off_anchor = np.asarray(split_off_anchor, dtype=np.int64).reshape(-1, 3)
        self.has_signal_annotations = has_signal
        from services.byte_cache import retained_size
        self.retained_bytes = (
            self.segments.nbytes + self.group_segments.nbytes + self.split_off_anchor.nbytes
            + retained_size(metadata) + 256
        )

    @classmethod
    def combine(cls, indexes):
        result = cls.__new__(cls)
        segments, bounds, metadata, group_segments, split_off_anchor = [], [], [], [], []
        group_names: dict[str, int] = {}
        grouped = all(getattr(index, 'group_names', None) is not None for index in indexes)
        has_nested_primary = False
        offset = 0
        for index in indexes:
            checkpoint()
            if getattr(index, 'has_nested_primary', False):
                has_nested_primary = True
            shifted = index.segments.copy()
            shifted[:, 0] += offset
            segments.append(shifted)
            if grouped:
                part = index.group_segments.copy()
                part[:, 0] += offset
                if len(part):
                    remap = np.zeros(max(index.group_names.values()) + 1, dtype=np.int64)
                    for name, gid in index.group_names.items():
                        remap[gid] = group_names.setdefault(name, len(group_names))
                    part[:, 3] = remap[part[:, 3]]
                group_segments.append(part)
            off = getattr(index, 'split_off_anchor', None)
            if off is not None and len(off):
                off_shifted = off.copy()
                off_shifted[:, 0] += offset
                split_off_anchor.append(off_shifted)
            bounds.append(index.bounds)
            metadata.extend(index.metadata)
            offset += len(index.bounds)
        result.segments = np.concatenate(segments) if segments else np.empty((0, 3), dtype=np.int64)
        result.group_segments = (np.concatenate(group_segments) if group_segments else np.empty((0, 4), dtype=np.int64)) \
            if grouped else None
        result.group_names = group_names if grouped else None
        result.bounds = np.concatenate(bounds) if bounds else np.empty((0, 2), dtype=np.int64)
        result.metadata = metadata
        result.has_nested_primary = has_nested_primary
        result.split_off_anchor = (
            np.concatenate(split_off_anchor) if split_off_anchor else np.empty((0, 3), dtype=np.int64)
        )
        result.has_signal_annotations = any(getattr(index, 'has_signal_annotations', False) for index in indexes)
        from services.byte_cache import retained_size
        result.retained_bytes = (
            result.segments.nbytes + result.split_off_anchor.nbytes + retained_size(metadata) + 256
            + (result.group_segments.nbytes if grouped else 0)
        )
        return result

    def _segments_for(self, include):
        """The merged segments of the groups ``include`` admits (all groups: the stored merge)."""
        names = getattr(self, 'group_names', None)
        if include is None or names is None:
            return self.segments
        allowed = tuple(sorted(gid for name, gid in names.items() if include(name)))
        if len(allowed) == len(names):
            return self.segments
        cache = self.__dict__.setdefault('_segments_cache', {})
        cached = cache.get(allowed)
        if cached is not None:
            return cached
        rows = self.group_segments[np.isin(self.group_segments[:, 3], allowed)]
        if not len(rows):
            result = np.empty((0, 3), dtype=np.int64)
            cache[allowed] = result
            return result
        rows = rows[np.lexsort((rows[:, 1], rows[:, 0]))]
        owner, starts, ends = rows[:, 0], rows[:, 1], rows[:, 2]
        # Merge touching intervals within each read, as the stored merge does: a run continues while its next start
        # is at most the run's furthest end (each read's coordinates shifted apart so runs never cross reads).
        shift = owner << 34
        reach = np.maximum.accumulate(ends + shift)
        new_run = np.ones(len(rows), dtype=bool)
        new_run[1:] = (starts[1:] + shift[1:]) > reach[:-1]
        first = np.flatnonzero(new_run)
        result = np.stack([owner[first], starts[first], np.maximum.reduceat(ends, first)], axis=1)
        # Keep the lazy group-subset cache tightly bounded (at most 2 subsets).
        if len(cache) >= 2:
            cache.pop(next(iter(cache)), None)
        cache[allowed] = result
        return result

    def _primary_rows(self):
        """Cached primary ('intervals') rows from group_segments."""
        cached = self.__dict__.get('_primary_rows_cache')
        if cached is not None:
            return cached
        names = getattr(self, 'group_names', None)
        if names is None or 'intervals' not in names or self.group_segments is None or not len(self.group_segments):
            rows = np.empty((0, 3), dtype=np.int64)
        else:
            prim_gid = names['intervals']
            rows = self.group_segments[self.group_segments[:, 3] == prim_gid][:, :3]
        self._primary_rows_cache = rows
        return rows

    def overlapping(self, start, end, include=None):
        """Reads with geometry in [start, end), with that geometry's extent (``include``: the groups that count)."""
        segments = self._segments_for(include)
        selected = segments[(segments[:, 1] < end) & (segments[:, 2] > start)]
        if not len(selected):
            return
        owners, first = np.unique(selected[:, 0], return_index=True)
        starts = np.minimum.reduceat(selected[:, 1], first)
        ends = np.maximum.reduceat(selected[:, 2], first)
        for index, left, right in zip(owners, starts, ends):
            index = int(index)
            yield index, self.metadata[index], int(left), int(right)

    def overlapping_bounds(self, start: int, end: int, include=None):
        """Vectorized overlapping extents for visible groups and primary intervals.

        Returns ``(owners, vis_lo, vis_hi, prim_lo, prim_hi, has_primary)`` arrays
        in ascending source row-index order so callers can compute exact display
        sort keys, body overlaps, and spanning counts without decompressing rows.
        """
        segments = self._segments_for(include)
        selected = segments[(segments[:, 1] < end) & (segments[:, 2] > start)]
        if not len(selected):
            empty = np.empty(0, dtype=np.int64)
            return empty, empty, empty, empty, empty, np.empty(0, dtype=bool)
        owners, first = np.unique(selected[:, 0], return_index=True)
        vis_lo = np.minimum.reduceat(selected[:, 1], first)
        vis_hi = np.maximum.reduceat(selected[:, 2], first)
        prim_lo = vis_lo.copy()
        prim_hi = vis_hi.copy()
        has_primary = np.zeros(len(owners), dtype=bool)
        prim_all = self._primary_rows()
        if len(prim_all):
            p_rows = prim_all[(prim_all[:, 1] < end) & (prim_all[:, 2] > start)]
            if len(p_rows):
                p_owners, p_first = np.unique(p_rows[:, 0], return_index=True)
                p_lo = np.minimum.reduceat(p_rows[:, 1], p_first)
                p_hi = np.maximum.reduceat(p_rows[:, 2], p_first)
                pos = np.searchsorted(owners, p_owners)
                valid = (pos < len(owners)) & (owners[np.minimum(pos, len(owners) - 1)] == p_owners)
                if np.any(valid):
                    vpos = pos[valid]
                    prim_lo[vpos] = p_lo[valid]
                    prim_hi[vpos] = p_hi[valid]
                    has_primary[vpos] = True
        return owners, vis_lo, vis_hi, prim_lo, prim_hi, has_primary


class PackedReadBuilder:
    """Decode a batch, pack it, and release its Python read dictionaries."""
    def __init__(self):
        self.blocks = []
        self.pending = []
        self.count = 0
        self.expanded_reserve = 0
        self.bounds = []
        self.read_ids = []
        self.qnames = []

    def append(self, read):
        self.pending.append(read)
        self.count += 1
        if len(self.pending) == PackedReads.block_size:
            self.flush()

    def __len__(self):
        return self.count

    def flush(self):
        if self.pending:
            sink = packed_block_sink.get()
            display = packed_display.get()
            if sink is not None and not display:
                # Worker streaming to parent for immediate unpack: skip bounds/retained_size/zlib overhead.
                sink((_RAW_BLOCK_TAG, pickle.dumps(self.pending, protocol=5)))
                self.pending.clear()
                return
            self.read_ids.extend(str(r.get("analysis_id") or r.get("id", "")) for r in self.pending)
            self.qnames.extend(str(r.get("id", "")) for r in self.pending)
            if display:
                # Whole-file blocks already arrive in physical record order.
                # The hash-partitioned analysis path still keeps its sort key.
                for read in self.pending:
                    read.pop('_fiberbrowser_source_order', None)
                index = ReadDisplayIndex(self.pending)
                self.bounds.append(index.bounds)
            else:
                self.bounds.append(_read_bounds_array(self.pending))
            from services.byte_cache import retained_size
            size = retained_size(self.pending)
            self.expanded_reserve = max(self.expanded_reserve, size)
            block = _encode_block(self.pending)
            if sink is not None:
                sink((block, index, size) if display else block)
            else:
                self.blocks.append(block)
            self.pending.clear()

    def finish(self):
        self.flush()
        result = PackedReads.__new__(PackedReads)
        bounds = np.concatenate(self.bounds) if self.bounds else np.empty((0, 2), dtype=np.int64)
        from services.byte_cache import retained_size
        ids = tuple(self.read_ids)
        qnames = tuple(self.qnames)
        result.__setstate__({'_blocks': tuple(self.blocks), '_length': self.count, '_read_ids': ids,
                            '_qnames': qnames,
                            '_bounds': bounds,
                            'retained_bytes': sum(_block_bytes(b) for b in self.blocks) + bounds.nbytes + retained_size((ids, qnames)) + self.expanded_reserve + 256})
        return result


def select_read_ids(reads, ids, *, aliases=False):
    if ids is None:
        return reads
    if isinstance(reads, PackedReads):
        return reads.selected(ids, aliases=aliases)
    from services.read_selection import ordinary_filter_aliases, read_id_keys, read_matches_ordinary_filter
    wanted = set(ids)
    raw_aliases = ordinary_filter_aliases(wanted) if aliases else None
    return (r for r in reads if (read_matches_ordinary_filter(r, wanted, raw_aliases)
                                if aliases else bool(read_id_keys(r) & wanted)))
