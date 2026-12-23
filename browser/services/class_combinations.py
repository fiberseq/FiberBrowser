"""Combinations of selected classes: the Python twin of the hub's Combinations tab.

A port of ``browser/frontend/src/features/classSelect/model.ts`` (``classColumns``, ``foldStates``, ``comboStats``,
``densityMatchedShare``, ``quantileEdges``, ``comboLabel``, ``wantsDensityMatch``, ``kCapMessage``), so a notebook gets
the numbers the hub shows for the same per-read states. ``tests/fixtures/class_combinations/golden.json`` is written by
the browser engine (``classSelect/pythonTwinGolden.test.ts``) and checked by both suites
(``tests/test_class_combinations_twin.py``).

Inputs are what the browser computes on:

- **refs**: the selected classes as feature refs ``{kind, source, id, dataset_id?, label?, chrom?, start?, end?}``
  (a footprint class is per dataset: the same family in several datasets of one Find classes run is one class);
- **states**: the ``/api/features/states`` answer for those refs (``{features, by_dataset}``: per dataset and read, one
  character per ref, '1' has it, '0' spans it without it, '.' not callable);
- **density** (optional): dataset -> read -> m6A per kb, for density-matched shares.

Standard library only: ``browser_client`` loads this file by path, in a source checkout and in the installed package.
"""
from __future__ import annotations

import math
from typing import Any, Callable, Dict, List, Optional, Sequence

# The frontend's feature kinds (stores/featureStore.ts, features/variants/register.tsx, lab/nfr/register.tsx,
# features/nucleosomes/geoHub.ts): which are per dataset, keyed by chromosome, their type ids and short names.
PER_DATASET_KINDS = frozenset({'fp-class', 'sv'})
KEYED_BY_CHROM_KINDS = frozenset({'sv'})
TYPE_IDS = {'fp-class': 'fp.class', 'sv': 'var.sv', 'nfr': 'nfr.region', 'nfr-variant': 'nfr.variant',
            'nuc-geometry': 'nuc.geometry'}
KIND_PREFIX = {'fp-class': 'FP'}
GEO_KIND = 'nuc-geometry'

DEFAULTS = dict(max_k=6, not_covered='separate', density_match='regularity', density_bins=5, density_min_per_bin=5)
MAX_K_LIMIT = 8
NOT_COVERED_LABEL = 'Not covered'
MINUS = '−'
PRIME = '′'


# ---------------------------------------------------------------- refs
def ref_dataset(r: dict) -> Optional[str]:
    """A ref's dataset (``dataset_id``, or the browser's ``datasetId``)."""
    v = r.get('dataset_id', r.get('datasetId'))
    return v if v else None


def feature_key(r: dict) -> str:
    kind = r.get('kind')
    per = ref_dataset(r) or '' if kind in PER_DATASET_KINDS else ''
    chrom = f"|{r.get('chrom') or ''}" if kind in KEYED_BY_CHROM_KINDS else ''
    return f"{kind}|{r.get('source')}|{r.get('id')}|{per}{chrom}"


def class_key(r: dict) -> str:
    """A class's identity across datasets: a per-dataset kind (footprint class) without its dataset."""
    if r.get('kind') in PER_DATASET_KINDS:
        chrom = f"|{r['chrom']}" if r.get('chrom') else ''
        return f"{r.get('kind')}|{r.get('source')}|{r.get('id')}|*{chrom}"
    return feature_key(r)


def _strip_class(text: str) -> str:
    import re
    return re.sub(r'^class\s*', '', text, flags=re.IGNORECASE)


def feature_short_name(r: dict) -> str:
    """The kind's own short name (the frontend registers one per kind); a ref's ``short`` wins."""
    if r.get('short'):
        return str(r['short'])
    import re
    kind, label, fid = r.get('kind'), r.get('label') or '', str(r.get('id') or '')
    if kind == 'fp-class':
        return re.sub(r'^class\s*', 'C', label or fid, flags=re.IGNORECASE)
    if kind in ('nfr', 'nfr-variant'):
        return label or (fid.replace(':', ' ', 1) if kind == 'nfr-variant' else fid)
    if kind == GEO_KIND:
        return label or re.sub(r'^geometry(-low)?:', '', fid)
    return label or fid


def class_short_name(r: dict) -> str:
    """"FP3", "G1", "N1 V2": the name combination labels use."""
    if r.get('short'):
        return str(r['short'])
    prefix = KIND_PREFIX.get(r.get('kind'))
    if prefix:
        raw = _strip_class(str(r.get('label') or r.get('id') or ''))
        if raw.startswith('#'):
            raw = raw[1:]
        return f"{prefix}{raw.strip()}"
    return feature_short_name(r)


def class_columns(refs: Sequence[dict]) -> List[dict]:
    """The selected classes, in selection order (a class's refs together); duplicate short names numbered."""
    out: List[dict] = []
    at: Dict[str, int] = {}
    for r in refs:
        key = class_key(r)
        if key in at:
            out[at[key]]['refs'].append(r)
            continue
        at[key] = len(out)
        col = dict(key=key, short=class_short_name(r), label=r.get('label') or r.get('id'), kind=r.get('kind'),
                   typeId=TYPE_IDS.get(r.get('kind'), r.get('kind')), refs=[r])
        if r.get('colour'):
            col['colour'] = r['colour']
        out.append(col)
    seen: Dict[str, int] = {}
    for c in out:
        n = seen.get(c['short'], 0) + 1
        seen[c['short']] = n
        if n > 1:
            c['short'] = f"{c['short']}{PRIME}{n - 1 if n > 2 else ''}"
    return out


def combo_label(key: str, shorts: Sequence[str]) -> str:
    """"G1+ FP3− NFR2+" ('.' = the class does not apply in that dataset, left out)."""
    parts = []
    for i, c in enumerate(key):
        if c == '.':
            continue
        parts.append(f"{shorts[i]}{'+' if c == '1' else MINUS}")
    return ' '.join(parts)


def k_cap_message(k: int, max_k: int) -> Optional[str]:
    if k <= max_k:
        return None
    return (f"{k} classes selected: combinations take up to {max_k} (k classes make up to 2^k = {2 ** k} groups, "
            "too many to read and too few reads per group). Remove some, or raise the limit in the selection options.")


# ---------------------------------------------------------------- folding refs into classes
def fold_states(states: dict, refs: Sequence[dict], columns: Sequence[dict]) -> dict:
    """The states per class (column) rather than per ref (model.ts foldStates)."""
    feats = list(states.get('features') or [])
    index = {feature_key(r): i for i, r in enumerate(refs)}
    col_refs = [[index[feature_key(r)] for r in c['refs'] if feature_key(r) in index] for c in columns]

    def info_at(i):
        return feats[i] if 0 <= i < len(feats) else None

    def applies(info, ref, ds):
        if info and (info.get('datasets') or []):
            return ds in info['datasets']
        return (ref_dataset(ref) or ds) == ds

    features = []
    for ci, c in enumerate(columns):
        infos = [info_at(i) for i in col_refs[ci] if info_at(i)]

        def summed(field):
            o: Dict[str, int] = {}
            for info in infos:
                for ds, n in (info.get(field) or {}).items():
                    o[ds] = o.get(ds, 0) + n
            return o
        first = infos[0] if infos else None
        datasets: List[str] = []
        for i in col_refs[ci]:
            info = info_at(i)
            got = info['datasets'] if info and info.get('datasets') else ([ref_dataset(refs[i])] if ref_dataset(refs[i]) else [])
            for d in got:
                if d not in datasets:
                    datasets.append(d)
        features.append(dict(kind=c['kind'], source=c['refs'][0].get('source'), id=c['refs'][0].get('id'), dataset_id=None,
                             label=c['label'], datasets=datasets, span=(first or {}).get('span'),
                             members=summed('members'), evaluated=summed('evaluated')))
    by_dataset: Dict[str, Dict[str, str]] = {}
    for ds, reads in (states.get('by_dataset') or {}).items():
        pick = [next((i for i in lst if applies(info_at(i), refs[i], ds)), None) for lst in col_refs]
        out = {}
        for name, s in reads.items():
            out[name] = ''.join('.' if i is None else (s[i] if i < len(s) else '.') for i in pick)
        by_dataset[ds] = out
    return dict(features=features, by_dataset=by_dataset)


def availability(folded: dict, datasets: Sequence[str]) -> Dict[str, List[bool]]:
    feats = folded.get('features') or []
    return {ds: [not (f.get('datasets') or []) or ds in f['datasets'] for f in feats] for ds in datasets}


# ---------------------------------------------------------------- density matching
def _median(xs: List[float]) -> Optional[float]:
    if not xs:
        return None
    s = sorted(xs)
    m = len(s) >> 1
    return s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2


def quantile_edges(values: Sequence[float], bins: int) -> List[float]:
    """Pooled quantile edges (inner), as numpy.quantile's default linear interpolation gives them."""
    s = sorted(values)
    out = []
    for k in range(1, bins):
        pos = (len(s) - 1) * (k / bins)
        lo, hi = math.floor(pos), math.ceil(pos)
        out.append(s[lo] + (s[hi] - s[lo]) * (pos - lo))
    return out


def _bin_of(edges: Sequence[float], v: float) -> int:
    b = 0
    while b < len(edges) and edges[b] <= v:
        b += 1
    return b


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def density_matched_share(items: Sequence[dict], outcome: Callable[[int], bool], datasets: Sequence[str],
                          bins: int = 5, min_per_bin: int = 5) -> Dict[str, Optional[float]]:
    """Shares standardised to the pooled density distribution (FiberHMM's density_matched_shares rule)."""
    idx = [i for i, it in enumerate(items) if _finite(it['density']) and it['dataset'] in datasets]
    if not idx:
        return {d: None for d in datasets}
    edges = quantile_edges([items[i]['density'] for i in idx], bins)
    b = [_bin_of(edges, items[i]['density']) for i in idx]
    num = {d: 0 for d in datasets}
    w = 0
    for k in range(bins):
        inb = [i for j, i in enumerate(idx) if b[j] == k]
        per = {d: [i for i in inb if items[i]['dataset'] == d] for d in datasets}
        if any(len(per[d]) < min_per_bin for d in datasets):
            continue
        for d in datasets:
            num[d] += len(inb) * len([i for i in per[d] if outcome(i)]) / len(per[d])
        w += len(inb)
    return {d: (num[d] / w if w else None) for d in datasets}


def wants_density_match(columns: Sequence[dict], mode: str, n_datasets: int) -> bool:
    if mode == 'off' or n_datasets < 2:
        return False
    return mode == 'always' or any(c.get('kind') == GEO_KIND for c in columns)


# ---------------------------------------------------------------- quantification
def combo_stats(folded: dict, shorts: Sequence[str], datasets: Sequence[str],
                density: Optional[Dict[str, Dict[str, Optional[float]]]] = None,
                bins: int = 5, min_per_bin: int = 5) -> dict:
    """Each dataset's reads in each combination, over the reads callable for every class there (model.ts comboStats).

    ``density`` None: no density matching. An empty dict still counts as given (the browser passes ``{}`` when its
    density request fails), as in the browser."""
    datasets = list(datasets)
    avail = availability(folded, datasets)
    feats = folded.get('features') or []
    counts: Dict[str, Dict[str, int]] = {}
    key_of: Dict[str, Dict[str, str]] = {}
    by_dataset: Dict[str, dict] = {}
    items: List[dict] = []
    given = density is not None
    for ds in datasets:
        reads = (folded.get('by_dataset') or {}).get(ds) or {}
        applies = avail[ds]
        callable_, not_covered, uncalled, n = 0, 0, 0, 0
        dens: List[float] = []
        key_of[ds] = {}
        for name, s in reads.items():
            if not any(a and s[i] != '.' for i, a in enumerate(applies)):
                if any(applies):
                    uncalled += 1
                    not_covered += 1
                continue
            n += 1
            if any(a and s[i] == '.' for i, a in enumerate(applies)):
                not_covered += 1
                continue
            callable_ += 1
            key = ''.join(c if applies[i] else '.' for i, c in enumerate(s))
            key_of[ds][name] = key
            row = counts.setdefault(key, {})
            row[ds] = row.get(ds, 0) + 1
            d = ((density or {}).get(ds) or {}).get(name) if given else None
            if d is not None and _finite(d):
                dens.append(d)
                items.append(dict(dataset=ds, density=d, key=key, state=s))
        prevalence = []
        for i, info in enumerate(feats):
            if not applies[i]:
                prevalence.append(dict(members=0, evaluated=0, fraction=None))
                continue
            members = (info.get('members') or {}).get(ds, 0)
            evaluated = (info.get('evaluated') or {}).get(ds, 0)
            prevalence.append(dict(members=members, evaluated=evaluated, fraction=members / evaluated if evaluated else None))
        entry = dict(reads=n, callable=callable_, notCovered=not_covered, uncalled=uncalled, available=applies,
                     prevalence=prevalence)
        if given:
            entry.update(medianDensity=_median(dens), densityReads=len(dens))
        by_dataset[ds] = entry

    def total(k):
        return sum((counts.get(k) or {}).values())
    keys = sorted(counts, key=lambda k: (-total(k), k))
    usable = [ds for ds in datasets if all(avail[ds]) and any(it['dataset'] == ds for it in items)]
    matched = given and len(usable) > 1
    rows = []
    for key in keys:
        per = {}
        for ds in datasets:
            c = (counts.get(key) or {}).get(ds, 0)
            denom = by_dataset[ds]['callable']
            per[ds] = dict(count=c, fraction=c / denom if denom else None)
        rows.append(dict(key=key, label=combo_label(key, shorts), perDataset=per, total=total(key)))
    out = dict(columns=list(shorts), datasets=datasets, rows=rows, byDataset=by_dataset, matched=matched)
    if matched:
        for row in rows:
            m = density_matched_share(items, lambda i, k=row['key']: items[i]['key'] == k, usable, bins, min_per_bin)
            for ds in usable:
                row['perDataset'][ds]['matched'] = m[ds]
        for ci in range(len(feats)):
            m = density_matched_share(items, lambda i, c=ci: items[i]['state'][c] == '1', usable, bins, min_per_bin)
            for ds in usable:
                if by_dataset[ds]['available'][ci]:
                    by_dataset[ds]['prevalence'][ci]['matched'] = m[ds]
        out['matchNote'] = (f"m6A/kb matched: {bins} pooled density bins, a bin counts when every dataset has at least "
                            f"{min_per_bin} callable reads in it (FiberHMM's rule for regularity geometry shares)"
                            + (f"; {len(datasets) - len(usable)} dataset(s) without every class or without densities are not matched"
                               if len(usable) < len(datasets) else '') + '.')
    out['keyOf'] = key_of
    return out


def not_covered_group(stats: dict) -> dict:
    """Cluster into combinations' "Not covered" group (utils/featureClustering.ts patternGroups with notCovered
    'separate'): per dataset, the reads not callable for some class, read for read."""
    per = {ds: dict(count=stats['byDataset'][ds]['notCovered'], fraction=None) for ds in stats['datasets']}
    return dict(key='na', label=NOT_COVERED_LABEL, perDataset=per, total=sum(p['count'] for p in per.values()))


def combinations(refs: Sequence[dict], states: dict, density: Optional[dict] = None, *, datasets: Optional[Sequence[str]] = None,
                 max_k: int = DEFAULTS['max_k'], not_covered: str = DEFAULTS['not_covered'],
                 density_match: str = DEFAULTS['density_match'], density_bins: int = DEFAULTS['density_bins'],
                 density_min_per_bin: int = DEFAULTS['density_min_per_bin']) -> dict:
    """The Combinations tab end to end: columns, folded states, comboStats, plus Cluster's Not covered group.

    ``density`` is used only when the comparison is density matched (``wants_density_match``), as in the tab."""
    if not_covered not in ('separate', 'exclude'):
        raise ValueError("not_covered must be 'separate' or 'exclude'")
    if density_match not in ('regularity', 'always', 'off'):
        raise ValueError("density_match must be 'regularity', 'always' or 'off'")
    max_k = max(1, min(MAX_K_LIMIT, int(max_k)))
    columns = class_columns(refs)
    cap = k_cap_message(len(columns), max_k)
    if cap:
        raise ValueError(cap)
    folded = fold_states(states, refs, columns)
    order = [d for d in (datasets or []) if d in folded['by_dataset']]
    ds = order + [d for d in folded['by_dataset'] if d not in order]
    use_density = density if wants_density_match(columns, density_match, len(ds)) and len(ds) > 1 else None
    stats = combo_stats(folded, [c['short'] for c in columns], ds, use_density, density_bins, density_min_per_bin)
    stats['classes'] = [{k: v for k, v in c.items() if k != 'refs'} | {'refs': list(c['refs'])} for c in columns]
    stats['notCoveredMode'] = not_covered
    if not_covered == 'separate' and any(stats['byDataset'][d]['notCovered'] for d in ds):
        stats['notCoveredGroup'] = not_covered_group(stats)
    return stats



_LIFT_KEY_PREFIXES = ("lift-record:v1 ", "lift-cohort:v1 ")


def _qname_of_key(key: str) -> str:
    """qnameOfId (utils/recordKeys.ts): the QNAME inside a lifted record key, else the key itself."""
    for prefix in _LIFT_KEY_PREFIXES:
        if key.startswith(prefix):
            import json
            try:
                parts = json.loads(key[len(prefix):])
            except ValueError:
                return key
            return parts[1] if isinstance(parts, list) and len(parts) > 1 and isinstance(parts[1], str) else key
    return key


def without_hidden_reads(states: dict, hidden: dict) -> dict:
    """withoutHiddenReads (selectionSource.ts): the states without the reads hidden with Hide read in a dataset's
    panels (``hidden``: {dataset: [ids]}), matched by the read's key, the QNAME inside a lifted key or a split read's
    segment id (r1_1 with r1, as the read track's stripSegmentSuffix). The features' per-dataset member / evaluated
    counts lose the hidden reads too, so a class's prevalence is over the reads left."""
    if not hidden:
        return states
    import re
    features = [dict(f, members=dict(f.get("members") or {}), evaluated=dict(f.get("evaluated") or {}))
                for f in (states.get("features") or [])]
    by = {}
    changed = False
    for ds, reads in (states.get("by_dataset") or {}).items():
        ids = set(map(str, hidden.get(ds) or ()))
        if not ids:
            by[ds] = reads
            continue
        kept = {}
        for k, v in reads.items():
            if k not in ids and _qname_of_key(k) not in ids and re.sub(r"_\d+$", "", k) not in ids:
                kept[k] = v
                continue
            changed = True
            for i, ch in enumerate(v):
                if i < len(features) and ch in ("1", "0"):
                    f = features[i]
                    if ds in f["evaluated"]:
                        f["evaluated"][ds] = max(0, f["evaluated"][ds] - 1)
                    if ch == "1" and ds in f["members"]:
                        f["members"][ds] = max(0, f["members"][ds] - 1)
        by[ds] = kept
    return {**states, "features": features, "by_dataset": by} if changed else states
