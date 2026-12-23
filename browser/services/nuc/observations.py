"""The panel's observations (NUC §5.2 "observation planner"), resolved to records, and their summaries.

An observation is one column of the panel: a dataset panel's reads in its view (a haplotype pop-out, a strand
split, a split panel's subset, a filtered or cluster-focused read set), a linked locus (a panel at its own view),
or a graph path's reads. The frontend builds the descriptors from the same windows a Cluster run sends
(``utils/clusterTargets.clusterWindows``, graph hosts' members); this module resolves each one to the source
records it shows:

- native: every record over the view passing the read filters (``live.view_records``);
- live lift: the lifted rows of the view (``lifted_reads_for_region``), restricted to the observation's haplotype,
  each named by its source file, record and provenance-qualified molecule key (``live_lift.library`` /
  ``record`` / ``molecule``); the view's windows in source coordinates are its haplotype's lift pieces;
- graph: the records over the path's span in the dataset's own coordinates (a haplotype's lift-piece hull);
- then, when the observation names reads (``readIds``), only those: a plain QNAME names every record of that read;
  a ``lift-record:v1`` key or ``lift-cohort:v1`` identity names its molecule (with its provenance group) and record,
  and a folded key its molecule's records only.

One record per physical molecule (``mol:v1``, a primary record first) enters every aggregate, so a split lifted
record, a supplementary or a CCS strand pair never counts twice.

Summaries are measured in molecular bases: each record's window is the view's span projected onto the molecule
(aligned bases), so deletions never inflate a segment and insertions never hide one. They are molecule-wide
distributions over each observation's outputs (size classes and density-matched z of footprints centred in the
window, per-molecule repeat length, regularity and gap CV, segment shares and events in the window), plus FiberHMM's
``window_metrics`` for the window. Live outputs count only under the dataset's active configuration; records without
them come from what is loaded (a bound scan's rows, an annotated BAM's groups). No nucleosome maths runs here.
"""
from __future__ import annotations

import json
import math
import threading
from collections import OrderedDict
from contextvars import ContextVar
from typing import Dict, List, Optional, Sequence, Tuple

from .inputs import NucSource, nuc_source, real
from .live import Rec
from .sizebytes import nucsz_bytes
from .store import STORE, RecordOutputs

_NB_FILTERS_OVERRIDE: ContextVar[Optional[dict]] = ContextVar('_nuc_nb_filters_override', default=None)
_MG_OVERRIDE: ContextVar[Optional[dict]] = ContextVar('_nuc_mg_override', default=None)


def _snapshot_molecule_groups(dataset) -> tuple:
    """Canonical immutable snapshot of a native dataset's declared molecule_groups & joint_dedup."""
    from collections.abc import Mapping
    if dataset is None:
        return ((), 'off')
    raw_mg = getattr(dataset, 'molecule_groups', None)
    if isinstance(raw_mg, Mapping):
        pairs = tuple(sorted((str(k), str(v)) for k, v in raw_mg.items()))
    elif isinstance(raw_mg, (list, tuple)) and all(isinstance(x, (list, tuple)) and len(x) == 2 for x in raw_mg):
        pairs = tuple(sorted((str(k), str(v)) for k, v in raw_mg))
    else:
        pairs = ()
    jd = str(getattr(dataset, 'joint_dedup', 'off') or 'off')
    return (pairs, jd)


def _lib_groups_for_dataset(ds_obj, mg_pairs=None) -> dict[str, str]:
    """Map resolved BAM path -> declared library label when >=2 distinct native libraries exist."""
    from collections.abc import Mapping
    from pathlib import Path
    if ds_obj is None:
        return {}
    if mg_pairs is None:
        raw_mg = getattr(ds_obj, 'molecule_groups', None)
        if isinstance(raw_mg, Mapping):
            lib_labels = dict(raw_mg)
        elif isinstance(raw_mg, (list, tuple)) and all(isinstance(x, (list, tuple)) and len(x) == 2 for x in raw_mg):
            lib_labels = dict(raw_mg)
        else:
            lib_labels = {}
    else:
        lib_labels = dict(mg_pairs)
    if not lib_labels:
        return {}
    cand = {str(Path(p).expanduser().resolve()): lib_labels.get(p) or f'{ds_obj.id}#{i}'
            for i, p in enumerate(ds_obj.paths)}
    return cand if len(set(cand.values())) >= 2 else {}

COARSE = ('cant_tell', 'short', 'mono', 'long', 'multi2', 'multi3', 'edge_truncated')
SEG_STATES = {1: 'regular', 2: 'disordered', 3: 'low_information', 4: 'undetermined'}
Z_EDGES = [round(-6 + 0.5 * i, 2) for i in range(25)]
NRL_EDGES = list(range(150, 262, 4))
_COHORT_LOCK = threading.RLock()
MAX_COHORT_RECORDS = 60_000
MAX_COHORTS = 32


class ObservationError(ValueError):
    pass


class _ReadIds:
    """What a read-id list names (QNAMEs, qualified alignment-record IDs, record keys, row identities)."""

    def __init__(self, ids):
        self.qnames, self.analysis_ids, self.records, self.molecules = set(), set(), set(), set()
        self.placements, self.placement_records = set(), set()
        for raw in ids or ():
            s = str(raw)
            if s.startswith('alignment-record:'):
                self.analysis_ids.add(s)
                continue
            if s.startswith('lift-record:v1 '):
                try:
                    parts = json.loads(s[len('lift-record:v1 '):])
                except ValueError:
                    parts = None
                if isinstance(parts, list) and len(parts) >= 3 and isinstance(parts[1], str):
                    if isinstance(parts[2], str):
                        self.records.add((parts[0], parts[1], parts[2]))
                    else:
                        self.molecules.add((parts[0], parts[1]))
                continue
            if s.startswith('lift-cohort:v1 '):
                try:
                    parts = json.loads(s[len('lift-cohort:v1 '):])
                except ValueError:
                    parts = None
                if isinstance(parts, list) and len(parts) >= 3 and isinstance(parts[1], str):
                    if not isinstance(parts[2], str):
                        self.molecules.add((parts[0], parts[1]))
                    elif s.endswith(',"primary"]'):
                        self.records.add((parts[0], parts[1], parts[2]))
                    else:
                        self.placements.add(s)
                        self.placement_records.add((parts[0], parts[1], parts[2]))
                continue
            self.qnames.add(s)

    def match(self, rec: Rec, *, analysis_id: Optional[str] = None) -> bool:
        if rec.qname in self.qnames:
            return True
        if analysis_id and analysis_id in self.analysis_ids:
            return True
        if rec.placements:
            if any(p in self.placements for p in rec.placements):
                return True
            if rec.molecule is not None:
                return (rec.molecule, rec.qname, f'{rec.sha}:{rec.occ}') in self.records or \
                    (rec.molecule, rec.qname) in self.molecules
            return False
        if rec.molecule is not None:
            key = (rec.molecule, rec.qname, f'{rec.sha}:{rec.occ}')
            return key in self.records or key in self.placement_records or \
                (rec.molecule, rec.qname) in self.molecules
        return False

    def filter_placements(self, rec: Rec, *, analysis_id: Optional[str] = None) -> Optional[Rec]:
        """Filter ``rec`` and, for multi-placement lifted records, retain only the placements
        matching this restriction (Round 43 M4)."""
        if not rec.placements:
            return rec if self.match(rec, analysis_id=analysis_id) else None
        if rec.qname in self.qnames or (analysis_id and analysis_id in self.analysis_ids):
            return rec
        if rec.molecule is not None and (
            (rec.molecule, rec.qname, f'{rec.sha}:{rec.occ}') in self.records
            or (rec.molecule, rec.qname) in self.molecules
        ):
            return rec
        kept = tuple(p for p in rec.placements if p in self.placements)
        return rec._replace(placements=kept) if kept else None


def resolve(state, obs: dict, policy: dict, *, molecular_windows: bool = True) -> Tuple[NucSource, List[Rec], List[Tuple[str, int, int]]]:
    """(source, records, windows) of one observation descriptor; the windows are in the records' own coordinates."""
    from .live import view_records
    ds_id = str(obs.get('datasetId') or '')
    source = nuc_source(state, ds_id)
    kind = obs.get('kind') or 'linear'
    if kind == 'graph':
        g = obs.get('graph') or {}
        contig, start, end = str(g.get('contig') or ''), int(g.get('start') or 0), int(g.get('end') or 0)
        if contig and end > start:
            windows = [(contig, start, end)]
        else:
            # The path's span over the view: a live-lift dataset's haplotype contig from the first to the last lift
            # piece in view (an insertion between pieces is on the path), or the view on a native dataset's target.
            chrom, v0, v1 = str(obs.get('chrom') or ''), int(obs.get('start') or 0), int(obs.get('end') or 0)
            if not chrom or v1 <= v0:
                raise ObservationError(f'{obs.get("label") or ds_id}: a graph observation needs its path span or view')
            if source.kind == 'native':
                windows = [(chrom, v0, v1)]
            else:
                hulls: Dict[str, List[int]] = {}
                for c, a, b in source_windows(state, source, chrom, v0, v1, obs.get('liftHap') or g.get('hap')):
                    h = hulls.setdefault(c, [a, b])
                    h[0], h[1] = min(h[0], a), max(h[1], b)
                windows = [(c, a, b) for c, (a, b) in hulls.items()]
        recs = view_records(source, windows, policy, windows=None if molecular_windows else [])
        if source.kind == 'lifted':
            recs = _with_molecule_keys(state, source, recs)
    else:
        chrom, start, end = str(obs.get('chrom') or ''), int(obs.get('start') or 0), int(obs.get('end') or 0)
        if not chrom or end <= start:
            raise ObservationError(f'{obs.get("label") or ds_id}: no view')
        if source.kind == 'native':
            windows = [(chrom, start, end)]
            recs = view_records(source, windows, policy, windows=None if molecular_windows else [])
        else:
            windows = source_windows(state, source, chrom, start, end, obs.get('liftHap'))
            recs = _lifted_records(state, source, chrom, start, end, obs.get('liftHap'), windows, policy)
    strand = obs.get('strand')
    raw_scope = obs.get('readScope')
    ids = obs.get('readIds')
    nb_override = _NB_FILTERS_OVERRIDE.get()
    if nb_override is None:
        from services.analysis_query import notebook_read_filters
        nb_map = notebook_read_filters()
    else:
        nb_map = nb_override
    nb_ids = nb_map.get(source.browser_id)
    lib_groups: dict[str, str] = {}
    if isinstance(raw_scope, dict) or nb_ids is not None or ids is not None:
        ds_obj = state.datasets.get(source.browser_id)
        mg_ovr = _MG_OVERRIDE.get()
        mg_pairs = mg_ovr[source.browser_id][0] if (mg_ovr is not None and source.browser_id in mg_ovr) else None
        lib_groups = _lib_groups_for_dataset(ds_obj, mg_pairs=mg_pairs)

    def _native_analysis_id(r: Rec) -> Optional[str]:
        if r.molecule is not None or not lib_groups or not r.sha:
            return None
        lib = lib_groups.get(real(r.path))
        if lib is None:
            return None
        from services.differences.calls import MoleculeId
        from services.differences.identity import content_id
        mol = MoleculeId('declared_source_library', lib, r.qname)
        return content_id('alignment-record:v1', [mol.key, r.sha, r.occ])

    if isinstance(raw_scope, dict) or nb_ids is not None:
        from services.read_selection import compile_scope_predicate, read_matches_compiled_scope, validate_scope_dict

        eff_raw = dict(raw_scope) if isinstance(raw_scope, dict) else {}
        if nb_ids is not None:
            eff_fg = list(eff_raw.get('filter_groups') or ())
            eff_fg.append([str(x) for x in nb_ids if x])
            eff_raw['filter_groups'] = eff_fg
        validated_scope = validate_scope_dict(eff_raw)
        compiled_scope = compile_scope_predicate(validated_scope)
        ds_lifted = (getattr(state, 'datasets', None) or {}).get(source.browser_id)
        fold_mol = bool(getattr(getattr(getattr(ds_lifted, 'live_lift', None), 'settings', None), 'fold_molecule', False))
        filtered_recs = []
        for r in recs:
            if r.placements:
                kept_p = tuple(
                    aid for aid in r.placements
                    if read_matches_compiled_scope({'id': r.qname, 'analysis_id': aid}, compiled_scope)
                )
                if kept_p:
                    filtered_recs.append(r._replace(placements=kept_p))
            elif r.molecule is not None:
                rec_part = None if fold_mol else f'{r.sha}:{r.occ}'
                cand_row = {'id': r.qname,
                            'analysis_id': f'lift-record:v1 {json.dumps([r.molecule, r.qname, rec_part], separators=(",", ":"))}'}
                if read_matches_compiled_scope(cand_row, compiled_scope):
                    filtered_recs.append(r)
            else:
                aid = _native_analysis_id(r)
                cand_row = {'id': r.qname, 'analysis_id': aid} if aid else {'id': r.qname}
                if read_matches_compiled_scope(cand_row, compiled_scope):
                    filtered_recs.append(r)
        recs = filtered_recs
    # Independently apply obs['readIds'] even when readScope or notebook filters are present so
    # per-cluster regularity series narrow rather than pooling the parent scope (Round 38 H11),
    # honoring qualified native alignment-record:v1 identities too (Round 39 H13) and preserving
    # only placements satisfying the complete restriction (Round 43 M4).
    if ids is not None:
        named = _ReadIds(ids)
        recs = [kept for r in recs if (kept := named.filter_placements(r, analysis_id=_native_analysis_id(r))) is not None]
    if strand in ('CT', 'GA'):
        # A DAF strand panel shows the reads whose st:Z call is that strand (the server's strand filter).
        recs = [r for r in recs if r.strand == strand]
    return source, recs, windows


def _with_molecule_keys(state, source: NucSource, recs: List[Rec]) -> List[Rec]:
    """A live-lift dataset's records with the provenance-qualified molecule key its lifted rows carry (the source
    file's provenance group and the QNAME), so record keys and row identities select them on a graph path too."""
    from services.lift.joint import molecule_key
    ds = state.datasets[source.browser_id]
    groups = ds.live_lift.settings.molecule_group_map(list(ds.paths), ds.id)
    by_real = {real(p): label for p, label in groups.items()}
    return [r._replace(molecule=molecule_key(by_real.get(r.path) or ds.id, r.qname)) for r in recs]


def source_windows(state, source: NucSource, chrom: str, start: int, end: int, hap: Optional[str] = None):
    """A target view in a live-lift dataset's source coordinates: its primary lift pieces (of ``hap`` when given)
    clipped to the view, merged per source contig."""
    from services.lift.live_lift import clip_piece, lift_key, select_pieces
    from .live import _merge
    config = state.datasets[source.browser_id].live_lift
    handle = config.handle
    if chrom not in handle.map.targets:
        return []
    haps = handle.resolve_haplotypes(config.haplotypes)
    key = lift_key(handle, haps, config.settings)
    sel = select_pieces(handle, chrom, int(start), int(end), haplotypes=haps, settings=config.settings, key=key)
    labels = getattr(handle, 'haplotype_labels', None) or {}
    out = []
    for p in sel.pieces:
        if not p.primary:
            continue
        if hap and hap not in (p.hap, labels.get(p.hap)):
            continue
        c = clip_piece(p, int(start), int(end))
        if c is not None:
            out.append((p.source, int(c.q_start), int(c.q_end)))
    return _merge(out)


def _lifted_records(state, source: NucSource, chrom: str, start: int, end: int, hap: Optional[str], windows,
                    policy) -> List[Rec]:
    """The records of a live-lift dataset's lifted rows in view (of ``hap``), with their molecular windows."""
    from services.lift.reads import lifted_reads_for_region
    from .live import view_records
    ds = state.datasets[source.browser_id]
    filters = (policy or {}).get('filters') or {}
    # The lifted rows follow the same read policy as the native records (duplicates, QC-fail chimeras).
    # Max gap is judged on the lifted rows (lift/compose, the policy's value), never again on the source alignments
    # (Codex r11 H3: a map that drops a record's long terminal stretch shows it).
    rows = lifted_reads_for_region(ds, chrom, int(start), int(end), {
        'include_duplicates': filters.get('duplicates') == 'include', 'include_qcfail': filters.get('chimeras') == 'include',
        'terminal_gap_rule': int(filters.get('max_terminal_gap') or 0),
        'min_fp_quality': int(filters.get('min_fp_quality') or 0)})
    policy = {**(policy or {}), 'filters': {k: v for k, v in filters.items() if k != 'max_terminal_gap'}}
    from .scalars import WITHOUT_CALLS_KEY
    lifted: Dict[Tuple[str, str, int], Tuple[str, Optional[str], Optional[str], bool]] = {}
    placements_by_key: Dict[Tuple[str, str, int], set[str]] = {}
    for row in rows:
        ll = row.get('live_lift') or {}
        if hap and hap not in (ll.get('hap'), ll.get('hap_label')):
            continue
        rec = str(ll.get('record') or '')
        if ':' not in rec:
            continue
        sha, occ = rec.rsplit(':', 1)
        lib = int(ll.get('library') or 0)
        if not 0 <= lib < len(source.paths):
            continue
        st = row.get('strand')
        k = (source.paths[lib], sha, int(occ))
        lifted.setdefault(k,
                          (str(row.get('id') or ''), st if st in ('CT', 'GA') else None, ll.get('molecule'),
                           bool(row.get(WITHOUT_CALLS_KEY))))
        aid = row.get('analysis_id')
        if aid:
            placements_by_key.setdefault(k, set()).add(str(aid))
        folded = ll.get('folded') if isinstance(ll, dict) else None
        if isinstance(folded, dict):
            for faid in folded.get('analysis_ids') or ():
                if faid:
                    placements_by_key.setdefault(k, set()).add(str(faid))
    by_key = {(r.path, r.sha, r.occ): r for r in view_records(source, windows, policy)} if windows else {}
    # Every record in the windows, whatever the read policy: a lifted row whose record is there but not in by_key
    # was rejected by the policy and is not reconstructed from geometry (Codex r1 H9); only a row whose record the
    # windows do not reach (an unavailable mapping) falls back.
    present = set()
    if windows:
        everything = {**((policy or {}).get('filters') or {})}
        for key in ('min_footprints', 'uncalled', 'min_fp_quality', 'signal', 'quality', 'max_terminal_gap'):
            everything.pop(key, None)
        everything.update(duplicates='include', chimeras='include')
        present = {(r.path, r.sha, r.occ) for r in view_records(source, windows, {**(policy or {}),
                                                                                 'filters': everything})}
    out = []
    for key, (qname, strand, molecule, without_calls) in lifted.items():
        r = by_key.get(key)
        if r is None and key in present:
            continue
        wins = r.molwins if r is not None else tuple((-1, -1) for _w in windows)
        out.append(Rec(*key, qname, strand, bool(r.supplementary) if r is not None else False, wins, molecule,
                       r.blocks if r is not None else (), without_calls or (r.without_calls if r is not None else False),
                       tuple(sorted(placements_by_key.get(key) or ()))))
    return out


# ------------------------------------------------------------------ summaries
def _quantiles(values: Sequence[float]) -> Optional[List[float]]:
    vs = sorted(v for v in values if v is not None and math.isfinite(v))
    if not vs:
        return None

    def q(p):
        k = (len(vs) - 1) * p
        lo, hi = math.floor(k), math.ceil(k)
        return vs[lo] + (vs[hi] - vs[lo]) * (k - lo)
    return [round(q(p), 3) for p in (0.1, 0.25, 0.5, 0.75, 0.9)]


def _hist(values: Sequence[float], edges: Sequence[float]) -> List[int]:
    counts = [0] * (len(edges) - 1)
    for v in values:
        if v is None or not math.isfinite(v) or v < edges[0] or v >= edges[-1]:
            continue
        lo, hi = 0, len(edges) - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if v >= edges[mid]:
                lo = mid
            else:
                hi = mid
        counts[lo] += 1
    return counts


def _overlap(molwins, a: int, b: int) -> int:
    """Molecular bases of ``[a, b)`` inside a record's windows (a zero-length span counts 1 when inside)."""
    n = 0
    for w0, w1 in molwins:
        if w1 <= w0:
            continue
        if a == b:
            if w0 <= a < w1:
                return 1
            continue
        n += max(0, min(b, w1) - max(a, w0))
    return n


def summarize_rows(items: Sequence[Tuple[RecordOutputs, Tuple[Tuple[int, int], ...]]]) -> dict:
    """Molecule-wide summary of outputs with each record's molecular windows (one item per molecule)."""
    coarse = {k: 0 for k in COARSE}
    tf = 0
    z = []
    seg_bp = {v: 0 for v in SEG_STATES.values()}
    undersized = missing = 0
    nrl, reg, cv = [], [], []
    too_short = low = 0
    for r, molwins in items:
        if r.low_information:
            low += 1
        flags = int(r.scalars.get('flags') or 0)
        if flags & 1:
            too_short += 1
        elif r.scalars.get('nrl') is not None:
            nrl.append(r.scalars['nrl'])
        if not flags & 2 and r.scalars.get('regularity') is not None:
            reg.append(r.scalars['regularity'])
            if r.scalars.get('gap_cv') is not None:
                cv.append(r.scalars['gap_cv'])
        for ms, ml, _a, _b, q, _n in r.groups.get('nucsz') or ():
            if not q or not _overlap(molwins, ms + ml // 2, ms + ml // 2):
                continue
            c0, _posterior, zb = nucsz_bytes(q)   # a FiberHMM 3.1 named byte is skipped
            code = c0 & 15
            if code < len(COARSE):
                coarse[COARSE[code]] += 1
            if c0 & 16:
                tf += 1
            if zb is not None and zb != 255 and code in (1, 2, 3):
                z.append((zb - 128) / 20.0)
        for ms, ml, _a, _b, q, _n in r.groups.get('nucseg') or ():
            if not q:
                continue
            inside = _overlap(molwins, ms, ms + ml)
            if q[0] >= 16:
                if inside:
                    if q[0] == 16:
                        undersized += 1
                    elif q[0] == 17:
                        missing += 1
                continue
            if inside and q[0] in SEG_STATES:
                seg_bp[SEG_STATES[q[0]]] += inside
    n_fp = sum(coarse.values())
    seg_total = sum(seg_bp.values())
    return dict(
        molecules=len(items), lowInformation=low,
        sizes=dict(coarse=coarse, tf=tf, footprints=n_fp,
                   cantTellFraction=round((coarse['cant_tell'] + coarse['edge_truncated']) / n_fp, 4) if n_fp else None,
                   z=dict(edges=Z_EDGES, counts=_hist(z, Z_EDGES), n=len(z))),
        spacing=dict(nrl=dict(quantiles=_quantiles(nrl), edges=NRL_EDGES, counts=_hist(nrl, NRL_EDGES), n=len(nrl)),
                     regularity=_quantiles(reg), gapCv=_quantiles(cv),
                     tooShortFraction=round(too_short / len(items), 4) if items else None),
        segments=dict(bp=seg_total, **{k: (round(v / seg_total, 4) if seg_total else None) for k, v in seg_bp.items()},
                      undersizedRuns=undersized, missingNucleosomes=missing),
    )


def _window_metrics(cohort: Sequence[Rec], window, cfg, used: Optional[list] = None) -> Optional[dict]:
    """FiberHMM's window metrics for one record per molecule of the observation (decoded molecules from the store,
    under the active configuration) over one window in their own coordinates."""
    from fiberhmm.nuc.window import window_metrics
    from .engine import nuc_params
    mols, results = [], {}
    for r in cohort:
        config = cfg.config_for(r.path)
        hit = STORE.get_result(r.path, r.sha, r.occ, config) if config is not None else None
        if hit is None:
            continue
        mol, res = hit
        mols.append(mol)
        results[id(mol)] = res
    if used is not None:
        used.append(len(mols))   # molecules decoded and used (summarize checks the cohort was complete)
    if not mols:
        return None
    window = (frame_chrom(mols, window[0]), window[1], window[2])
    wr = window_metrics(mols, window, params=nuc_params(cfg.settings), cal=cfg.calibration.calibration,
                        results=results)
    agg = dict(wr.groups.get('all') or {})
    return json.loads(json.dumps(agg, default=lambda o: None if isinstance(o, float) and not math.isfinite(o) else str(o)))


def window_hull(windows) -> Optional[Tuple[str, int, int]]:
    """One measurement window from an observation's windows in its records' coordinates: the hull of the pieces on
    the contig they cover most. A lifted window crossing an insertion projects to source pieces with the inserted
    sequence between them; the hull keeps every piece and measures the insertion with them (as graph-path columns
    count the haplotype's lift-piece hull)."""
    by: Dict[str, List[int]] = {}
    for c, a, b in windows or ():
        if b <= a:
            continue
        h = by.setdefault(c, [a, b, 0])
        h[0], h[1], h[2] = min(h[0], a), max(h[1], b), h[2] + (b - a)
    if not by:
        return None
    c, (a, b, _n) = max(by.items(), key=lambda kv: kv[1][2])
    return c, int(a), int(b)


def same_contig(a: str, b: str) -> bool:
    """Contig names equal up to the chr prefix (chr1 / 1)."""
    norm = lambda x: str(x or '').lower().removeprefix('chr')  # noqa: E731
    return norm(a) == norm(b)


def frame_chrom(mols, chrom: str) -> str:
    """A window's contig as the molecules' BAM names it (chr1 / 1 aliases): FiberHMM matches names exactly."""
    from utils.chrom import normalize_chrom_name
    want = normalize_chrom_name(chrom)
    for m in mols:
        if m.chrom == chrom:
            return chrom
        if m.chrom and normalize_chrom_name(m.chrom) == want:
            return m.chrom
    return chrom


def _molecule_key(qname: str) -> str:
    from fiberhmm.scan.identity import molecule_id
    return molecule_id([qname])


def _not_analysed(state, source, obs: dict, cfg, policy: Optional[dict] = None):
    """The answer for a native linear view nothing was computed over, without resolving its records (the panel's
    "not analysed" state, and Auto-Analyse, wait on it): no stored row or finished region of the dataset's
    configuration overlaps the view, and no bound scan or annotated BAM could supply rows. The records passing the
    read policy's filters (``policy['filters']``: secondary, supplementary, duplicates, MAPQ, chimeras, as the
    resolved cohort counts them) are counted on the helper process (``counts['records']``, all of them ``missing``);
    a view whose records all fail the filters is not "not analysed" (it is resolved: nothing to analyse). None:
    resolve the records."""
    from services.analysis_query import notebook_read_filters
    nb_map = _NB_FILTERS_OVERRIDE.get()
    if nb_map is None:
        nb_map = notebook_read_filters()
    if source.kind != 'native' or (obs.get('kind') or 'linear') != 'linear' or obs.get('readIds') is not None \
            or obs.get('readScope') is not None or obs.get('strand') in ('CT', 'GA') \
            or source.browser_id in nb_map:
        return None          # (a strand panel's count would include the other strand: Codex r7 M1)
    chrom, start, end = str(obs.get('chrom') or ''), int(obs.get('start') or 0), int(obs.get('end') or 0)
    if not chrom or end <= start:
        return None
    from .live import bam_chrom, header_references
    from .loaded import may_have_loaded_rows
    n = 0
    for p in source.paths:
        if cfg is not None and STORE.config_of(p) == cfg.config_for(p):
            name = bam_chrom(list(header_references(p)), chrom)      # (the header once per file, not per request)
            if name is not None and STORE.touches(p, {chrom, name}, start, end):
                return None
    try:
        if may_have_loaded_rows(state, source):
            return None
        from .record_count import count
        filters = dict((policy or {}).get('filters') or {}) or None
        for p in source.paths:
            name = bam_chrom(list(header_references(p)), chrom)
            if name is not None:
                n += count(p, name, start, end, filters)      # on a helper process (record_count: no GIL convoy)
    except (OSError, ValueError):
        return None
    if n == 0 and filters is not None:
        return None          # nothing passes the filters: resolved (an empty cohort), never "not analysed"
    return source, [], [(chrom, start, end)], cfg, [], dict(missing=n, undecodable=0, withoutCalls=0, records=n,
                                                            notAnalysed=True)


def outputs_match_transforms(config, policy) -> bool:
    """Whether stored outputs (their per-file configuration) were computed under ``policy``'s call transforms (Codex
    r3 H10): the active configuration may be an earlier computation's, made under another quality policy."""
    from .inputs import call_transform_tag
    want = call_transform_tag(policy)
    head = str((config or ('',))[0])
    return head.endswith(want) if want else '|q:' not in head


def population_matches(made_under: Optional[dict], policy: dict) -> bool:
    """Whether outputs fitted under the read policy ``made_under`` hold for ``policy``: the calibration's population
    filters (Min footprints, the uncalled rule, footprint quality, signal and quality filters) agree (Codex r5 H3: the
    call transforms alone left a fit over another population in use)."""
    from .calibration import calibration_filters
    return made_under is not None and calibration_filters((made_under or {}).get('filters')) == \
        calibration_filters((policy or {}).get('filters'))


def config_matches(cfg, policy: dict) -> bool:
    """The dataset's active configuration answers ``policy``: made under the same population filters."""
    return cfg is not None and population_matches(getattr(cfg, 'policy', None), policy)


def observation_cohort(state, obs: dict, policy: dict, *, molecular_windows: bool = True, quick: bool = False,
                       spanning: Optional[bool] = None):
    """(source, records, windows, active configuration, [(record, outputs)] one per molecule, counts). ``quick``
    (the Regularity view and its patch section): a view nothing was computed over answers at once
    (``_not_analysed``: no records listed, ``counts['notAnalysed']``) instead of reading its records. ``spanning``:
    the caller's resolved Spanning reads only (Regularity: the panel's or the toolbar's); else the toolbar's."""
    from .jobs import active_config, config_identity
    from services.lift.reads import lift_identity
    from services.background_work import file_identity
    from services.signal_evidence import request_spanning
    # The resolved selection filters before the quick path and molecule representatives (Codex r7 H5).
    spanning = bool(spanning) or request_spanning()
    # Reuse the summary's exact record membership and molecular windows for subsequent value clicks.
    # Only fully live cohorts are retained: loaded scans/annotated rows retain their normal lookup path.
    from services.analysis_query import notebook_read_filters
    source = nuc_source(state, str(obs.get('datasetId') or ''))
    ds_obj = state.datasets[source.browser_id]
    cfg = active_config(state, source.browser_id)
    # Respect an outer atomic snapshot (e.g., regularity_analysis) so multi-observation requests
    # never suffer ABA notebook-filter or provenance drift (Round 40 H1 & H7).
    outer_nb = _NB_FILTERS_OVERRIDE.get()
    nb_snap = outer_nb if outer_nb is not None else notebook_read_filters()
    outer_mg = _MG_OVERRIDE.get()
    if outer_mg is not None and source.browser_id in outer_mg:
        prov_snap = outer_mg[source.browser_id]
    else:
        prov_snap = _snapshot_molecule_groups(ds_obj)
    nb_entry = nb_snap.get(source.browser_id)
    nb_key = None if nb_entry is None else tuple(sorted(str(x) for x in nb_entry))
    lift_snap = lift_identity(ds_obj)
    key = (source, config_identity(cfg), STORE.token(source.paths), file_identity(source.paths),
           lift_snap, prov_snap, nb_key,
           json.dumps([obs, policy, molecular_windows, spanning], sort_keys=True, separators=(',', ':')))
    with _COHORT_LOCK:
        cache = state.__dict__.setdefault('_nuc_cohorts', OrderedDict())
        cached = cache.get(key)
        if cached is not None:
            cache.move_to_end(key)
            return cached
    # (The quick count of overlapping records cannot represent a Spanning-reads-only cohort or notebook filter: Codex r6 H4 / Round 39 H8.)
    nb_tok = _NB_FILTERS_OVERRIDE.set(nb_snap)
    mg_tok = _MG_OVERRIDE.set({**(outer_mg or {}), source.browser_id: prov_snap})
    try:
        fast = _not_analysed(state, source, obs, cfg, policy) if quick and not spanning and nb_entry is None else None
        if fast is not None:
            return fast
        source, recs, windows = resolve(state, obs, policy) if molecular_windows else \
            resolve(state, obs, policy, molecular_windows=False)
    finally:
        _MG_OVERRIDE.reset(mg_tok)
        _NB_FILTERS_OVERRIDE.reset(nb_tok)
    cfg = active_config(state, source.browser_id)
    if spanning and len({w[0] for w in windows or ()}) == 1:
        # Spanning reads only, before anything is counted or reduced to one record per molecule (Codex r1 H6): a
        # record not covering the whole view is not in the cohort, so neither missing nor a molecule's stand-in.
        # (A lifted view's windows span several haplotype contigs; summarize narrows those per record's contig.)
        from .regularity import _spanning
        recs = [r for r in recs if _spanning(r, windows)]

    def transforms_match(config) -> bool:
        return outputs_match_transforms(config, policy)

    def live_row(r: Rec) -> Optional[RecordOutputs]:
        # Live outputs count under the dataset's active configuration only (another dataset may have computed
        # this file with other settings).
        if cfg is None or not config_matches(cfg, policy) or STORE.config_of(r.path) != cfg.config_for(r.path) \
                or not transforms_match(STORE.config_of(r.path)):
            return None
        return STORE.get(r.path, r.sha, r.occ)

    def failed(r: Rec) -> bool:
        # A stored failure answers only under the transforms it was decoded with (Codex r4 H4: a 'no_calls' under a
        # layer gate is not one without it).
        return cfg is not None and config_matches(cfg, policy) and STORE.config_of(r.path) == cfg.config_for(r.path) \
            and transforms_match(STORE.config_of(r.path)) and STORE.failed(r.path, r.sha, r.occ) is not None

    without_calls = [r for r in recs if r.without_calls or
                     (failed(r) and STORE.failed(r.path, r.sha, r.occ) == 'no_calls')]
    excluded = {(r.path, r.sha, r.occ) for r in without_calls}
    recs = [r for r in recs if (r.path, r.sha, r.occ) not in excluded]
    absent = [(r.path, r.sha, r.occ) for r in recs if live_row(r) is None and not failed(r)]
    loaded = {}
    declined: dict = {}
    if absent:
        try:
            from .loaded import loaded_rows
            loaded = loaded_rows(state, source, windows, absent, policy, declined)
        except Exception:   # noqa: BLE001 - loaded rows are an addition; live rows still summarise
            loaded = {}
    # One record per physical molecule (mol:v1), a primary record first. Preserve declared source
    # library identity for multi-library native datasets and qualified lifted molecule keys so
    # independent libraries sharing a QNAME never merge during aggregation (Round 40 H4).
    lib_groups_agg = _lib_groups_for_dataset(ds_obj, mg_pairs=prov_snap[0])
    by_molecule: Dict[str, Tuple[Rec, RecordOutputs]] = {}
    aliases: Dict[Tuple[str, str, int], List[Rec]] = {}
    missing = undecodable = 0
    for r in sorted(recs, key=lambda x: x.supplementary):
        row = live_row(r) or loaded.get((r.path, r.sha, r.occ))
        if row is None:
            if failed(r):
                undecodable += 1
            else:
                missing += 1
            continue
        if r.molecule is not None:
            mol_k = str(r.molecule)
        elif lib_groups_agg:
            lib = lib_groups_agg.get(real(r.path))
            mol_k = f'{lib}\x1f{_molecule_key(r.qname)}' if lib is not None else _molecule_key(r.qname)
        else:
            mol_k = _molecule_key(r.qname)
        kept = by_molecule.setdefault(mol_k, (r, row))
        if kept[0] is not r:
            aliases.setdefault((kept[0].path, kept[0].sha, kept[0].occ), []).append(r)
    result = source, recs, windows, cfg, list(by_molecule.values()), dict(
        missing=missing, undecodable=undecodable, withoutCalls=len(without_calls), aliases=aliases,
        loadedDeclined=_declined_note(declined))
    if cfg is not None and not loaded and not missing and len(recs) <= MAX_COHORT_RECORDS:
        with _COHORT_LOCK:
            # Do not publish a cohort assembled while a job, native provenance, or live-lift map changed (Round 40 H7 / Round 43 H12).
            if (
                key[2] == STORE.token(source.paths)
                and _snapshot_molecule_groups(state.datasets.get(source.browser_id)) == prov_snap
                and lift_identity(state.datasets.get(source.browser_id)) == lift_snap
            ):
                cache[key] = result
                cache.move_to_end(key)
                while len(cache) > MAX_COHORTS or sum(len(v[1]) for v in cache.values()) > MAX_COHORT_RECORDS:
                    cache.popitem(last=False)
    return result


def _declined_note(declined: dict) -> Optional[dict]:
    """Stored nucleosome outputs (a scan's, an annotated BAM's) left out for the current filters, in words for the
    panel: the FIRE quality rule alone ('fire'), else other filters."""
    if not declined:
        return None
    reason = next(iter(declined)) if len(declined) == 1 and set(declined) <= {'fire', 'fire_off'} else 'filters'
    message = {'fire': "The file's nucleosome calls were made without the current FIRE quality filter.",
               'fire_off': "The file's nucleosome calls were made with a FIRE quality filter that is now off.",
               }.get(reason, "The file's nucleosome calls were made under other read filters than the current ones.")
    return dict(reason=reason, records=int(sum(declined.values())), message=message)


def summarize(state, observations: Sequence[dict], *, include_duplicates: bool = False, include_qcfail: bool = False) -> dict:
    from .inputs import browser_read_policy
    policy = browser_read_policy(state, include_duplicates=include_duplicates, include_qcfail=include_qcfail)
    out = []
    for obs in observations:
        entry = dict(obsId=obs.get('obsId'), label=obs.get('label'), datasetId=obs.get('datasetId'),
                     kind=obs.get('kind') or 'linear')
        try:
            source, recs, windows, cfg, cohort, counts = observation_cohort(state, obs, policy)
        except (ObservationError, ValueError) as error:
            entry['error'] = str(error)
            out.append(entry)
            continue
        from services.signal_evidence import request_spanning
        if request_spanning():
            # Spanning reads only (the toolbar's): the molecules covering the whole view (audit 63 B-H6)
            from .regularity import _spanning
            cohort = [(r, row) for r, row in cohort if _spanning(r, windows, row.chrom)]
        # The active configuration's calibration and its decoded molecules describe this request only when it was
        # made under the request's filters and every cohort row is its own live output (Codex r5 H2: a matching
        # scan row was summarised with an earlier configuration's window metrics and calibration).
        cfg_ok = config_matches(cfg, policy)
        live_only = cfg_ok and all(row.source == 'live' for _r, row in cohort)
        # The calibration describes live outputs only; scan or annotated rows carry their own (Codex r6 H3).
        entry.update(records=counts.get('records', len(recs)), computed=len(cohort), notComputed=counts['missing'],
                     undecodable=counts['undecodable'], withoutCalls=counts['withoutCalls'],
                     windows=[dict(chrom=c, start=a, end=b) for c, a, b in windows],
                     calibration=cfg.calibration.summary() if live_only and cohort else None,
                     sources=sorted({row.source for _r, row in cohort}))
        if counts.get('loadedDeclined'):
            entry['loadedDeclined'] = counts['loadedDeclined']
        entry.update(summarize_rows([(row, r.molwins) for r, row in cohort]))
        if not live_only and cohort and windows:
            entry['windowMetrics'] = None
            entry['windowMetricsNote'] = 'Window metrics need this view analysed under the current filters.'
        elif cfg is not None and cohort and windows:
            # window metrics over the observation's largest window (a lifted view through an insertion is still
            # one source span per haplotype)
            window = max(windows, key=lambda w: w[2] - w[1])
            try:
                used: list = []
                entry['windowMetrics'] = _window_metrics([r for r, _row in cohort], window, cfg, used)
                if entry['windowMetrics'] is not None and used and used[0] < len(cohort):
                    # Some decoded molecules were evicted: metrics over part of the cohort are not reported (r6 H3).
                    entry['windowMetrics'] = None
                    entry['windowMetricsNote'] = 'Window metrics need this view analysed again (decoded molecules expired).'
            except Exception as error:   # noqa: BLE001 - a metrics failure must not hide the summary
                entry['windowMetrics'] = None
                entry['windowMetricsError'] = str(error)
        out.append(entry)
    return dict(observations=out)


def record_rows(state, dataset_id: str, chrom: str, start: int, end: int, *, include_duplicates: bool = False, include_qcfail: bool = False) -> dict:
    """The stored outputs of a dataset's records over a view (tests, exports, debugging)."""
    from .inputs import browser_read_policy
    from .live import source_regions, view_records
    policy = browser_read_policy(state, include_duplicates=include_duplicates, include_qcfail=include_qcfail)
    source = nuc_source(state, dataset_id)
    regions = source_regions(state, source, chrom, int(start), int(end))
    rows = []
    without_calls = 0
    from .jobs import active_config
    cfg = active_config(state, source.browser_id)

    def compatible(r) -> bool:
        # As observation_cohort (Codex r5 H1): stored outputs and failures answer only under the dataset's active
        # configuration and the request's call transforms.
        config = STORE.config_of(r.path)
        return cfg is not None and config_matches(cfg, policy) and config == cfg.config_for(r.path) \
            and outputs_match_transforms(config, policy)

    from services.signal_evidence import request_spanning
    spanning = request_spanning()
    windows = [(c, a, b) for c, a, b in regions] if regions else [(chrom, int(start), int(end))]
    for r in view_records(source, regions, policy):
        # (Native views only: a live-lift dataset's regions are padded fetch regions, not the view: Codex r7 H4.)
        if spanning and source.kind == 'native' and len({w[0] for w in windows}) == 1:
            from .regularity import _spanning
            if not _spanning(r, windows):
                continue   # Spanning reads only, as the summary's cohort (Codex r6 H4)
        if r.without_calls or (compatible(r) and STORE.failed(r.path, r.sha, r.occ) == 'no_calls'):
            without_calls += 1
            continue
        out = STORE.get(r.path, r.sha, r.occ) if compatible(r) else None
        rows.append(dict(record=f'{r.sha}:{r.occ}', file=source.paths.index(real(r.path)) if real(r.path) in source.paths else 0,
                         qname=r.qname, outputs=out.to_json() if out is not None else None))
    return dict(datasetId=dataset_id, regions=[list(x) for x in regions], records=rows, withoutCalls=without_calls)

