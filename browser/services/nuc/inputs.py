"""A browser dataset as nucleosome-module inputs.

- A native BAM dataset reads its own files, in the browser's reference coordinates.
- A live-lift dataset (``bam_livelift``) reads its **source** BAM files in the source assembly's coordinates:
  molecule-wide outputs are frame-free and follow each record through live lift and graph composition, as its
  calls do (feature hub DESIGN §4.3).

The read policy is the browser's (``services.scan.planning.read_policy``) resolved by FiberHMM, the policy a
feature-hub scan of the same dataset uses, so a calibration computed here equals that scan's.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Dict, Optional, Tuple


class NucInputError(ValueError):
    """A dataset the nucleosome module cannot read."""


@dataclass(frozen=True)
class NucSource:
    browser_id: str
    label: str
    kind: str                       # 'native' | 'lifted'
    paths: Tuple[str, ...]          # real paths, in the dataset's file order (input_index)
    content_ids: Tuple[str, ...]
    chemistry: Optional[str]


def real(path) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


def nuc_source(state, dataset_id: str) -> NucSource:
    from utils.validation import is_url
    from services.scan.identity import content_id
    ds = (getattr(state, 'datasets', None) or {}).get(dataset_id)
    if ds is None:
        raise NucInputError(f'Dataset {dataset_id!r} is not loaded')
    label = getattr(ds, 'label', dataset_id)
    data_type = getattr(ds, 'data_type', None)
    if data_type == 'bam_livelift':
        if getattr(ds, 'live_lift', None) is None:
            raise NucInputError(f'{label}: its lift map is not open')
        kind = 'lifted'
    elif data_type == 'bam':
        kind = 'native'
    else:
        raise NucInputError(f'{label}: the nucleosome panel reads FiberHMM- or fibertools-called BAMs')
    paths = list(getattr(ds, 'paths', None) or [ds.path])
    if any(is_url(p) or str(p).startswith('ssh://') for p in paths):
        raise NucInputError(f'{label}: a remote BAM; the nucleosome panel reads local files')
    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        raise NucInputError(f'{label}: file not found: {os.path.basename(missing[0])}')
    meta = getattr(ds, 'chemistry_metadata', None) or {}
    chemistry = getattr(ds, 'consensus_chemistry', None) if meta.get('source') == 'user-selection' else None
    return NucSource(dataset_id, label, kind, tuple(real(p) for p in paths),
                     tuple(content_id(p) for p in paths), chemistry)


def browser_read_policy(state, include_duplicates: bool = False, include_qcfail: bool = False,
                        hide_uncalled: Optional[bool] = None, min_footprints: Optional[int] = None,
                        min_fp_quality: Optional[int] = None, signal: Optional[dict] = None,
                        quality_filters: Optional[list] = None, max_terminal_gap: Optional[int] = None) -> dict:
    """The browser's read policy, resolved by FiberHMM (defaults filled), plus the browser's own
    ``filters['uncalled']`` ("Hide reads without footprint calls": 'exclude' by default, as the read track; the
    request's ``hide_uncalled`` when not given). FiberHMM's engines ignore that key; the browser's record loops
    apply it (``policy_passes`` / ``iter_policy_records``). Likewise ``filters['min_footprints']``, Min footprints'
    threshold (the request's when not given: the browser's value, default 5): a record with fewer footprint calls
    is left out (bam_tags.record_passes_call_rule). And ``filters['max_terminal_gap']``, Hide terminal gaps' Max gap
    (the request's when not given; 0: off): the record loops leave out a record the read track hides for it."""
    from fiberhmm.scan.reads import resolve_read_policy
    from services.scan.planning import read_policy
    policy = resolve_read_policy(read_policy(state, include_duplicates=include_duplicates, include_qcfail=include_qcfail))
    if hide_uncalled is None:
        from services.signal_evidence import request_hide_uncalled
        hide_uncalled = request_hide_uncalled()
    from services.signal_evidence import request_min_fp_quality, resolve_min_footprints
    threshold = resolve_min_footprints(min_footprints) if (hide_uncalled or min_footprints is not None) else 0
    quality = request_min_fp_quality() if min_fp_quality is None else max(0, int(min_fp_quality))
    # A snapshot of the request's filters: the record loops (and worker processes) read them from here only.
    if max_terminal_gap is None:
        from services.signal_evidence import request_max_terminal_gap
        max_terminal_gap = request_max_terminal_gap()
    policy['filters'] = {**policy['filters'], 'uncalled': 'exclude' if hide_uncalled else 'include',
                         'min_footprints': int(threshold), 'min_fp_quality': int(quality)}
    # Always written (coordinator, 14 Dec: the default Max gap is applied too): the browser's record loops apply it
    # (iter_records), FiberHMM 3.3.2's calibration and scans take it as their opt-in filter (0: off), and an older
    # FiberHMM's calibration is refused while it is on (calibration.calibration_filters).
    policy['filters']['max_terminal_gap'] = max(0, int(max_terminal_gap))
    # The signal filters and the layer-quality filters (audit 63 B-H6): FiberHMM 3.3.1's record gate applies them in
    # every record loop (fiberhmm.scan.reads.passes / iter_records), the calibration's included. Written only when
    # set, so a policy without them keeps its keys.
    if signal is None:
        from services.signal_evidence import active_signal_filters
        signal = active_signal_filters(state)
    signal = {k: True for k, v in (signal or {}).items() if v}
    if quality_filters is None:
        from services.read_quality_filters import active_quality_filters
        quality_filters = active_quality_filters(state)
    from services.read_policy import ReadPolicy, _quality_tuple
    gates = ReadPolicy(quality=_quality_tuple(quality_filters)).fiberhmm_quality_filters
    from services.scan.planning import scan_filter_supported
    for key, value, label in (('signal', signal, 'the signal filters'), ('quality', gates, 'the quality filters')):
        if not value:
            continue
        if not scan_filter_supported(key):
            raise NucInputError(f'The nucleosome panel cannot apply {label} with this FiberHMM (needs FiberHMM 3.3.1 '
                                'or later): update FiberHMM or turn them off')
        policy['filters'][key] = value
    return policy


BROWSER_FILTER_KEYS = ('uncalled', 'min_footprints', 'min_fp_quality', 'max_terminal_gap')   # the browser's own record filters


def browser_filters_key(filters) -> tuple:
    """The browser's own read filters, for cache keys: (uncalled rule, Min footprints, footprint quality), and the
    signal and layer-quality filters when set."""
    import json
    f = filters or {}
    key = (f.get('uncalled'), int(f.get('min_footprints') or 0), int(f.get('min_fp_quality') or 0))
    if f.get('signal') or f.get('quality'):
        key += (json.dumps(f.get('signal') or {}, sort_keys=True), json.dumps(f.get('quality') or [], sort_keys=True))
    gap = int(f.get('max_terminal_gap') or 0)
    if gap > 0:    # 0 and absent (a policy from before the rule, a FiberHMM scan's): no reads left out for it
        key += (('max_terminal_gap', gap),)
    return key


def keeps_uncalled(read, filters) -> bool:
    """The browser's Min footprints over a policy's filters: the uncalled-read rule ('exclude') and the threshold
    (``min_footprints``; bam_tags.record_passes_call_rule, QC-fail and supplementary records exempt)."""
    f = filters or {}
    hide = f.get('uncalled') == 'exclude'
    threshold = int(f.get('min_footprints') or 0)
    if not hide and threshold <= 0:
        return True
    from services.bam_tags import record_passes_call_rule
    return record_passes_call_rule(read, hide, threshold, int(f.get('min_fp_quality') or 0))


def policy_passes(read, filters) -> bool:
    """FiberHMM's read filters, then the browser's uncalled-read rule."""
    from fiberhmm.scan.reads import passes
    return passes(read, filters) and keeps_uncalled(read, filters)


def _gap_rejected(bam, chrom, start, end, filters) -> frozenset:
    """The records over the window the read track's terminal-gap rule hides (``filters['max_terminal_gap']``; absent or
    0: none), decided by the read loader (signal_bam_input.terminal_gap_rejected)."""
    gap = int((filters or {}).get('max_terminal_gap') or 0)
    if gap <= 0:
        return frozenset()
    path = bam.filename.decode() if isinstance(bam.filename, bytes) else str(bam.filename)
    from services.signal_bam_input import terminal_gap_rejected
    return terminal_gap_rejected(path, chrom, max(0, int(start)), max(int(end), int(start) + 1), gap,
                                 min_fp_quality=int((filters or {}).get('min_fp_quality') or 0))


def _gap_hides(read, gone) -> bool:
    if not gone:
        return False
    from services.compact_read_loader import gap_record_key
    return gap_record_key(read) in gone


def iter_records(bam, chrom, start, end, filters):
    """FiberHMM's ``iter_records`` with the read track's terminal-gap rule on top (``filters['max_terminal_gap']``, set
    by browser_read_policy), decided by the browser's read loader whatever FiberHMM's release (the key is not handed
    to it: FiberHMM 3.3.1 has no such filter)."""
    from fiberhmm.scan.reads import iter_records as fiberhmm_iter_records
    gone = _gap_rejected(bam, chrom, start, end, filters)
    own = {k: v for k, v in (filters or {}).items() if k != 'max_terminal_gap'}
    for item in fiberhmm_iter_records(bam, chrom, start, end, own):
        if not _gap_hides(item[0], gone):
            yield item


def iter_policy_records(bam, chrom, start, end, filters):
    """FiberHMM's ``iter_records`` with the browser's uncalled-read rule on top, decided on the source record before
    FiberHMM's call transforms (Codex r4 H2: counting the transformed calls again removed a read the read track
    shows). Identity and occurrence are the source record's, as iter_records gives them."""
    gone = _gap_rejected(bam, chrom, start, end, filters)
    try:
        from fiberhmm.scan.reads import _bam_path, _policy_gate, passes, record_sha256
    except ImportError:   # a FiberHMM without the pieces: its iterator, the rule after (the earlier behaviour)
        from fiberhmm.scan.reads import iter_records
        for item in iter_records(bam, chrom, start, end, filters):
            if keeps_uncalled(item[0], filters) and not _gap_hides(item[0], gone):
                yield item
        return
    seen: Dict[str, int] = {}
    gate = _policy_gate(filters)
    transform = gate is not None and gate.transforms
    path = _bam_path(bam) if transform else None
    for read in bam.fetch(chrom, max(0, start), end):
        if not passes(read, filters) or not keeps_uncalled(read, filters) or _gap_hides(read, gone):
            continue
        sha = record_sha256(read)
        occ = seen.get(sha, 0)
        seen[sha] = occ + 1
        if transform:
            gate.transform(read, path)
        yield read, sha, occ


def reference_of(paths) -> Dict[str, int]:
    import pysam
    with pysam.AlignmentFile(paths[0], 'rb', check_sq=False) as bam:
        return {n: int(l) for n, l in zip(bam.references, bam.lengths)}


def datasets_using(state, path: str):
    """Browser dataset ids that read ``path`` (several can: the same BAM opened twice)."""
    want = real(path)
    out = []
    for ds_id, ds in (getattr(state, 'datasets', None) or {}).items():
        for p in getattr(ds, 'paths', None) or []:
            if isinstance(p, str) and '://' not in p and real(p) == want:
                out.append(ds_id)
                break
    return out


def call_transform_tag(policy) -> str:
    """The call transforms of a read policy (Min footprint quality, the layer-quality filters) as a short tag for the
    per-file output configuration: '' when there are none (the configuration is then the scan's, unchanged). A
    record's nucleosome outputs depend on them (FiberHMM's record gate drops the calls below them before the decode;
    Codex r1 H7), while its SHA-256 does not."""
    import hashlib
    import json
    f = (policy or {}).get('filters') or {}
    q, gates = int(f.get('min_fp_quality') or 0), f.get('quality') or []
    if q <= 0 and not gates:
        return ''
    return '|q:' + hashlib.sha256(json.dumps([q, gates], sort_keys=True).encode()).hexdigest()[:12]


_FIRE_SCORED: dict = {}


def _fire_scored(path) -> bool:
    """FiberHMM's own per-file verdict (its record gate applies an aq rule to MSPs only on a FIRE-scored file),
    cached per file state (path, size, mtime)."""
    try:
        st = os.stat(str(path))
        key = (real(path), st.st_size, st.st_mtime_ns)
    except OSError:
        return True      # unreadable here: treat the rule as applying (strict)
    hit = _FIRE_SCORED.get(key)
    if hit is None:
        try:
            from fiberhmm.scan.read_filters import file_fire_status
            hit = bool(file_fire_status(str(path)))
        except Exception:   # noqa: BLE001 - unknown: treat the rule as applying (strict)
            hit = True
        if len(_FIRE_SCORED) > 256:
            _FIRE_SCORED.clear()
        _FIRE_SCORED[key] = hit
    return hit


def file_policy(policy, path):
    """``policy`` as it acts on one file: a FIRE aq rule (layer fire or msp) is dropped for a file without FIRE scores,
    where FiberHMM's gate skips it, so it changes neither that file's calls nor its population (coordinator decision
    on the FIRE rule, 3.1.4). Every other rule stays."""
    f = dict((policy or {}).get('filters') or {})
    gates = f.get('quality') or []
    fire = [g for g in gates if str(g.get('layer') or '*') in ('fire', 'msp') and g.get('quality_name') == 'aq']
    if not fire or _fire_scored(path):
        return policy
    kept = [g for g in gates if g not in fire]
    f['quality'] = kept
    if not kept:
        f.pop('quality', None)
    return {**(policy or {}), 'filters': f}


def without_fire_rules(policy):
    """``policy`` without its FIRE aq rules (to tell whether they alone decline stored outputs)."""
    f = dict((policy or {}).get('filters') or {})
    kept = [g for g in (f.get('quality') or [])
            if not (str(g.get('layer') or '*') in ('fire', 'msp') and g.get('quality_name') == 'aq')]
    f['quality'] = kept
    if not kept:
        f.pop('quality', None)
    return {**(policy or {}), 'filters': f}


def output_config(cal, policy):
    """The per-file output configuration a store entry is valid for: (settings hash + call transforms, calibration
    digest)."""
    return (cal.settings_hash + call_transform_tag(policy), cal.digest)
