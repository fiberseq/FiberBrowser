"""A manageable read display working set for deep or wide BAM views.

A deep BAM (a targeted PacBio m6A library: ~24,000 reads per 150 kb) has
thousands of reads in a 100 kb view, and the display load used to parse every
one of them (footprint tags, marks, a fingerprint per record) although only
~800 are drawn. Here the display load keeps a stable, deterministic sample:

- **Before parsing.** A record is kept or skipped on its name alone (a hash),
  before any tag is parsed; a skipped record costs its decompression only.
  Its alignment extent is remembered, so "N of M reads" is exact.
- **Stable.** A read is kept at level ``L`` when its name hash falls below
  ``2**-L``. Levels are nested: zooming in (a lower level) only adds reads,
  zooming out only removes them, and panning at one zoom keeps or drops the
  same reads, so layout and clustering stay consistent.
- **Sized from the index.** The level comes from the reads expected in the
  view, read off the BAM index (the BAI linear index: file bytes per 16 kb
  window), against a target of ~4,000 reads (``FIBERBROWSER_WORKING_READS_TARGET``,
  0 turns sampling off), growing slowly with the window.

Only the read display samples. Analyses that build their own working set
(``state.build_working_set``) get every read, unless the reads they are asked
about (``read_ids``, the reads the panel shows) are all in the display sample.
"""
from __future__ import annotations

import hashlib
import math
import os
import struct
import threading
from contextvars import ContextVar

decode_read_scope = ContextVar('decode_read_scope', default=None)
# A request naming its reads (services/read_endpoint.named_decode_scope): a record outside the named set is passed
# over on its name alone, before any tag is read, and the load feeds no shared per-window signal counts.
named_decode = ContextVar('named_decode', default=False)
prefetch_sample_level = ContextVar('prefetch_sample_level', default=None)
from collections import OrderedDict
from contextlib import contextmanager
from typing import Optional

import numpy as np

DEFAULT_TARGET = 4000
MAX_LEVEL = 8
_BAI_WINDOW = 1 << 14
_LOOKAHEAD_WINDOWS = 2


def target_reads(width: int, state=None) -> int:
    """Reads a view of ``width`` bp may hold before the display samples (0: never)."""
    try:
        base = int(os.environ.get("FIBERBROWSER_WORKING_READS_TARGET", DEFAULT_TARGET))
    except ValueError:
        base = DEFAULT_TARGET
    config = getattr(state, 'performance', {})
    if config and (config.get('effective') == 'low' or 'FIBERBROWSER_WORKING_READS_TARGET' not in os.environ):
        base = config['sample_target']
    if base <= 0:
        return 0
    # Wider windows hold a few more (up to twice the target at 200 kb and beyond).
    return int(min(2 * base, max(base, base * math.sqrt(max(1, width) / 50_000))))


def name_hash(name: str) -> int:
    """A stable 64-bit hash of a read name (the same in every process and run)."""
    return int.from_bytes(hashlib.blake2b(name.encode("utf-8", "surrogateescape"), digest_size=8).digest(), "little")


def keeps(name: str, level: int) -> bool:
    """Whether a read is in the sample at ``level`` (always at level 0)."""
    return level <= 0 or name_hash(name) < (1 << 64) >> int(level)


def fraction(level: int) -> float:
    return 1.0 / (1 << max(0, int(level)))


class Sampler:
    """One load's sampling: which records to parse, and the extents of those skipped."""

    __slots__ = (
        "level", "threshold", "skipped_starts", "skipped_ends", "kept_starts", "kept_ends",
        "keep_ids", "only_ids", "raw_aliases", "conjunctive_groups", "max_records", "tier_cap",
        "exact_ids", "pool_members", "exclude_ids", "exact_exclude_ids", "spanning_bounds", "required_strand", "cached_strands", "reserved_remaining", "admitted_count",
        "exact_pins", "alias_pins", "exact_fitted", "alias_fitted",
        "_c_epin", "_c_apin", "_c_efit", "_c_afit", "_c_other",
        "_pending_reserved", "_pending_tier", "admitted_names", "cap_rejected",
    )

    def __init__(
        self,
        level: int,
        keep_ids=None,
        only_ids=None,
        raw_aliases=(),
        conjunctive_groups=None,
        max_records=None,
        exact_ids=False,
        pool_members=None,
        reserved_ids=(),
        tier_cap=None,
        pin_ids=(),
        fitted_ids=(),
        exclude_ids=(),
        exact_exclude_ids=(),
        spanning_bounds=None,
        required_strand=None,
        cached_strands=None,
    ):
        from services.read_selection import base_read_id
        self.level = int(level)
        self.threshold = (1 << 64) >> self.level
        self.skipped_starts: list[int] = []
        self.skipped_ends: list[int] = []
        # The kept records' alignment extents too: "N of M" counts both on the
        # same footing (alignments in view, before the read filters).
        self.kept_starts: list[int] = []
        self.kept_ends: list[int] = []
        self.keep_ids = frozenset(keep_ids or ())
        self.only_ids = only_ids
        self.raw_aliases = raw_aliases
        from services.read_selection import compile_filter_groups
        self.conjunctive_groups = (
            compile_filter_groups(conjunctive_groups)
            if conjunctive_groups is not None else None
        )
        self.max_records = max_records
        self.tier_cap = int(tier_cap) if tier_cap is not None else None
        self.exact_ids = exact_ids
        self.pool_members = pool_members
        self.exclude_ids = frozenset(str(x) for x in (exclude_ids or ()) if x)
        self.exact_exclude_ids = frozenset(str(x) for x in (exact_exclude_ids or ()) if x)
        self.spanning_bounds = tuple(spanning_bounds) if spanning_bounds is not None else None
        self.required_strand = str(required_strand).strip().upper() if required_strand else None
        self.cached_strands = cached_strands if isinstance(cached_strands, dict) else None
        # Tiered admission sets matching cap_working_reads_preserving_pins precedence
        # (exact pins -> alias pins -> exact fitted -> alias fitted -> backfill) so Low-memory
        # pre-decode strictly bounds decoded molecules to O(tier_cap) even for huge fitted sets
        # and unrestricted refills (Round 28 M8 / Round 29 M8).
        epins = frozenset(str(x) for x in (pin_ids or ()) if x)
        apins = frozenset(
            base_read_id(x) for x in epins
            if not x.startswith(("alignment-record:", "lift-cohort:v1 ", "lift-record:v1 "))
            and base_read_id(x) not in epins
        )
        efit = frozenset(str(x) for x in (fitted_ids or ()) if x and str(x) not in epins)
        afit = frozenset(
            base_read_id(x) for x in efit
            if not x.startswith(("alignment-record:", "lift-cohort:v1 ", "lift-record:v1 "))
            and base_read_id(x) not in epins and base_read_id(x) not in efit
        )
        self.exact_pins = epins
        self.alias_pins = apins
        self.exact_fitted = efit
        self.alias_fitted = afit
        self._c_epin = 0
        self._c_apin = 0
        self._c_efit = 0
        self._c_afit = 0
        self._c_other = 0
        self.reserved_remaining: set[str] = set(str(x) for x in (reserved_ids or ()) if x)
        self.admitted_count: int = 0
        self._pending_reserved: Optional[str] = None
        self._pending_tier: Optional[int] = None
        self.admitted_names: set[str] = set()
        self.cap_rejected: bool = False

    def matches_name(self, name: str) -> bool:
        """Read-only name/hash membership check without advancing admission counts."""
        if self.exact_exclude_ids and name in self.exact_exclude_ids:
            return False
        if self.exclude_ids:
            from services.read_selection import read_matches_id_filter
            if read_matches_id_filter(name, self.exclude_ids):
                return False
        if self.conjunctive_groups is not None:
            from services.read_selection import base_read_id
            base = base_read_id(name)
            for g_set, g_aliases in self.conjunctive_groups:
                if not g_set:
                    return False
                if name not in g_set and name not in g_aliases and base not in g_set:
                    return False
            if self.only_ids is None:
                return True
        if self.only_ids is not None:
            if self.exact_ids:
                return name in self.only_ids
            from services.read_selection import base_read_id
            return name in self.only_ids or name in self.raw_aliases or base_read_id(name) in self.only_ids
        if self.tier_cap is not None or self.max_records is not None:
            return True
        return self.level <= 0 or name in self.keep_ids or name_hash(name) < self.threshold

    def _commit_pending_tier(self) -> None:
        t = self._pending_tier
        if t is None:
            return
        self._pending_tier = None
        if t == 0:
            self._c_epin += 1
        elif t == 1:
            self._c_apin += 1
        elif t == 2:
            self._c_efit += 1
        elif t == 3:
            self._c_afit += 1
        else:
            self._c_other += 1

    def admit(self, name: str) -> bool:
        """Admit a molecule (called once per eligible molecule during batch collection or record-scoped decode),
        delegating to ``keep(name)`` so sampler instrumentation observes admitted molecules while immediately
        advancing admission and reservation counters."""
        if not self.keep(name):
            return False
        if self._pending_reserved is not None:
            self.reserved_remaining.discard(self._pending_reserved)
            self._pending_reserved = None
        self._commit_pending_tier()
        self.admitted_count += 1
        if self.tier_cap is not None or self.max_records is not None:
            self.admitted_names.add(str(name))
        return True

    def keep(self, name: str) -> bool:
        self._pending_reserved = None
        self._pending_tier = None
        if not self.matches_name(name):
            return False
        if self.tier_cap is not None:
            from services.read_selection import base_read_id
            cap = self.tier_cap
            base = base_read_id(name)
            if name in self.exact_pins:
                if self._c_epin >= cap:
                    self.cap_rejected = True
                    return False
                self._pending_tier = 0
                return True
            if name in self.alias_pins or base in self.exact_pins:
                if (self._c_epin + self._c_apin) >= cap:
                    self.cap_rejected = True
                    return False
                self._pending_tier = 1
                return True
            if name in self.exact_fitted:
                if (self._c_epin + self._c_apin + self._c_efit) >= cap:
                    self.cap_rejected = True
                    return False
                self._pending_tier = 2
                return True
            if name in self.alias_fitted or base in self.exact_fitted:
                if (self._c_epin + self._c_apin + self._c_efit + self._c_afit) >= cap:
                    self.cap_rejected = True
                    return False
                self._pending_tier = 3
                return True
            if (self._c_epin + self._c_apin + self._c_efit + self._c_afit + self._c_other) >= cap:
                self.cap_rejected = True
                return False
            self._pending_tier = 4
            return True
        if self.only_ids is not None or self.conjunctive_groups is not None or self.max_records is not None:
            is_reserved = name in self.reserved_remaining
            if self.max_records is not None:
                used = max(self.admitted_count, len(self.kept_starts))
                if is_reserved:
                    if used >= self.max_records:
                        self.cap_rejected = True
                        return False
                    self._pending_reserved = name
                    return True
                # Leave enough decode slots for any outstanding reserved IDs.
                if (used + len(self.reserved_remaining)) >= self.max_records:
                    self.cap_rejected = True
                    return False
                return True
            if is_reserved:
                self._pending_reserved = name
            return True
        return True

    def skip(self, start: int, end: int) -> None:
        self._pending_reserved = None
        self._pending_tier = None
        self.skipped_starts.append(int(start))
        self.skipped_ends.append(int(end))

    def kept(self, start: int, end: int) -> None:
        if self._pending_reserved is not None:
            self.reserved_remaining.discard(self._pending_reserved)
            self._pending_reserved = None
        self._commit_pending_tier()
        self.kept_starts.append(int(start))
        self.kept_ends.append(int(end))


_local = threading.local()


def active_sampler() -> Optional[Sampler]:
    """The sampler of the load running on this thread (None: parse every record)."""
    return getattr(_local, "sampler", None)


@contextmanager
def sampling(sampler: Optional[Sampler]):
    previous = active_sampler()
    _local.sampler = sampler
    try:
        yield sampler
    finally:
        _local.sampler = previous


class SampledReads(list):
    """A broad load's kept reads, with the extents of the records it skipped."""

    def __init__(self, reads=(), *, level: int = 0, skipped_starts=None, skipped_ends=None,
                 kept_starts=None, kept_ends=None, estimated: bool = False):
        super().__init__(reads)
        self.sample_level = int(level)
        self.sampling_estimated = bool(estimated)
        as_array = lambda v: np.asarray(v if v is not None else [], dtype=np.int64)  # noqa: E731
        self.skipped_starts = as_array(skipped_starts)
        self.skipped_ends = as_array(skipped_ends)
        self.kept_starts = as_array(kept_starts)
        self.kept_ends = as_array(kept_ends)


def _overlapping(starts, ends, start: int, end: int, spanning: bool = False) -> int:
    if starts is None or ends is None or not len(starts):
        return 0
    if spanning:
        return int(((starts <= start) & (ends >= end)).sum())
    return int(((starts < end) & (ends > start)).sum())


def skipped_overlapping(reads, start: int, end: int, spanning: bool = False) -> int:
    """Records a sampled load skipped that overlap (or, ``spanning``, span) ``[start, end)``."""
    return _overlapping(getattr(reads, "skipped_starts", None), getattr(reads, "skipped_ends", None), start, end, spanning)


def sampling_info(reads, start: int, end: int, kept_overlapping: int, kept_spanning: int) -> Optional[dict]:
    """For a sampled load: ``kept`` of ``total`` primary alignments in view (both counted
    on their alignment extents, before the read filters: exact), and ``loaded``, the
    sampled reads in view after the filters (what the panel counts). None otherwise."""
    level = int(getattr(reads, "sample_level", 0) or 0)
    if level <= 0:
        return None
    k_starts, k_ends = getattr(reads, "kept_starts", None), getattr(reads, "kept_ends", None)
    kept = _overlapping(k_starts, k_ends, start, end)
    kept_span = _overlapping(k_starts, k_ends, start, end, spanning=True)
    info = {
        "level": level,
        "fraction": fraction(level),
        "kept": kept,
        "total": kept + skipped_overlapping(reads, start, end),
        "kept_spanning": kept_span,
        "total_spanning": kept_span + skipped_overlapping(reads, start, end, spanning=True),
        "loaded": int(kept_overlapping),
        "loaded_spanning": int(kept_spanning),
    }
    if getattr(reads, "sampling_estimated", False):
        # Target extents are counted before composing bodies and resolving
        # primary haplotypes, so the target row counts are estimates.
        info["estimated"] = True
    return info


def merge_sampling_info(parts) -> Optional[dict]:
    """One view's sampling from its parts (a circular view's two segments)."""
    parts = [p for p in parts or () if p]
    if not parts:
        return None
    out = {"level": max(p["level"] for p in parts)}
    out["fraction"] = fraction(out["level"])
    for k in ("kept", "total", "kept_spanning", "total_spanning", "loaded", "loaded_spanning"):
        out[k] = sum(int(p.get(k, 0)) for p in parts)
    return out


# ---------------------------------------------------------------------------
# Reads in a window, from the BAM index


from services.byte_cache import shared_cache
_bai_cache = shared_cache('indexes')
_bai_lock = threading.Lock()


def _bai_path(bam_path: str) -> Optional[str]:
    for candidate in (bam_path + ".bai", os.path.splitext(bam_path)[0] + ".bai"):
        if os.path.isfile(candidate):
            return candidate
    return None


def _parse_bai(path: str) -> list:
    """Per reference: (linear index compressed offsets, first byte, last byte, mapped reads)."""
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:4] != b"BAI\x01":
        raise ValueError("not a BAI index")
    pos = 4
    (n_ref,) = struct.unpack_from("<i", data, pos)
    pos += 4
    refs = []
    for _ in range(n_ref):
        (n_bin,) = struct.unpack_from("<i", data, pos)
        pos += 4
        meta = None
        for _ in range(n_bin):
            bin_id, n_chunk = struct.unpack_from("<Ii", data, pos)
            pos += 8
            if bin_id == 37450 and n_chunk == 2:
                beg, end_, mapped, _unmapped = struct.unpack_from("<QQQQ", data, pos)
                meta = (beg >> 16, end_ >> 16, mapped)
            pos += 16 * n_chunk
        (n_intv,) = struct.unpack_from("<i", data, pos)
        pos += 4
        offsets = np.frombuffer(data, dtype="<u8", count=n_intv, offset=pos) >> 16
        pos += 8 * n_intv
        refs.append((np.array(offsets, dtype=np.int64), meta))
    return refs


def _bai_refs(bam_path: str) -> Optional[list]:
    path = _bai_path(bam_path)
    if path is None:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime_ns, st.st_size)
    with _bai_lock:
        hit = _bai_cache.get(key)
    if hit is not None:
        return hit
    try:
        refs = _parse_bai(path)
    except (OSError, ValueError, struct.error):
        refs = []
    with _bai_lock:
        _bai_cache[key] = refs
    return refs


def estimate_reads(bam_path: str, chrom: str, start: int, end: int, *, bam_handle_getter=None,
                   chrom_map=None, contig_links=None) -> Optional[float]:
    """Reads expected to overlap ``[start, end)``, from the BAM index; None when unknown."""
    if "://" in str(bam_path):
        return None
    try:
        if bam_handle_getter is None:
            from services.bam_handles import get_bam_handle as bam_handle_getter
        bam = bam_handle_getter(bam_path)
        if bam is None:
            return None
        from utils.chrom import resolve_reference_name
        actual = resolve_reference_name(chrom, bam.references, chrom_map or {}, links=contig_links)
        if actual is None:
            return 0.0
        tid = bam.get_tid(actual)
    except Exception:  # noqa: BLE001 - no estimate, no sampling
        return None
    refs = _bai_refs(str(bam_path))
    if not refs or tid < 0 or tid >= len(refs):
        return None
    offsets, meta = refs[tid]
    if meta is None or not len(offsets):
        return 0.0 if meta is None or meta[2] == 0 else None
    first_byte, last_byte, mapped = meta
    if mapped <= 0 or last_byte <= first_byte:
        return 0.0
    bytes_per_read = (last_byte - first_byte) / mapped
    w0 = max(0, int(start)) // _BAI_WINDOW
    # The linear index gives the first record overlapping each 16 kb window; a
    # record starting in the view but ending past it sits after the first one
    # overlapping the next window, so look two windows on (long reads, ~32 kb).
    w1 = max(0, int(end) - 1) // _BAI_WINDOW + 1 + _LOOKAHEAD_WINDOWS
    if w0 >= len(offsets):
        return 0.0
    lo = int(offsets[w0]) if offsets[w0] else first_byte
    hi = int(offsets[w1]) if w1 < len(offsets) and offsets[w1] else last_byte
    return max(0.0, (hi - lo) / bytes_per_read)


_LIFTED_ESTIMATES: "OrderedDict[tuple, Optional[float]]" = OrderedDict()
_LIFTED_ESTIMATES_MAX = 4096


def clear_lifted_estimates() -> None:
    with _bai_lock:
        _LIFTED_ESTIMATES.clear()


def _index_signature(path: str) -> Optional[tuple]:
    index = _bai_path(path)
    if index is None:
        return None
    try:
        st = os.stat(index)
    except OSError:
        return None
    return index, st.st_mtime_ns, st.st_size


def _lift_estimate_context(dataset):
    """Validate the files once for the neighboring depth probes of one sample-level decision."""
    from services.lift.live_lift import lift_key
    config = dataset.live_lift
    handle = config.handle
    return (handle, lift_key(handle, config.haplotypes, config.settings), tuple(map(str, dataset.paths)),
            tuple(_index_signature(str(p)) for p in dataset.paths))


def estimate_dataset_reads(state, dataset, chrom: str, start: int, end: int, *, _lift_context=None) -> Optional[float]:
    """Reads of a BAM dataset expected in ``[start, end)`` (None: unknown)."""
    if str(chrom).startswith("meta:"):
        # A meta-locus contig shows its view (services/meta_locus_jobs), which is already the sample (seeded,
        # sized by the working-set control): never sampled again by name here.
        return None
    if getattr(dataset, "data_type", None) == "bam_livelift":
        from services.lift.live_lift import LiftRefused, select_pieces, plan_fetch, estimate_lifted_reads
        config = dataset.live_lift
        handle, identity, paths, indexes = _lift_context or _lift_estimate_context(dataset)
        if chrom not in handle.map.targets:
            return 0.0
        # A lifted estimate selects pieces and plans a fetch: the display's
        # sample level asks for a dozen of them on every request. It depends
        # only on the lift identity, the files' indexes and the range.
        key = (identity, paths, indexes, chrom, int(start), int(end))
        with _bai_lock:
            if key in _LIFTED_ESTIMATES:
                _LIFTED_ESTIMATES.move_to_end(key)
                return _LIFTED_ESTIMATES[key]
        try:
            selection = select_pieces(handle, chrom, start, end, haplotypes=config.haplotypes,
                                      settings=config.settings, key=identity)
            value = estimate_lifted_reads(dataset.paths, plan_fetch(selection, config.settings, fetch_range=(start, end)))
        except LiftRefused:
            value = None
        if value is None:
            # Unknown (an unreadable file, a refused plan): never remembered, so a recovered file is estimated again.
            return None
        with _bai_lock:
            _LIFTED_ESTIMATES[key] = value
            while len(_LIFTED_ESTIMATES) > _LIFTED_ESTIMATES_MAX:
                _LIFTED_ESTIMATES.popitem(last=False)
        return value
    if dataset is None or getattr(dataset, "data_type", None) != "bam":
        return None
    if getattr(dataset, "is_unmaterialized_pool", None) and dataset.is_unmaterialized_pool():
        pool = getattr(dataset, "read_pool", None) or {}
        windows = pool.get("windows") or ([pool["origin"]] if pool.get("origin") else [])
        from utils.chrom import get_chrom_variants
        variants = set(get_chrom_variants(chrom))
        overlaps = any(
            (w.get("chrom") in variants or w.get("chrom") == chrom)
            and int(w.get("start", 0)) < int(end)
            and int(w.get("end", 0)) > int(start)
            for w in windows
            if isinstance(w, dict)
        )
        return float(pool.get("count") or 0) if overlaps else 0.0
    total = 0.0
    from services.plasmid_reconcile import contig_links
    for path in getattr(dataset, "paths", None) or ():
        try:
            links = contig_links(state, path=path)
        except Exception:  # noqa: BLE001
            links = None
        n = estimate_reads(path, chrom, start, end, chrom_map=getattr(state, "chrom_map", None), contig_links=links)
        if n is None:
            return None
        total += n
    return total


def level_block(start: int, end: int) -> tuple[int, int]:
    """The grid block a view's level is read from: a power of two at least four
    views wide, holding the view's centre. Every pan inside it gets the same
    level (the same reads, and the same cached load); only crossing into the
    next block can change it."""
    width = max(1, int(end) - int(start))
    block = 1 << max(14, (4 * width - 1).bit_length())
    centre = (int(start) + int(end)) // 2
    lo = (centre // block) * block
    return lo, lo + block


def sample_level(
    state,
    dataset,
    chrom: str,
    start: int,
    end: int,
    *,
    target_override: Optional[int] = None,
    floor_level: bool = False,
) -> int:
    """The display sample level for this view of a BAM dataset (0: every read):
    the reads a view of this width holds at the depth of its block."""
    level = prefetch_sample_level.get()
    if level is not None:
        return level
    width = max(1, int(end) - int(start))
    target = int(target_override) if (target_override is not None and int(target_override) > 0) else target_reads(width, state)
    if target <= 0:
        return 0
    lo, hi = level_block(start, end)
    estimate = estimate_dataset_reads
    if getattr(dataset, 'data_type', None) == 'bam_livelift':
        from functools import partial
        estimate = partial(estimate, _lift_context=_lift_estimate_context(dataset))
    in_block = estimate(state, dataset, chrom, lo, hi)
    if in_block is None:
        if getattr(state, 'performance', {}).get('effective') == 'low' and getattr(dataset, 'data_type', None) == 'bam':
            # CSI/remote indexes lack the BAI estimate. Count alignments in C
            # before decoding tags, so a missing estimate cannot defeat Low.
            from services.bam_handles import get_bam_handle
            from utils.chrom import resolve_reference_name
            total = 0
            for path in dataset.paths:
                bam = get_bam_handle(path)
                actual = resolve_reference_name(chrom, bam.references, getattr(state, 'chrom_map', None))
                if actual is not None:
                    total += bam.count(actual, start, end, read_callback='nofilter')
            ratio = max(1, total) / target
            raw = int(math.floor(math.log2(ratio))) if floor_level else int(math.ceil(math.log2(ratio)))
            return max(0, raw)
        return 0  # unknown depth: never sample blind
    # The block's busiest view: its reads over the view's share of the block,
    # read off the densest view-wide stretch (targeted libraries are lumpy).
    total = max(in_block * width / (hi - lo),
                max((estimate(state, dataset, chrom, a, a + width) or 0.0)
                    for a in range(lo, hi, max(1, width // 2))))
    if total <= target:
        return 0
    ceiling = 24 if getattr(state, 'performance', {}).get('effective') == 'low' else MAX_LEVEL
    raw = int(math.floor(math.log2(total / target))) if floor_level else int(math.ceil(math.log2(total / target)))
    return min(ceiling, max(0, raw))


MIN_PREFETCH = 3
# Even when hash-sampling keeps only ~4k reads, BGZF-decompressing 1M+ raw records
# across a 20x prefetch window takes ~9s cold; bound raw records scanned too.
RAW_PREFETCH_RECORD_BUDGET = 60_000


def bounded_prefetch(state, dataset, chrom: str, start: int, end: int, multiplier: int, level: int) -> int:
    """The prefetch multiplier for a deep view: the configured one, halved (down to
    ``MIN_PREFETCH``: a view on each side) while the reads it would parse exceed
    twice the target (or the raw BAM records scanned exceed ``RAW_PREFETCH_RECORD_BUDGET``).
    A 100 kb view of a deep library at 10x parsed a whole 1 Mb of reads before it drew any."""
    width = int(end) - int(start)
    target = target_reads(width, state)
    multiplier = max(1, int(multiplier))
    if target <= 0 or multiplier <= MIN_PREFETCH:
        return multiplier
    budget = 2 * target
    while multiplier > MIN_PREFETCH:
        broad = width * multiplier
        lo = max(0, int(start) - (broad - width) // 2)
        est = estimate_dataset_reads(state, dataset, chrom, lo, lo + broad)
        if est is None or (est * fraction(level) <= budget and est <= RAW_PREFETCH_RECORD_BUDGET):
            break
        multiplier = max(MIN_PREFETCH, multiplier // 2)
    return multiplier
