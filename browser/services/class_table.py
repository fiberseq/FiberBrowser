"""The Footprints class table of a lattice-recaller Find classes run: the Python twin of the browser's table and TSV.

A port of ``browser/frontend/src/utils/recallerTable.ts`` (``recallerChannels``, ``recallerClassRows``,
``pooledPrevalence``, ``wilsonLower``, ``discrepancyFlags``, ``formatRecallerTableTsv``) and
``utils/classIdentity.ts`` (``classLabel``), so ``BrowserClient.export_classes_tsv`` writes the rows the panel's
Export TSV writes. ``tests/fixtures/class_combinations/golden.json`` (written by the browser engine in
``classSelect/pythonTwinGolden.test.ts``) pins both.

Numbers are written as JavaScript's ``String()`` writes them (``1`` not ``1.0``, ``true`` not ``True``), and
``Math.round`` / ``toFixed`` round as JavaScript does.

Standard library only: ``browser_client`` loads this file by path.
"""
from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Dict, List, Optional, Sequence

STRAND_ORDER = {'CT': 0, 'GA': 1, 'pooled': 2}
DISCREPANCY = dict(strandFold=2, strandMinDifference=.10, assayDifference=.20)
TSV_HEAD = ['class', 'class_id', 'start', 'end', 'bp', 'channel', 'molecules', 'prevalence_core', 'prevalence_edge',
            'prevalence_loose', 'prevalence_lower_bound', 'supported', 'support_gain_nats', 'resolved', 'resolution_nats',
            'broader', 'other_shape', 'accessible', 'spots', 'edge_contraction', 'flags']
_INDEX = re.compile(r'^(0|[1-9][0-9]*)$')


# ---------------------------------------------------------------- JavaScript semantics
def js_keys(obj: dict) -> List[str]:
    """``Object.keys`` order: array-index keys ascending first, then the others in insertion order."""
    keys = list(obj)
    idx = sorted((k for k in keys if isinstance(k, str) and _INDEX.match(k) and int(k) < 2 ** 32 - 1), key=int)
    return idx + [k for k in keys if k not in set(idx)]


def js_round(x: float) -> int:
    """``Math.round``: halves round up (towards +infinity)."""
    return int(math.floor(x + 0.5))


def to_fixed(x: float, digits: int) -> str:
    """``Number.prototype.toFixed`` on the exact binary value, halves away from zero."""
    if not math.isfinite(x):
        return js_string(x)
    q = Decimal(x).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return f"{q:f}"


def _number_string(v: float) -> str:
    if v != v:
        return 'NaN'
    if v in (math.inf, -math.inf):
        return 'Infinity' if v > 0 else '-Infinity'
    if v == 0:
        return '0'
    if v < 0:
        return '-' + _number_string(-v)
    # Shortest round-trip digits (Python's repr and JavaScript agree on them), laid out by ECMAScript's rules.
    mant, _, exp = repr(float(v)).partition('e')
    whole, _, frac = mant.partition('.')
    digits = (whole + frac).lstrip('0')
    point = len(whole) + (int(exp) if exp else 0)          # decimal point position relative to whole+frac
    lead = len(whole + frac) - len((whole + frac).lstrip('0'))
    n = point - lead                                      # value = 0.digits * 10^n
    digits = digits.rstrip('0') or '0'
    k = len(digits)
    if k <= n <= 21:
        return digits + '0' * (n - k)
    if 0 < n <= 21:
        return digits[:n] + '.' + digits[n:]
    if -6 < n <= 0:
        return '0.' + '0' * (-n) + digits
    e = n - 1
    sign = '+' if e >= 0 else '-'
    body = digits[0] + ('.' + digits[1:] if k > 1 else '')
    return f"{body}e{sign}{abs(e)}"


def js_string(v: Any) -> str:
    """``String(v)`` for the values a class table holds."""
    if v is None:
        return 'null'
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return _number_string(v)
    return str(v)


# ---------------------------------------------------------------- class names
def class_number(cid: Any) -> Optional[int]:
    if cid is None:
        return None
    if isinstance(cid, (int, float)) and not isinstance(cid, bool):
        return int(cid) if math.isfinite(cid) else None
    m = re.search(r'(\d+)(?!.*\d)', str(cid))
    return int(m.group(1)) if m else None


def class_label(cid: Any) -> str:
    """"Class 025": the class's id, zero-padded to three digits; an id without a number keeps its own text."""
    if isinstance(cid, dict):
        cid = next((cid.get(k) for k in ('family', 'class_id', 'id', 'label') if cid.get(k) is not None), None)
    n = class_number(cid)
    if n is not None:
        return f"Class {str(n).zfill(3)}"
    text = '' if cid is None else re.sub(r'^class\s*', '', str(cid), flags=re.IGNORECASE).strip()
    return f"Class {text}" if text else 'Class'


# ---------------------------------------------------------------- channels and rows
def is_recaller_catalog(catalog: Optional[dict]) -> bool:
    return bool(catalog) and catalog.get('cr_mode') == 'lattice_recaller'


def channel_key(dataset_id: str, strand: str) -> str:
    return f"{dataset_id}::{strand}"


def recaller_channels(catalog: dict, labels: Dict[str, str]) -> List[dict]:
    """Channels in dataset order (the catalog's), strands CT, GA, then pooled."""
    out = []
    datasets = catalog.get('datasets') or {}
    for dataset_id in js_keys(datasets):
        strands: List[str] = []
        for f in datasets[dataset_id].get('catalog') or []:
            for s in js_keys(f.get('recaller') or {}):
                if s not in strands:
                    strands.append(s)
        label = labels.get(dataset_id, dataset_id)
        for strand in sorted(strands, key=lambda s: (STRAND_ORDER.get(s, 9), s)):
            ch = dict(key=channel_key(dataset_id, strand), datasetId=dataset_id, strand=strand,
                      daf=strand in ('CT', 'GA'), label=label if strand == 'pooled' else f"{label} {strand}")
            src = (catalog.get('region_sources') or {}).get(dataset_id)
            if src is not None:
                ch['source'] = src
            out.append(ch)
    return out


def recaller_class_rows(catalog: dict) -> List[dict]:
    """One row per class (classes share ids across datasets in a recaller run), in genomic order."""
    rows: Dict[str, dict] = {}
    datasets = catalog.get('datasets') or {}
    for dataset_id in js_keys(datasets):
        for f in datasets[dataset_id].get('catalog') or []:
            if not f.get('recaller'):
                continue
            row = rows.get(f['family'])
            if row is None:
                row = dict(family=f['family'], start=f.get('consensus_start'), end=f.get('consensus_end'), datasets=[], channels={})
                if isinstance(f.get('robust'), bool):
                    row['robust'] = f['robust']
                    if 'order_robustness' in f:   # JSON drops an undefined field, keeps a null one
                        row['orderRobustness'] = f['order_robustness']
            row['datasets'].append(dataset_id)
            for strand in js_keys(f['recaller']):
                row['channels'][channel_key(dataset_id, strand)] = f['recaller'][strand]
            rows[f['family']] = row
    return sorted(rows.values(), key=lambda r: (r['start'], r['end'], r['family']))


def tier_edge(r: dict) -> float:
    v = r.get('prevalence_edge')
    return r.get('prevalence') if v is None else v


def tier_loose(r: dict) -> float:
    v = r.get('prevalence_loose')
    return tier_edge(r) if v is None else v


def wilson_lower(k: float, n: float, z: float = 1.96) -> Optional[float]:
    if n <= 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0, (c - r) / d)


def pooled_prevalence(row: dict, keys: Sequence[str], weighting: str = 'molecules') -> dict:
    parts = [row['channels'][k] for k in keys if row['channels'].get(k) and row['channels'][k].get('molecules', 0) > 0]
    if not parts:
        return dict(value=None, lower=None, molecules=0, supported=False, resolved=False, edge=None, loose=None)
    molecules = 0
    for r in parts:
        molecules = molecules + r['molecules']
    supported = any(r.get('supported') for r in parts)
    resolved = any(r.get('resolved') for r in parts)

    def mean(f):
        s = 0
        if weighting == 'equal':
            for r in parts:
                s = s + f(r)
            return s / len(parts)
        for r in parts:
            s = s + f(r) * r['molecules']
        return s / molecules
    value = mean(lambda r: r['prevalence'])
    return dict(value=value, lower=None if weighting == 'equal' else wilson_lower(js_round(value * molecules), molecules),
                molecules=molecules, supported=supported, resolved=resolved, edge=mean(tier_edge), loose=mean(tier_loose))


def _pct(v: float) -> str:
    return f"{to_fixed(100 * v, 1)}%"


def discrepancy_flags(row: dict, channels: Sequence[dict]) -> List[dict]:
    """Strong discrepancies between strands of a DAF dataset and between datasets; notes for unresolved channels."""
    flags: List[dict] = []
    by_dataset: Dict[str, List[dict]] = {}
    for c in channels:
        if row['channels'].get(c['key']):
            by_dataset.setdefault(c['datasetId'], []).append(c)

    def dataset_label(cs):
        return cs[0]['label'] if cs[0]['strand'] == 'pooled' else re.sub(r' (CT|GA)$', '', cs[0]['label'])
    for cs in by_dataset.values():
        ct = next((c for c in cs if c['strand'] == 'CT'), None)
        ga = next((c for c in cs if c['strand'] == 'GA'), None)
        if not ct or not ga:
            continue
        a, b, name = row['channels'][ct['key']], row['channels'][ga['key']], dataset_label(cs)
        if bool(a.get('supported')) != bool(b.get('supported')):
            flags.append(dict(kind='one_strand', strong=True,
                              text=f"{name}: {'CT' if a.get('supported') else 'GA'} only (CT {_pct(a['prevalence'])}, GA {_pct(b['prevalence'])})"))
        elif a.get('supported') and b.get('supported'):
            fold = abs(math.log2((a['prevalence'] + .01) / (b['prevalence'] + .01)))
            if max(a['prevalence'], b['prevalence']) >= .1 and fold > math.log2(DISCREPANCY['strandFold']) \
                    and abs(a['prevalence'] - b['prevalence']) >= DISCREPANCY['strandMinDifference']:
                flags.append(dict(kind='strand_gap', strong=True, text=f"{name}: CT {_pct(a['prevalence'])} vs GA {_pct(b['prevalence'])}"))
    levels = [dict(name=dataset_label(cs), p=pooled_prevalence(row, [c['key'] for c in cs], 'molecules')) for cs in by_dataset.values()]
    levels = [d for d in levels if d['p']['value'] is not None and d['p']['supported']]
    for i in range(len(levels)):
        for j in range(i + 1, len(levels)):
            x, y = levels[i], levels[j]
            if abs(x['p']['value'] - y['p']['value']) >= DISCREPANCY['assayDifference']:
                both = x['p']['resolved'] and y['p']['resolved']
                flags.append(dict(kind='assay_gap', strong=both,
                                  text=f"{x['name']} {_pct(x['p']['value'])} vs {y['name']} {_pct(y['p']['value'])}{'' if both else ' (one side unresolved)'}"))
    unresolved = [c for c in channels if row['channels'].get(c['key']) and not row['channels'][c['key']].get('resolved')]
    if unresolved:
        flags.append(dict(kind='unresolved', strong=False, text=f"unresolved on {', '.join(c['label'] for c in unresolved)}"))
    return flags


def _cell(v: Any) -> str:
    return re.sub(r'[\t\n]', ' ', js_string(v))


def _or_blank(v: Any) -> Any:
    return '' if v is None else v


def format_recaller_table_tsv(rows: Sequence[dict], channels: Sequence[dict], name: Callable[[dict], str] = None,
                              notes: Sequence[str] = ()) -> str:
    """The class table as TSV: one row per class and channel, all three prevalence tiers, support, resolution and
    flags; ``notes`` are written first as ``# …`` comment lines (read it with comment='#')."""
    name = name or (lambda row: class_label(row['family']))
    out = ['# ' + re.sub(r'[\r\n]+', ' ', n) for n in notes] + ['\t'.join(TSV_HEAD)]
    for row in rows:
        flags = '; '.join(f['text'] for f in discrepancy_flags(row, channels))
        for c in channels:
            r = row['channels'].get(c['key'])
            if not r:
                continue
            values = [name(row), row['family'], js_round(row['start']), js_round(row['end']), js_round(row['end'] - row['start']),
                      c['label'], r.get('molecules'), r.get('prevalence'), tier_edge(r), tier_loose(r), r.get('prevalence_lower_bound'),
                      r.get('supported'), _or_blank(r.get('support_gain_nats')), r.get('resolved'), r.get('resolution_nats'),
                      r.get('broader'), r.get('other_shape'), r.get('accessible'), _or_blank(r.get('spots')),
                      _or_blank(r.get('edge_contraction')), flags]
            out.append('\t'.join(_cell(v) for v in values))
    return '\n'.join(out) + '\n'


def class_table(catalog: dict, labels: Optional[Dict[str, str]] = None, job_id: Optional[str] = None) -> dict:
    """Rows and channels of a recaller catalog, each row with its display name, flags, pooled prevalence per dataset
    and the feature refs (``{kind: 'fp-class', source: <run>, id, dataset_id}``) the hub's selection, Combinations and
    Differential take."""
    labels = labels or {}
    channels = recaller_channels(catalog, labels)
    rows = recaller_class_rows(catalog)
    out = []
    for row in rows:
        per_dataset = {}
        for ds in row['datasets']:
            keys = [c['key'] for c in channels if c['datasetId'] == ds]
            per_dataset[ds] = pooled_prevalence(row, keys, 'molecules')
        entry = dict(row, name=class_label(row['family']), bp=js_round(row['end'] - row['start']),
                     flags=[f['text'] for f in discrepancy_flags(row, channels)], pooled=per_dataset)
        if job_id:
            entry['refs'] = [dict(kind='fp-class', source=job_id, id=row['family'], dataset_id=ds, label=entry['name'],
                                  chrom=(catalog.get('region') or {}).get('chrom'), start=row['start'], end=row['end'])
                             for ds in row['datasets']]
        out.append(entry)
    return dict(channels=channels, rows=out)
