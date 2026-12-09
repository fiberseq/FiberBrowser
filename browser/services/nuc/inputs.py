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
                        min_fp_quality: Optional[int] = None) -> dict:
    """The browser's read policy, resolved by FiberHMM (defaults filled), plus the browser's own
    ``filters['uncalled']`` ("Hide reads without footprint calls": 'exclude' by default, as the read track; the
    request's ``hide_uncalled`` when not given). FiberHMM's engines ignore that key; the browser's record loops
    apply it (``policy_passes`` / ``iter_policy_records``). Likewise ``filters['min_footprints']``, Min footprints'
    threshold (the request's when not given: the browser's value, default 5): a record with fewer footprint calls
    is left out (bam_tags.record_passes_call_rule)."""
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
    policy['filters'] = {**policy['filters'], 'uncalled': 'exclude' if hide_uncalled else 'include',
                         'min_footprints': int(threshold), 'min_fp_quality': int(quality)}
    return policy


BROWSER_FILTER_KEYS = ('uncalled', 'min_footprints', 'min_fp_quality')   # the browser's own record filters


def browser_filters_key(filters) -> tuple:
    """The browser's own read filters, for cache keys: (uncalled rule, Min footprints, footprint quality)."""
    f = filters or {}
    return (f.get('uncalled'), int(f.get('min_footprints') or 0), int(f.get('min_fp_quality') or 0))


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


def iter_policy_records(bam, chrom, start, end, filters):
    """FiberHMM's ``iter_records`` with the browser's uncalled-read rule on top."""
    from fiberhmm.scan.reads import iter_records
    for item in iter_records(bam, chrom, start, end, filters):
        if keeps_uncalled(item[0], filters):
            yield item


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
