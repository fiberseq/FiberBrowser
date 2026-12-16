"""Nucleosome rows read from an opened scan (CONTRACTS §7, §11.3), in the store's shape.

- Tables mode (BED scans, ``--no-annotate``, the browser's scan cache): ``nuc/marks.tsv.bgz`` (one row per
  ``nucsz``/``nucseg`` mark: reference envelope, molecular start and length, bytes, AN name) and
  ``nuc/molecules.tsv.bgz`` (exact scalars), keyed by (dataset_id, input_index, record).
- Annotated BAMs carry the groups on the records themselves: ``read_nuc_groups`` decodes them, with the staleness
  rule (calls digest) and group versions.

Rows join a loaded dataset's records through the scan's binding (its scan dataset and input file per browser
file), never by read name alone.
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

from .inputs import real
from .store import RecordOutputs

MARK_GROUPS = ('nucsz', 'nucseg', 'nucreg')


def _float(value) -> Optional[float]:
    if value in (None, ''):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_EVIDENCE_ROWS = {}


def scan_rows(scan, browser_id: str, chrom: str, start: int, end: int):
    """Read scan outputs in the loaded records' frame, including live evidence snapshots."""
    from services.scan.live_evidence import source_record_map
    mapping = source_record_map(scan)
    files = {(sid, int(i)): real(path) for sid, bid, _via, by_index in scan.bound_pairs()
             if bid == browser_id for i, path in by_index.items()}
    mapped_inputs = {(sid, i) for sid, i, _record in mapping} & files.keys()
    if not mapped_inputs:
        return _native_scan_rows(scan, browser_id, chrom, start, end)
    out = _native_scan_rows(scan, browser_id, chrom, start, end, inputs=files.keys() - mapped_inputs)
    cache_key = (scan.manifest_digest, browser_id)
    cached = _EVIDENCE_ROWS.get(cache_key)
    if cached is None:
        targets = {(files[(sid, i)], *record.rsplit(':', 1)): source_record
                   for (sid, i, record), source_record in mapping.items() if (sid, i) in files}
        cached = {}
        for contig, length in scan.manifest['reference']['contigs']:
            rows = _native_scan_rows(scan, browser_id, contig, 0, int(length), inputs=mapped_inputs)
            for (path, sha, occurrence), row in rows.items():
                original = targets.get((path, sha, str(occurrence)))
                if original is not None:
                    source_sha, source_occ = original.rsplit(':', 1)
                    cached.setdefault((path, source_sha, int(source_occ)), row)
        if len(_EVIDENCE_ROWS) >= 4:
            _EVIDENCE_ROWS.clear()
        _EVIDENCE_ROWS[cache_key] = cached
    import pysam
    from dataclasses import replace
    from fiberhmm.nuc.records import DecodeContext, decode_record
    from fiberhmm.scan.modules.nuc import _ref_envelope
    from fiberhmm.scan.reads import resolve_read_policy
    from services.nuc.inputs import iter_records
    from .engine import nuc_params
    from .live import bam_chrom
    params = nuc_params(scan.module('nuc').get('settings') or {})
    filters = resolve_read_policy({})['filters']
    for path in {files[key] for key in mapped_inputs}:
        with pysam.AlignmentFile(path, 'rb') as bam:
            name = bam_chrom(bam.references, chrom)
            if name is None:
                continue
            context = DecodeContext(bam.header, params)
            for read, sha, occurrence in iter_records(bam, name, start, end, {**filters, 'duplicates': 'include'}):
                key = path, sha, int(occurrence)
                row = cached.get(key)
                if row is None:
                    continue
                mol, _reason = decode_record(read, context)
                if mol is None:
                    continue
                groups = {group: [(ms, ml, *_ref_envelope(mol, ms, ms + ml), q, label)
                                   for ms, ml, _a, _b, q, label in marks] for group, marks in row.groups.items()}
                out[key] = replace(row, chrom=name, ref_start=read.reference_start, ref_end=read.reference_end,
                                   reverse=read.is_reverse, supplementary=read.is_supplementary,
                                   hp=int(read.get_tag('HP')) if read.has_tag('HP') else None, groups=groups)
    return out


def _native_scan_rows(scan, browser_id: str, chrom: str, start: int, end: int, *, inputs=None) -> Dict[Tuple[str, str, int], RecordOutputs]:
    """``{(file, sha, occ): RecordOutputs}`` of a tables-mode scan's nuc rows for a bound browser dataset, over
    records whose alignment overlaps ``[start, end)`` (molecules) and their marks."""
    files: Dict[Tuple[str, int], str] = {}
    for sid, bid, _via, by_index in scan.bound_pairs():
        if bid == browser_id:
            for i, path in by_index.items():
                if inputs is None or (sid, int(i)) in inputs:
                    files[(sid, int(i))] = real(path)
    if not files or not scan.tables.has('nuc/molecules.tsv.bgz'):
        return {}
    out: Dict[Tuple[str, str, int], RecordOutputs] = {}
    for row in scan.tables.fetch('nuc/molecules.tsv.bgz', chrom, start, end):
        path = files.get((row.get('dataset_id'), int(row.get('input_index') or 0)))
        if path is None or ':' not in str(row.get('record') or ''):
            continue
        sha, occ = str(row['record']).rsplit(':', 1)
        scalars = {k: _float(v) for k, v in row.items()
                   if k not in ('chrom', 'start', 'end', 'idx_start', 'idx_end', 'dataset_id', 'input_index', 'qname',
                                'record', 'molecule')}
        flags = int(scalars.get('flags') or 0)
        out[(path, sha, int(occ))] = RecordOutputs(
            qname=str(row.get('qname') or ''), input_index=int(row.get('input_index') or 0), chrom=str(row['chrom']),
            ref_start=int(row['start']), ref_end=int(row['end']), reverse=False, supplementary=False, hp=None,
            groups={g: [] for g in MARK_GROUPS}, nucmol=[], scalars=scalars, source=f'scan:{scan.scan_id}',
            low_information=bool(flags & 16))
    if not out or not scan.tables.has('nuc/marks.tsv.bgz'):
        return out
    lo = min(r.ref_start for r in out.values())
    hi = max(r.ref_end for r in out.values())
    for row in scan.tables.fetch('nuc/marks.tsv.bgz', chrom, lo, max(hi, lo + 1)):
        path = files.get((row.get('dataset_id'), int(row.get('input_index') or 0)))
        if path is None or ':' not in str(row.get('record') or ''):
            continue
        sha, occ = str(row['record']).rsplit(':', 1)
        rec = out.get((path, sha, int(occ)))
        if rec is None or row.get('group') not in MARK_GROUPS:
            continue
        q = tuple(int(x) for x in str(row.get('q') or '').split(',') if x != '')
        name = row.get('name') if row.get('name') not in (None, '.') else ''
        rec.groups[row['group']].append((int(row['mol_start']), int(row['mol_len']), int(row['start']), int(row['end']),
                                         q, str(name)))
    for rec in out.values():
        for g in MARK_GROUPS:
            rec.groups[g].sort(key=lambda m: (m[0], m[1], m[4][:1]))
        rec.regularity_digest = regularity_digest(rec.groups.get('nucreg'))
    return out


def regularity_digest(marks) -> str:
    """The regularity parameters' digest in ``nucreg`` AN names (``nucreg@<calls8>.<params8>_<i>``); '' without."""
    for m in marks or ():
        name = str(m[5])
        if '@' in name and '.' in name.split('@', 1)[1]:
            return name.split('@', 1)[1].split('_', 1)[0].split('.', 1)[1]
    return ''


def annotated_record_outputs(read, input_index: int, ctx) -> Optional[RecordOutputs]:
    """A record's own nuc groups (an annotated BAM) as the store's row, or None when it has none or they are stale
    (``fiberhmm.nuc.tags.read_nuc_groups``: the calls digest no longer matches, or another group version). Marks get
    their reference envelopes through the record's alignment, as the scan writes them (``_ref_envelope``)."""
    from fiberhmm.nuc.records import decode_record
    from fiberhmm.nuc.tags import read_nuc_groups
    from fiberhmm.scan.modules.nuc import _ref_envelope
    if not read.has_tag('MA'):
        return None
    mol, _why = decode_record(read, ctx)
    from .scalars import nuc_header_context
    contracts, _context = nuc_header_context(read.header)
    groups = read_nuc_groups(read, mol=mol, contracts=contracts, context=ctx)
    if not groups or any(g.get('stale') or g.get('unsupported') for g in groups.values()) or 'nucmol' not in groups:
        return None
    out_groups: Dict[str, list] = {g: [] for g in MARK_GROUPS}
    for g in MARK_GROUPS:
        info = groups.get(g)
        if not info:
            continue
        tag = info.get('digest')
        if tag and g == 'nucreg':
            tag = f'{tag}.{info.get("params_digest") or ""}'
        names = [f'{g}@{tag}_{k}' for k in range(len(info['intervals']))] if tag else [''] * len(info['intervals'])
        for (s, n), q, name in zip(info['intervals'], info['q'], names):
            if mol is not None:
                a, b = _ref_envelope(mol, int(s), int(s) + int(n))
            else:
                a = b = int(read.reference_start)
            out_groups[g].append((int(s), int(n), int(a), int(b), tuple(int(x) for x in q), name))
    scalars = dict(groups['nucmol'].get('scalars') or {})
    flags = groups['nucmol'].get('flags') or {}
    from fiberhmm.nuc.tags import FLAG_BITS
    scalars['flags'] = float(sum(1 << i for i, k in enumerate(FLAG_BITS) if flags.get(k)))
    return RecordOutputs(
        qname=str(read.query_name), input_index=int(input_index), chrom=str(read.reference_name),
        ref_start=int(read.reference_start), ref_end=int(read.reference_end or read.reference_start),
        reverse=bool(read.is_reverse), supplementary=bool(read.is_supplementary),
        hp=int(read.get_tag('HP')) if read.has_tag('HP') else None, groups=out_groups,
        nucmol=[int(x) for x in (groups['nucmol']['q'][0] if groups['nucmol'].get('q') else [])], scalars=scalars,
        source='annotated', low_information=bool(flags.get('low_information')),
        regularity_digest=str((groups.get('nucreg') or {}).get('params_digest') or '') if out_groups['nucreg'] else '')


def loaded_rows(state, source, windows, keys, policy=None, declined: Optional[dict] = None
                ) -> Dict[Tuple[str, str, int], RecordOutputs]:
    """Rows for ``keys`` ((file, sha, occ)) from what is loaded: the bound tables-mode scans' nuc rows, and the
    records' own groups when the dataset's files are annotated BAMs. Live outputs are not consulted here.
    ``policy`` (the request's read policy): only outputs computed under its call transforms and calibration
    population answer (Codex r4 H4, r5 H3, r6 H1), judged per file (``file_policy``): a FIRE aq rule counts only on
    a file with FIRE scores, where it changes the MSPs the segmentation reads. ``declined`` (optional): records of
    stored outputs left out, by reason ('fire': the FIRE quality rule alone; 'filters': other filters)."""
    from services.scan.registry import list_scans
    from .inputs import call_transform_tag, file_policy, without_fire_rules
    from .observations import population_matches
    want = {(real(p), s, int(o)) for p, s, o in keys}
    paths = sorted({k[0] for k in want})
    out: Dict[Tuple[str, str, int], RecordOutputs] = {}
    refused: Dict[Tuple[str, str, int], str] = {}

    def answers(made, path) -> bool:
        req, mine = file_policy(policy, path), file_policy(made, path)
        return call_transform_tag(mine) == call_transform_tag(req) and population_matches(mine, req)

    def reason(made, path) -> str:
        req, mine = without_fire_rules(file_policy(policy, path)), without_fire_rules(file_policy(made, path))
        fire_only = call_transform_tag(mine) == call_transform_tag(req) and population_matches(mine, req)
        if not fire_only:
            return 'filters'
        # The direction (Codex r8 L1): the request's FIRE rule is not in the output's ('fire'), or the output was
        # made under a FIRE rule now off ('fire_off').
        def has_fire(p) -> bool:
            return any(str(g.get('layer') or '*') in ('fire', 'msp') and g.get('quality_name') == 'aq'
                       for g in (((p or {}).get('filters') or {}).get('quality') or []))
        return 'fire_off' if has_fire(file_policy(made, path)) and not has_fire(file_policy(policy, path)) else 'fire'

    for scan in list_scans(state):
        if 'nuc' not in (scan.manifest.get('modules') or {}) or not scan.datasets_of_browser(source.browser_id):
            continue
        made = scan.manifest.get('read_policy') or {}
        ok = {p: policy is None or answers(made, p) for p in paths}
        for chrom, a, b in windows:
            for key, row in scan_rows(scan, source.browser_id, chrom, a, b).items():
                if key in want and key not in out:
                    if ok.get(key[0]):
                        out[key] = row
                    else:
                        refused.setdefault(key, reason(made, key[0]))
    left = want - set(out)
    if left:
        # An annotated BAM's own outputs carry no population provenance: they were made by FiberHMM's nucleosome
        # tool at its default read policy (Codex r6 H1).
        # When the file's nuc contract names a scan the browser knows, that scan's read policy is the producer's
        # (Codex r8 H6: an annotation written by a Min 5 scan is not at the default population).
        from fiberhmm.scan.reads import DEFAULT_READ_POLICY
        default = {'filters': dict(DEFAULT_READ_POLICY['filters'])}
        candidates = {k for k in left if is_annotated(k[0])}
        producers = _annotation_producers(state, {k[0] for k in candidates}) if candidates else {}
        made_of = {p: producers.get(p) or default for p in paths}
        usable = {p for p in paths if policy is None or answers(made_of[p], p)}
        found = _annotated(source, windows, candidates) if candidates else {}
        for key, row in found.items():
            if key[0] in usable:
                out[key] = row
            else:
                refused.setdefault(key, reason(made_of[key[0]], key[0]))
    if declined is not None:
        for key, why in refused.items():
            if key not in out:
                declined[why] = declined.get(why, 0) + 1
    return out


def _annotation_producers(state, paths) -> Dict[str, dict]:
    """{annotated BAM path: the read policy of the registered scan its nuc contract names (scan_id)}, for the paths
    whose producer the browser knows; the others are left to FiberHMM's default."""
    out: Dict[str, dict] = {}
    try:
        import pysam
        from fiberhmm.io.scan_ma import scan_contracts
        from services.scan.registry import list_scans
        scans = {str(sc.manifest.get('scan_id') or ''): sc for sc in list_scans(state)}
    except Exception:
        return out
    for path in paths:
        try:
            with pysam.AlignmentFile(str(path), 'rb', check_sq=False) as bam:
                contracts = scan_contracts(bam.header)
        except Exception:
            continue
        ids = {str(c.get('scan_id') or '') for c in contracts.values() if c.get('module') == 'nuc'} - {''}
        hits = [scans[i] for i in ids if i in scans and scans[i].manifest.get('read_policy')]
        if len(hits) == 1:
            out[path] = hits[0].manifest['read_policy']
    return out


def _default_population(policy) -> bool:
    """The request's calibration population is FiberHMM's default read policy's (None: not asked, the old use)."""
    if policy is None:
        return True
    from fiberhmm.scan.reads import DEFAULT_READ_POLICY
    from .observations import population_matches
    return population_matches({'filters': DEFAULT_READ_POLICY['filters']}, policy)


_ANNOTATED: Dict[tuple, bool] = {}


def is_annotated(path: str) -> bool:
    """Whether a BAM carries FiberHMM nuc groups (a fiberhmm-scan MA header with nucsz), cached per file state."""
    import os
    import pysam
    try:
        st = os.stat(path)
    except OSError:
        return False
    key = (path, st.st_size, st.st_mtime_ns)
    hit = _ANNOTATED.get(key)
    if hit is None:
        with pysam.AlignmentFile(path, 'rb') as bam:
            hit = any(line.startswith('FIBERHMM-SCAN-MA:v1:') and '"nucsz"' in line
                      for line in bam.header.to_dict().get('CO', []))
        _ANNOTATED[key] = hit
    return hit


def may_have_loaded_rows(state, source) -> bool:
    """Whether ``loaded_rows`` could find anything for the dataset: a bound tables-mode scan with nuc outputs, or
    an annotated BAM among its files."""
    from services.scan.registry import list_scans
    for scan in list_scans(state):
        if 'nuc' in (scan.manifest.get('modules') or {}) and scan.datasets_of_browser(source.browser_id):
            return True
    return any(is_annotated(p) for p in source.paths)


def _annotated(source, windows, keys) -> Dict[Tuple[str, str, int], RecordOutputs]:
    import pysam
    from fiberhmm.nuc.params import NucParams
    from fiberhmm.nuc.records import DecodeContext
    from fiberhmm.scan.reads import resolve_read_policy
    from services.nuc.inputs import iter_records
    filters = resolve_read_policy({})['filters']
    out: Dict[Tuple[str, str, int], RecordOutputs] = {}
    for i, path in enumerate(source.paths):
        if not any(k[0] == path for k in keys):
            continue
        with pysam.AlignmentFile(path, 'rb') as bam:
            if not any(line.startswith('FIBERHMM-SCAN-MA:v1:') and '"nucsz"' in line
                       for line in bam.header.to_dict().get('CO', [])):
                continue          # not an annotated BAM with nuc groups
            ctx = DecodeContext(bam.header, NucParams())
            from .live import bam_chrom
            refs = list(bam.references)
            for chrom, a, b in windows:
                chrom = bam_chrom(refs, chrom)
                if chrom is None:
                    continue
                for read, sha, occ in iter_records(bam, chrom, int(a), int(b), {**filters, 'duplicates': 'include'}):
                    key = (path, sha, int(occ))
                    if key in keys and key not in out:
                        row = annotated_record_outputs(read, i, ctx)
                        if row is not None:
                            out[key] = row
    return out
