"""Select a reproducible clustering cohort before decoding annotation tags."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import heapq
import json
import os

from services.byte_cache import shared_cache

cluster_sample_scope = ContextVar('cluster_sample_scope', default=None)
assigned_cluster_scope = ContextVar('assigned_cluster_scope', default=False)
_selections = shared_cache('indexes')


@dataclass(frozen=True)
class ClusterSample:
    names: frozenset[str]
    target: int
    total: int
    fingerprint: str
    sampled: bool
    path_totals: tuple = field(default=(), repr=False, compare=False)
    start: int = field(default=0, repr=False, compare=False)
    end: int = field(default=0, repr=False, compare=False)


@dataclass(frozen=True)
class _RankedName:
    rank: tuple[int, str]

    def __lt__(self, other):
        # A max heap: discard the largest rank when a smaller one arrives.
        return self.rank > other.rank


def select_names(names, target, seed, *, with_status=False):
    """Bottom-k distinct names in O(k) memory, independent of source order.

    All physical records sharing a name stay together. The target counts
    names, not alignments; duplicates can therefore exceed it.
    """
    selected, heap = set(), []
    sampled = False
    from services.read_sampling import name_hash
    from services.read_metrics import DEFAULT_SAMPLE_SEED
    for name in names:
        if name in selected:
            continue
        # Nest the default cluster sample around the default display sample.
        # This keeps the visible fibers represented in the first clustering.
        rank = (name_hash(name if seed == DEFAULT_SAMPLE_SEED else seed + '\0' + name), name)
        entry = _RankedName(rank)
        if len(heap) < target:
            heapq.heappush(heap, entry)
            selected.add(name)
        else:
            sampled = True
            if rank < heap[0].rank:
                selected.remove(heapq.heapreplace(heap, entry).rank[1])
                selected.add(name)
    result = frozenset(selected)
    return (result, sampled) if with_status else result


def prepare_cluster_sample(state, dataset_id, chrom, start, end, target, seed, *, read_ids=None, exclude_ids=None,
                           strand=None):
    """Return an early BAM sample, or None for full/explicit/circular cohorts. ``exclude_ids``: the panel's hidden
    reads (Hide read), left out before ranking so they never take a slot (audit 63 B-M1). A one-strand panel (``strand``)
    takes the full cohort: a record's strand can come from its marks, decided only after loading."""
    if not target or read_ids is not None or strand:
        return None
    excluded = frozenset(str(i) for i in (exclude_ids or ()) if i)
    if getattr(state, 'performance', {}).get('effective') == 'low' and getattr(state, 'max_working_reads', 0):
        target = min(target, state.max_working_reads)
    dataset = state.get_dataset(dataset_id)
    if dataset is None or dataset.data_type != 'bam':
        return None
    from services.circular_genome import is_circular_chrom
    if is_circular_chrom(state, chrom):
        return None
    if getattr(dataset, 'is_unmaterialized_pool', None) and dataset.is_unmaterialized_pool():
        from services.read_pools import get_pool_record
        from services.read_policy import ReadPolicy
        rec = get_pool_record(state, dataset_id)
        cur_policy = ReadPolicy.capture(state)
        if any(layer not in ('fire', 'msp') for layer, _name, _value in cur_policy.quality):
            return None
        if (
            rec is not None
            and len(rec.admissions) == 1
            and len(rec.windows) == 1
            and rec.exact_qname_only
            and cur_policy.as_dict() == rec.source_policy
        ):
            w = rec.windows[0]
            w_chrom = state.translate_chrom(w["chrom"])
            w_start, w_end = int(w["start"]), int(w["end"])
            covers_window = (
                w_chrom == chrom
                and ((start == w_start and end == w_end) if cur_policy.spanning else (start <= w_start and end >= w_end))
            )
            if covers_window:
                eligible_names = [m for m in rec.members if m not in excluded]
                if len(eligible_names) <= target:
                    return None
                selected, sampled = select_names(eligible_names, target, seed, with_status=True)
                if not sampled:
                    return None
                fp = hashlib.sha256('\0'.join(sorted(selected)).encode('utf-8', 'surrogateescape')).hexdigest()
                return ClusterSample(names=selected, target=target, total=len(eligible_names),
                                     fingerprint=fp, sampled=True)
    paths = list(dataset.paths)
    if not paths or not all(os.path.isfile(path) for path in paths):
        return None
    from services.dataset_generation import dataset_generation
    from services.plasmid_reconcile import contig_links
    generation = dataset_generation(state, dataset_id)
    from services.file_handles import file_stamp
    from services.bam_handles import bam_index_candidates
    sources = tuple((path, file_stamp(path, bam_index_candidates(path))) for path in paths)
    links = [contig_links(state, path=path) for path in paths]
    chrom_map = getattr(state, 'chrom_map', None) or {}
    # Reads the read track hides never take a sample slot: Min footprints (uncalled, fewer calls, footprint quality),
    # the duplicate / QC-fail toggles and the signal filters. All part of the selection's identity.
    from services.signal_evidence import (read_policy_key, record_keeps_signal, request_hide_uncalled,
                                          request_min_footprints, request_min_fp_quality, request_spanning,
                                          signal_filter_key, signal_header)
    from services.bam_tags import record_passes_call_rule, record_passes_read_policy
    hide_uncalled = request_hide_uncalled()
    min_footprints = request_min_footprints()
    min_fp_quality = request_min_fp_quality()
    spanning = request_spanning()   # Spanning reads only: a read that doesn't span the view takes no slot
    # The whole read policy, layer-quality rules included (Codex r3 M3), in the key.
    from services.read_policy import ReadPolicy
    _policy = ReadPolicy.capture(state)
    include_duplicates = _policy.include_duplicates
    include_qcfail = _policy.include_qcfail
    has_signal_filters = any(_policy.signal)
    check_call_rule = bool(hide_uncalled) or min_footprints > 0 or min_fp_quality > 0
    if any(layer not in ('fire', 'msp') for layer, _name, _value in _policy.quality):
        # Footprint layer-quality rules change what each window draws (a read whose only calls in the view they
        # remove is not drawn there): the early per-record sample cannot tell, so the full cohort decides (Codex r4
        # H1). A FIRE/MSP rule (the default colormap's FIRE aq rule) removes accessible intervals only, never a read's
        # footprints, so the sample stays in use at the defaults.
        return None
    key = ('cluster_names_v1', dataset_id, generation, sources, chrom, start, end, target, seed,
           json.dumps([chrom_map, links], sort_keys=True), hide_uncalled, min_footprints, read_policy_key(),
           signal_filter_key(state), spanning, _policy.key(),
           hashlib.sha256('\0'.join(sorted(excluded)).encode()).hexdigest() if excluded else '')
    cached = _selections.get(key)
    if cached is not None:
        _selections.move_to_end(key)
        return cached if cached.sampled else None

    from services.bam_handles import transient_bam_handle
    from services.bam_tags import bam_consensus_contracts, bam_ma_group_frame
    from services.background_work import checkpoint
    from services.read_metrics import DEFAULT_SAMPLE_SEED
    from services.read_sampling import name_hash
    from services.server_activity import track_phase_or_activity
    from utils.chrom import resolve_reference_name
    threads = max(1, int(getattr(state, 'performance', {}).get('bam_threads', 1)))
    total = 0
    circular = False
    path_counts: dict[str, list[int]] = {}
    skip_mask = 4 | 256 | 2048 | (0 if include_duplicates else 0x400) | (0 if include_qcfail else 0x200)
    use_default_seed = (seed == DEFAULT_SAMPLE_SEED)
    seed_prefix = '' if use_default_seed else (seed + '\0')

    # Hide terminal gaps (Max gap): a read the read track hides takes no slot (Codex r10 M2). Decided by the read
    # loader on the sampled names only (signal_bam_input.terminal_gap_rejected(records=)). Buffer a small margin
    # beyond ``target`` during the first scan so typical rare terminal-gap rejections are resolved in memory in a
    # single pass instead of re-scanning the entire BAM 2-4 times; fall back to extra passes only if rejections
    # exhaust the buffer.
    gap = max(0, int(_policy.max_terminal_gap or 0))
    gap_gone: dict = {}            # path -> gap_record_keys the rule rejects (decided so far)
    from services.compact_read_loader import gap_record_key

    with track_phase_or_activity(
        "cluster_fit", "Preparing clustering sample…", state=state, dataset=dataset_id,
        phase="sampling reads", done=0, total=None, unit="reads",
    ) as _sample_act:
        def _iter_eligible(collect=None, buffer_target: int = 0):
            """Yield eligible names (or populate ``collect`` / buffered top-k heap in one pass)."""
            nonlocal total, circular
            scanned = 0
            buf_heap: list[_RankedName] = []
            buf_records: dict[str, list[tuple[str, object]]] = {}
            seen_more_than_buf = False
            collect_names = collect['__names__'] if collect is not None else None
            for path, path_links in zip(paths, links):
                checkpoint()
                path_total = 0
                path_span = 0
                with transient_bam_handle(path, threads=threads) as bam:
                    if bam is None:
                        raise RuntimeError('Could not open a BAM while preparing the clustering sample.')
                    actual = resolve_reference_name(chrom, bam.references, chrom_map, links=path_links)
                    if actual is None:
                        continue
                    if any(sq.get('SN') == actual and str(sq.get('TP', '')).lower() == 'circular'
                           for sq in bam.header.to_dict().get('SQ', [])):
                        circular = True
                        return
                    from services.graph_lift import lift_hidden_predicate
                    from services.legacy_frame import bam_legacy_frame_for
                    lift_hidden = lift_hidden_predicate(bam.header)
                    provenance = signal_header(bam.header) if has_signal_filters else {}
                    ma_frame = bam_ma_group_frame(bam.header)
                    family_contracts = bam_consensus_contracts(bam.header)
                    try:
                        legacy_frame = bam_legacy_frame_for(path, bam.header)
                    except Exception:
                        legacy_frame = None
                    path_gone = gap_gone.get(path)
                    records = bam.fetch(actual, start, end)
                    try:
                        for index, read in enumerate(records):
                            if not index & 255:
                                checkpoint()
                            scanned += 1
                            if not scanned & 2047:
                                _sample_act.set_progress(scanned, None, unit="reads", phase="sampling reads")
                            flag = getattr(read, 'flag', None)
                            if flag is not None:
                                if flag & skip_mask:
                                    continue
                            else:
                                if not record_passes_read_policy(read, include_duplicates, include_qcfail):
                                    continue
                            qname = read.query_name
                            if collect_names is not None and qname not in collect_names:
                                continue
                            if excluded and qname in excluded:
                                continue  # hidden in the panel (Hide read)
                            if spanning and not (read.reference_start <= start and (read.reference_end or 0) >= end):
                                continue  # Spanning reads only
                            if lift_hidden is not None and lift_hidden(read):
                                continue  # hidden by the read loaders: not a clustering candidate
                            if check_call_rule and not record_passes_call_rule(
                                    read, hide_uncalled, min_footprints, min_fp_quality, legacy_frame,
                                    ma_frame=ma_frame, family_contracts=family_contracts):
                                continue  # hidden by Min footprints (uncalled, or fewer calls)
                            if has_signal_filters and not record_keeps_signal(read, provenance):
                                continue  # hidden by the signal filters
                            if path_gone and gap_record_key(read) in path_gone:
                                continue  # Hide terminal gaps (Max gap)
                            if collect_names is not None:
                                collect.setdefault(path, []).append(read)
                                continue
                            total += 1
                            path_total += 1
                            if read.reference_start <= start and (read.reference_end or 0) >= end:
                                path_span += 1
                            if buffer_target > 0:
                                if qname in buf_records:
                                    buf_records[qname].append((path, read))
                                elif len(buf_heap) < buffer_target:
                                    rank = (name_hash(qname if use_default_seed else seed_prefix + qname), qname)
                                    heapq.heappush(buf_heap, _RankedName(rank))
                                    buf_records[qname] = [(path, read)]
                                else:
                                    seen_more_than_buf = True
                                    rank = (name_hash(qname if use_default_seed else seed_prefix + qname), qname)
                                    if rank < buf_heap[0].rank:
                                        evicted = heapq.heapreplace(buf_heap, _RankedName(rank)).rank[1]
                                        del buf_records[evicted]
                                        buf_records[qname] = [(path, read)]
                            else:
                                yield qname
                    finally:
                        # pysam region iterators have no close(); release the
                        # iterator before its explicitly owned reader is closed.
                        records = None
                if collect_names is None:
                    path_counts[path] = [path_total, path_span]
            if buffer_target > 0:
                yield (buf_heap, buf_records, seen_more_than_buf)

        def names(collect=None):
            return _iter_eligible(collect=collect, buffer_target=0)

        checked: set = set()
        resolved_in_buffer = False
        rounds_used = 0
        selected = frozenset()
        sampled = False
        target_int = int(target)

        if gap > 0:
            # Single-pass buffered scan: retain the bottom-(target + margin) distinct names' records
            # so typical rare terminal-gap rejections are resolved without re-scanning the BAM.
            buf_k = target_int + min(2048, max(256, target_int // 8))
            total = 0
            path_counts.clear()
            buf_payload = None
            for item in _iter_eligible(collect=None, buffer_target=buf_k):
                buf_payload = item
            if not circular and buf_payload is not None:
                buf_heap, buf_records, seen_more_than_buf = buf_payload
                buf_order = sorted(buf_heap, key=lambda e: e.rank)
                from services.signal_bam_input import terminal_gap_rejected
                while rounds_used < 8:
                    surviving = [e.rank[1] for e in buf_order if buf_records.get(e.rank[1])]
                    if seen_more_than_buf and len(surviving) <= target_int:
                        break  # buffer exhausted by heavy rejections: fall back to multi-pass loop
                    top_names = surviving[:target_int]
                    unchecked = [n for n in top_names if n not in checked]
                    if not unchecked:
                        selected, sampled = select_names(iter(surviving), target_int, seed, with_status=True)
                        resolved_in_buffer = True
                        break
                    by_path: dict[str, list] = {}
                    for n in unchecked:
                        for p, rec in buf_records[n]:
                            by_path.setdefault(p, []).append(rec)
                    rejected = 0
                    for path, recs in by_path.items():
                        if not recs:
                            continue
                        gone = terminal_gap_rejected(path, recs[0].reference_name, 0, 0, gap, records=recs,
                                                     min_fp_quality=min_fp_quality)
                        if gone:
                            gap_gone.setdefault(path, set()).update(gone)
                            for n in unchecked:
                                kept_recs = []
                                for p, rec in buf_records[n]:
                                    if p == path and gap_record_key(rec) in gone:
                                        rejected += 1
                                        total -= 1
                                        if p in path_counts:
                                            path_counts[p][0] = max(0, path_counts[p][0] - 1)
                                            if rec.reference_start <= start and (rec.reference_end or 0) >= end:
                                                path_counts[p][1] = max(0, path_counts[p][1] - 1)
                                    else:
                                        kept_recs.append((p, rec))
                                buf_records[n] = kept_recs
                    checked.update(unchecked)
                    rounds_used += 1
                    if not rejected:
                        selected, sampled = select_names(iter(surviving), target_int, seed, with_status=True)
                        resolved_in_buffer = True
                        break

        if not circular and not resolved_in_buffer:
            remaining_rounds = 8 - rounds_used
            if remaining_rounds <= 0:
                return None      # 8-round terminal-gap rejection budget exhausted: full cohort decides
            for _round in range(remaining_rounds):
                total = 0
                path_counts.clear()
                selected, sampled = select_names(names(), target_int, seed, with_status=True)
                if circular or gap <= 0:
                    break
                unchecked = set(selected) - checked
                if not unchecked:
                    break
                collect = {'__names__': unchecked}
                for _ in names(collect):
                    pass
                from services.signal_bam_input import terminal_gap_rejected
                rejected = 0
                for path, records in collect.items():
                    if path == '__names__' or not records:
                        continue
                    gone = terminal_gap_rejected(path, records[0].reference_name, 0, 0, gap, records=records,
                                                 min_fp_quality=min_fp_quality)
                    if gone:
                        gap_gone.setdefault(path, set()).update(gone)
                        rejected += len(gone)
                checked |= unchecked
                if not rejected:
                    break
            else:
                return None      # (a window where nearly every read has a terminal gap: the full cohort decides)
    if circular:
        return None
    if dataset_generation(state, dataset_id) != generation or state.get_dataset(dataset_id) is not dataset:
        raise RuntimeError('Dataset changed while preparing the clustering sample; cluster again.')
    fingerprint = hashlib.sha256(json.dumps(sorted(selected), ensure_ascii=True).encode()).hexdigest()
    path_totals = tuple((p, c[0], c[1]) for p, c in path_counts.items())
    result = ClusterSample(selected, target_int, total, fingerprint, sampled, path_totals=path_totals,
                           start=int(start), end=int(end))
    _selections[key] = result
    return result if sampled else None


@contextmanager
def using_cluster_sample(sample):
    token = cluster_sample_scope.set(sample)
    try:
        yield
    finally:
        cluster_sample_scope.reset(token)


@contextmanager
def using_assigned_cluster_reads():
    """Follow-ups consume exact assignment IDs, never an open-ended base scope."""
    token = assigned_cluster_scope.set(True)
    try:
        yield
    finally:
        assigned_cluster_scope.reset(token)
