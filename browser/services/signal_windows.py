"""Reuse alignment signal evidence seen during a complete indexed BAM fetch.

These small arrays include reads hidden by call, signal and duplicate filters.
Complete indexed fetches, including disjoint edge ranges, can jointly cover a
nearby view without another scan. Interrupted loads never publish; partitioned
worker loads merge their disjoint shares only once every worker completes.
"""
from array import array
from contextvars import ContextVar

import numpy as np

from services.background_work import file_identity
from services.byte_cache import shared_cache
from services.signal_evidence import active_signal_filters

_STATUSES = ("background", "detectable", "unclassified", "unscored", "unknown")
_CODES = {name: index for index, name in enumerate(_STATUSES)}
_windows = shared_cache("profiles")
_sources = shared_cache("profiles")
signal_window_sink = ContextVar('signal_window_sink', default=None)


def _identity(path):
    identity = file_identity([path])[0]
    # Remote sources without a stable file version use the ordinary scan.
    return identity if identity[1] is not None else None


class SignalWindow:
    def __init__(self, path, chrom, start, end, *, regions=None, source=None, partition=None):
        self.path, self.chrom, self.start, self.end = str(path), chrom, start, end
        self.regions = tuple((left, right) for left, right in regions) if regions is not None else ((start, end),)
        self.source = source
        self.partition = tuple(partition) if partition is not None else None
        self.identity = _identity(path)
        self.max_records = min(1_000_000, _windows.max_bytes // 24)
        self.enabled = self.identity is not None and self.max_records > 0
        self.starts, self.ends = array("q"), array("q")
        self.status, self.structure, self.duplicates = array("B"), array("B"), array("B")
        self.qcfail, self.chimeras = array("B"), array("B")
        # Records without footprint calls (bam_tags.read_has_footprint_calls).
        self.uncalled = array("B")
        # Whole-fiber footprint calls (bam_tags.footprint_call_count), capped at 65535.
        self.fp_calls = array("H")
        self._order = array("I") if self.partition is not None else None

    def append(self, read, evidence, *, called=True, footprint_calls=0, order_index=None):
        if not self.enabled:
            return
        if len(self.starts) >= self.max_records:
            # Genome-scale analysis cannot accumulate an unbounded sidecar.
            self.enabled = False
            self.starts = self.ends = self.status = self.structure = self.duplicates = self.qcfail = self.chimeras = self.uncalled = self.fp_calls = self._order = None
            return
        self.starts.append(read.reference_start)
        self.ends.append(read.reference_end)
        self.status.append(_CODES[evidence["status"]])
        structure = evidence["structure"]["status"]
        self.structure.append(0 if structure == "unscored" else 1 if structure == "supported" else 2)
        self.duplicates.append(bool(getattr(read, "is_duplicate", False)))
        self.qcfail.append(bool(getattr(read, "is_qcfail", False)))
        self.chimeras.append(bool(getattr(read, "is_qcfail", False) and read.has_tag("xc") and read.get_tag("xc") == "strand_swap"))
        self.uncalled.append(not called)
        self.fp_calls.append(min(65535, max(0, int(footprint_calls or 0))))
        if self._order is not None:
            self._order.append(int(order_index) if order_index is not None else len(self._order))

    def finish(self):
        if not self.enabled or self.identity != _identity(self.path):
            return
        for name, dtype in (("starts", np.int64), ("ends", np.int64),
                            ("status", np.uint8), ("structure", np.uint8), ("duplicates", np.uint8), ("qcfail", np.uint8), ("chimeras", np.uint8),
                            ("uncalled", np.uint8), ("fp_calls", np.uint16)):
            values = np.frombuffer(getattr(self, name), dtype=dtype)
            values.flags.writeable = False
            setattr(self, name, values)
        if self._order is not None:
            order_vals = np.frombuffer(self._order, dtype=np.uint32)
            order_vals.flags.writeable = False
            self._order = order_vals
        self.retained_bytes = sum(getattr(self, name).nbytes for name in
                                  ("starts", "ends", "status", "structure", "duplicates", "qcfail", "chimeras", "uncalled", "fp_calls")) + 1024
        sink = signal_window_sink.get()
        if sink is not None:
            sink(self)
        elif self.partition is None:
            self.publish()

    @classmethod
    def merge_partitions(cls, windows):
        """Combine complete disjoint hash-partition windows ``(0, W)..(W-1, W)`` into one publishable window."""
        if not windows:
            return None
        first = windows[0]
        part = first.partition
        if part is None or len(part) != 2 or part[1] < 2:
            return None
        total_parts = int(part[1])
        seen = {}
        for w in windows:
            if (not w.enabled or w.partition is None or len(w.partition) != 2
                    or int(w.partition[1]) != total_parts
                    or w.identity != first.identity or w.chrom != first.chrom
                    or w.start != first.start or w.end != first.end or w.regions != first.regions):
                return None
            seen[int(w.partition[0])] = w
        if len(seen) != total_parts or any(i not in seen for i in range(total_parts)):
            return None
        ordered = [seen[i] for i in range(total_parts)]
        total_n = sum(len(w.starts) for w in ordered)
        if total_n > first.max_records:
            return None
        merged = cls(first.path, first.chrom, first.start, first.end,
                     regions=first.regions, source=first.source, partition=None)
        if not merged.enabled or merged.identity != first.identity:
            return None
        perm = None
        if total_n > 1 and all(getattr(w, "_order", None) is not None for w in ordered):
            perm = np.argsort(np.concatenate([w._order for w in ordered]), kind="stable")
        fields = ("starts", "ends", "status", "structure", "duplicates", "qcfail", "chimeras", "uncalled", "fp_calls")
        for name in fields:
            vals = np.concatenate([getattr(w, name) for w in ordered])
            if perm is not None:
                vals = vals[perm]
            vals.flags.writeable = False
            setattr(merged, name, vals)
        merged._order = None
        merged.retained_bytes = sum(getattr(merged, name).nbytes for name in fields) + 1024
        return merged

    def publish(self):
        """Publish a completed local/worker fetch only if its source still matches."""
        if not self.enabled or self.partition is not None or self.identity != _identity(self.path):
            return
        for name in ('starts', 'ends', 'status', 'structure', 'duplicates', 'qcfail', 'chimeras', 'uncalled', 'fp_calls'):
            getattr(self, name).flags.writeable = False
        _windows[(self.identity, self.chrom, self.start, self.end, self.regions)] = self
        if self.source is not None:
            _sources[self.identity] = self.source
            self.source = None  # metadata has its own byte budget and LRU entry

    @classmethod
    def combine(cls, parts):
        """Merge disjoint name-hash partitions of one complete fetch into a single publishable window."""
        parts = [p for p in (parts or ()) if p is not None]
        if not parts or any(not p.enabled for p in parts):
            return None
        first = parts[0]
        if first.identity is None or first.identity != _identity(first.path):
            return None
        key = (first.identity, first.chrom, first.start, first.end, first.regions)
        if any((p.identity, p.chrom, p.start, p.end, p.regions) != key for p in parts[1:]):
            return None
        total = sum(len(p.starts) for p in parts)
        if total > first.max_records:
            return None
        merged = cls.__new__(cls)
        merged.path, merged.chrom = first.path, first.chrom
        merged.start, merged.end = first.start, first.end
        merged.regions = first.regions
        merged.identity = first.identity
        merged.max_records = first.max_records
        merged.enabled = True
        merged.source = next((p.source for p in parts if p.source is not None), None)
        fields = ("starts", "ends", "status", "structure", "duplicates", "qcfail", "chimeras", "uncalled", "fp_calls")
        for name in fields:
            arr = np.concatenate([getattr(p, name) for p in parts])
            arr.flags.writeable = False
            setattr(merged, name, arr)
        merged.retained_bytes = sum(getattr(merged, name).nbytes for name in fields) + 1024
        return merged

    def counts(self, start, end, *, include_duplicates=False, include_qcfail=False, spanning=False, previous=(),
               min_footprints=0, extents_cap=0):
        selected = (self.starts < end) & (self.ends > start)
        if spanning:
            selected &= (self.starts <= start) & (self.ends >= end)
        for left, right in previous:
            selected &= ~((self.starts < right) & (self.ends > left))
        duplicate_hidden = int(np.count_nonzero(selected & (self.duplicates != 0))) if not include_duplicates else 0
        qcfail_hidden = int(np.count_nonzero(selected & (self.qcfail != 0))) if not include_qcfail else 0
        chimera_hidden = int(np.count_nonzero(selected & (self.chimeras != 0))) if not include_qcfail else 0
        if not include_duplicates:
            selected &= self.duplicates == 0
        if not include_qcfail:
            selected &= self.qcfail == 0
        status, structure = self.status[selected], self.structure[selected]
        frequencies = np.bincount(status, minlength=len(_STATUSES))
        counts = {name: int(frequencies[index]) for index, name in enumerate(_STATUSES)}
        filters = active_signal_filters()
        kept = np.ones(len(status), dtype=bool)
        if filters["hideBackground"]:
            kept &= status != _CODES["background"]
        if filters["excludeUnscored"]:
            kept &= (status != _CODES["unscored"]) & (status != _CODES["unknown"])
        if filters["requireDetectable"]:
            kept &= status == _CODES["detectable"]
        if filters["requireStructure"]:
            kept &= structure == 1
        kept_count = int(np.count_nonzero(kept))
        # Shown reads (past the duplicate, QC-fail and signal filters) without footprint calls.
        # A QC-fail read shown by choice is never hidden as uncalled (chimeras carry no calls).
        uncalled_mask = (self.uncalled[selected] != 0) & (self.qcfail[selected] == 0)
        uncalled = int(np.count_nonzero(kept & uncalled_mask))
        # Shown called reads with fewer footprint calls than Min footprints.
        few = (int(np.count_nonzero(kept & ~uncalled_mask & (self.fp_calls[selected] < int(min_footprints))))
               if min_footprints and int(min_footprints) > 0 else 0)
        # Alignment extents of the uncalled ones (a view inside this one counts its own), only
        # when asked and at most extents_cap of them: None past the cap (nothing is built).
        extents = []
        if extents_cap and uncalled:
            if uncalled > extents_cap:
                extents = None
            else:
                hidden_uncalled = kept & uncalled_mask
                extents = np.stack([self.starts[selected][hidden_uncalled], self.ends[selected][hidden_uncalled]],
                                   axis=1).tolist()
        return dict(counts, duplicate_hidden=duplicate_hidden, qcfail_hidden=qcfail_hidden, chimera_hidden=chimera_hidden, total=len(status), kept=kept_count, hidden=len(status)-kept_count,
                    structure_scored=int(np.count_nonzero(structure)), uncalled=uncalled, few_footprints=few,
                    uncalled_extents=extents)


class _CombinedWindow:
    def __init__(self, windows):
        self.windows = windows

    def counts(self, start, end, *, previous=(), **options):
        from services.background_work import checkpoint

        counts, seen = {}, list(previous)
        for window in self.windows:
            checkpoint()
            # Every physical record overlapping an earlier complete fetch was
            # present there, including identical primary records. Exclude by
            # overlap rather than QNAME or alignment coordinates as an identity.
            values = window.counts(start, end, previous=seen, **options)
            for name, value in values.items():
                if name == "uncalled_extents":
                    # None (past the cap) wins; the union stays bounded by the cap.
                    previous = counts.get(name, [])
                    cap = options.get("extents_cap", 0)
                    joined = None if previous is None or value is None else previous + value
                    counts[name] = None if joined is not None and cap and len(joined) > cap else joined
                    continue
                counts[name] = counts[name] + value if name in counts else value
            seen.extend(window.regions)
        return counts


def window_published(path, chrom, start, end, regions=None) -> bool:
    """Whether the complete fetch of exactly this file version and region was published already: a load of the
    same region would rebuild the same arrays (they hold every record the fetch returns, whatever the filters)."""
    identity = _identity(path)
    if identity is None:
        return False
    regions = tuple((left, right) for left, right in regions) if regions is not None else ((start, end),)
    with _windows._lock:
        return (identity, chrom, start, end, regions) in _windows


def find_signal_source(path):
    identity = _identity(path)
    with _sources._lock:
        source = _sources.get(identity)
        if source is not None:
            _sources.move_to_end(identity)
        return source


def find_signal_window(path, chrom, start, end):
    identity = _identity(path)
    if identity is None:
        return None
    with _windows._lock:
        spans = [(left, right, key, value) for key, value in _windows.items()
                 if key[0] == identity and key[1] == chrom
                 for left, right in value.regions if left < end and right > start]
        containing = [span for span in spans if span[0] <= start and span[1] >= end]
        if containing:
            _, _, key, window = min(containing, key=lambda span: span[1] - span[0])
            _windows.move_to_end(key)
            return window
        # Select a small set of complete fetches whose union covers the view.
        # A missing/evicted middle must fall back to the ordinary scan.
        spans.sort(key=lambda span: span[0])
        selected, cursor, covered = {}, 0, start
        while covered < end:
            best = None
            while cursor < len(spans) and spans[cursor][0] <= covered:
                span = spans[cursor]
                if span[1] > covered and (best is None or span[1] > best[1]):
                    best = span
                cursor += 1
            if best is None:
                return None
            _, covered, key, window = best
            selected[key] = window
        if not selected:
            return None
        for key in selected:
            _windows.move_to_end(key)
        return _CombinedWindow(list(selected.values()))
