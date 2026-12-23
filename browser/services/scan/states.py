"""Per-read states of a scan hit, for Cluster, Sort and Filter (``/api/features/states``, hub sources).

A hub ref is ``{kind, source: <set id>, id: <hit id>, dataset_id?}``. Its states come from the scan, never
recomputed in the browser:

- **tables mode** (BED-scoped scans, the browser's scan cache): ``<module>/states.tsv.bgz``, one row per (owned
  hit, source record) with the record's ``qname`` and ``record`` (``<record_sha256>:<occurrence>``);
- **annotated mode** (grid scans): the module's MA state group (``fpcls``, ``nfrvar``) on the scan's annotated
  BAMs, read live over the hit: one interval per (hit, record), AN = the hit id, byte 0 the state code. This is
  the same per-molecule result the reads carry when the annotated BAM is opened as a dataset.

Keys. Native datasets are keyed by read name; a name whose records disagree (a primary and a supplementary, or
identical copies) gives '.'. Live-lift datasets are keyed by record key (``lift-record:v1 [<group>|<QNAME>,
<QNAME>, <record>]``, ``services/lift/cohort.py``), the identity every lifted row of that record shares, so split
rows get their record's state; ``<group>`` is the loaded file's provenance group (the binding maps each scan file
to the loaded file holding it). Under ``fold_molecule`` the record part is null and the molecule's records are
combined (agreeing states, else '.').
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Dict, List, Optional, Tuple

STATE_FETCH_PAD = 2_000
CODE_TO_STATE = {1: '1', 2: '0', 3: '.'}


def _state_char(value) -> str:
    v = str(value)
    return v if v in ('1', '0', '.') else '.'


class _Keyer:
    """Builds a bound browser dataset's read keys (read name, or record key for live-lift datasets)."""

    def __init__(self, state, dataset_id: str, files: Dict[int, str]):
        self.dataset_id = dataset_id
        ds = (getattr(state, 'datasets', None) or {}).get(dataset_id)
        self.lifted = getattr(ds, 'data_type', None) == 'bam_livelift'
        config = getattr(ds, 'live_lift', None)
        settings = getattr(config, 'settings', None)
        self.fold = bool(getattr(settings, 'fold_molecule', False))
        self.groups = {}
        if self.lifted and settings is not None and hasattr(settings, 'molecule_group_map'):
            self.groups = settings.molecule_group_map(list(getattr(ds, 'paths', None) or []), dataset_id)
        self.files = files                   # scan input index -> the loaded file holding it

    def key(self, input_index: int, qname: str, record: Optional[str]) -> str:
        if not self.lifted:
            return qname
        from services.lift.cohort import _encode_record
        from services.lift.joint import group_for, molecule_key
        source = self.files.get(int(input_index))
        resolved = os.path.realpath(source) if source else None
        group = group_for(self.groups, source, resolved) or self.dataset_id
        return _encode_record([molecule_key(group, qname), qname, None if self.fold else (record or None)])


def hidden_names(state, dataset_id: str, chrom: str, lo: int, hi: int, policy=None) -> Optional[set]:
    """The read names the read track hides now for a plain BAM dataset over ``[lo, hi)`` (every record of the name
    there hidden), each record decided by ``record_exclusion`` under the current ReadPolicy (audit 63 C-11: a saved scan's states are reused only for the
    reads the current filters show). None (no restriction) for a dataset that is not a plain BAM (a live lift: its
    keys are records; the lifted path is open in the FIX63 report). With Spanning reads only and the browser's view
    given (feature_states.states_view), a record is shown only if it spans the view, as the read track's (merge
    audit 63 Codex 321 r2 #17)."""
    ds = (getattr(state, 'datasets', None) or {}).get(dataset_id)
    if ds is None or getattr(ds, 'data_type', None) != 'bam':
        return None
    from services.read_policy import ReadPolicy
    from services.signal_bam_input import record_exclusion
    from services.signal_evidence import signal_header
    from services.graph_lift import lift_hidden_predicate
    from services.legacy_frame import bam_legacy_frame_for
    from services.remote_sources.opening import open_alignment_file
    from utils.chrom import resolve_reference_name
    policy = policy or ReadPolicy.capture(state)
    from services.feature_states import _VIEW, _same_chrom
    from services.signal_evidence import request_spanning
    view = _VIEW.get() if request_spanning() else None
    span = (int(view['start']), int(view['end'])) if view and _same_chrom(view.get('chrom'), chrom) else None
    seen: set = set()
    shown: set = set()
    for path in list(getattr(ds, 'paths', None) or []):
        with open_alignment_file(path, 'rb') as bam:
            ref = resolve_reference_name(chrom, bam.references)
            if ref is None:
                continue
            provenance = signal_header(bam.header.to_dict())
            hidden = lift_hidden_predicate(bam.header)
            frame = bam_legacy_frame_for(path, bam.header)
            from services.signal_bam_input import terminal_gap_rejected
            gap_rejected = terminal_gap_rejected(path, ref, max(0, int(lo)), max(int(hi), int(lo) + 1),
                                                 policy.max_terminal_gap, min_fp_quality=policy.min_fp_quality)
            for read in bam.fetch(ref, max(0, int(lo)), max(int(hi), int(lo) + 1)):
                if read.is_unmapped:
                    continue
                seen.add(read.query_name)
                if read.is_secondary or (hidden is not None and hidden(read)):
                    continue
                if span is not None and (read.reference_start > span[0] or (read.reference_end or 0) < span[1]):
                    continue
                if record_exclusion(read, provenance, None, policy, legacy_frame=frame, gap_rejected=gap_rejected) is None:
                    shown.add(read.query_name)
    # A name without a record here is left alone (its state row names it; nothing here shows it hidden).
    return seen - shown


def restrict_to_shown(state, found: Dict[Tuple[str, str], str], chrom: str, lo: int, hi: int) -> Dict[Tuple[str, str], str]:
    """``found`` without the reads the current filters hide (audit 63 C-11), per plain-BAM dataset."""
    from services.read_policy import ReadPolicy
    policy = ReadPolicy.capture(state)
    hidden: Dict[str, Optional[set]] = {}
    out = {}
    for (bid, key), st in found.items():
        if bid not in hidden:
            hidden[bid] = hidden_names(state, bid, chrom, lo, hi, policy)
        names = hidden[bid]
        if names is None or key not in names:
            out[(bid, key)] = st
    return out


def _combine(found: Dict[Tuple[str, str], list]) -> Dict[Tuple[str, str], str]:
    out = {}
    for key, states in found.items():
        called = {s for s in states if s != '.'}
        out[key] = next(iter(called)) if len(called) == 1 else '.'
    return out


def _bindings(scan, want_dataset: Optional[str]):
    """{(scan dataset id, browser dataset id): (browser dataset id, via, {input index: loaded path})} of every
    binding (a scan dataset can bind to several loaded datasets holding its files)."""
    out = {}
    for sid, bid, via, files in scan.bound_pairs():
        if want_dataset and bid != want_dataset:
            continue
        out[(sid, bid)] = (bid, via, files)
    return out


def _record_identity(read) -> str:
    return hashlib.sha256(read.to_string().encode('utf-8')).hexdigest()


def _records_in(path: str, chrom: str, start: int, end: int) -> Dict[str, None]:
    """``<sha>:<occ>`` of the records a file holds over a region (occurrence counted within the fetch, as the
    scan and the browser count it: identical records share a position)."""
    import pysam
    out: Dict[str, None] = {}
    occ: Dict[str, int] = {}
    with pysam.AlignmentFile(path, 'rb') as bam:
        if chrom not in bam.references:
            return out
        for read in bam.fetch(chrom, start, end):
            sha = _record_identity(read)
            n = occ.get(sha, 0)
            occ[sha] = n + 1
            out[f'{sha}:{n}'] = None
    return out


def states_from_table(state, scan, module: str, hit: dict, bound) -> Dict[Tuple[str, str], list]:
    found: Dict[Tuple[str, str], list] = {}
    a, b = int(hit['start']), max(int(hit['end']), int(hit['start']) + 1)
    lo, hi = max(0, a - STATE_FETCH_PAD), b + STATE_FETCH_PAD
    sids = {sid for sid, _bid in bound}
    rows = [r for r in scan.tables.fetch(f'{module}/states.tsv.bgz', hit['chrom'], lo, hi)
            if r.get('hit_id') == hit['hit_id'] and r.get('dataset_id') in sids]
    if not rows:
        return found
    from .live_evidence import source_record_map
    record_map = source_record_map(scan)
    mapped_inputs = {(sid, i) for sid, i, _record in record_map}
    for pair, binding in bound.items():
        sid, bid = pair
        native_rows = [r for r in rows if (r.get('dataset_id'), int(r.get('input_index') or 0)) not in mapped_inputs]
        _states_for_binding(state, hit, native_rows, pair, binding, found)
        if any(s == sid for s, _i in mapped_inputs):
            keyer = _Keyer(state, bid, binding[2])
            for row in rows:
                if row.get('dataset_id') != sid:
                    continue
                i = int(row.get('input_index') or 0)
                source = record_map.get((sid, i, row.get('record')))
                if source is None:
                    continue
                key = keyer.key(i, row.get('qname', ''), source)
                found.setdefault((bid, key), []).append(_state_char(row.get('state')))
    return found


def _states_for_binding(state, hit, rows, pair, binding, found) -> None:
    sid, _bid = pair
    bid, _via, files = binding
    rows = [r for r in rows if r.get('dataset_id') == sid]
    if not rows:
        return
    bound = {sid: binding}
    keyers = {sid: _Keyer(state, bid, files)}
    # The states tables name records without their input file: a dataset of several files finds each record's
    # file by its records over the rows' span (only live-lift keys need it: the provenance group is per file).
    file_of: Dict[str, Dict[str, List[int]]] = {}
    for sid, (bid, _via, files) in bound.items():
        mine = rows
        if keyers[sid].lifted and len(files) > 1 and mine:
            r_lo = min(int(r['start']) for r in mine)
            r_hi = max(max(int(r['end']), int(r['start']) + 1) for r in mine)
            index: Dict[str, List[int]] = {}
            for i, path in sorted(files.items()):
                for rec in _records_in(path, hit['chrom'], r_lo, r_hi):
                    index.setdefault(rec, []).append(i)
            file_of[sid] = index
    by_record: Dict[tuple, List[dict]] = {}
    for r in rows:
        by_record.setdefault((r['dataset_id'], r.get('record') or ''), []).append(r)
    for (sid, record), group in by_record.items():
        candidates = file_of.get(sid, {}).get(record) if sid in file_of else [0]
        candidates = candidates or [0]
        states = [_state_char(r.get('state')) for r in group]
        if len(candidates) == 1:
            pairs = [(candidates[0], st) for st in states]
        elif len(states) == len(candidates) and len(set(states)) == 1:
            # The same record in several files (identical copies): a row for every file, all agreeing.
            pairs = [(i, states[0]) for i in candidates]
        else:
            # Copies the tables can't tell apart (they name no input file): some may not have been evaluated (a cap
            # can keep one of them), or they disagree: not evaluated.
            pairs = [(i, '.') for i in candidates]
        for input_index, st in pairs:
            key = keyers[sid].key(input_index, group[0].get('qname', ''), record or None)
            found.setdefault((bound[sid][0], key), []).append(st)


def _align_key(read) -> tuple:
    return (read.query_name, int(read.flag), int(read.reference_start), read.cigarstring or '')


def states_from_annotated(state, scan, module: str, type_id: str, hit: dict, bound) -> Dict[Tuple[str, str], list]:
    """States from the scan's annotated BAMs (the MA state group, AN = hit id), keyed for each bound dataset."""
    import pysam
    groups = (scan.module(module) or {}).get('ma_groups') or []
    state_groups = [g for g in groups if g.get('kind') == 'state']
    if not state_groups:
        return {}
    group = state_groups[0]
    name = group.get('group')
    to_state = {}
    for code, meaning in (group.get('state_codes') or {}).items():
        m = str(meaning).lower()
        to_state[int(code)] = '1' if m in ('member', 'open') else '0' if m in ('non_member', 'non-member', 'closed') else '.'
    to_state = to_state or CODE_TO_STATE
    contracts = None
    found: Dict[Tuple[str, str], list] = {}
    a, b = int(hit['start']), max(int(hit['end']), int(hit['start']) + 1)
    for out, (bid, via, files) in [(o, b) for o in (scan.manifest.get('outputs') or {}).get('annotated') or []
                                   for (sid, _bid), b in bound.items() if sid == o.get('dataset_id')]:
        path = scan.path / out['path']
        input_index = int(out.get('input_index', 0))
        # The annotated records of each alignment, in file order (identical copies stay apart).
        per_align: Dict[tuple, List[str]] = {}
        with pysam.AlignmentFile(str(path), 'rb') as bam:
            if hit['chrom'] not in bam.references:
                continue
            if contracts is None:
                contracts = _contracts(bam.header)
            for read in bam.fetch(hit['chrom'], a, b):
                state_here = None
                for item in _state_items(read, name, contracts):
                    if item[0] == hit['hit_id']:
                        state_here = to_state.get(int(item[1]), '.')
                # Every record keeps its place (a copy without a mark too), so the k-th records match below.
                per_align.setdefault(_align_key(read), []).append(state_here)
        per_align = {k: v for k, v in per_align.items() if any(x is not None for x in v)}
        if not per_align:
            continue
        keyer = _Keyer(state, bid, files)
        if not keyer.lifted:
            for (qname, *_rest), states in per_align.items():
                for st in states:
                    if st is not None:
                        found.setdefault((bid, qname), []).append(st)
            continue
        # Record keys name the records of the file the dataset reads (the annotated BAM, or the input BAM): the k-th
        # record of an alignment there is the k-th annotated record of that alignment.
        source = files.get(input_index)
        if not source or not Path(source).is_file():
            continue
        occurrences: Dict[str, int] = {}
        seen: Dict[tuple, int] = {}
        with pysam.AlignmentFile(source, 'rb') as bam:
            for read in bam.fetch(hit['chrom'], a, b):
                sha = _record_identity(read)
                occ = occurrences.get(sha, 0)
                occurrences[sha] = occ + 1
                k = _align_key(read)
                states = per_align.get(k)
                if not states:
                    continue
                i = seen.get(k, 0)
                seen[k] = i + 1
                if i < len(states) and states[i] is not None:
                    found.setdefault((bid, keyer.key(input_index, read.query_name, f'{sha}:{occ}')), []).append(states[i])
    return found


def _contracts(header) -> dict:
    """Scan MA contracts of a header: group -> contract (``@CO FIBERHMM-SCAN-MA:v1:<json>``)."""
    from services.bam_tags import scan_ma_contracts
    return scan_ma_contracts(header)


def _state_items(read, group: str, contracts: dict):
    """(AN name, state byte) of every interval of one MA group on a read."""
    if group not in contracts or not read.has_tag('MA'):
        return []
    from services.bam_tags import ma_tag_is_spec
    ma = str(read.get_tag('MA'))
    if not ma_tag_is_spec(ma):  # FiberHMM rejects the whole tag (a section head without a strand)
        return []
    aq = list(read.get_tag('AQ')) if read.has_tag('AQ') else []
    names = _parse_an(str(read.get_tag('AN'))) if read.has_tag('AN') else []
    out = []
    cursor_q = 0
    cursor_n = 0
    for section in ma.split(';')[1:]:
        head, _sep, body = section.partition(':')
        name, nq = _split_head(head)
        intervals = [x for x in body.split(',') if x] if body else []
        for _iv in intervals:
            if name == group and nq >= 1 and cursor_q < len(aq):
                out.append((names[cursor_n] if cursor_n < len(names) else '', aq[cursor_q]))
            cursor_q += nq
            cursor_n += 1
    return out


def _split_head(head: str):
    """MA section head 'name<strand><Q...>' -> (name, number of quality bytes)."""
    i = len(head)
    while i > 0 and head[i - 1] == 'Q':
        i -= 1
    nq = len(head) - i
    name = head[:i]
    if name and name[-1] in '+-.':
        name = name[:-1]
    return name, nq


def _parse_an(text: str):
    """AN:Z names, one per MA interval across sections, comma-separated; '.' is an unnamed interval."""
    return [tok if tok != '.' else '' for tok in text.split(',')] if text else []


def hub_feature_states(state, source: str, feature: dict):
    """``/api/features/states`` provider for hub refs: ``(states, datasets, label, span)``."""
    from .registry import ensure_bound, find_set
    from .serve import find_hit
    ensure_bound(state)
    found_set = find_set(state, source)
    if found_set is None:
        raise ValueError('The scan of this feature is not open in this session: open it in the Feature hub')
    scan, module, type_id = found_set
    decl = scan.type_decl(module, type_id) or {}
    if 'state' not in (decl.get('provides') or []) and not type_id.startswith('peaks.'):
        raise ValueError(f'{decl.get("plural") or type_id} have no per-read states')
    hit = find_hit(scan, module, feature['id'])
    if hit is None:
        raise ValueError(f'Hit {feature["id"]} is not in its scan')
    bound = _bindings(scan, feature.get('dataset_id'))
    if not bound:
        raise ValueError('No loaded dataset is bound to this scan (scan of other files): no per-read states')
    if type_id.startswith('peaks.') and not scan.tables.has(f'{module}/states.tsv.bgz'):
        from services.hub.provider_states import browser_feature_states
        hit_descriptor = dict(setId='browser:scan-peak', hitId=feature['id'], typeId=type_id, chrom=hit['chrom'],
            start=int(hit['start']), end=int(hit['end']), anchor=int(hit.get('anchor') or hit['start']),
            datasets=sorted({bid for bid, _via, _files in bound.values()}), stateSpec=dict(kind='open'))
        return browser_feature_states(state, hit_descriptor['setId'], dict(hub_hit=hit_descriptor, id=feature['id']))
    if scan.tables.has(f'{module}/states.tsv.bgz'):
        found = states_from_table(state, scan, module, hit, bound)
    else:
        found = states_from_annotated(state, scan, module, type_id, hit, bound)
    datasets = sorted({bid for bid, _via, _files in bound.values()})
    label = hit.get('label') or feature['id']
    # Over the window the states were read from (the table's padded fetch): a state row names a read there.
    a, b = int(hit['start']), max(int(hit['end']), int(hit['start']) + 1)
    return restrict_to_shown(state, _combine(found), hit['chrom'], max(0, a - STATE_FETCH_PAD), b + STATE_FETCH_PAD), datasets, f'{decl.get("label") or type_id} {label}'.strip(), (int(hit['start']), int(hit['end']))
