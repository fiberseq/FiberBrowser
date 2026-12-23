"""Select a reproducible clustering cohort before decoding annotation tags."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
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
    from services.background_work import checkpoint
    from services.server_activity import track_phase_or_activity
    from utils.chrom import resolve_reference_name
    threads = max(1, int(getattr(state, 'performance', {}).get('bam_threads', 1)))
    total = 0
    circular = False

    # Hide terminal gaps (Max gap): a read the read track hides takes no slot (Codex r10 M2). Decided by the read
    # loader on the sampled names only (signal_bam_input.terminal_gap_rejected(records=)), then the sample is drawn
    # again without the rejected records until it holds none: a deep window never pays for its every read.
    gap = max(0, int(_policy.max_terminal_gap or 0))
    gap_gone: dict = {}            # path -> gap_record_keys the rule rejects (decided so far)
    from services.compact_read_loader import gap_record_key

    with track_phase_or_activity(
        "cluster_fit", "Preparing clustering sample…", state=state, dataset=dataset_id,
        phase="sampling reads", done=0, total=None, unit="reads",
    ) as _sample_act:
        def names(collect=None):
            """The candidate names; with ``collect`` (path -> [records]), the records of those names are gathered
            (only names in ``collect['__names__']``)."""
            nonlocal total, circular
            scanned = 0
            for path, path_links in zip(paths, links):
                checkpoint()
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
                    try:
                        legacy_frame = bam_legacy_frame_for(path, bam.header)
                    except Exception:
                        legacy_frame = None
                    records = bam.fetch(actual, start, end)
                    try:
                        for index, read in enumerate(records):
                            if not index & 255:
                                checkpoint()
                            scanned += 1
                            if not scanned & 2047:
                                _sample_act.set_progress(scanned, None, unit="reads", phase="sampling reads")
                            if read.flag & (4 | 256 | 2048) or not record_passes_read_policy(read, include_duplicates, include_qcfail):
                                continue  # unmapped, secondary, supplementary; duplicates / QC-fail unless shown
                            if lift_hidden is not None and lift_hidden(read):
                                continue  # hidden by the read loaders: not a clustering candidate
                            if check_call_rule and not record_passes_call_rule(read, hide_uncalled, min_footprints, min_fp_quality, legacy_frame):
                                continue  # hidden by Min footprints (uncalled, or fewer calls)
                            if has_signal_filters and not record_keeps_signal(read, provenance):
                                continue  # hidden by the signal filters
                            if spanning and not (read.reference_start <= start and (read.reference_end or 0) >= end):
                                continue  # Spanning reads only
                            if excluded and read.query_name in excluded:
                                continue  # hidden in the panel (Hide read)
                            if gap_gone.get(path) and gap_record_key(read) in gap_gone[path]:
                                continue  # Hide terminal gaps (Max gap)
                            if collect is not None:
                                if read.query_name in collect['__names__']:
                                    collect.setdefault(path, []).append(read)
                                continue
                            total += 1
                            yield read.query_name
                    finally:
                        # pysam region iterators have no close(); release the
                        # iterator before its explicitly owned reader is closed.
                        records = None

        checked: set = set()
        for _round in range(8):
            total = 0
            selected, sampled = select_names(names(), int(target), seed, with_status=True)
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
    result = ClusterSample(selected, int(target), total, fingerprint, sampled)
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
