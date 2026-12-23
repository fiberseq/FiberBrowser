"""Read track (read-track/ReadTrack.tsx + ReadTrackCanvas.ts).

Which reads: the same /api/reads/compact request the browser makes for the
panel (layers, methylation, caps and filter_ids from ReadTrack.tsx /
useReadTrackData.ts), then the browser's client-side derivation: duplicate
filter, filteredReadIds, cluster-branch scope, clusterFocus, readSortOrder /
cluster ordering, and fit-mode sampling (sampleReadsForFit) or the
"all reads" cap.

How: every read row is painted like drawReadTrack in the browser's z-order
(read background, FIRE, primary nuc/FP, base marks, TF/custom overlays in
render-rank order, evidence marks) with the browser's colouring (Cart
entries, colormap rules incl. conditions/targets/quality gates/gradients,
layer colours and opacities, TF overlay, quality shading, edge ambiguity
strict/soft/loose). The rows are rasterised with numpy (see _read_raster)
and placed as one image, like the browser's own image export; cluster
separators, read-boundary lines, selections and labels are vector.

The figure always shows every displayed read (the browser Export's "expand
read tracks"): height = rows x (row height + separator gap).
"""
from __future__ import annotations

import math
import json
import re
import urllib.parse
from itertools import chain
from typing import Optional

from services.signal_counts import DEFAULT_MIN_FOOTPRINTS

import numpy as np

from services.figure.tracks import TrackContext, register
from services.figure.tracks import _read_colors as rc
from services.figure.tracks import _read_sv as sv
from services.figure.tracks._read_raster import RowRaster, gaussian_blur
from services.read_marks import m6a_positions

SIDEBAR_WIDTH = 16
DEFAULT_ROW_HEIGHT = 2.0
DEFAULT_PANEL_HEIGHT = 838      # track area assumed when there is no browser layout (1500x1000 window)
MIN_READ_TRACK_HEIGHT = 120
DEFAULT_ALL_READS_DISPLAY_CAP = 2000
MAX_QUERY_FILTER_IDS = 5000
MAX_QUERY_FILTER_BYTES = 32000
HISTOGRAM_HEIGHT = 30
EMPTY_HEIGHT = 60
DEFAULT_SEED = 'fiberbrowser-analysis'

METHYLATION_LAYER_KEYS = ('m6a', 'mod', 'm5c', 'deam')
PRIMARY_INTERVAL_LAYER_KEYS = {'footprint', 'subnuc'}
SERVER_METAPROFILE_EXCLUDED_KEYS = {'m6a', 'mod', 'm5c', 'deam', 'deam_opportunity'}
# The same read-signal sources the Peaks track (and the browser) scan on the server.
from services.peak_scanning import READ_SIGNAL_SOURCES as BACKEND_PEAK_SOURCES, is_read_signal_source  # noqa: E402,F401


# --------------------------------------------------------------------------
# small ports
# --------------------------------------------------------------------------
def _num(value, default: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def strip_segment_suffix(read_id: str) -> str:
    import re
    return re.sub(r'_\d+$', '', read_id)


def cluster_for(assignments: dict, read_id: str) -> Optional[int]:
    """clusterAssignmentForRead."""
    if read_id in assignments:
        return assignments[read_id]
    return assignments.get(strip_segment_suffix(read_id))


def read_cluster_for(assignments: dict, read: dict) -> Optional[int]:
    """Row-aware clusterAssignmentForRead: prefers analysis_id (qualified multi-library/lifted),
    then folded member analysis_ids, then lifted record_key(analysis_id), with bare QNAME fallback
    strictly restricted to non-lifted rows (matching frontend readFilter.ts; Round 36 M10)."""
    aid = read.get('analysis_id')
    if aid is not None:
        aid_s = str(aid)
        if aid_s in assignments:
            return assignments[aid_s]
    rid = str(read.get('id', ''))
    is_lifted_row = bool(read.get('live_lift'))
    if not is_lifted_row and rid in assignments:
        return assignments[rid]
    if aid is not None:
        folded = (read.get('live_lift') or {}).get('folded') if isinstance(read.get('live_lift'), dict) else None
        if isinstance(folded, dict):
            for fid in folded.get('analysis_ids') or ():
                if fid is not None and str(fid) in assignments:
                    return assignments[str(fid)]
        from services.lift.cohort import record_key
        rk = record_key(str(aid))
        if rk and rk in assignments:
            return assignments[rk]
        if not is_lifted_row and rid in assignments:
            return assignments[rid]
        return None
    if rid in assignments:
        return assignments[rid]
    return assignments.get(strip_segment_suffix(rid))


def _c999_read(assignments: dict, read: dict) -> int:
    c = read_cluster_for(assignments, read)
    return 999 if c is None else c


def _has_lossy_normalized_ids(ids: Optional[set]) -> bool:
    """True when any ID in ``ids`` would be lossily collapsed by segment-suffix stripping
    or placement-specific lifted identity normalization. Native qualified ``alignment-record:...``
    IDs travel losslessly via ``large_request_filter_ids`` (exact list) so they are NOT lossy (Round 22 M6)."""
    if not ids:
        return False
    for rid in ids:
        s = str(rid)
        if s.startswith('lift-cohort:v1 ') or s.startswith('lift-record:v1 '):
            return True
        if not s.startswith('alignment-record:') and (',' in s or re.search(r'_\d+$', s)):
            return True
    return False


def _has_numeric_suffix_ids(ids: Optional[set]) -> bool:
    if not ids:
        return False
    return any(
        not str(rid).startswith(('alignment-record:', 'lift-cohort:v1 ', 'lift-record:v1 '))
        and bool(re.search(r'_\d+$', str(rid)))
        for rid in ids
    )


def _read_policy_key_from_fe(fe: dict, state=None) -> str:
    """Mirror frontend readPolicyKeyOf(s) (utils/readPolicyKey.ts)."""
    mf = fe.get('minFootprints', 5)
    min_fp = round(mf) if isinstance(mf, (int, float)) and math.isfinite(mf) else 5
    min_fpq = max(0, round(_num(fe.get('minFpQuality'), 0)))
    spanning = 1 if fe.get('spanningOnly') else 0
    dups = 1 if fe.get('showDuplicateReads') else 0
    qcfail = 1 if fe.get('showQcFailReads') else 0
    ds_list = fe.get('datasets') or []
    has_explicit_sig = any(isinstance(d, dict) and 'signal_tags' in d for d in ds_list)
    if has_explicit_sig:
        has_sig_tags = any(isinstance(d, dict) and d.get('signal_tags') is True for d in ds_list)
    elif state is not None:
        from services.signal_evidence import state_carries_signal
        has_sig_tags = bool(state_carries_signal(state))
    else:
        has_sig_tags = False
    sf = fe.get('signalFilters')
    if isinstance(sf, dict) and has_sig_tags:
        sig_str = ''.join(
            '1' if sf.get(k) else '0'
            for k in ('hideBackground', 'excludeUnscored', 'requireDetectable', 'requireStructure')
        )
    else:
        sig_str = '0000'
    cmap = fe.get('activeColormap') or {}
    q_rules = []
    for f in (cmap.get('qualityFilters') or []):
        if isinstance(f, dict) and f.get('enabled') is not False and _num(f.get('minValue'), 0) > 0 and f.get('qualityName'):
            q_rules.append(f"{f.get('layer') or '*'}:{f.get('qualityName')}:{_num(f.get('minValue'), 0):g}")
    hide_tg = fe.get('hideTerminalGaps', True)
    tg_thresh = max(0, round(_num(fe.get('terminalGapThreshold'), 500))) if hide_tg else 0
    parts = [str(min_fp), str(min_fpq), str(spanning), str(dups), str(qcfail), sig_str, ';'.join(q_rules)]
    if tg_thresh != 500:
        parts.append(f"gap{tg_thresh}")
    return '|'.join(parts)


def _fit_cohort_key_matches_fe(saved_key: str, fe: dict, dataset_id: str, state=None) -> bool:
    """Compare a saved displayed_only_v1 fit_cohort_key against current figure state.
    Requires exact 11-element schema, finite numbers, string-only pins, boolean-only CIGAR flags,
    and no integer truncation; malformed keys always return False."""
    try:
        parsed = json.loads(saved_key)
        if not isinstance(parsed, list) or len(parsed) != 11:
            return False
        p_mode, p_load_all, p_pins, p_cigar, p_sv_min, p_fill_gaps, p_fill_size, p_ds, p_cap, p_bg_cap, p_policy = parsed
        if (
            not isinstance(p_mode, str)
            or not isinstance(p_load_all, bool)
            or not isinstance(p_pins, list) or not all(isinstance(x, str) for x in p_pins)
            or not isinstance(p_cigar, dict) or not all(isinstance(k, str) and isinstance(v, bool) for k, v in p_cigar.items())
            or not isinstance(p_sv_min, (int, float)) or isinstance(p_sv_min, bool) or not math.isfinite(p_sv_min)
            or not isinstance(p_fill_gaps, bool)
            or not isinstance(p_fill_size, (int, float)) or isinstance(p_fill_size, bool) or not math.isfinite(p_fill_size)
            or (p_ds is not None and (not isinstance(p_ds, (int, float)) or isinstance(p_ds, bool) or not math.isfinite(p_ds)))
            or not isinstance(p_cap, (int, float)) or isinstance(p_cap, bool) or not math.isfinite(p_cap)
            or (p_bg_cap is not None and (not isinstance(p_bg_cap, (int, float)) or isinstance(p_bg_cap, bool) or not math.isfinite(p_bg_cap)))
            or not isinstance(p_policy, str)
        ):
            return False
        mode = fe.get('readDisplayMode') or 'sample'
        if p_mode != mode:
            return False
        if p_load_all != bool((fe.get('loadAllReads') or {}).get(dataset_id)):
            return False
        if p_pins != [str(x) for x in (fe.get('pinnedReadIds') or [])]:
            return False
        cur_cigar = fe.get('enabledCigarTypes') if isinstance(fe.get('enabledCigarTypes'), dict) else {}
        saved_cigar_norm = {k: v for k, v in p_cigar.items() if v}
        cur_cigar_norm = {str(k): bool(v) for k, v in cur_cigar.items() if v}
        if saved_cigar_norm != cur_cigar_norm:
            return False
        if p_sv_min != _num(fe.get('svMinLen'), 50):
            return False
        if p_fill_gaps != bool(fe.get('fillSmallGaps')) or p_fill_size != _num(fe.get('fillGapSize'), 0):
            return False
        cur_ds = None if mode == 'all' else fe.get('downsampleCount')
        if p_ds != cur_ds:
            return False
        cur_cap = _num(fe.get('allReadsDisplayCap'), 0) or DEFAULT_ALL_READS_DISPLAY_CAP
        if p_cap != cur_cap:
            return False
        cur_bg_cap = fe.get('backgroundReadCap')
        if p_bg_cap != cur_bg_cap:
            return False
        if p_policy != _read_policy_key_from_fe(fe, state=state):
            return False
        return True
    except (ValueError, TypeError, OverflowError):
        return False


def _keep_pinned_reads(sample: list, pool: list, pinned_ids: tuple[str, ...]) -> list:
    """Mirror frontend keepPinnedReads (useReadTrackData.ts): restore missing pinned reads in pool order."""
    if not pinned_ids or len(sample) == len(pool):
        return sample
    from services.read_selection import read_id_keys
    pins = set(pinned_ids)
    kept = {str(r.get('analysis_id') or r['id']) for r in sample}
    missing = [
        r for r in pool
        if str(r.get('analysis_id') or r['id']) not in kept
        and any(k in pins or strip_segment_suffix(k) in pins for k in read_id_keys(r))
    ]
    if not missing:
        return sample
    for r in missing:
        kept.add(str(r.get('analysis_id') or r['id']))
    return [r for r in pool if str(r.get('analysis_id') or r['id']) in kept]


def row_gap(row_height: float, mode: str = 'auto', min_height: float = 3, width: float = 1) -> float:
    """computeReadRowGap (layout.ts)."""
    if mode == 'off':
        return 0.0
    if row_height < max(0.0, _num(min_height, 0)):
        return 0.0
    if mode == 'fixed':
        return max(0.0, min(10.0, max(0.0, row_height - 0.5), _num(width, 0) or 0))
    if row_height < 6:
        return 0.5
    if row_height < 9:
        return 1.0
    if row_height < 12:
        return 1.5
    if row_height < 16:
        return 2.0
    return 3.0


def display_capacity(height: float, row_height, mode: str, min_h: float, sep_w: float) -> int:
    height = max(0.0, height)
    if row_height == 'auto':
        return max(1, math.floor(height))
    rh = _num(row_height, 1)
    return max(1, math.floor(height / (rh + row_gap(rh, mode, min_h, sep_w))))


def _fnv(value: str) -> int:
    h = 2166136261
    for unit in value.encode('utf-16-le').decode('utf-16-le'):
        h = ((h ^ ord(unit)) * 16777619) & 0xFFFFFFFF
    return h


def sample_reads_for_fit(reads: list, limit: int, seed: str) -> list:
    """sampleReadsForFit: stable hash sample that keeps the input order."""
    if limit <= 0:
        return []
    if len(reads) <= limit:
        return reads
    keyed = sorted(((_fnv(f"{seed}:{r.get('analysis_id') or r['id']}"), i) for i, r in enumerate(reads)))[:limit]
    return [reads[i] for i in sorted(i for _, i in keyed)]


def format_read_status(displayed: int, returned: int, working: int, in_scope: int,
                       overlapping: Optional[int], spanning: int) -> str:
    """formatReadStatus (readCounts.ts) -> the 'N reads' label."""
    working = max(0, working if working > 0 else returned)
    in_scope = max(0, in_scope if in_scope > 0 else working)
    overlapping = max(0, in_scope if overlapping is None else overlapping)
    if displayed == 0 and returned == 0 and working == 0 and overlapping > 0 and spanning == 0:
        return f"0 spanning / {overlapping:,} overlapping"
    return f"{displayed:,} reads" if displayed == working else f"{displayed:,}/{working:,} visible"


def _id_set(values) -> Optional[set]:
    if not values:
        return None
    return {str(v) for v in values}


def _filter_set(values) -> Optional[set]:
    """A saved read filter: None when absent, and an empty set when it matches no reads."""
    if values is None:
        return None
    return {str(v) for v in values}


def request_filter_param(*sets: Optional[set]) -> str:
    """requestFilterParamFromSets (useReadTrackData.ts)."""
    active = [{strip_segment_suffix(v) for v in s} for s in sets if s]
    active = [s for s in active if s]
    if not active:
        return ''
    active.sort(key=len)
    smallest, rest = active[0], active[1:]
    if len(smallest) > MAX_QUERY_FILTER_IDS:
        return ''
    ids = sorted(i for i in smallest if all(i in s for s in rest))
    if not ids or len(ids) > MAX_QUERY_FILTER_IDS or any(',' in i for i in ids):
        return ''
    param = ','.join(ids)
    if len(urllib.parse.urlencode({'filter_ids': param})) > MAX_QUERY_FILTER_BYTES:
        return ''
    return param


def _exact_request_filter_param(ids: Optional[set]) -> str:
    """Encode an exact read-ID set for ``filter_ids`` without stripping numeric suffixes."""
    if not ids:
        return ''
    exact = sorted(str(v) for v in ids if v)
    if not exact or len(exact) > MAX_QUERY_FILTER_IDS or any(',' in i for i in exact):
        return ''
    param = ','.join(exact)
    if len(urllib.parse.urlencode({'filter_ids': param})) > MAX_QUERY_FILTER_BYTES:
        return ''
    return param


def _exact_large_filter_ids(ids: Optional[set]) -> tuple:
    """Exact read-ID tuple for ``filter_set`` when too large or comma-bearing for ``filter_ids``."""
    if not ids or _exact_request_filter_param(ids):
        return ()
    exact = sorted(str(v) for v in ids if v)
    if not exact or len(exact) > 500_000:
        return ()
    return tuple(exact)


def _encode_single_scope_filter(scope: Optional[set]):
    """Encode one safe restriction for the server, preserving exact numeric-suffix QNAMEs."""
    if not scope:
        return ''
    if _has_numeric_suffix_ids(scope):
        return _exact_request_filter_param(scope) or _exact_large_filter_ids(scope) or ''
    return request_filter_param(scope) or large_request_filter_ids(scope) or ''


def large_request_filter_ids(*sets: Optional[set]) -> tuple:
    """largeRequestFilterIds (useReadTrackData.ts): the intersection when it is too large for filter_ids, as exact
    ids (a tuple: the read endpoint takes a list as a registered read set's names)."""
    active = [{strip_segment_suffix(v) for v in s} for s in sets if s]
    active = [s for s in active if s]
    if not active or request_filter_param(*sets):
        return ()
    active.sort(key=len)
    smallest, rest = active[0], active[1:]
    return tuple(sorted(i for i in smallest if all(i in s for s in rest)))


# --------------------------------------------------------------------------
# per-panel state (ReadTrack.tsx)
# --------------------------------------------------------------------------
def _split_shows_all_here(fe: dict, key: str, view) -> bool:
    """The split panel is away from its split's locus with "Show all reads here" on (splitAway + showAllAway): the
    read track then draws every read in view under its read filter, not the split's reads (Codex r9 H4)."""
    if not view:
        return False
    panel = next((p for p in fe.get('panels') or [] if isinstance(p, dict)
                  and (p.get('stateKey') or p.get('datasetId') or p.get('id')) == key), None)
    sub = (panel or {}).get('readSubset') if isinstance((panel or {}).get('readSubset'), dict) else None
    locus = (sub or {}).get('locus') if isinstance((sub or {}).get('locus'), dict) else None
    if not sub or not sub.get('showAllAway') or not locus or (sub.get('rule') or {}).get('liftHap'):
        return False
    chrom, start, end = view
    strip = lambda c: str(c or '').removeprefix('chr').lower()
    return strip(chrom) != strip(locus.get('chrom')) or end <= int(locus.get('start', 0)) or start >= int(locus.get('end', 0))


def panel_read_filter(fe: dict, key: str, view=None) -> Optional[set]:
    """A panel's saved read membership: its read filter (frontend.filteredReadIds), within its frozen split's reads
    (frontend.splitPanelReads, a "Split into panels" panel's saved subset) as the read track intersects them
    (splitReadFilter); None when it has neither (Codex r8 H2). ``view`` (chrom, start, end): away from the split's
    locus with "Show all reads here" on, the read filter alone."""
    base = _filter_set(_per_key(fe, 'filteredReadIds', key))
    split = _per_key(fe, 'splitPanelReads', key)
    if split is None or _split_shows_all_here(fe, key, view):
        return base
    ids = {str(v) for v in split}
    if base is None:
        return ids
    return {i for i in ids if i in base or strip_segment_suffix(i) in base}


def _per_key(fe: dict, name: str, key: str):
    value = fe.get(name) or {}
    return value.get(key) if isinstance(value, dict) else None


def _has_any_clusters(fe: dict) -> bool:
    ca = fe.get('clusterAssignments') or {}
    return isinstance(ca, dict) and any(isinstance(v, dict) and v for v in ca.values())


def _overlay_order(shared: list, order: list) -> list:
    """``order``'s clusters take the slots they hold in ``shared``; new ones go after their predecessor in ``order``
    (the browser's overlayOrder, stores/sharedClusterOrder.ts)."""
    incoming = set(order)
    placed = iter([c for c in order if c in shared])
    out = [next(placed) if c in incoming else c for c in shared]
    for i, c in enumerate(order):
        if c in out:
            continue
        at = out.index(order[i - 1]) + 1 if i > 0 and order[i - 1] in out else 0
        out.insert(at, c)
    return out


def _label_space(fe: dict, key: str):
    """The fit a panel's cluster numbers come from, with its group names (None: its own, an SV allele split)."""
    if key in (fe.get('svSplits') or {}):
        return None
    spaces = fe.get('clusterLabelSpace') or {}
    labels = (fe.get('clusterGroupLabels') or {}).get(key) or {}
    base = spaces.get(key) or 'default'
    return (base, tuple(sorted((int(k), str(v)) for k, v in labels.items()))) if labels else (base, ())


def _merge_chains(chains: list) -> list:
    """One order holding as many of ``chains`` as it can, earlier first: a step is kept unless an earlier chain puts
    its clusters the other way; unrelated clusters keep their first appearance (mergeChains in
    stores/sharedClusterOrder.ts)."""
    rank: dict = {}
    for chain in chains:
        for c in chain:
            rank.setdefault(c, len(rank))
    nxt: dict = {}

    def reaches(src, dst):
        stack, seen = [src], set()
        while stack:
            c = stack.pop()
            if c == dst:
                return True
            if c in seen:
                continue
            seen.add(c)
            stack.extend(nxt.get(c, ()))
        return False

    for chain in chains:
        for a, b in zip(chain, chain[1:]):
            if a == b or b in nxt.get(a, set()) or reaches(b, a):
                continue
            nxt.setdefault(a, set()).add(b)
    indeg = {c: 0 for c in rank}
    for outs in nxt.values():
        for d in outs:
            indeg[d] += 1
    ready = [c for c in rank if indeg[c] == 0]
    out = []
    while ready:
        ready.sort(key=rank.get)
        c = ready.pop(0)
        out.append(c)
        for d in nxt.get(c, ()):
            indeg[d] -= 1
            if indeg[d] == 0:
                ready.append(d)
    return out


def _chains_consistent(orders: list) -> bool:
    """One order holds every given order as its projection: their "a before b" steps have no cycle (chainsConsistent
    in stores/sharedClusterOrder.ts; agreeing pairwise is not enough)."""
    nxt: dict = {}
    indeg: dict = {}
    for order in orders:
        for i, c in enumerate(order):
            indeg.setdefault(c, 0)
            if i == 0 or order[i - 1] == c:
                continue
            out = nxt.setdefault(order[i - 1], set())
            if c not in out:
                out.add(c)
                indeg[c] = indeg.get(c, 0) + 1
    queue = [c for c, d in indeg.items() if d == 0]
    seen = 0
    while queue:
        c = queue.pop()
        seen += 1
        for d in nxt.get(c, ()):
            indeg[d] -= 1
            if indeg[d] == 0:
                queue.append(d)
    return seen == len(indeg)


def _orders_agree(orders: list) -> bool:
    """Every panel has an order holding its clusters, and one shared order holds them all (ordersAgree in
    stores/sharedClusterOrder.ts): such panels are drawn with their own orders."""
    for order, ids in orders:
        if order is None or not set(ids) <= set(order):
            return False
    return _chains_consistent([order for order, _ in orders])


def _shared_cluster_order(fe: dict, key: str) -> list:
    """The panel's cluster order as the browser draws it: with the shared cluster order (the default), the merged
    order of every panel of its fit (first panel first), limited to its clusters, so a session saved with diverging
    orders (before 3.1.4) draws every panel alike; with ``clusterOrderScope`` 'per-panel', its own."""
    own = [int(c) for c in (_per_key(fe, 'clusterOrder', key) or [])]
    if (fe.get('clusterOrderScope') or 'shared') != 'shared':
        return own
    space = _label_space(fe, key)
    if space is None:
        return own
    assignments = fe.get('clusterAssignments') or {}
    orders = fe.get('clusterOrder') or {}
    ranked = []
    for p in fe.get('panels') or []:
        k = (p or {}).get('stateKey') or (p or {}).get('datasetId')
        if k and k not in ranked:
            ranked.append(k)
    ranked += sorted(k for k in set(assignments) | set(orders) if k not in ranked)
    # Every clustered panel of the fit; one without an order does not agree (as in the browser).
    members = [k for k in ranked if (assignments.get(k) or {}) and _label_space(fe, k) == space]
    group = [k for k in members if orders.get(k)]
    ids_of = lambda k: sorted({int(v) for v in (assignments.get(k) or {}).values() if v is not None})  # noqa: E731
    if _orders_agree([([int(c) for c in orders[k]] if orders.get(k) else None, ids_of(k)) for k in members]):
        return own + [c for c in ids_of(key) if c not in own]
    shared = _merge_chains([[int(c) for c in orders[k]] for k in group])
    ids = sorted({int(v) for v in (assignments.get(key) or {}).values() if v is not None})
    keep = set(ids) | set(own)
    out = [c for c in shared if c in keep]
    return out + [c for c in ids if c not in out]


def _panel_dataset_id(fe: dict, key: str) -> str:
    panel = next((p for p in fe.get('panels') or [] if isinstance(p, dict)
                  and (p.get('stateKey') or p.get('datasetId') or p.get('id')) == key), None)
    return str((panel or {}).get('datasetId') or key)


def _within(ids: Optional[set], keep: set) -> set:
    """``ids`` within ``keep`` by identity (a native segment name and its read match), ``keep`` when ``ids`` is None."""
    if ids is None:
        return set(keep)
    expanded = keep | {strip_segment_suffix(i) for i in keep}
    return {i for i in ids if i in expanded or strip_segment_suffix(i) in expanded}


def _panel_filter_sets(fe: dict, key: str, view=None) -> list[set]:
    """Separate membership restrictions for a panel (filteredReadIds, splitPanelReads, jupyterReadFilter).
    Keeping them separate lets fetched rows be matched against each restriction using their complete
    identity keys (QNAME + opaque qualified analysis_id), matching browser panelDisplayScope."""
    sets: list[set] = []
    base = _filter_set(_per_key(fe, 'filteredReadIds', key))
    if base is not None:
        sets.append(base)
    split = _per_key(fe, 'splitPanelReads', key)
    if split is not None and not _split_shows_all_here(fe, key, view):
        sets.append({str(v) for v in split})
    notebook = _per_key(fe, 'jupyterReadFilter', _panel_dataset_id(fe, key))
    if notebook is not None:
        sets.append({str(i) for i in notebook})
    return sets


def _is_pure_qualified_set(s) -> bool:
    return bool(s) and all(str(i).startswith('alignment-record:') for i in s)


def _expand_filter_group(s: set, *, exact: bool = False) -> frozenset[str]:
    """Preserve original restriction IDs in each conjunctive group (no base-prefix pre-expansion)
    so single-level non-sibling ordinary matching evaluates consistently across display, clustering,
    and refill (Round 34 H5)."""
    return frozenset(str(x) for x in s if x)


def _panel_state(fe: dict, key: str, view=None) -> dict:
    """A panel's saved display state (ReadTrack.tsx; utils/panelDisplayScope.ts is the browser's twin): its read
    filter within its split's reads and a notebook's read filter (by dataset id), the active branch where the branch was
    computed for this panel (and is not a refinement), its focus, its hidden reads (Codex round 3 #16)."""
    fitted_assignments = {str(k): int(v) for k, v in (_per_key(fe, 'clusterAssignments', key) or {}).items()
                          if v is not None}
    dyn_added = {str(k): int(v) for k, v in (_per_key(fe, 'clusterDynamicAdded', key) or {}).items()
                 if v is not None}
    # Live unfocused figures color dynamically projected reads alongside fitted reads, while
    # ``fitted_assignments`` stays immutable for focused refill protection (Round 18 H4).
    assignments = {**dyn_added, **fitted_assignments} if dyn_added else fitted_assignments
    focus_raw = _per_key(fe, 'clusterFocus', key)
    focus = {int(c) for c in focus_raw} if focus_raw else None
    raw_filter_sets = _panel_filter_sets(fe, key, view)
    # Round 25 M2: intersect restrictions expressed exclusively in the qualified alignment-record
    # namespace immediately so both display and headless refill receive the exact intersection.
    pure_qual_filters = [s for s in raw_filter_sets if _is_pure_qualified_set(s)]
    other_filters = [s for s in raw_filter_sets if not _is_pure_qualified_set(s)]
    if len(pure_qual_filters) > 1:
        inter_qual = set.intersection(*pure_qual_filters)
        filter_sets = [inter_qual, *other_filters]
    else:
        filter_sets = list(raw_filter_sets)
    has_opaque_combo = len(filter_sets) > 1 and any(
        any(str(i).startswith('alignment-record:') or str(i).startswith('lift-cohort:v1 ') or str(i).startswith('lift-record:v1 ') for i in s)
        for s in filter_sets
    )
    has_multi_suffix_combo = (
        len(filter_sets) > 1
        and all(bool(s) for s in filter_sets)
        and any(
            any(
                not str(i).startswith(('alignment-record:', 'lift-cohort:v1 ', 'lift-record:v1 '))
                and strip_segment_suffix(str(i)) != str(i)
                for i in s
            )
            for s in filter_sets
        )
    )
    if not filter_sets:
        filt = None
    elif len(filter_sets) == 1:
        filt = set(filter_sets[0])
    elif has_opaque_combo or has_multi_suffix_combo:
        # Genuinely mixed qualified + QNAME restrictions OR multiple ordinary numeric-suffix
        # restrictions (e.g. panel `r` AND notebook `r_1_2` matching `r_1`) cannot be
        # pre-intersected by literal string equality; leave `filt = None` so conjunctive
        # filter_groups evaluate every restriction against complete row identity keys before
        # sampling/refill caps (Round 18 M1 / Round 25 M2 / Round 33 M4).
        filt = None
    else:
        filt = panel_read_filter(fe, key, view)
        notebook = _per_key(fe, 'jupyterReadFilter', _panel_dataset_id(fe, key))
        if notebook is not None:
            filt = _within(filt, {str(i) for i in notebook})
    # Reads hidden with "Exclude selected" (stores/readActionsStore.ts; ReadTrack effectiveExcludeIds).
    excluded = {str(i) for i in (_per_key(fe, 'excludedReadIds', key) or []) if i}
    nodes = fe.get('clusterTreeNodes') or {}
    active_id = fe.get('activeClusterTreeNodeId')
    branch_node = nodes.get(active_id) if isinstance(nodes, dict) and active_id else None
    # (branchScopesPanel: a child branch limits only the panels it was computed for; a refinement keeps every read.)
    branch_active = bool(isinstance(branch_node, dict) and branch_node.get('parentId')
                         and not branch_node.get('refinement')
                         and isinstance(branch_node.get('assignments'), dict) and key in branch_node['assignments'])

    def scope_ids(focus_set, include_all):
        if focus_set:
            return {r for r, c in assignments.items() if c in focus_set}
        return set(assignments) if include_all else None

    return {
        'assignments': assignments,
        'fitted_assignments': fitted_assignments,
        'order': _shared_cluster_order(fe, key),
        'sort': [str(r) for r in (_per_key(fe, 'readSortOrder', key) or [])],
        'focus': focus,
        'filter': filt,
        'filter_sets': filter_sets,
        'has_opaque_combo': has_opaque_combo,
        'has_multi_suffix_combo': has_multi_suffix_combo,
        'has_notebook_filter': _per_key(fe, 'jupyterReadFilter', _panel_dataset_id(fe, key)) is not None,
        'excluded': excluded,
        'has_cluster': bool(assignments),
        'branch_active': branch_active,
        'branch_ids': scope_ids(focus if branch_active else None, branch_active),
        'root_focus_ids': None if branch_active else scope_ids(focus, False),
        'selected': _id_set(_per_key(fe, 'selectedReadIds', key)) or set(),
    }


def refill_model(fe: dict, panel, chrom, start, end, st: dict):
    """The stored fit a panel's drawn state is refilled with (cluster_refill_state), as (model label space, patterns,
    centroids, peaks), or None when the refill doesn't apply to it (as refillRequestKey)."""
    live_refilled = bool((fe.get('clusterRefillInfo') or {}).get(panel.state_key))
    if fe.get('clusterRefill', True) is False or not st['focus'] or (not st['assignments'] and not live_refilled) or st['branch_active']:
        return None
    if panel.strand or panel.region or str(chrom).startswith('meta:'):
        return None
    # As refillRequestKey: panels with their own reference, read subset or haplotype keep their fit as it is; a fit
    # a merge or a split cleared (no model signature) would bring the clusters it numbered back.
    raw = next((p for p in fe.get('panels') or [] if isinstance(p, dict) and p.get('id') == panel.id), {})
    if raw.get('viewportOverride') or raw.get('genome') or raw.get('readSubset') or raw.get('liftHap'):
        return None
    if not fe.get('clusterModelSignature'):
        return None
    patterns = {int(k): [int(x) for x in v] for k, v in (fe.get('clusterPatterns') or {}).items()}
    centroids = {int(k): [float(x) for x in v] for k, v in (fe.get('clusterCentroids') or {}).items()}
    if not patterns and not centroids:
        return None
    peaks = [p for p in (fe.get('clusterPeakRegions') or []) if isinstance(p, dict)]
    if not peaks or any(p.get('genome') for p in peaks):
        return None
    if not any((not p.get('chrom') or p.get('chrom') == chrom) and p['start'] < end and p['end'] > start
               for p in peaks):
        return None
    # Only a panel the model's fit numbered (refillModelSpace: the model's recorded fit, else the space most clustered
    # panels are in); the pass's labels are in that fit.
    spaces = fe.get('clusterLabelSpace') or {}
    model_space = fe.get('clusterModelLabelSpace')
    if not model_space:
        tally: dict = {}
        for k, a in (fe.get('clusterAssignments') or {}).items():
            if a:
                sp = spaces.get(k) or 'default'
                tally[sp] = tally.get(sp, 0) + 1
        model_space = max(tally, key=tally.get) if tally else None
    if (spaces.get(panel.state_key) or 'default') != (model_space or 'default'):
        return None
    # A fit matched to an earlier fit's numbers refills only the panels it labelled (its model is not the others').
    fit_keys = fe.get('clusterModelFitKeys')
    if isinstance(fit_keys, list) and panel.state_key not in {str(k) for k in fit_keys}:
        return None
    return model_space, patterns, centroids, peaks


def cluster_refill_state(ctx: TrackContext, st: dict) -> dict:
    """The browser's cluster refill (features/clusterRefill, "Fill from all reads", default on): while clusters are
    hidden, every working-set read of the panel's view (under the figure's read filters, which compose.view_filters
    sets) is assigned to the stored fit, the fit's labels kept, so the figure draws the visible clusters' members from
    the whole working set as the browser does. Assignments that already cover the working set (a live tab's, after its
    pass) come back unchanged; a view saved before its pass ran is filled."""
    fe, panel = ctx.fe, ctx.panel
    model = refill_model(fe, panel, ctx.chrom, ctx.start, ctx.end, st)
    if model is None:
        return st
    model_space, patterns, centroids, peaks = model
    from models.requests import AssignToClustersRequest
    from services.clustering_endpoint import run_assign_to_clusters_endpoint
    from services.read_policy import current_read_policy
    try:
        max_distance = min(1.0, max(0.0, float(fe.get('clusterRefillMaxDistance', 0.5))))
    except (TypeError, ValueError):
        max_distance = 0.5
    # Empty filter intersection: no reads in scope to refill (Round 25 M2 / Round 33 M4).
    # Short-circuit only on genuinely empty restrictions or proven-empty literal intersections,
    # never on multi-suffix alias combinations (e.g. panel `r` AND notebook `r_1_2` matching `r_1`).
    if any(not s for s in (st.get('filter_sets') or ())):
        return st
    if (
        st['filter'] is not None
        and not st['filter']
        and not st.get('has_opaque_combo')
        and not st.get('has_multi_suffix_combo')
    ):
        return st
    # Preserve conjunctive multi-filter semantics (Round 31 M6) and ordinary numeric-suffix
    # alias semantics (Round 31 M5) identically to frontend clusterTargets / useClusterRefill:
    # expand each ordinary restriction into its own conjunctive filter_group (read_matches_id_filter
    # applies once per group without double-stripping).
    raw_filter_sets = [s for s in (st.get('filter_sets') or ()) if s]
    has_ordinary_suffix = lambda s: any(
        not str(i).startswith(('alignment-record:', 'lift-cohort:v1 ', 'lift-record:v1 '))
        and strip_segment_suffix(str(i)) != str(i)
        for i in s
    )
    use_refill_groups = bool(
        st.get('has_opaque_combo')
        or (len(raw_filter_sets) > 1 and any(has_ordinary_suffix(s) for s in raw_filter_sets))
        or (st['filter'] is not None and has_ordinary_suffix(st['filter']))
    )
    if use_refill_groups:
        source_sets = raw_filter_sets if raw_filter_sets else ([st['filter']] if st['filter'] is not None else [])
        mixed_refill_groups = [sorted(_expand_filter_group(s, exact=False)) for s in source_sets if s] or None
        ordinary_refill_ids = None
    else:
        mixed_refill_groups = None
        ordinary_refill_ids = sorted(st['filter']) if st['filter'] is not None else None
    pin_ids = [str(x) for x in (fe.get('pinnedReadIds') or []) if x]
    body = dict(
        dataset_ids=[panel.dataset_id],
        peak_regions=[{'start': int(p['start']), 'end': int(p['end']), 'mode': p.get('mode') or 'accessibility'}
                      for p in peaks],
        cluster_patterns=patterns,
        overlap_mode=fe.get('dynamicOverlapMode') or 'aggressive',
        subnucleosomal_threshold=int(_num(fe.get('subnucleosomalThreshold'), 90)),
        accessibility_threshold=float(_num(fe.get('accessibilityThreshold'), 0.5)),
        sample_seed=fe.get('analysisSampleSeed') or DEFAULT_SEED,
        cluster_feature_rules=list(fe.get('clusterFeatureRules') or []),
        cluster_metric_cohort=fe.get('clusterMetricCohort') or None,
        max_distance=max_distance,
        pin_ids=pin_ids or None,
        # One window: the panel's view and displayed reads apart from focus (its read filter, split, notebook
        # filter; less its hidden reads), as the browser's pass (utils/panelDisplayScope).
        # Pass conjunctive filter_groups directly in the viewport request so mixed restrictions survive
        # working-set caps (Round 27 M4) and expand ordinary segment aliases (Round 27 M6).
        viewports=[{'dataset_id': panel.dataset_id, 'result_key': panel.state_key, 'chrom': ctx.chrom,
                    'start': int(ctx.start), 'end': int(ctx.end),
                    'read_ids': ordinary_refill_ids,
                    'filter_groups': mixed_refill_groups,
                    'exclude_read_ids': sorted(st['excluded']) or None,
                    'fitted_read_ids': sorted(st.get('fitted_assignments') or {}) or None}],
        label_space=model_space if model_space and model_space != 'default' else None,
    )
    if not patterns:
        body.update(cluster_centroids=centroids, cluster_peak_widths=[int(w) for w in fe.get('clusterPeakWidths') or []])
    spanning = bool(fe.get('spanningOnly'))
    key = ('cluster-refill', panel.dataset_id, ctx.chrom, int(ctx.start), int(ctx.end), spanning,
           current_read_policy(ctx.state).key(), json.dumps(body, sort_keys=True, default=str))

    def load():
        res = run_assign_to_clusters_endpoint(state=ctx.state, req=AssignToClustersRequest(**body), chrom=ctx.chrom,
                                              start=int(ctx.start), end=int(ctx.end), spanning=spanning, publish=False)
        return ((res.get('results') or {}).get(panel.state_key) or {}).get('assignments') or {}

    returned = ctx.data.get(key, load)
    if not returned:
        return st
    # Protect only genuine fitted labels (never transient dynamic pan additions; Round 18 H4).
    fitted = st.get('fitted_assignments') if st.get('fitted_assignments') is not None else st['assignments']
    # The working set's labels, a fitted read keeping its own (mergeRefill).
    final = {str(r): fitted.get(str(r), int(c)) for r, c in returned.items()}
    focus = st['focus']
    return {**st, 'assignments': final, 'has_cluster': True,
            'root_focus_ids': {r for r, c in final.items() if c in focus}}


def _layer_available(ds: dict, key: str) -> bool:
    layers = ds.get('available_layers') or {}
    lt = ds.get('layer_type')
    if layers.get(key) or lt == key:
        return True
    if key == 'm6a' and (layers.get('mod') or lt == 'mod'):
        return True
    if key == 'mod' and (layers.get('m6a') or lt == 'm6a'):
        return True
    if key == 'fire':
        return bool(layers.get('fire') or layers.get('msp') or lt == 'msp')
    if ds.get('data_type') == 'bam' and not ds.get('available_layers'):
        return key in ('footprint', 'nuc', 'tf', 'fire', 'msp', 'mod', 'm6a')
    return False


def _metaprofile_key(layer: Optional[str]) -> Optional[str]:
    if not layer:
        return None
    key = 'fire' if layer == 'msp' else layer
    return 'nuc' if key == 'footprint' else key


def _active_metaprofile_ids(fe: dict) -> set:
    ids = set()
    for comp in fe.get('compositeTracks') or []:
        if not isinstance(comp, dict) or not comp.get('visible', True) or comp.get('kind') != 'metaprofile':
            continue
        for src in comp.get('sources') or []:
            ref = (src or {}).get('ref') or {}
            if not src.get('visible') or ref.get('kind') != 'metaprofile':
                continue
            rule = ref.get('ruleId')
            key = _metaprofile_key('m6a' if rule == 'mod' else rule)
            if key:
                ids.add(key)
    return ids


def _default_metaprofile_toggles(fe: dict) -> dict:
    """What the default metaprofile shows (ReadTrack's defaultMetaprofileToggles; it replaced the retired
    enabledMetaProfiles). Saved sessions carry its source flags already following the layers, and its layers are
    requested even while the track is hidden. No default track: the active layers, which `enabledModTypes` covers."""
    out = {}
    for comp in fe.get('compositeTracks') or []:
        if not isinstance(comp, dict) or comp.get('id') != '__default_metaprofile__':
            continue
        for src in comp.get('sources') or []:
            ref = (src or {}).get('ref') or {}
            if not src.get('visible') or ref.get('kind') != 'metaprofile':
                continue
            rule = ref.get('ruleId')
            key = _metaprofile_key('m6a' if rule == 'mod' else rule)
            if key:
                out[key] = True
    return out


def _source_ids(ds: dict, cached: dict, cache_only: bool) -> set:
    from services.figure.defaults import metaprofile_source_entries
    ids = set()
    for entry in metaprofile_source_entries([ds]):
        key = _metaprofile_key('m6a' if entry['key'] == 'mod' else entry['key'])
        if not key:
            continue
        if cache_only:
            if key in ('nuc', 'footprint') or bool((cached or {}).get(key)):
                ids.add(key)
        elif key not in SERVER_METAPROFILE_EXCLUDED_KEYS:
            ids.add(key)
    return ids


def _request_plan(fe: dict, ds: dict) -> dict:
    """What ReadTrack.tsx asks /api/reads/compact for (layers, methylation, qualities)."""
    enabled = fe.get('enabledModTypes') or {}
    meta = _default_metaprofile_toggles(fe)
    active = _active_metaprofile_ids(fe)
    cached = _source_ids(ds, fe.get('cachedLayerTypes') or {}, True)
    layer_backed = _source_ids(ds, {}, False)

    wants_methyl = any(enabled.get(k) or meta.get(k) or k in active or k in cached for k in METHYLATION_LAYER_KEYS)
    needs_methyl = wants_methyl and any(_layer_available(ds, k) for k in METHYLATION_LAYER_KEYS)

    names: set = set()

    def add(key, on):
        if not on:
            return
        canon = 'fire' if key == 'msp' else key
        if canon == 'deam_opportunity' or canon in PRIMARY_INTERVAL_LAYER_KEYS or canon in METHYLATION_LAYER_KEYS:
            return
        if canon == 'fire':
            names.add('fire')
        elif _layer_available(ds, canon):
            names.add(canon)

    for k, v in enabled.items():
        add(k, v)
    for k, v in meta.items():
        add(k, v)
    for k in cached | active:
        add(k, True)
    if fe.get('footprintAnalysisLayer'):
        add(fe['footprintAnalysisLayer'], True)
    available = [n for n, p in (ds.get('available_layers') or {}).items() if p]
    if names & {'nuc_sr', 'tf_sr'}:
        names |= {n for n in ('nuc_sr', 'tf_sr') if n in available}
    if 'tf_consensus' in names and 'tf_sr' in available:
        names.add('tf_sr')
    requested = sorted(names)

    cmap = fe.get('activeColormap') or {}
    edge = cmap.get('edgeAmbiguity') or {}
    edge_active = edge.get('mode') in ('soft', 'loose') and bool(edge.get('applyNuc') or edge.get('applyTf'))

    def needs_qualities(layers):
        if not layers:
            return False
        req = {('fire' if l == 'msp' else l) for l in layers}

        def includes(layer):
            key = 'fire' if layer == 'msp' else layer
            return bool(key) and (key in req or (key == 'fire' and 'msp' in req))
        if req & {'nuc_sr', 'tf_sr', 'tf_consensus', 'tf_cross_consensus'}:
            return True
        qs = cmap.get('qualityShading') or {}
        if qs.get('enabled') and qs.get('mode') == 'quality':
            return True
        if any(f.get('enabled') and _num(f.get('minValue'), 0) > 0 and includes(f.get('layer'))
               for f in cmap.get('qualityFilters') or [] if isinstance(f, dict)):
            return True
        for rule in cmap.get('rules') or []:
            if not rule.get('enabled') or not rule.get('qualityGates'):
                continue
            targets = rule.get('targetLayers') or []
            if not targets or any(includes(t) for t in targets):
                return True
        return False

    server_meta = sorted(active)
    if not server_meta or any(k not in layer_backed for k in server_meta):
        server_meta = []
    return {
        'layers': requested,
        'needs_layers': bool(requested) or edge_active,
        'qualities': needs_qualities(requested) or edge_active,
        'methylation': needs_methyl,
        'server_meta_ok': bool(server_meta) and len(server_meta) == len(active),
    }


def _row_height(spec, fe: dict) -> float:
    if spec.read_row_height:
        return max(0.5, float(spec.read_row_height))
    value = fe.get('readRowHeight')
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 1:
        return float(value)
    return DEFAULT_ROW_HEIGHT


COVERAGE_MIN, COVERAGE_MAX, COVERAGE_DEFAULT = 20, 240, 40


def _coverage_height(fe: dict, row, shown: bool = True) -> float:
    """The coverage row (trackRegistry 'coverage'): with Coverage histogram on, its height or the default."""
    if not fe.get('showCoverageHistogram') or not shown:
        return 0
    override = getattr(row, 'height', None)
    if override is None:
        return COVERAGE_DEFAULT
    return max(COVERAGE_MIN, min(COVERAGE_MAX, _num(override, COVERAGE_DEFAULT)))


ROW_COLLAPSE_BAR_HEIGHT = 20
HIDDEN_SUBTRACK_STRIP_HEIGHT = 24


def _fixed_height(ctx: TrackContext, fe_panel: dict) -> float:
    """calcFixedHeight (SubTrackDispatch.tsx): header + non-read tracks of the panel."""
    fe, h = ctx.fe, ctx.heights()
    total = h['panelHeader']
    composites = {c.get('id'): c for c in fe.get('compositeTracks') or [] if isinstance(c, dict)}
    open_panels = {p.get('contentType') for p in fe.get('panels') or [] if isinstance(p, dict)}
    has_fasta = bool(getattr(ctx.state, 'fasta', None) or getattr(ctx.state, 'fasta_path', None))
    sub_tracks = fe_panel.get('subTracks') or [{'type': t.type, 'visible': True, 'heightOverride': t.height}
                                               for t in ctx.panel.tracks]
    for t in sub_tracks:
        if not isinstance(t, dict) or not t.get('visible', True) or t.get('removed'):
            continue
        kind, override = str(t.get('type')), t.get('heightOverride')
        fixed = {'axis': h['axis'], 'meta': h['meta'], 'fire': h['fire'], 'gene': h['gene']}
        if kind in fixed:
            total += override if override is not None else fixed[kind]
        elif kind == 'capture' and 'capture' in open_panels:
            total += override if override is not None else h['capture']
        elif kind == 'primer' and 'primer-design' in open_panels:
            total += override if override is not None else h['primer']
        elif kind == 'sequence' and has_fasta and ctx.end - ctx.start <= 2000:
            total += override if override is not None else h['sequence']
        elif kind.startswith('composite-'):
            comp = composites.get(kind[len('composite-'):])
            if comp and comp.get('visible', True):
                default = h['annotation'] if comp.get('kind') == 'annotation' else h['ortho']
                total += override if override is not None else default
        # consensus / microc / coacc / ortho-* depend on browser-only state (not counted)
    if any(isinstance(t, dict) and not t.get('visible', True) and not t.get('removed') for t in fe_panel.get('subTracks') or []):
        total += HIDDEN_SUBTRACK_STRIP_HEIGHT
    return total


def _read_area_height(ctx: TrackContext) -> float:
    """The browser's read-track height for this panel (TrackContainer.tsx), for fit-mode capacity."""
    fe, spec = ctx.fe, ctx.spec
    layout = {}
    if spec.source == 'current':
        layout = (getattr(ctx.state, 'live_figure_state', None) or {}).get('layout') or {}
    panels = [p for p in fe.get('panels') or [] if isinstance(p, dict)]
    rows = {(p.get('layoutRow') if p.get('layoutRow') is not None else (1 if p.get('layoutPosition') == 'column' else 0))
            for p in panels if not p.get('collapsed')} or {0}
    collapsed_rows = set(fe.get('collapsedRows') or [])
    expanded = max(1, len(rows - collapsed_rows))
    area = _num(layout.get('height'), 0) or DEFAULT_PANEL_HEIGHT
    reserved = ROW_COLLAPSE_BAR_HEIGHT * len(rows)
    panel_h = max(200, math.floor((area - reserved) / expanded))
    fe_panel = next((p for p in panels if str(p.get('id')) == ctx.panel.id), {})
    height = max(MIN_READ_TRACK_HEIGHT, panel_h - _fixed_height(ctx, fe_panel))
    cov_row = next((t for t in ctx.panel.tracks if t.type == 'coverage'), None)
    return height - _coverage_height(fe, cov_row, 'coverage' not in (getattr(ctx.panel, 'rows_off', set()) or set()))


# --------------------------------------------------------------------------
# which reads (useReadTrackData.ts)
# --------------------------------------------------------------------------
def _hydrate(read: dict) -> dict:
    """hydrateDerivedReadLayers: nuc derived from the primary stream."""
    if 'nuc' not in (read.get('derived_layers') or []) or (read.get('layers') or {}).get('nuc'):
        return read
    nuc = [iv for iv in read.get('intervals') or [] if iv[2] > 0]
    if not nuc:
        return read
    out = dict(read)
    out['layers'] = {**(read.get('layers') or {}), 'nuc': {'intervals': nuc}}
    return out


def _fetch(ctx: TrackContext, plan: dict, max_reads: int, filter_param: str, server_meta: bool,
           profile_cap: int, excluded=None, full_working_set_override: bool = False, use_compact_all_sampling: bool = False,
           exact_filter_ids: bool = False, filter_groups=None) -> dict:
    """The exact /api/reads/compact request useReadTrackData.ts sends for this panel.

    DataCache.compact_reads can't express every parameter the browser sends
    (min_footprints, include_layer_qualities=false, the metaprofile request),
    and those change which reads the server samples, so the request is
    issued here through DataCache.get with a key of all its parameters.
    """
    from services.read_endpoint import compact_reads_payload_for_request
    from services.lift.capability import require

    # Figure read tracks paint extent hulls: refused for live-lift datasets (§3.10).
    require(ctx.state.get_dataset(ctx.panel.dataset_id) if hasattr(ctx.state, 'get_dataset') else None, 'figure')
    fe, ds = ctx.fe, ctx.panel.dataset
    meta_layers = sorted(_active_metaprofile_ids(fe)) if server_meta else []
    params = dict(
        chrom=ctx.chrom, start=ctx.start, end=ctx.end, max_reads=int(max_reads),
        spanning=bool(fe.get('spanningOnly')), dataset_id=ctx.panel.dataset_id,
        include_methylation=bool(plan['methylation']), include_layers=bool(plan['needs_layers']),
        layer_names=','.join(plan['layers']) or None, include_layer_qualities=bool(plan['qualities']),
        ml_threshold=125,
        fill_gap_size=int(_num(fe.get('fillGapSize'), 0)) if fe.get('fillSmallGaps') and _num(fe.get('fillGapSize'), 0) > 0 else None,
        min_fp_quality=int(_num(fe.get('minFpQuality'), 0)) if ds.get('data_type') == 'bam' else 0,
        # -1: "All reads, including uncalled" (uncalled reads are hidden at every threshold).
        min_footprints=int(_num(fe.get("minFootprints", DEFAULT_MIN_FOOTPRINTS), DEFAULT_MIN_FOOTPRINTS)),
        filter_ids=(list(filter_param) if isinstance(filter_param, tuple) else filter_param) or None,
        filter_groups=(list(filter_groups) if filter_groups else None),
        exact_filter_ids=bool(exact_filter_ids),
        hide_terminal_gaps=bool(fe.get('hideTerminalGaps', True)),
        terminal_gap_threshold=int(_num(fe.get('terminalGapThreshold'), 500)),
        infer_legacy_layers=bool(fe.get('legacyLayerInference', True)),
        legacy_nuc_min_size=int(_num(fe.get('legacyNucMinSize'), 90)),
        include_duplicates=bool(fe.get('showDuplicateReads')), include_qcfail=bool(fe.get('showQcFailReads')),
        include_metaprofile=bool(server_meta),
        profile_max_reads=int(profile_cap) if server_meta else 1000,
        metaprofile_layers=','.join(meta_layers) or None,
        sample_seed=fe.get('analysisSampleSeed') or DEFAULT_SEED,
        strand=ctx.panel.strand,
        # SV display (fb-n9-sv): each read's events and the panel's SV summary.
        min_sv_len=sv.settings(fe)[1],
        include_sv_summary=sv.settings(fe)[0] and ds.get('data_type') == 'bam',
        sv_conflict_options=(
            json.dumps(fe.get('svConflictOptions'), sort_keys=True)
            if isinstance(fe.get('svConflictOptions'), dict)
            else (str(fe.get('svConflictOptions')) if fe.get('svConflictOptions') else None)
        ),
        include_cigar=bool(ds.get('data_type') == 'bam' and any((fe.get('enabledCigarTypes') or {}).values())),
        full_working_set=bool(
            full_working_set_override
            or fe.get('readDisplayMode') == 'all'
            or (fe.get('loadAllReads') or {}).get(ctx.panel.dataset_id)
        ),
        pin_ids=(
            (
                json.dumps([str(x) for x in (fe.get('pinnedReadIds') or []) if x])
                if any((',' in str(x) or str(x).strip().startswith('[')) for x in (fe.get('pinnedReadIds') or []) if x)
                else ','.join(str(x) for x in (fe.get('pinnedReadIds') or []) if x)
            ) or None
        ),
    )
    if ctx.panel.strand:
        params['include_methylation'] = True  # a read's strand comes from its deamination marks
    # The panel's reads hidden with Hide read leave its SV summary, as the browser panel asks (sv_hidden_reads; merge
    # audit 63 Codex 32 r3 #15); in the key.
    sv_hidden = tuple(sorted(excluded)) if excluded and params['include_sv_summary'] else ()
    if use_compact_all_sampling:
        params['request_mode'] = 'compact_all'
    key = (('reads-compact',) + tuple(sorted(
        (k, tuple(tuple(sorted(g)) for g in v) if k == 'filter_groups' and isinstance(v, list)
         else (tuple(v) if isinstance(v, list) else v))
        for k, v in params.items()
    )) + (('sv_hidden', sv_hidden),))
    def load():
        # The figure's own terminal-gap rule (Hide terminal gaps + Max gap), whatever request runs it.
        from services.read_endpoint import sv_summary_hidden
        from services.signal_evidence import max_terminal_gap_for_request
        call_params = {k: v for k, v in params.items() if k != 'request_mode'}
        if use_compact_all_sampling:
            from services.analysis_query import AnalysisReadQuery
            from services.read_endpoint import compact_all_dataset_result, normalize_min_footprints_choice
            from services.read_pins import parse_pin_ids, pinned_reads
            norm = normalize_min_footprints_choice(call_params)
            q = AnalysisReadQuery.from_request(
                ctx.state,
                capability='display',
                chrom=norm['chrom'],
                start=norm['start'],
                end=norm['end'],
                spanning=norm['spanning'],
                dataset_ids=[norm['dataset_id']],
                sample_seed=norm['sample_seed'],
                min_footprints=norm['min_footprints'],
                hide_uncalled=norm.get('hide_uncalled'),
                include_methylation=norm['include_methylation'],
                include_layers=norm['include_layers'],
                requested_layers=(norm['layer_names'].split(',') if norm.get('layer_names') else None),
                include_layer_qualities=norm['include_layer_qualities'],
                infer_legacy_layers=norm['infer_legacy_layers'],
                legacy_nuc_min_size=norm['legacy_nuc_min_size'],
            )
            with max_terminal_gap_for_request(norm['terminal_gap_threshold'] if norm['hide_terminal_gaps'] else 0), \
                    pinned_reads(parse_pin_ids(norm.get('pin_ids'))), \
                    sv_summary_hidden(sv_hidden):
                res_pair = compact_all_dataset_result(
                    state=ctx.state,
                    dataset_id=norm['dataset_id'],
                    query=q,
                    chrom=q.chrom,
                    start=norm['start'],
                    end=norm['end'],
                    region_width=norm['end'] - norm['start'],
                    spanning=norm['spanning'],
                    max_reads=norm['max_reads'],
                    downsample=None,
                    coverage_sample=not norm['spanning'],
                    include_methylation=norm['include_methylation'],
                    ml_threshold=norm['ml_threshold'],
                    min_fp_quality=norm['min_fp_quality'],
                    hide_terminal_gaps=norm['hide_terminal_gaps'],
                    terminal_gap_threshold=norm['terminal_gap_threshold'],
                    include_layers=norm['include_layers'],
                    requested_layers=q.requested_layers,
                    include_layer_qualities=norm['include_layer_qualities'],
                    include_metaprofile=False,
                    profile_max_reads=norm['profile_max_reads'],
                    min_footprints=norm['min_footprints'],
                    fill_gap_size=norm['fill_gap_size'],
                    infer_legacy_layers=norm['infer_legacy_layers'],
                    legacy_nuc_min_size=norm['legacy_nuc_min_size'],
                    sample_seed=q.sample_seed,
                    include_duplicates=norm['include_duplicates'],
                    include_qcfail=norm['include_qcfail'],
                    min_sv_len=norm['min_sv_len'],
                    include_sv_summary=norm['include_sv_summary'],
                    sv_conflict_options=norm.get('sv_conflict_options'),
                    hide_uncalled=norm.get('hide_uncalled'),
                    full_working_set=norm['full_working_set'],
                )
                if not res_pair:
                    return {'reads': []}
                _ds_id, result = res_pair
                return result or {'reads': []}
        with max_terminal_gap_for_request(call_params['terminal_gap_threshold'] if call_params['hide_terminal_gaps'] else 0), \
                sv_summary_hidden(sv_hidden):
            return compact_reads_payload_for_request(ctx.state, **call_params)
    return ctx.data.get(key, load)


def quant_active(fe: dict) -> bool:
    """ReadTrack's quantActive: named windows saved, or the Quantify card open. While it holds, the read track
    computes its curve from the panel's reads (no server metaprofile), so a window's bars and the curve inside it
    come from the same reads and bins (features/windowQuant)."""
    wq = fe.get('windowQuant') if isinstance(fe, dict) else None
    if not isinstance(wq, dict):
        return False
    return bool(wq.get('windows')) or bool(wq.get('openIn'))


def _display(ctx: TrackContext, quantifying: bool = False) -> dict:
    """Memoized per panel: the reads the browser draws, in order, plus counts. ``quantifying``: as the browser draws
    them while its Quantify card is open (quant_active), whatever the session saved: what the card reads."""
    saved = quant_active(ctx.fe)
    # The session's own state keeps the plain key (the manifest reads it); a forced card-open view has its own.
    key = ('reads-view' if saved or not quantifying else 'reads-view-quantifying', ctx.panel.id, ctx.panel.strand) + ctx.region
    return ctx.data.get(key, lambda: _compute_display(ctx, saved or quantifying))


def _compute_display(ctx: TrackContext, quantifying: bool = False) -> dict:
    fe, spec, panel = ctx.fe, ctx.spec, ctx.panel
    st = drawn_panel_state(ctx)
    plan = _request_plan(fe, panel.dataset)
    region = ctx.end - ctx.start
    max_region = _num(fe.get('maxRegionForReads'), 100_000)
    n_datasets = len(getattr(ctx.state, 'datasets', {}) or {}) or len(spec.panels)
    # canUseServerMetaprofile (ReadTrack.tsx): disabled for quantActive, notebook filters, opaque combos,
    # and multi-restriction scopes that cannot be represented as one server filter (Round 24 H3).
    use_server_meta = (
        plan['server_meta_ok'] and not quantifying and not st['has_cluster'] and n_datasets <= 1
        and not st.get('has_notebook_filter')
        and not st.get('has_opaque_combo')
        and len(st.get('filter_sets') or ()) <= 1
        and (st['filter'] is None or 0 < len(st['filter']) <= 5000)
        and not st['excluded']
    )
    base = {'state': st, 'plan': plan, 'reads': [], 'pool': [], 'payload': {}, 'zoomed_out': region > max_region,
            'use_server_meta': use_server_meta}
    if base['zoomed_out']:
        return base

    display_max = max(1, min(200_000, int(_num(fe.get('allReadsDisplayCap'), 0) or DEFAULT_ALL_READS_DISPLAY_CAP)))
    bg_cap = fe.get('backgroundReadCap')
    profile_cap = 0 if bg_cap is None else max(1, min(1_000_000, int(_num(bg_cap, 1000))))
    mode = fe.get('readDisplayMode') or 'sample'
    downsample = fe.get('downsampleCount')
    panel_cap = spec.panel_max_reads(panel) if hasattr(spec, 'panel_max_reads') else spec.max_reads
    if panel_cap:
        fit_limit = max(1, int(panel_cap))
        desired = fit_limit
        sample_display = mode != 'all'
    elif mode == 'all':
        fit_limit = math.inf
        desired = display_max
        sample_display = False
    else:
        capacity = display_capacity(_read_area_height(ctx), fe.get('readRowHeight', 1),
                                    fe.get('readSeparatorMode') or 'auto',
                                    _num(fe.get('readSeparatorMinHeight'), 3), _num(fe.get('readSeparatorWidth'), 1))
        fit_limit = min(downsample if downsample and downsample > 0 else math.inf, capacity, display_max)
        desired = fit_limit
        sample_display = True
    fetch_cap = max(1, math.floor(desired))

    clustered = set(st['assignments']) or None
    # Mirror useReadTrackData.ts unfilteredDynamic + savedFitActive so dynamically reassigned
    # unfocused panels fetch the exact same display cohort as the browser canvas (respecting
    # clusterWindows panel selection, modelReassignmentKeys label space, and full fit_cohort_key).
    all_panels = [p for p in (fe.get('panels') or []) if isinstance(p, dict)]
    raw_panel = next((p for p in all_panels if p.get('id') == panel.id), {})
    selected_panel_ids = {str(x) for x in (fe.get('selectedDatasets') or []) if x}
    # clusterWindows checks !selectedDatasets.size || selectedDatasets.has(panel.id) directly (no linkGroup expansion).
    panel_is_selected_target = (not selected_panel_ids) or (str(panel.id) in selected_panel_ids)
    prep_sample = (fe.get('clusterPreparationSamples') or {}).get(panel.state_key)
    saved_fit_cohort_key = prep_sample.get('fit_cohort_key') if isinstance(prep_sample, dict) else None
    at_displayed_only_fit = False
    if (
        isinstance(prep_sample, dict)
        and prep_sample.get('method') == 'displayed_only_v1'
        and prep_sample.get('chrom') == ctx.chrom
        and prep_sample.get('start') == ctx.start
        and prep_sample.get('end') == ctx.end
    ):
        cur_seed = fe.get('analysisSampleSeed') or DEFAULT_SEED
        prep_seed = prep_sample.get('sample_seed')
        seed_matches = (prep_seed is None or str(prep_seed) == str(cur_seed))
        if not seed_matches:
            at_displayed_only_fit = False
        elif saved_fit_cohort_key:
            at_displayed_only_fit = _fit_cohort_key_matches_fe(saved_fit_cohort_key, fe, panel.dataset_id, state=ctx.state)
        else:
            at_displayed_only_fit = True
    has_other_scope_filter = bool(
        st['branch_active']
        or st['filter'] is not None
        or st.get('has_opaque_combo')
        or st['root_focus_ids']
    )
    spaces = fe.get('clusterLabelSpace') or {}
    model_space = fe.get('clusterModelLabelSpace')
    if not model_space:
        # Mirror dominantLabelSpace(s, Object.values(getStateKeyMap(...)).flat()):
        # group deduplicated state keys by dataset in target-dataset order (matching getStateKeyMap).
        ds_panels = [p for p in all_panels if p.get('contentType') == 'dataset' and p.get('datasetId')]
        if selected_panel_ids:
            sel_groups = {p.get('linkGroup') for p in ds_panels if str(p.get('id')) in selected_panel_ids and p.get('linkGroup')}
            target_panels = [
                p for p in ds_panels
                if str(p.get('id')) in selected_panel_ids or (p.get('linkGroup') and p.get('linkGroup') in sel_groups)
            ]
        else:
            target_panels = ds_panels
        by_dataset: dict[str, list[str]] = {}
        for p in target_panels:
            did = str(p.get('datasetId'))
            sk = str(p.get('stateKey') or did)
            bucket = by_dataset.setdefault(did, [])
            if sk not in bucket:
                bucket.append(sk)
        if not selected_panel_ids:
            for d in (fe.get('datasets') or []):
                did = str(d.get('id')) if isinstance(d, dict) and d.get('id') else ''
                if did and did not in by_dataset:
                    by_dataset[did] = [did]
        ordered_target_keys = [k for sks in by_dataset.values() for k in sks]
        if not ordered_target_keys:
            ordered_target_keys = list((fe.get('clusterAssignments') or {}).keys())
        tally: dict = {}
        all_assigns = fe.get('clusterAssignments') or {}
        for k in ordered_target_keys:
            if all_assigns.get(k):
                sp = spaces.get(k) or 'default'
                tally[sp] = tally.get(sp, 0) + 1
        model_space = max(tally, key=tally.get) if tally else None
    # modelReassignmentKeys uses label-space compatibility (unclustered or matching model_space);
    # clusterModelFitKeys belongs to focused refill only (refill_model above).
    panel_in_model = (
        not st['has_cluster']
        or (spaces.get(panel.state_key) or 'default') == (model_space or 'default')
    )
    main_chrom = fe.get('chrom')
    main_start = fe.get('start')
    main_end = fe.get('end')
    shows_main_view = (
        main_chrom is None
        or (ctx.chrom == main_chrom and ctx.start == main_start and ctx.end == main_end)
    )
    panel_dynamically_reassigned = bool(
        fe.get('dynamicClustering')
        and panel_is_selected_target
        and shows_main_view
        and not st['branch_active']
        and (bool(fe.get('clusterPatterns')) or bool(fe.get('clusterCentroids')))
        and bool(fe.get('clusterPeakRegions'))
        and panel_in_model
    )
    saved_fit_active = bool(at_displayed_only_fit and st['has_cluster'] and not st['focus'] and not st['branch_active'])
    unfiltered_dynamic = bool(
        not has_other_scope_filter
        and not saved_fit_active
        and panel_dynamically_reassigned
        and clustered
    )
    fitted_ids_raw = prep_sample.get('fitted_read_ids') if (saved_fit_active and isinstance(prep_sample, dict)) else None
    saved_fit_clustered = ({str(x) for x in fitted_ids_raw} or None) if isinstance(fitted_ids_raw, list) and fitted_ids_raw else clustered
    request_clustered = None if unfiltered_dynamic else (saved_fit_clustered if saved_fit_active else clustered)
    # Only placement-specific live-lift IDs are lossy; native numeric-suffix/comma IDs travel losslessly
    # via exact_filter_ids=True (Round 25 M1).
    saved_fit_lossy = bool(saved_fit_active and saved_fit_clustered and any(
        str(i).startswith(('lift-cohort:v1 ', 'lift-record:v1 ')) for i in saved_fit_clustered
    ))
    def _set_has_opaque(s) -> bool:
        return bool(s) and any(
            str(i).startswith(('alignment-record:', 'lift-cohort:v1 ', 'lift-record:v1 '))
            for i in s
        )
    def _set_is_pure_qualified(s) -> bool:
        return _is_pure_qualified_set(s)
    # Use a single cluster-derived set (branch_ids / root_focus_ids are already subsets of
    # request_clustered in the same identity namespace) so focused qualified clusters without
    # conflicting filters do not falsely trigger mixed-opaque fallback (Round 21 M3).
    cluster_scope_set = (
        st['branch_ids'] if st['branch_active']
        else (st['root_focus_ids'] if st['root_focus_ids'] is not None else request_clustered)
    )
    active_scope_sets = [s for s in (st.get('filter_sets') or []) if s is not None]
    if cluster_scope_set is not None:
        active_scope_sets.append(cluster_scope_set)
    # Round 24 M2: intersect all restrictions expressed exclusively in the qualified alignment-record
    # namespace before sampling; for genuinely mixed namespaces, pass all representable groups so the
    # server evaluates membership against complete row identities before applying max_working_reads.
    qualified_only_sets = [s for s in active_scope_sets if _set_is_pure_qualified(s)]
    other_scope_sets = [s for s in active_scope_sets if not _set_is_pure_qualified(s)]
    empty_qualified_intersection = any(len(s) == 0 for s in (st.get('filter_sets') or []))
    if not empty_qualified_intersection and len(qualified_only_sets) > 1:
        intersected_qualified = set.intersection(*qualified_only_sets)
        if not intersected_qualified:
            empty_qualified_intersection = True
            effective_scope_sets = []
        else:
            effective_scope_sets = [intersected_qualified, *other_scope_sets]
    elif empty_qualified_intersection:
        effective_scope_sets = []
    else:
        effective_scope_sets = list(active_scope_sets)
    has_mixed_opaque_scope = (
        not empty_qualified_intersection
        and len(effective_scope_sets) > 1
        and any(_set_has_opaque(s) for s in effective_scope_sets)
    )
    numeric_suffix_needs_full = (
        _has_numeric_suffix_ids(st['root_focus_ids'])
        or (st['branch_active'] and _has_numeric_suffix_ids(st['branch_ids']))
    )
    def _is_representable_scope(s) -> bool:
        return bool(s) and len(s) <= 500_000 and not any(
            str(i).startswith(('lift-cohort:v1 ', 'lift-record:v1 ')) for i in s
        )
    # Explicit native fitted (saved_fit_active), focused, or branched cluster cohort:
    # apply ordinary non-cluster filter alias semantics to the explicit cluster membership first,
    # then request the surviving exact cluster identities with exact_filter_ids=True so adding a
    # redundant filter never re-enables base-alias displacement (Round 25 M1 / Round 26 M2).
    explicit_native_cluster_scope = bool(
        not empty_qualified_intersection
        and not saved_fit_lossy
        and not has_mixed_opaque_scope
        and cluster_scope_set is not None
        and _is_representable_scope(cluster_scope_set)
        and (saved_fit_active or bool(st['focus']) or bool(st['branch_active']))
        and all(_is_representable_scope(s) for s in (st.get('filter_sets') or []))
    )
    surviving_cluster_ids = None
    empty_cluster_filter_intersection = False
    if explicit_native_cluster_scope:
        non_cluster_filters = [s for s in (st.get('filter_sets') or []) if s is not None]
        if not non_cluster_filters:
            surviving_cluster_ids = cluster_scope_set
        else:
            from services.read_selection import compile_filter_groups, read_matches_compiled_groups
            compiled_nc = compile_filter_groups(non_cluster_filters)
            surviving_cluster_ids = {
                cid for cid in cluster_scope_set
                if read_matches_compiled_groups(cid, compiled_nc)
            }
            if not surviving_cluster_ids:
                empty_cluster_filter_intersection = True
    has_multi_ordinary_suffix_scope = bool(
        not empty_qualified_intersection
        and not explicit_native_cluster_scope
        and len(effective_scope_sets) > 1
        and any(
            any(
                not str(i).startswith(('alignment-record:', 'lift-cohort:v1 ', 'lift-record:v1 '))
                and strip_segment_suffix(str(i)) != str(i)
                for i in s
            )
            for s in effective_scope_sets
        )
    )
    has_single_ordinary_suffix_scope = bool(
        not empty_qualified_intersection
        and not explicit_native_cluster_scope
        and not has_mixed_opaque_scope
        and len(effective_scope_sets) == 1
        and _is_representable_scope(effective_scope_sets[0])
        and any(
            not str(i).startswith(('alignment-record:', 'lift-cohort:v1 ', 'lift-record:v1 '))
            and strip_segment_suffix(str(i)) != str(i)
            for i in effective_scope_sets[0]
        )
    )
    filter_groups = None
    use_exact_filter_ids = False
    if empty_qualified_intersection or empty_cluster_filter_intersection:
        from services.read_sets import NO_READS
        filter_param = (NO_READS,)
    elif saved_fit_lossy:
        filter_param = ''
    elif has_mixed_opaque_scope or has_multi_ordinary_suffix_scope:
        # Genuinely mixed namespaces (qualified alignment-record + QNAME) OR multiple ordinary
        # numeric-suffix restrictions (e.g. panel r_1 + notebook r_1_2; Round 32 M6):
        # expand ordinary QNAME filter groups with segment-suffix aliases while keeping
        # qualified identities and explicit cluster cohorts exact.
        rep_groups = [
            _expand_filter_group(s, exact=(s is cluster_scope_set))
            for s in effective_scope_sets
            if _is_representable_scope(s)
        ]
        if len(rep_groups) > 1:
            filter_groups = rep_groups
            filter_param = ''
        else:
            safe_superset = min((s for s in effective_scope_sets if _is_representable_scope(s)), key=len, default=None)
            filter_param = _encode_single_scope_filter(safe_superset)
    elif len(qualified_only_sets) > 1 and len(effective_scope_sets) == 1:
        # All active restrictions were in the qualified alignment-record namespace and intersected cleanly.
        single_q = effective_scope_sets[0]
        filter_param = _encode_single_scope_filter(single_q) if _is_representable_scope(single_q) else ''
        use_exact_filter_ids = bool(filter_param)
    elif explicit_native_cluster_scope and surviving_cluster_ids:
        filter_param = _exact_request_filter_param(surviving_cluster_ids) or _exact_large_filter_ids(surviving_cluster_ids) or ''
        use_exact_filter_ids = bool(filter_param)
    elif has_single_ordinary_suffix_scope:
        # Preserve original ordinary identifiers (e.g. r_1_2) with exact_filter_ids=False so the
        # server performs single-level alias matching (r_1_2 -> r_1) without double-stripping to r (Round 33 M3).
        single_ord = effective_scope_sets[0]
        filter_param = _exact_request_filter_param(single_ord) or _exact_large_filter_ids(single_ord) or ''
        use_exact_filter_ids = False
    elif numeric_suffix_needs_full:
        # Exact focused/branched numeric-suffix cohort combined with another filter (Round 23 M3 / Round 24 M1):
        candidates = [s for s in effective_scope_sets if _is_representable_scope(s)]
        safe_superset = min(candidates, key=len) if candidates else None
        filter_param = _encode_single_scope_filter(safe_superset)
        use_exact_filter_ids = bool(filter_param and safe_superset is cluster_scope_set)
    else:
        filter_param = request_filter_param(
            st['branch_ids'] if st['branch_active'] else None,
            st['filter'],
            st['root_focus_ids'],
            request_clustered,
        )
        if not filter_param and st['branch_active'] and not st['branch_ids']:
            filter_param = request_filter_param(set(), st['filter'], st['root_focus_ids'], request_clustered)
        # Cluster refill, standalone/split filters, branches, and saved fits too large (or comma-bearing)
        # for filter_ids go as an exact registered read list (Round 21 M3 & M6).
        if not filter_param and (
            st['filter'] is not None
            or (st['branch_active'] and st['branch_ids'])
            or (st['focus'] and not st['branch_active'] and st['root_focus_ids'])
            or (saved_fit_active and not has_other_scope_filter and request_clustered)
            or (request_clustered and not unfiltered_dynamic)
        ):
            filter_param = large_request_filter_ids(
                st['branch_ids'] if st['branch_active'] else None,
                st['filter'],
                st['root_focus_ids'],
                request_clustered,
            ) or ''
    cohort = st['root_focus_ids'] or request_clustered
    has_unrepresented_filter = not filter_param and not filter_groups and (
        st['filter'] is not None
        or bool(st.get('filter_sets'))
        or bool(st['branch_active'])
        or bool(cohort)
    )
    full_pool = has_unrepresented_filter or saved_fit_lossy or has_mixed_opaque_scope or numeric_suffix_needs_full
    if full_pool or filter_groups or empty_qualified_intersection:
        use_server_meta = False
    if full_pool:
        max_reads = 0
    elif use_server_meta:
        max_reads = fetch_cap
    else:
        max_reads = 0 if profile_cap == 0 else max(profile_cap, fetch_cap)

    # Multi-dataset batch-eligible requests (both ordinary unclustered panels and unfiltered
    # dynamic panels) use compact_all in the browser (lowest_k stable sampling when spanning=True).
    batch_eligible_ds = [
        d for d in (fe.get('datasets') or [])
        if isinstance(d, dict) and d.get('id') and (d.get('data_type') != 'bam_livelift' or d.get('id') == panel.dataset_id)
    ]
    sv_min_len = _num(fe.get('svMinLen'), 50)
    perf_tier = fe.get('browserPerformanceTier') or (getattr(ctx.state, 'performance', None) or {}).get('effective')
    prefer_individual = (perf_tier == 'high') and (fetch_cap >= 2000)
    use_compact_all_sampling = bool(
        not filter_param
        and not filter_groups
        and not request_clustered
        and not has_mixed_opaque_scope
        and not has_unrepresented_filter
        and not use_server_meta
        and not panel.strand
        and not raw_panel.get('liftHap')
        and not fe.get('fullViewPanelId')
        and not prefer_individual
        and shows_main_view
        and sv_min_len >= 50
        and len(batch_eligible_ds) > 1
        and not any((fe.get('enabledCigarTypes') or {}).values())
    )
    fetch_extra = {}
    if st['excluded']:
        fetch_extra['excluded'] = st['excluded']
    if use_exact_filter_ids:
        fetch_extra['exact_filter_ids'] = True
    if filter_groups:
        fetch_extra['filter_groups'] = filter_groups
    payload = _fetch(ctx, plan, max_reads, filter_param, use_server_meta, profile_cap,
                     full_working_set_override=(saved_fit_lossy or has_mixed_opaque_scope or has_unrepresented_filter or numeric_suffix_needs_full),
                     use_compact_all_sampling=use_compact_all_sampling,
                     **fetch_extra) or {}
    reads = [_hydrate(r) for r in payload.get('reads') or []]

    if not fe.get('showDuplicateReads'):
        reads = [r for r in reads if not r.get('duplicate')]
    if not fe.get('showQcFailReads'):
        reads = [r for r in reads if not r.get('qcfail')]
    from services.read_selection import filter_reads_by_ordinary_id_set, read_matches_id_filter
    if st['excluded']:
        reads = [r for r in reads if not read_matches_id_filter(r, st['excluded'])]
    if st.get('filter_sets'):
        # Evaluate every restriction (panel filter, split, notebook filter) independently using
        # single-level non-sibling ordinary matching (matching backend & frontend; Round 34 H5).
        for fset in st['filter_sets']:
            reads = filter_reads_by_ordinary_id_set(reads, fset)
    elif st['filter'] is not None:
        # An applied filter matching no reads shows none (useReadTrackData.ts).
        reads = filter_reads_by_ordinary_id_set(reads, st['filter'])
    if st['branch_active']:
        ids = st['branch_ids']
        if not ids:
            reads = []
        else:
            expanded = ids | {strip_segment_suffix(i) for i in ids}
            reads = [r for r in reads if read_matches_id_filter(r, expanded)]
    if saved_fit_active and saved_fit_clustered:
        reads = [
            r for r in reads
            if (r.get('analysis_id') and str(r['analysis_id']) in saved_fit_clustered)
            or str(r['id']) in saved_fit_clustered
        ]
    elif has_mixed_opaque_scope and request_clustered and not st['focus'] and not st['branch_active']:
        expanded_clustered = request_clustered | {strip_segment_suffix(i) for i in request_clustered}
        reads = [r for r in reads if read_matches_id_filter(r, expanded_clustered)]
    assignments = st['assignments']
    if st['focus']:
        reads = [r for r in reads if read_cluster_for(assignments, r) in st['focus']]

    order, sort = st['order'], st['sort']
    if sort and st['has_cluster'] and order:
        cpos = {c: i for i, c in enumerate(order)}
        rpos = {r: i for i, r in enumerate(sort)}
        reads = sorted(reads, key=lambda r: (cpos.get(_c999_read(assignments, r), 999), rpos.get(r.get('analysis_id') or r['id'], rpos.get(r['id'], 999999))))
    elif sort:
        rpos = {r: i for i, r in enumerate(sort)}
        reads = sorted(reads, key=lambda r: rpos.get(r.get('analysis_id') or r['id'], rpos.get(r['id'], 999999)))
    elif st['has_cluster'] and order:
        cpos = {c: i for i, c in enumerate(order)}
        reads = sorted(reads, key=lambda r: cpos.get(_c999_read(assignments, r), 999))
    elif st['has_cluster']:
        reads = sorted(reads, key=lambda r: _c999_read(assignments, r))

    seed = fe.get('analysisSampleSeed') or DEFAULT_SEED
    pinned_ids = tuple(str(x) for x in (fe.get('pinnedReadIds') or []) if x)
    if sample_display:
        shown = sample_reads_for_fit(reads, max(1, math.floor(fit_limit)), seed)
    else:
        # An explicit max_reads also caps "all reads" mode.
        shown = reads[:min(display_max, math.floor(fit_limit)) if math.isfinite(fit_limit) else display_max]
    shown = _keep_pinned_reads(shown, reads, pinned_ids)
    # profileReads: the metaprofile's pool is the sorted reads, not the drawn sample.
    pool = reads if profile_cap == 0 else sample_reads_for_fit(reads, profile_cap, seed)
    return {**base, 'reads': shown, 'pool': pool, 'use_server_meta': use_server_meta,
            'payload': payload, 'server_count': len(payload.get('reads') or [])}


def display_read_ids(ctx: TrackContext) -> list:
    """The reads this panel draws (the browser's activeReadIds), e.g. for peak scans."""
    return [r.get('analysis_id') or r['id'] for r in _display(ctx).get('reads') or []]


def profile_view(ctx: TrackContext) -> dict:
    """{pool, use_server_meta, zoomed_out}: what the panel's metaprofile is computed from."""
    view = _display(ctx)
    return {'pool': view.get('pool') or [], 'use_server_meta': bool(view.get('use_server_meta')),
            'zoomed_out': bool(view.get('zoomed_out'))}


def drawn_panel_state(ctx: TrackContext) -> dict:
    """The panel's state as its read track draws it: its cluster refill's labels while clusters are hidden
    (cluster_refill_state), for every analysis, annotation and manifest count of the panel."""
    return cluster_refill_state(ctx, _panel_state(ctx.fe, ctx.panel.state_key, ctx.region))


def panel_cohort_ids(ctx: TrackContext) -> Optional[list]:
    """Reads the panel is limited to (read filter, cluster branch, cluster focus), or None."""
    st = drawn_panel_state(ctx)
    ids: Optional[set] = set(st['filter']) if st['filter'] is not None else None
    if st['branch_active']:
        branch = set(st['branch_ids'] or ())
        ids = branch if ids is None else ids & branch
    if st['focus']:
        focused = {r for r, c in (st['assignments'] or {}).items() if c in st['focus']}
        ids = focused if ids is None else ids & focused
    return sorted(ids) if ids is not None else None


def _c999(assignments, read_id):
    c = cluster_for(assignments, read_id)
    return 999 if c is None else c


# --------------------------------------------------------------------------
# genes + peaks for colormap rule conditions
# --------------------------------------------------------------------------
def _genes(ctx: TrackContext) -> list:
    def load():
        from services.read_auxiliary_endpoint import get_genes_payload
        try:
            payload = get_genes_payload(ctx.state, chrom=ctx.chrom, start=ctx.start, end=ctx.end)
        except Exception:
            return []
        content = payload.get('content') if isinstance(payload, dict) and 'content' in payload else payload
        return list((content or {}).get('genes') or [])
    return ctx.data.get(('genes', ctx.chrom, ctx.start, ctx.end), load)


def _all_peaks(ctx: TrackContext) -> list:
    """getAllPeaks(): peaks of enabled peak rules; auto-scanned like the browser when unknown.

    Only those on this panel's chromosome: a peak without a chrom was scanned
    in the main view; panels at other loci have peaks tagged with theirs.
    """
    def load():
        return [p for p in ctx.data.get(('all_peaks',), lambda: _load_peaks(ctx))
                if (p.get('chrom') or ctx.spec.chrom) == ctx.chrom]
    return ctx.data.get(('all_peaks',) + ctx.region, load)


def _load_peaks(ctx: TrackContext) -> list:
    fe = ctx.fe
    rules = [r for r in fe.get('peakRules') or [] if isinstance(r, dict)]
    by_rule = fe.get('peaksByRule')
    if isinstance(by_rule, dict) or any(p.region for p in ctx.spec.panels):
        # The Peaks track's own peaks: the saved ones, rescanned when they came
        # from another view (a region override) or are missing, and a scan of
        # each region for panels at other loci. Colouring matches what it draws.
        from services.figure.tracks.peaks import peaks_by_rule
        found = peaks_by_rule(ctx)
        return [p for r in rules if r.get('enabled') for p in found.get(r.get('id')) or [] if isinstance(p, dict)]
    if fe.get('peaksLocked'):
        return []
    try:
        from models.requests import ScanPeaksRequest
        from services.clustering_endpoint import run_scan_peaks_endpoint
    except Exception:
        return []
    spec = ctx.spec
    # Every panel of a dataset counts (CT and GA panels, a filtered copy): the
    # union of what they show, as the browser's collectScanReadIds does.
    ids_by_ds: dict = {}
    for panel in spec.panels:
        other = TrackContext(ctx.state, spec, panel, ctx.data, ctx.width)
        shown = _display(other)['reads']
        if shown:
            ids = ids_by_ds.setdefault(panel.dataset_id, [])
            have = set(ids)
            for r in shown:
                rid = r.get('analysis_id') or r['id']
                if rid not in have:
                    have.add(rid)
                    ids.append(rid)
    if not ids_by_ds:
        return []
    datasets = list(dict.fromkeys(p.dataset_id for p in spec.panels))
    peaks = []
    for rule in rules:
        if not rule.get('enabled') or rule.get('source') == 'custom' or not is_read_signal_source(rule.get('source')):
            continue
        th = list(rule.get('thresholds') or [0.5, 0.3, 0.15, 0.08]) + [0.5, 0.3, 0.15, 0.08]
        req = ScanPeaksRequest(
            min_width=int(rule.get('minPeakWidth') or 80), min_reads=int(rule.get('minReads') or 5),
            smooth_width=int(rule.get('smoothWidth') or 100),
            threshold_strong=th[0], threshold_medium=th[1], threshold_weak=th[2], threshold_rare=th[3],
            read_ids_by_dataset=ids_by_ds, dataset_ids=list(ids_by_ds), signal_source=rule.get('source'),
            return_signal=False, sample_seed=fe.get('analysisSampleSeed') or DEFAULT_SEED,
            exact_read_ids=True,
        )
        try:
            res = run_scan_peaks_endpoint(state=ctx.state, req=req, chrom=ctx.chrom, start=ctx.start, end=ctx.end,
                                          dataset_id=datasets[0] if len(datasets) == 1 else None, spanning=False)
        except Exception:
            continue
        peaks.extend(p for p in res.get('peaks') or [] if isinstance(p, dict))
    return peaks


# --------------------------------------------------------------------------
# measure
# --------------------------------------------------------------------------
def _geometry(ctx: TrackContext) -> dict:
    fe = ctx.fe
    rh = _row_height(ctx.spec, fe)
    gap = row_gap(rh, fe.get('readSeparatorMode') or 'auto', _num(fe.get('readSeparatorMinHeight'), 3),
                  _num(fe.get('readSeparatorWidth'), 1))
    # The SV and coverage rows (their own tracks in the browser, fb-n11-tracks) sit above the reads,
    # at their own heights; here they are drawn at the top of the reads.
    # A panel with SV / coverage rows of its own draws them where they sit (the 'sv' and 'coverage'
    # modules below); without them (a spec built by hand, an older client) they go on top of the reads.
    rows = {t.type: t for t in ctx.panel.tracks}
    off = getattr(ctx.panel, 'rows_off', set()) or set()
    cov = _coverage_height(fe, None, 'coverage' not in off and 'coverage' not in rows)
    summary = sv.visible_summary(_display(ctx).get('payload') or {}, fe) if ctx.panel.dataset.get('data_type') == 'bam' else None
    band = sv.band_height(summary, fe, None, 'sv' not in off and 'sv' not in rows)
    return {'rh': rh, 'gap': gap, 'stride': rh + gap, 'hist': cov + band, 'cov': cov, 'sv_band': band,
            'sv_summary': summary, 'sidebar': SIDEBAR_WIDTH if _has_any_clusters(fe) else 0}


def measure(ctx: TrackContext, track) -> float:
    view = _display(ctx)
    if view['zoomed_out']:
        return float(track.height or MIN_READ_TRACK_HEIGHT)
    geo = _geometry(ctx)
    n = len(view['reads'])
    if n == 0:
        return float(geo['hist'] + EMPTY_HEIGHT)
    return float(geo['hist'] + math.ceil(n * geo['stride']))


# --------------------------------------------------------------------------
# draw
# --------------------------------------------------------------------------
class _Flat:
    """One layer's intervals over all displayed reads, as arrays."""

    def __init__(self, rows, ivs, per_read, n_total):
        self.rows = rows
        self.s, self.e, self.size = ivs[:, 0], ivs[:, 1], ivs[:, 2]
        self.per_read = per_read            # [(row, layer dict, offset, count)]
        self.n = n_total


def _flatten(reads: list, getter) -> Optional[_Flat]:
    rows, chunks, per_read, offset = [], [], [], 0
    for row, read in enumerate(reads):
        layer = getter(read)
        if not layer:
            continue
        ivs = layer.get('intervals') or []
        if not ivs:
            continue
        rows.append(np.full(len(ivs), row, dtype=np.int64))
        chunks.append(ivs)
        per_read.append((row, layer, offset, len(ivs)))
        offset += len(ivs)
    if not offset:
        return None
    arr = np.array(list(chain.from_iterable(chunks)), dtype=np.float64).reshape(-1, 3)
    return _Flat(np.concatenate(rows), arr, per_read, offset)


def _flat_qualities(flat: _Flat, names: Optional[set] = None) -> dict:
    """{quality name: (N,) float array, NaN where the interval lacks it}."""
    out: dict[str, np.ndarray] = {}
    for _, layer, off, cnt in flat.per_read:
        qn = layer.get('quality_names') or []
        qs = layer.get('qualities') or []
        for qi, name in enumerate(qn):
            if names is not None and name not in names:
                continue
            if name not in out:
                out[name] = np.full(flat.n, np.nan)
            row = qs[qi] if qi < len(qs) else None
            if row:
                vals = np.array([np.nan if v is None else v for v in row[:cnt]], dtype=float)
                out[name][off:off + len(vals)] = vals
    return out


def _flat_strings(flat: _Flat, field: str) -> Optional[np.ndarray]:
    if not any(layer.get(field) for _, layer, _, _ in flat.per_read):
        return None
    out = np.full(flat.n, '', dtype=object)
    for _, layer, off, cnt in flat.per_read:
        vals = layer.get(field) or []
        for i, v in enumerate(vals[:cnt]):
            out[off + i] = v or ''
    return out


class _Painter:
    """Shared drawing state: coordinates, opacity helpers, raster."""

    def __init__(self, ctx: TrackContext, geo: dict, n_rows: int, scale: float):
        fe = ctx.fe
        self.ctx = ctx
        self.fe = fe
        self.cmap = fe.get('activeColormap') or {}
        self.width = ctx.width
        self.sidebar = geo['sidebar']
        self.region = ctx.end - ctx.start
        self.scale = (self.width - self.sidebar) / max(1, self.region)
        self.rev = ctx.reversed
        self.rh, self.gap = geo['rh'], geo['gap']
        self.fh = self.rh - self.gap                 # rowHeight - rowGap
        bg = rc.normalize_hex(self.cmap.get('noReadBackgroundColor', self.cmap.get('backgroundColor')), '#ffffff')
        self.raster = RowRaster(n_rows, self.width, geo['stride'], scale, rc.rgb(bg))
        self.fill_band = (0.0, self.fh)
        self.border_band = (self.fh - 1, self.fh)
        # Per-row (x0, x1) of each read's drawn body while its calls are drawn
        # (withReadBodyClip in ReadTrackCanvas.ts); None = no clip.
        self.body_x: Optional[tuple[np.ndarray, np.ndarray]] = None

    def x(self, rel):
        rel = np.asarray(rel, dtype=np.float64)
        return self.sidebar + (self.region - rel) * self.scale if self.rev else self.sidebar + rel * self.scale

    def span(self, a, b, min_w: float = 1.0):
        """Genomic span -> (x0, x1) with the browser's max(1, w) minimum width."""
        xa, xb = self.x(a), self.x(b)
        x0 = np.minimum(xa, xb)
        return x0, x0 + np.maximum(min_w, np.abs(xb - xa))

    def layer_opacity(self, name: str, fallback: float) -> float:
        disp = rc.display_layer(name)
        ops = self.cmap.get('layerOpacities') or {}
        raw = ops.get(disp, ops.get(name, fallback))
        return max(0.0, min(1.0, _num(raw, fallback)))

    def layer_bg_opacity(self, name: str) -> float:
        disp = rc.display_layer(name)
        ops = self.cmap.get('layerBackgroundOpacities') or {}
        return rc.clamp01(ops.get(disp, ops.get(name, 1)))

    def add(self, band, rows, x0, x1, color, alpha, clip=True):
        if clip and self.body_x is not None:
            rows = np.asarray(rows, dtype=np.int64)
            if rows.size:
                idx = np.clip(rows, 0, len(self.body_x[0]) - 1)
                x0 = np.maximum(np.broadcast_to(np.asarray(x0, dtype=np.float64), rows.shape), self.body_x[0][idx])
                x1 = np.minimum(np.broadcast_to(np.asarray(x1, dtype=np.float64), rows.shape), self.body_x[1][idx])
        self.raster.add(band, rows, x0, x1, color, alpha, clip_left=self.sidebar if clip else 0.0)

    def soft_rect(self, rows, x0, w, color, alpha, gap_l, gap_r, soft_mask):
        """drawStrictToLooseSoftEdgeRect for the rows in soft_mask; plain fills otherwise."""
        use = soft_mask & (self.fh >= 4) & ((gap_l >= 0.5) | (gap_r >= 0.5)) & (alpha > 0)
        plain = ~use
        self.add(self.fill_band, rows[plain], x0[plain], x0[plain] + w[plain], color[plain], alpha[plain])
        if not use.any():
            return
        r, x, ww, c, a = rows[use], x0[use], w[use], color[use], alpha[use]
        self.add(self.fill_band, r, x, x + ww, c, a)
        for gaps, left in ((gap_l[use], True), (gap_r[use], False)):
            ok = gaps >= 0.5
            steps = np.where(gaps >= 6, 3, np.where(gaps >= 2, 2, 1))
            start = np.where(left, x - gaps, x + ww)
            for i in range(3):
                m = ok & (i < steps)
                if not m.any():
                    continue
                st = steps[m].astype(float)
                seg0 = start[m] + i / st * gaps[m]
                seg1 = start[m] + (i + 1) / st * gaps[m]
                segw = np.maximum(0.5, seg1 - seg0)
                t = (i + 0.5) / st
                t = t if left else 1 - t
                self.add(self.fill_band, r[m], seg0, seg0 + segw, c[m], a[m] * np.clip(t, 0.08, 0.9))


def _extent(read: dict):
    """getCompactReadExtent."""
    lo, hi = math.inf, -math.inf
    for iv in read.get('intervals') or []:
        lo, hi = min(lo, iv[0]), max(hi, iv[1])
    if hi > lo:
        return lo, hi
    for layer in (read.get('layers') or {}).values():
        for iv in (layer or {}).get('intervals') or []:
            lo, hi = min(lo, iv[0]), max(hi, iv[1])
    for iv in read.get('fire') or []:
        lo, hi = min(lo, iv[0]), max(hi, iv[1])
    for pos in chain(read.get('methyl_m6a') or read.get('methyl') or [], read.get('methyl_m5c') or [],
                     (d[0] for d in read.get('deam') or [])):
        lo, hi = min(lo, pos), max(hi, pos + 1)
    return (lo, hi) if hi > lo else None


def _group_on_chrom(group: dict, chrom) -> bool:
    ref = group.get('referenceChrom')
    if not ref or group.get('referenceAbsStart') is None or not chrom:
        return True
    from utils.chrom import same_chrom
    return same_chrom(str(ref), str(chrom))


def _paint_reads(p: _Painter, reads: list, st: dict, peaks: list, genes: list, dataset: dict):
    from services.figure.layer_colours import mark_color as _mark_color
    ctx, fe, cmap = p.ctx, p.fe, p.cmap
    n = len(reads)
    rows_all = np.arange(n)
    enabled = fe.get('enabledModTypes') or {}
    rules = [r for r in cmap.get('rules') or [] if isinstance(r, dict)]
    from services.figure.tracks.composite import RuleTracks
    rctx = rc.RuleContext(genes, peaks, ctx.start, ctx.end, ctx.chrom, tracks=RuleTracks(ctx))
    # A definition pinned to a position on another chromosome doesn't apply
    # here (the browser's rule); one without a position applies everywhere.
    all_groups = [g for g in fe.get('footprintGroups') or []
                  if isinstance(g, dict) and _group_on_chrom(g, ctx.chrom)]
    groups = [g for g in all_groups if g.get('enabled')]
    # The loaded set's palette colours for layers without a curated one (the browser's
    # assignExtraLayerColors), then each derived layer's own colour.
    from services.figure.defaults import assign_extra_layer_colors, dataset_dict
    # Over every loaded dataset, as the browser assigns them (not only the panels drawn).
    loaded = [dataset_dict(d) for d in (getattr(getattr(p.ctx, 'state', None), 'datasets', None) or {}).values()]
    if not loaded:
        spec_panels = getattr(getattr(p.ctx, 'spec', None), 'panels', None) or []
        loaded = [panel.dataset for panel in spec_panels if isinstance(getattr(panel, 'dataset', None), dict)] or [dataset]
    # The user's layer colours (Labels -> Layer colours) win over both, as in the browser.
    from services.figure.layer_colours import layer_colors_for
    layer_colors = {**assign_extra_layer_colors(loaded),
                    **{k: v.get('color') for k, v in (dataset.get('derived_layers') or {}).items()
                       if isinstance(v, dict) and v.get('color')},
                    **layer_colors_for(fe)}
    targeted = set()
    for rule in rules:
        for t in rule.get('targetLayers') or []:
            targeted.add(t)
            if t == 'fire':
                targeted.add('msp')
            if t == 'msp':
                targeted.add('fire')

    def has_targeted(name):
        return name in targeted or rc.display_layer(name) in targeted

    edge = cmap.get('edgeAmbiguity') or {'mode': 'strict', 'applyNuc': True, 'applyTf': True, 'maxGapBp': 30}
    edge_mode = edge.get('mode') or 'strict'
    max_gap = _num(edge.get('maxGapBp'), 30)

    def gap_bp(q):
        return max_gap * (1 - np.clip(np.nan_to_num(q, nan=255.0), 0, 255) / 255)

    # --- cluster sidebar (drawn before the genomic clip) --------------------
    p.raster.phase()
    if st['has_cluster'] and p.sidebar > 0:
        rows, cols, alphas = [], [], []
        for i, read in enumerate(reads):
            c = read_cluster_for(st['assignments'], read)
            if c is None:
                continue
            focused = bool(st['focus']) and c in st['focus']
            rows.append(i)
            cols.append(rc.rgb(rc.cluster_color(c)))
            alphas.append(1.0 if focused else 0x66 / 255)
        if rows:
            p.add(p.fill_band, np.array(rows), 0.0, p.sidebar - 2, np.array(cols), np.array(alphas), clip=False)

    # --- read backgrounds -------------------------------------------------
    p.raster.phase()
    read_bg = rc.rgb(rc.normalize_hex(cmap.get('readBackgroundColor'), '#f1f5f9'))
    ext = [_extent(r) for r in reads]
    has = np.array([e is not None for e in ext], dtype=bool)
    body_x0, body_x1 = np.full(n, -np.inf), np.full(n, np.inf)
    if has.any():
        lo = np.array([e[0] if e else 0 for e in ext], float)[has]
        hi = np.array([e[1] if e else 0 for e in ext], float)[has]
        cs, ce = np.maximum(0, lo), np.minimum(p.region, hi)
        ok = ce > cs
        x0, x1 = p.span(cs[ok], ce[ok])
        p.add((0.0, max(1.0, p.fh)), rows_all[has][ok], x0, x1, read_bg, 1.0)
        # A read's calls are drawn inside its body only (an MSP in a hidden
        # terminal gap is not left floating off the read); a read whose body
        # is out of view draws none.
        body_x0[has], body_x1[has] = 0.0, 0.0
        rows_ok = rows_all[has][ok]
        body_x0[rows_ok], body_x1[rows_ok] = x0, x1
    p.body_x = (body_x0, body_x1)

    # --- overlay layers (FIRE first, the rest after the primary) ------------
    layer_names: list[str] = []
    for read in reads:
        for name in (read.get('layers') or {}):
            if name not in layer_names:
                layer_names.append(name)
    first_seen = {nm: i for i, nm in enumerate(layer_names)}
    layer_names.sort(key=lambda nm: (rc.layer_render_rank(nm), first_seen[nm]))
    fire_layers = [nm for nm in layer_names if nm in ('msp', 'fire')]
    other_layers = [nm for nm in layer_names if nm not in ('msp', 'fire', 'nuc')]

    for name in fire_layers:
        _paint_overlay(p, reads, name, enabled, rules, rctx, groups, all_groups, layer_colors,
                       has_targeted, edge, edge_mode, gap_bp)

    # --- legacy FIRE (read.fire when there is no msp/fire layer) -----------
    if enabled.get('fire'):
        legacy = [(i, r) for i, r in enumerate(reads)
                  if not (r.get('layers') or {}).get('msp') and not (r.get('layers') or {}).get('fire') and r.get('fire')]
        if legacy:
            flat = _flatten([r for _, r in legacy], lambda r: {'intervals': r.get('fire')})
            rows = np.array([legacy[i][0] for i in flat.rows])
            q = np.where(np.isfinite(flat.size), flat.size, 255.0)
            fs, fe_ = flat.s, flat.e
            size = fe_ - fs
            vis = ~((fe_ < 0) | (fs > p.region))
            color = np.broadcast_to(rc.rgb(_mark_color(fe, 'fire', rc.MOD_COLORS['fire'])), (flat.n, 3)).copy()
            vo = np.ones(flat.n, np.float32)
            if has_targeted('fire'):
                m, cols, ops = rc.match_rules(rules, rctx, fs, fe_, size, 'fire', {'aq': q}, None,
                                              eligible=lambda rule: bool(rule.get('targetLayers'))
                                              and rc.rule_targets_layer(rule, 'fire'))
                color[m] = cols[m]
                vo = np.where(m, ops, p.layer_bg_opacity('fire')).astype(np.float32)
            keep = vis & (vo > 0)
            x0, x1 = p.span(np.maximum(0, fs), np.minimum(p.region, fe_))
            alpha = np.round(255 * p.layer_opacity('fire', 0.55) * vo * (0.35 + 0.65 * (q / 255))) / 255
            p.raster.phase()
            p.add(p.fill_band, rows[keep], x0[keep], x1[keep], color[keep], alpha[keep])
            p.raster.phase()
            p.add(p.border_band, rows[keep], x0[keep], x1[keep], color[keep], (np.round(0x90 * vo) / 255)[keep])

    # --- primary nuc / FP --------------------------------------------------
    _paint_primary(p, reads, enabled, rules, rctx, groups, has_targeted, layer_colors, edge, edge_mode, gap_bp)

    # --- base modification marks ------------------------------------------
    _paint_marks(p, reads, enabled, evidence=False)

    for name in other_layers:
        _paint_overlay(p, reads, name, enabled, rules, rctx, groups, all_groups, layer_colors,
                       has_targeted, edge, edge_mode, gap_bp)

    if enabled.get('deam_opportunity'):
        _paint_marks(p, reads, enabled, evidence=True)
    # A deletion breaks the body (ReadTrackCanvas bodyClipRects): its span
    # shows the empty background, over anything painted there (the calls
    # were split at it by the loader, but a soft edge may reach in).
    on, min_len, _collapsed = sv.settings(fe)
    if on and ctx.panel.dataset.get('data_type') == 'bam':
        d_rows, d_s, d_e = sv.deleted_spans(reads, ctx.start, ctx.end, min_len)
        if d_rows.size:
            empty = rc.rgb(rc.normalize_hex(cmap.get('noReadBackgroundColor', cmap.get('backgroundColor')), '#ffffff'))
            xa, xb = p.x(np.maximum(0, d_s)), p.x(np.minimum(p.region, d_e))
            p.raster.phase()
            p.add((0.0, max(1.0, p.fh)), d_rows, np.minimum(xa, xb), np.maximum(xa, xb), empty, 1.0, clip=False)
    p.body_x = None


def _paint_primary(p: _Painter, reads, enabled, rules, rctx, groups, has_targeted, layer_colors, edge, edge_mode, gap_bp):
    ctx = p.ctx
    ds = ctx.panel.dataset
    layer_type = ds.get('layer_type')
    toggle = layer_type if (ds.get('data_type') != 'bam' and layer_type and layer_type not in ('footprint', 'bam')) else 'footprint'
    for layer_name in ('nuc', 'footprint'):
        if layer_name == 'nuc':
            sel = [(i, r) for i, r in enumerate(reads) if (r.get('layers') or {}).get('nuc')]
            on = enabled.get('nuc', True)
            getter = lambda r: r['layers']['nuc']  # noqa: E731
        else:
            sel = [(i, r) for i, r in enumerate(reads) if not (r.get('layers') or {}).get('nuc')]
            on = enabled.get(toggle, True)
            getter = lambda r: {'intervals': [iv for iv in r.get('intervals') or [] if iv[2] > 0],  # noqa: E731
                                'quality_names': ['q'] if r.get('qualities') else [],
                                'qualities': [r.get('qualities')] if r.get('qualities') else []}
        if not sel or not on:
            continue
        flat = _flatten([r for _, r in sel], getter)
        if flat is None:
            continue
        rows = np.array([sel[i][0] for i in flat.rows])
        s, e, size = flat.s, flat.e, flat.size
        pos = size > 0
        quals = _flat_qualities(flat)
        if layer_name == 'nuc':
            first = None
            for _, layer, _, _ in flat.per_read:
                if layer.get('quality_names'):
                    first = layer['quality_names'][0]
                    break
            quality = quals.get(first) if first else None
            ql = quals.get('el', quals.get('lq'))
            qr = quals.get('er', quals.get('rq'))
            edge_on = np.zeros(flat.n, bool)
            if edge.get('applyNuc', True) and (ql is not None or qr is not None):
                edge_on = (~np.isnan(ql) if ql is not None else False) | (~np.isnan(qr) if qr is not None else False)
                edge_on = np.asarray(edge_on, bool)
        else:
            quality = quals.get('q')
            ql = qr = None
            edge_on = np.zeros(flat.n, bool)
        gl = np.where(edge_on, gap_bp(ql) if ql is not None else 0.0, 0.0)
        gr = np.where(edge_on, gap_bp(qr) if qr is not None else 0.0, 0.0)
        ds_, de_ = s.copy(), e.copy()
        if edge_mode == 'loose':
            ds_ = np.where(edge_on, s - gl, s)
            de_ = np.where(edge_on, e + gr, e)
        soft = edge_on & (edge_mode == 'soft')
        vs = np.where(soft, s - gl, ds_)
        ve = np.where(soft, e + gr, de_)
        keep = pos & ~((ve < 0) | (vs > p.region))

        color = np.broadcast_to(rc.rgb(rc.UNMATCHED_COLOR), (flat.n, 3)).copy()
        vo = np.ones(flat.n, np.float32)
        cart_hit, cart_cols = rc.cart_match(groups, ctx.start + s, ctx.start + e, size, layer_name, active=keep)
        color[cart_hit] = cart_cols[cart_hit]
        m, cols, ops = rc.match_rules(rules, rctx, s, e, size, layer_name, active=keep & ~cart_hit)
        color[m] = cols[m]
        vo[m] = ops[m]
        matched = cart_hit | m
        if has_targeted(layer_name):
            un = ~matched
            color[un] = rc.layer_color_rgb(layer_name, layer_colors)
            vo[un] = p.layer_bg_opacity(layer_name)
        keep &= vo > 0
        alpha = (p.layer_opacity(layer_name, 1.0 if layer_name == 'nuc' else 0.85) * vo).astype(np.float64)
        qs = p.cmap.get('qualityShading') or {}
        if qs.get('enabled') and qs.get('mode') == 'quality' and quality is not None:
            has_q = ~np.isnan(quality)
            qv = np.nan_to_num(quality) / 255
            t = 1 - qv if qs.get('invert') else qv
            a2 = _num(qs.get('minOpacity'), 0.2) + t * (_num(qs.get('maxOpacity'), 1) - _num(qs.get('minOpacity'), 0.2))
            if qs.get('vizMode', 'opacity') in ('opacity', 'both'):
                alpha = np.where(has_q, a2 * alpha, alpha)
        alpha = np.clip(alpha, 0, 1)
        x0, x1 = p.span(ds_, de_)
        gvl = (gr if p.rev else gl) * p.scale
        gvr = (gl if p.rev else gr) * p.scale
        p.raster.phase()
        k = keep
        p.soft_rect(rows[k], x0[k], (x1 - x0)[k], color[k], alpha[k], gvl[k], gvr[k], soft[k])


def _paint_marks(p: _Painter, reads, enabled, evidence: bool):
    from services.figure.layer_colours import mark_color
    mh = max(2.0, p.fh)
    mw = max(1.0, p.scale * 0.8)
    band = (0.0, mh)

    def marks(field_getter, color, opacity, band_=band):
        rows, pos = [], []
        for i, r in enumerate(reads):
            vals = field_getter(r)
            if vals:
                rows.append(np.full(len(vals), i))
                pos.append(np.asarray(vals, float))
        if not rows:
            return
        rows_a, pos_a = np.concatenate(rows), np.concatenate(pos)
        ok = (pos_a >= 0) & (pos_a <= p.region)
        x = p.x(pos_a[ok])
        p.raster.phase()
        p.add(band_, rows_a[ok], x - mw / 2, x + mw / 2, rc.rgb(color), opacity)

    if not evidence and (enabled.get('m6a') or enabled.get('mod')):
        marks(m6a_positions,
              mark_color(p.fe, 'm6a', rc.MOD_COLORS['m6a']), p.layer_opacity('m6a', 1))
    if not evidence and enabled.get('m5c'):
        marks(lambda r: r.get('methyl_m5c'), mark_color(p.fe, 'm5c', rc.MOD_COLORS['m5c']), p.layer_opacity('m5c', 1))
    show_opp = bool(enabled.get('deam_opportunity'))
    if show_opp and evidence:
        op = p.layer_opacity('deam_opportunity', 1)
        tick = max(1.0, min(3.0, math.floor(mh / 3)))
        marks(lambda r: r.get('possible_deam_ct'), rc.MOD_COLORS['deam_possible_ct'], op, (0.0, tick))
        marks(lambda r: r.get('possible_deam_ga'), rc.MOD_COLORS['deam_possible_ga'], op, (mh - tick, mh))
    if enabled.get('deam') and evidence == show_opp:
        op = p.layer_opacity('deam', 1)
        if show_opp:
            marks(lambda r: [d[0] for d in r.get('deam') or []], rc.MOD_COLORS['deam_observed'], op)
        else:
            marks(lambda r: [d[0] for d in r.get('deam') or [] if d[1] != 1], mark_color(p.fe, 'deam_r', rc.MOD_COLORS['deam_r']), op)
            marks(lambda r: [d[0] for d in r.get('deam') or [] if d[1] == 1], mark_color(p.fe, 'deam_y', rc.MOD_COLORS['deam_y']), op)


def _consensus_record_color(record: dict, colors: dict) -> str:
    """consensusRecordColor (consensusVisual.ts): a call's best-fit class colour."""
    from services.figure.tracks.consensus import family_color
    if record.get('manual_ignored') or record.get('classification_status') == 'manual_ignored':
        return '#94a3b8'
    if record.get('manual_group_id'):
        return family_color(str(record['manual_group_id']), colors)
    if record.get('classification_status') == 'provisional_unresolved':
        return '#9ba6ae'
    if record.get('family'):
        return family_color(str(record['family']), colors)
    kind = record.get('kind')
    if kind == 'recaller_broader':
        return '#b4bec8'
    if kind == 'new_recall':
        return '#db2777'
    if kind == 'internal_accessible_separator':
        return '#e9a123'
    if kind in ('projection_equivalent_normalization', 'likelihood_compatible_edge_change'):
        return '#8b5cf6'
    return '#328b7b' if kind == 'alternative_protected_piece' else '#9ba6ae'


def _paint_consensus_records(p: _Painter, rows, flat: _Flat, name: str) -> None:
    """ReadTrackCanvas: consensus-workflow layers paint each frozen per-unit span in its class colour.

    No Cart, rule, quality or family-median geometry applies to these calls.
    """
    from services.figure.tracks.consensus import load_catalog, palette
    colors: dict = {}
    for job_id in {layer.get('job_id') for _, layer, _, _ in flat.per_read if layer.get('job_id')}:
        catalog, _ = load_catalog(p.ctx, str(job_id))
        if catalog:
            colors.update(palette(catalog))
    n = flat.n
    fill = np.zeros((n, 3), np.float64)
    alpha = np.zeros(n, np.float32)
    outline = np.zeros(n, bool)
    s_in, e_in = flat.s.astype(float).copy(), flat.e.astype(float).copy()     # drawn span
    s_out, e_out = s_in.copy(), e_in.copy()                                     # soft mode: faint widest span
    edge = p.cmap.get('edgeAmbiguity') or {}
    apply_tf = bool(edge.get('applyTf', True))
    mode = edge.get('mode', 'strict')
    has_range = np.zeros(n, bool)
    rc_stroke = np.zeros(n, bool)      # recaller-added or looser-tier call: thin dark outline
    rc_dashed = np.zeros(n, bool)      # looser tier (edge / overlap): dashed
    for _, layer, off, cnt in flat.per_read:
        records = layer.get('consensus_records') or []
        for i in range(cnt):
            record = records[i] if i < len(records) else {}
            fill[off + i] = rc.rgb(_consensus_record_color(record, colors))
            outline[off + i] = layer.get('draw_style') == 'outline'
            alpha[off + i] = 0.5 if name == 'tf_native_replay' else 0.95
            # Looser-tier calls take their edges from the class and the molecule's protected run: drawn whole. Edge
            # ranges apply only while TF edge ambiguity is on (ReadTrackCanvas: edgeAmb.applyTf); otherwise the
            # supplied span is drawn unchanged.
            looser = name == 'tf_rc' and str(record.get('tier') or '') in ('edge', 'loose')
            if name == 'tf_rc' and (record.get('recaller_added') or looser):
                rc_stroke[off + i] = True
                rc_dashed[off + i] = looser
            er = (record.get('edge_range') if name == 'tf_rc' and apply_tf and not looser
                  and layer.get('draw_style') != 'outline' else None)
            if er:
                # Recaller calls: strict = sure inner span, loose = widest span the marks allow, soft = both.
                lo, hi = (er[0][1], er[1][0]) if er[0][1] < er[1][0] else (record['interval'][0], record['interval'][1])
                if mode == 'loose':
                    lo, hi = er[0][0], er[1][1]
                s_in[off + i], e_in[off + i] = lo - p.ctx.start, hi - p.ctx.start
                s_out[off + i], e_out[off + i] = er[0][0] - p.ctx.start, er[1][1] - p.ctx.start
                has_range[off + i] = mode == 'soft'
    alpha[outline] = 0
    keep = (e_in > 0) & (s_in < p.region)
    if has_range.any():
        o0, o1 = p.span(np.maximum(0, s_out), np.minimum(p.region, e_out))
        k = keep & has_range
        p.raster.phase()
        p.add(p.fill_band, rows[k], o0[k], o1[k], fill[k], np.full(int(k.sum()), .35, np.float32))
    x0, x1 = p.span(np.maximum(0, s_in), np.minimum(p.region, e_in))
    x1 = np.maximum(x1, x0 + 1)
    p.raster.phase()
    p.add(p.fill_band, rows[keep], x0[keep], x1[keep], fill[keep], alpha[keep])
    if outline.any():
        k = keep & outline
        p.raster.phase()
        p.add(p.border_band, rows[k], x0[k], x1[k], fill[k], np.ones(int(k.sum()), np.float32))
    k = keep & rc_stroke
    if k.any():
        # Footprint-class calls the native caller did not make (the recaller's own): a thin dark outline, dashed for
        # calls counted only by a looser rule (edge / overlap). Stroked around the record's supplied span.
        s0, s1 = p.span(np.maximum(0, flat.s.astype(float)), np.minimum(p.region, flat.e.astype(float)))
        _stroke_rects(p, rows[k], s0[k], s1[k], rc_dashed[k])


def _stroke_rects(p: _Painter, rows, x0, x1, dashed) -> None:
    """ctx.strokeRect(x + .25, y + .25, w - .5, h - .5) in #1f2937 at alpha .75, line width min(1, max(.5, h / 4)),
    dashed [2, 1.5] where ``dashed`` (the dash pattern restarts on each side).

    Each vertical band gets its own raster phase: ops of one phase must not share a pixel, and bands that only
    partly cover a pixel line would. The sides run between the top and bottom strokes, so corners are painted once."""
    h = p.fh
    lw = min(1.0, max(0.5, h / 4))
    half = lw / 2
    color = np.asarray(rc.rgb('#1f2937'), np.float64)
    alpha = np.float32(0.75)
    top = 0.25
    bottom = top + max(0.5, h - 0.5)
    left = x0 + 0.25
    right = left + np.maximum(0.5, (x1 - x0) - 0.5)

    def horizontal(band):
        a, b = left - half, right + half
        p.raster.phase()
        solid = ~dashed
        p.add(band, rows[solid], a[solid], b[solid], color, alpha)
        if dashed.any():
            r, a, b = rows[dashed], a[dashed], b[dashed]
            for i in range(int(np.ceil(np.max(b - a) / 3.5)) + 1):
                s0 = a + i * 3.5
                s1 = np.minimum(b, s0 + 2.0)
                m = s1 > s0
                p.add(band, r[m], s0[m], s1[m], color, alpha)

    def vertical(band, sel):
        if not sel.any():
            return
        p.raster.phase()
        # Left and right sides of one rectangle only meet when it is under a pixel wide; the raster splits those.
        p.add(band, np.concatenate([rows[sel], rows[sel]]), np.concatenate([left[sel], right[sel]]) - half,
              np.concatenate([left[sel], right[sel]]) + half, color, alpha)

    horizontal((top - half, top + half))
    horizontal((bottom - half, bottom + half))
    y0, y1 = top + half, bottom - half
    if y1 > y0:
        vertical((y0, y1), ~dashed)
        y = y0
        while y < y1:
            vertical((y, min(y1, y + 2.0)), dashed)
            y += 3.5


def _paint_overlay(p: _Painter, reads, name, enabled, rules, rctx, groups, all_groups, layer_colors,
                   has_targeted, edge, edge_mode, gap_bp):
    ctx, cmap = p.ctx, p.cmap
    is_fire = name in ('msp', 'fire')
    disp = rc.display_layer(name)
    fam_enabled = bool(enabled.get('tf_consensus'))
    base_on = bool(enabled.get('fire') or enabled.get('msp')) if name == 'msp' else bool(enabled.get(name))

    def native(layer):
        return name == 'tf_sr' and 'fi' in (layer.get('quality_names') or [])

    sel = [(i, r) for i, r in enumerate(reads)
           if (r.get('layers') or {}).get(name) and (base_on or (native(r['layers'][name]) and fam_enabled))]
    if not sel:
        return
    flat = _flatten([r for _, r in sel], lambda r: r['layers'][name])
    if flat is None:
        return
    rows = np.array([sel[i][0] for i in flat.rows])
    if all(layer.get('consensus_workflow') and layer.get('consensus_records') for _, layer, _, _ in flat.per_read):
        _paint_consensus_records(p, rows, flat, name)
        return
    n = flat.n
    ls, le, lsize = flat.s, flat.e, flat.size
    size = np.where(np.isfinite(lsize), lsize, le - ls)
    is_tf = name == 'tf'
    is_sr = rc.is_strand_rescue(name)
    consensus_fam = name in ('tf_consensus', 'tf_cross_consensus')
    tf_cfg = cmap.get('tfOverlay') if is_tf else None
    base_color = (tf_cfg.get('color') if tf_cfg and tf_cfg.get('color')
                  else (layer_colors.get(disp) or rc.layer_color(disp)))
    max_op = 1.0 if consensus_fam else p.layer_opacity(disp, _num(tf_cfg.get('maxOpacity'), 0.85) if tf_cfg else 0.65)
    min_op = 1.0 if consensus_fam else min(_num(tf_cfg.get('minOpacity'), 0.2) if tf_cfg else 0.25, max_op)
    min_q = _num(tf_cfg.get('minTq'), 0) if tf_cfg else 0.0

    quals = _flat_qualities(flat)
    # Body quality: q0 for refinement layers, else the layer's first dimension.
    q = np.full(n, 255.0)
    edge_l = np.full(n, np.nan)
    edge_r = np.full(n, np.nan)
    has_edge = np.zeros(n, bool)
    carries_native = np.zeros(n, bool)
    meta_parts = []
    for _, layer, off, cnt in flat.per_read:
        qn = layer.get('quality_names') or []
        qs = layer.get('qualities') or []
        q_idx = (qn.index('q0') if 'q0' in qn else -1) if is_sr else (0 if qn else -1)
        vals = None
        if q_idx >= 0 and q_idx < len(qs) and qs[q_idx]:
            vals = np.array([np.nan if v is None else v for v in qs[q_idx][:cnt]], float)
        fire_unavailable = (is_fire and q_idx >= 0 and qn[q_idx] == 'aq' and vals is not None and len(vals)
                            and all(np.isnan(v) or v in (0, 128) for v in vals))
        if vals is not None and not fire_unavailable:
            seg = np.where(np.isnan(vals), 255.0, vals)
            q[off:off + len(seg)] = seg
        if not is_sr:
            li = qn.index('el') if 'el' in qn else (qn.index('lq') if 'lq' in qn else -1)
            ri = qn.index('er') if 'er' in qn else (qn.index('rq') if 'rq' in qn else -1)
            if li >= 0 or ri >= 0:
                has_edge[off:off + cnt] = True
                for idx, dest in ((li, edge_l), (ri, edge_r)):
                    if idx >= 0 and idx < len(qs) and qs[idx]:
                        v = np.array([np.nan if x is None else x for x in qs[idx][:cnt]], float)
                        dest[off:off + len(v)] = v
        if native(layer):
            carries_native[off:off + cnt] = True
        want_meta = consensus_fam or (native(layer) and fam_enabled)
        meta_parts.append(rc.family_metadata(layer, cnt) if want_meta else None)

    keep = q >= min_q
    meta = None
    if any(m is not None for m in meta_parts):
        meta = {'fid': np.zeros(n, np.int64), 'conf': np.zeros(n), 'kind': np.full(n, '', dtype=object),
                'ann': np.full(n, '', dtype=object)}
        for (_, _, off, cnt), m in zip(flat.per_read, meta_parts):
            if m is not None:
                for k in meta:
                    meta[k][off:off + cnt] = m[k]
    has_meta = meta['fid'] > 0 if meta is not None else np.zeros(n, bool)

    edge_mode_eff = (edge_mode if edge.get('applyTf', True) else 'strict') if is_tf else 'soft'
    gl = np.where(has_edge, gap_bp(edge_l), 0.0)
    gr = np.where(has_edge, gap_bp(edge_r), 0.0)
    src = [layer.get('source_intervals') for _, layer, _, _ in flat.per_read]
    abs_s = ctx.start + ls
    abs_e = ctx.start + le
    if any(src):
        for (_, layer, off, cnt), si in zip(flat.per_read, src):
            for i, iv in enumerate((si or [])[:cnt]):
                if iv:
                    abs_s[off + i] = ctx.start + iv[0]
                    abs_e[off + i] = ctx.start + iv[1]

    a_start, a_end = ls.copy(), le.copy()
    if edge_mode_eff == 'loose':
        a_start = np.where(has_edge, ls - gl, ls)
        a_end = np.where(has_edge, le + gr, le)
    vis_lo = np.where(has_edge & (edge_mode_eff == 'soft'), ls - gl, a_start)
    vis_hi = np.where(has_edge & (edge_mode_eff == 'soft'), le + gr, a_end)

    # Family models (Cart auto-families): fill geometry for mode 'family'.
    if has_meta.any():
        fam_ids = np.flatnonzero(has_meta)
        for i in fam_ids:
            disp_geo = rc.family_display(all_groups, ctx.panel.dataset_id, int(meta['fid'][i]), abs_s[i], abs_e[i],
                                         name, float(meta['conf'][i]), meta['ann'][i] or None)
            if disp_geo is None:
                if name == 'tf_cross_consensus':
                    keep[i] = False
                continue
            _, mode, fs, fe_ = disp_geo
            rs, re_ = fs - ctx.start, fe_ - ctx.start
            if mode == 'family':
                a_start[i], a_end[i] = rs, re_
                vis_lo[i], vis_hi[i] = (rs, re_) if not (has_edge[i] and edge_mode_eff == 'soft') else (vis_lo[i], vis_hi[i])
            elif mode == 'both':
                vis_lo[i], vis_hi[i] = min(vis_lo[i], rs), max(vis_hi[i], re_)
    keep &= ~((vis_hi < 0) | (vis_lo > p.region))

    cart_hit, cart_cols = rc.cart_match(groups, abs_s, abs_e, size, name, meta, active=keep)
    fill = np.broadcast_to(rc.rgb(base_color), (n, 3)).copy()
    if is_sr:
        kinds = _flat_strings(flat, 'refinement_kinds')
        anns = _flat_strings(flat, 'annotation_names')
        baseline = layer_colors.get('nuc' if name == 'nuc_sr' else 'tf') or rc.layer_color('nuc' if name == 'nuc_sr' else 'tf')
        for i in range(n):
            act = rc.rescue_action(kinds[i] if kinds is not None else None, anns[i] if anns is not None else None)
            fill[i] = rc.rgb(rc.rescue_color(name, act, baseline))
    if has_meta.any():
        for i in np.flatnonzero(has_meta):
            fill[i] = rc.rgb(rc.tf_family_color(int(meta['fid'][i]), meta['ann'][i] or None))
    fill[cart_hit] = cart_cols[cart_hit]
    if consensus_fam:
        vo = np.ones(n, np.float32)
    elif meta is not None:
        vo = np.where(np.array([k == 'assignment' for k in meta['kind']]) & has_meta,
                      0.4 + 0.6 * meta['conf'], 1.0).astype(np.float32)
    else:
        vo = np.ones(n, np.float32)
    matched = cart_hit.copy()
    targeted = has_targeted(name)
    if is_tf or targeted:
        anns = _flat_strings(flat, 'annotation_names')
        m, cols, ops = rc.match_rules(
            rules, rctx, ls, le, size, name, quals if quals else None, anns,
            eligible=None if is_tf else (lambda rule: bool(rule.get('targetLayers')) and rc.rule_targets_layer(rule, name)),
            active=keep & ~cart_hit)
        fill[m] = cols[m]
        vo[m] = ops[m]
        matched |= m
    if targeted:
        vo = np.where(matched, vo, p.layer_bg_opacity(disp)).astype(np.float32)
    keep &= vo > 0
    alpha = np.round(255 * vo * (min_op + (max_op - min_op) * (q / 255))) / 255

    x0, x1 = p.span(np.maximum(0, a_start), np.minimum(p.region, a_end))
    soft = has_edge & (edge_mode_eff == 'soft')
    sx0, sx1 = p.span(ls, le)
    body_x = np.where(soft, sx0, x0)
    body_w = np.where(soft, sx1 - sx0, x1 - x0)
    gvl = (gr if p.rev else gl) * p.scale
    gvr = (gl if p.rev else gr) * p.scale
    k = keep
    p.raster.phase()
    # Soft rendering falls back to the plain (clamped) rect when it can't feather.
    can_soft = soft & (p.fh >= 4) & ((gvl >= 0.5) | (gvr >= 0.5))
    bx = np.where(can_soft, body_x, x0)
    bw = np.where(can_soft, body_w, x1 - x0)
    p.soft_rect(rows[k], bx[k], bw[k], fill[k], alpha[k], gvl[k], gvr[k], can_soft[k])
    stage = {'tf_cross_consensus': '#db2777', 'tf_consensus': '#0891b2'}.get(name)
    border = fill if stage is None else np.broadcast_to(rc.rgb(stage), (n, 3))
    p.raster.phase()
    p.add(p.border_band, rows[k], x0[k], x1[k], border[k], (np.round(0x90 * vo) / 255)[k])

    if is_sr:
        # Exact-edge ticks for refined calls (q1/q2 confidence).
        kinds = _flat_strings(flat, 'refinement_kinds')
        anns = _flat_strings(flat, 'annotation_names')
        changed = np.array([rc.rescue_action(kinds[i] if kinds is not None else None,
                                             anns[i] if anns is not None else None) != 'unchanged'
                            for i in range(n)], bool) & k
        ql, qr = quals.get('q1'), quals.get('q2')
        p.raster.phase()
        for pos, conf in ((ls, ql), (le, qr)):
            if conf is None:
                continue
            c = np.nan_to_num(conf, nan=0.0)
            m = changed & (c > 0)
            if not m.any():
                continue
            xs = np.round(p.x(pos[m])) - 1
            p.add((0.0, max(1.0, p.fh)), rows[m], xs, xs + 2, fill[m], np.clip(c[m] / 255, 0.08, 1))


def _vector_decorations(surface, p: _Painter, reads: list, st: dict, top: float, stride: float):
    fe = p.fe
    n = len(reads)
    width, sidebar = p.width, p.sidebar
    # Selected reads (shift+click): cyan outline + 4 px bar.
    for i, read in enumerate(reads):
        if read['id'] not in st['selected'] or not read.get('intervals'):
            continue
        lo = min(iv[0] for iv in read['intervals'])
        hi = max(iv[1] for iv in read['intervals'])
        x0, x1 = p.span(np.array([lo]), np.array([hi]))
        y = top + i * stride
        surface.save()
        surface.clip_rect(sidebar, top, width - sidebar, n * stride)
        surface.rect(float(x0[0]) - 1, y - 1, float(x1[0] - x0[0]) + 2, p.fh + 2, stroke='#06b6d4', stroke_width=2)
        surface.rect(sidebar, y, 4, p.fh, fill='#06b6d4')
        surface.restore()
    # Cluster separators.
    if st['has_cluster']:
        bounds: dict[int, list] = {}
        for i, read in enumerate(reads):
            c = read_cluster_for(st['assignments'], read)
            if c is None:
                continue
            y = i * stride
            if c not in bounds:
                bounds[c] = [y, y + p.rh]
            else:
                bounds[c][1] = y + p.rh
        if len(bounds) > 1:
            ordered = [c for c in st['order'] if c in bounds] if st['order'] else sorted(bounds)
            height = n * stride
            for j, c in enumerate(ordered[:-1]):
                end_y = bounds[c][1]
                if 0 < end_y < height:
                    surface.line(sidebar, top + end_y, width, top + end_y, 'rgba(0,0,0,0.4)', 1)
    # Read boundary lines for few, tall rows.
    mode = fe.get('readSeparatorMode') or 'auto'
    if n <= 50 and p.rh >= 6 and mode != 'off':
        for i in range(n + 1):
            y = top + i * stride
            surface.line(sidebar, y, width, y, 'rgba(200,200,200,0.5)', 0.5)


def _draw_histogram(surface, p: _Painter, reads: list, height: float = HISTOGRAM_HEIGHT):
    track_w = p.width - p.sidebar
    bins = max(1, int(min(track_w, 500)))
    bin_size = p.region / bins
    diff = np.zeros(bins + 1)
    for read in reads:
        for s, e, _ in read.get('intervals') or []:
            b0 = max(0, math.floor(s / bin_size))
            b1 = min(bins, math.ceil(e / bin_size))
            if b1 > b0:
                diff[b0] += 1
                diff[b1] -= 1
    cov = np.cumsum(diff[:bins])
    max_cov = max(1, int(cov.max()) if len(cov) else 1)
    top, h = 1, max(1, height - 3)
    bar_w = track_w / bins
    surface.rect(p.sidebar, top, track_w, h, fill='#f8f8f8')
    for b in np.flatnonzero(cov):
        bh = cov[b] / max_cov * h
        bx = p.sidebar + ((bins - 1 - b) if p.rev else b) * bar_w
        surface.rect(bx, top + h - bh, max(1, bar_w), bh, fill='rgba(100,140,200,0.5)')
    surface.text(p.sidebar + track_w - 2, top + 9, str(max_cov), size=9, color='#999999', anchor='end')
    surface.line(p.sidebar, height - 1, p.width, height - 1, '#e0e0e0', 1)


def _draw_zoomed_out(surface, ctx: TrackContext, height: float):
    region = ctx.end - ctx.start
    label = f"{region / 1e6:.1f} Mb" if region >= 1e6 else f"{region / 1e3:.0f} kb"
    cov = None
    from services.read_auxiliary_endpoint import get_coverage_payload
    bins = int(max(100, min(ctx.width, 2000)))
    try:
        include_duplicates = bool(ctx.fe.get('showDuplicateReads'))
        include_qcfail = bool(ctx.fe.get('showQcFailReads'))
        # (a strand panel's coverage: that strand's reads, as its read track; 3.1.4 merge Codex #9)
        cov = ctx.data.get(('coverage', ctx.panel.dataset_id, bins, include_duplicates, include_qcfail, ctx.panel.strand)
                           + ctx.region,
                           lambda: get_coverage_payload(
            ctx.state, chrom=ctx.chrom, start=ctx.start, end=ctx.end, bins=bins, dataset_id=ctx.panel.dataset_id,
            include_duplicates=include_duplicates, include_qcfail=include_qcfail, strand=ctx.panel.strand))
    except Exception:
        cov = None
    values = (cov or {}).get('coverage') or []
    cmax = (cov or {}).get('max') or 0
    if values and cmax > 0:
        surface.rect(0, 0, ctx.width, height, fill='#fafafa')
        plot_h, plot_top = height - 20, 10
        bar_w = ctx.width / len(values)
        for b, v in enumerate(values):
            if not v:
                continue
            bh = v / cmax * plot_h
            surface.rect(b * bar_w, plot_top + plot_h - bh, max(1, bar_w), bh, fill='rgba(100,140,200,0.5)')
        surface.text(ctx.width - 4, 10, f"max {cmax}", size=9, color='#999999', anchor='end')
        surface.text(ctx.width / 2, 10, f"Coverage · {label}", size=10, color='#aaaaaa', anchor='middle')
    # Without coverage the browser shows a 'zoom in' hint; a figure stays blank.


def draw(surface, ctx: TrackContext, track, height: float) -> None:
    view = _display(ctx)
    fe = ctx.fe
    cmap = fe.get('activeColormap') or {}
    bg = rc.normalize_hex(cmap.get('noReadBackgroundColor', cmap.get('backgroundColor')), '#ffffff')
    surface.rect(0, 0, ctx.width, height, fill=bg)
    if view['zoomed_out']:
        _draw_zoomed_out(surface, ctx, height)
        return
    reads = view['reads']
    geo = _geometry(ctx)
    if not reads:
        surface.text(ctx.width / 2, geo['hist'] + (height - geo['hist']) / 2, 'No reads', size=12,
                     color='#999999', anchor='middle', baseline='middle')
        return
    scale = float(getattr(surface, 'scale', 2.0) or 2.0)
    painter = _Painter(ctx, geo, len(reads), scale)
    if geo['sv_band']:
        sv.draw_band(surface, painter, geo['sv_summary'], 0, geo['sv_band'], ctx.start)
    if geo['cov']:
        surface.save()
        surface.translate(0, geo['sv_band'])
        _draw_histogram(surface, painter, reads, geo['cov'])
        surface.restore()
    _paint_reads(painter, reads, view['state'], _all_peaks(ctx), _genes(ctx), ctx.panel.dataset)
    image = painter.raster.render()
    smoothing = cmap.get('displaySmoothing') or {}
    if smoothing.get('enabled') and (_num(smoothing.get('sigmaX'), 0) > 0 or _num(smoothing.get('sigmaY'), 0) > 0):
        left = int(round(painter.sidebar * painter.raster.sx))
        image[:, left:] = gaussian_blur(image[:, left:], min(10, _num(smoothing.get('sigmaX'), 0)) * painter.raster.sx,
                                        min(10, _num(smoothing.get('sigmaY'), 0)) * painter.raster.sy)
    rows_h = len(reads) * geo['stride']
    surface.image(0, geo['hist'], ctx.width, rows_h, image)
    _vector_decorations(surface, painter, reads, view['state'], geo['hist'], geo['stride'])
    on, min_len, _collapsed = sv.settings(fe)
    if on and ctx.panel.dataset.get('data_type') == 'bam':
        sv.draw_read_marks(surface, painter, reads, geo['hist'], geo['stride'], ctx.start, ctx.end, min_len)
    if (ctx.spec.options or {}).get('annotations'):
        # Scripted figures: BED boxes, opening classes and statistics (services/figure/annotations.py).
        from services.figure.annotations import draw_over_reads
        draw_over_reads(surface, ctx, view, geo, painter)


register("reads", measure, draw)


# --------------------------------------------------------------------------
# the SV and coverage rows (their own tracks in the browser since fb-n11-tracks)
# --------------------------------------------------------------------------
class _Axis:
    """The reads' x mapping for a row drawn from them (sidebar, reverse)."""

    def __init__(self, ctx: TrackContext):
        self.width = ctx.width
        self.sidebar = SIDEBAR_WIDTH if _has_any_clusters(ctx.fe) else 0
        self.region = ctx.end - ctx.start
        self.scale = (self.width - self.sidebar) / max(1, self.region)
        self.rev = ctx.reversed

    def x(self, rel):
        rel = np.asarray(rel, dtype=np.float64)
        return self.sidebar + (self.region - rel) * self.scale if self.rev else self.sidebar + rel * self.scale


def _sv_summary(ctx: TrackContext) -> Optional[dict]:
    view = _display(ctx)
    if view['zoomed_out'] or ctx.panel.dataset.get('data_type') != 'bam':
        return None
    return sv.visible_summary(view.get('payload') or {}, ctx.fe)


def measure_sv(ctx: TrackContext, track) -> float:
    return float(sv.band_height(_sv_summary(ctx), ctx.fe, track.height))


def draw_sv(surface, ctx: TrackContext, track, height: float) -> None:
    summary = _sv_summary(ctx)
    if not summary or height <= 0:
        return
    surface.rect(0, 0, ctx.width, height, fill='#fafafa')
    sv.draw_band(surface, _Axis(ctx), summary, 0, height, ctx.start)


def measure_coverage(ctx: TrackContext, track) -> float:
    view = _display(ctx)
    if view['zoomed_out'] or not view['reads']:
        return 0.0
    return float(_coverage_height(ctx.fe, track))


def draw_coverage(surface, ctx: TrackContext, track, height: float) -> None:
    view = _display(ctx)
    if view['zoomed_out'] or not view['reads'] or height <= 0:
        return
    _draw_histogram(surface, _Axis(ctx), view['reads'], height)


register("sv", measure_sv, draw_sv)
register("coverage", measure_coverage, draw_coverage)
