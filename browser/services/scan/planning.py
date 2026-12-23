"""What a live scan computes, and the fiberhmm-scan command that computes the same.

A live scan reads files or full target-frame record evidence through ``fiberhmm.scan.run_units``, the
entry point the CLI uses, so a browser scan equals a CLI scan given the same inputs, read policy, settings and
units (DESIGN §4.2). This module fixes each of those the same way the CLI would:

- **Datasets** in canonical order (sorted by their files' content ids, FiberHMM's ordinal), labelled
  ``dataset_1``, ``dataset_2``... in that order: exactly what ``fiberhmm-scan --bam A --bam B`` labels them when
  the BAMs are listed in that order, which is the order the command line shows. Chemistry is left to FiberHMM
  (read from the BAM) unless the user chose one in this session (``--chemistry``).
- **Read policy**: FiberHMM's defaults (MAPQ filter off, secondary and duplicate records out, supplementaries in),
  duplicates in when the reads panel shows them, and the depth caps: the machine cap Find classes applies in
  Low-memory mode (``read_depth.machine_depth_parameters``) or explicit caps from the scan dialog.
- **Units**: scope ``view`` takes the genome grid's units (``plan(genome=True, contigs=[chrom])``: 50 kb units
  owning their central 25 kb) whose zones meet the view, plus one more on each side; ``bed`` a BED file;
  ``genes`` a BED of TSS +/- ``flank``; ``regions`` one unit per window (Find classes' window).
- **Settings**: each module's defaults (``fiberhmm-scan --schema``), or the dialog's JSON (``--parameters``).

Execution-only controls (workers) never change a row and are not part of any key.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
from typing import Dict, List, Optional, Sequence

VIEW_NEIGHBOURS = 1
DEFAULT_GENE_FLANK = 5_000
MAX_VIEW_UNITS = 64
MODULE_ORDER = ('peaks', 'fp', 'nfr', 'nuc')


class ScanPlanError(ValueError):
    """A scan request that cannot be planned (no FiberHMM scan engine, unsupported datasets, bad scope)."""



import threading as _threading
_RESOLVE_LOCK = _threading.Lock()

def scan_engine():
    """FiberHMM's scan package, configured the way inference is (paired source first), or a clear error."""
    from services.fiberhmm_runtime import configure_fiberhmm_runtime
    try:
        configure_fiberhmm_runtime(strict=True)
    except ValueError as error:
        raise ScanPlanError(str(error)) from None
    try:
        import fiberhmm.scan as scan  # noqa: F401
        from fiberhmm.scan import runner, units, reads, identity  # noqa: F401
        from fiberhmm.scan.modules import available_modules  # noqa: F401
    except ImportError:
        raise ScanPlanError('Live scans need FiberHMM with fiberhmm-scan (fiberhmm.scan, FiberHMM 3.1 or later). '
                            'Opening scan directories works without it.') from None
    return scan


def available() -> dict:
    """Whether live scans can run here, and which modules exist."""
    try:
        scan_engine()
    except ScanPlanError as error:
        return dict(available=False, reason=str(error), modules=[])
    from fiberhmm.scan.modules import available_modules, load_module
    import fiberhmm
    mods = []
    for name in available_modules():
        try:
            m = load_module(name)
        except Exception:   # a module whose engine is missing in this FiberHMM
            continue
        mods.append(dict(name=name, version=m.version, experimental=bool(m.experimental),
                         types=[t.type_id for t in m.feature_types()]))
    from .live_evidence import LIVE_LIFT_SCAN_PARITY
    return dict(available=True, liveLiftScans=LIVE_LIFT_SCAN_PARITY, fiberhmm=getattr(fiberhmm, '__version__', None), modules=mods)


# ------------------------------------------------------------------ datasets and read policy
def _dataset_inputs(state, dataset_ids: Sequence[str]) -> List[dict]:
    """The scan's datasets in canonical order with labels dataset_<n>; refuses what a scan cannot read."""
    from utils.validation import is_url
    from .identity import content_id
    if not dataset_ids:
        raise ScanPlanError('Choose at least one dataset to scan')
    items = []
    for ds_id in dict.fromkeys(dataset_ids):
        ds = (getattr(state, 'datasets', None) or {}).get(ds_id)
        if ds is None:
            raise ScanPlanError(f'Dataset {ds_id!r} is not loaded')
        label = getattr(ds, 'label', ds_id)
        lifted = getattr(ds, 'data_type', None) == 'bam_livelift'
        from .live_evidence import LIVE_LIFT_SCAN_PARITY
        if lifted and not LIVE_LIFT_SCAN_PARITY:
            raise ScanPlanError(f'{label}: a live-lift dataset is scanned in its own assembly. Run fiberhmm-scan on its '
                                'BAM and open the scan here: its per-read states join the lifted rows and its hits are '
                                'lifted onto this genome. Pooled scans of lifted molecules in this genome\'s frame need '
                                'fiberhmm-lift and fiberhmm-scan on the lifted BAM for now')
        if getattr(ds, 'data_type', None) not in ('bam', 'bam_livelift'):
            raise ScanPlanError(f'{label}: scans read FiberHMM-called BAMs')
        paths = list(getattr(ds, 'paths', None) or [ds.path])
        if any(is_url(p) or str(p).startswith('ssh://') for p in paths):
            raise ScanPlanError(f'{label}: a remote BAM; scans read local files')
        meta = getattr(ds, 'chemistry_metadata', None) or {}
        chemistry = getattr(ds, 'consensus_chemistry', None) if meta.get('source') == 'user-selection' else None
        items.append(dict(browser_id=ds_id, label=label, paths=[str(p) for p in paths], chemistry=chemistry,
                          content_ids=[content_id(p) for p in paths]))
        if lifted:
            from .live_evidence import input_ids
            items[-1].update(content_ids=input_ids(ds), live_lift=True, lift_map=str(ds.live_lift.handle.path),
                             split_gap=ds.live_lift.settings.g_split)
    items.sort(key=lambda x: (tuple(x['content_ids']), x['browser_id']))
    for i, x in enumerate(items, 1):
        x['dataset_id'] = f'dataset_{i}'
    return items


def read_policy(state, *, caps: Optional[dict] = None, include_duplicates: bool = False, include_qcfail: bool = False) -> dict:
    """The browser's read policy as fiberhmm-scan settings (``read_policy``), before FiberHMM fills defaults."""
    from services.read_depth import machine_depth_parameters
    policy: dict = {}
    filters = {}
    if include_duplicates:
        filters['duplicates'] = 'include'
    if include_qcfail:
        # The toolbar's Show QC-fail reads: FiberHMM's marked strand-swap chimeras (0x200 + xc:Z:strand_swap) too.
        filters['chimeras'] = 'include'
    if filters:
        policy['filters'] = filters
    chosen = {k: int(v) for k, v in (caps or {}).items()
              if k in ('max_discovery_molecules', 'max_quantification_molecules', 'sample_seed') and v not in (None, '')}
    perf = getattr(state, 'performance', None) or {}
    if perf.get('effective') == 'low':
        # Find classes' Low-memory cap (consensus_workflow.submit): the working-set cap on both molecule budgets.
        capped = machine_depth_parameters(state, {k: v for k, v in chosen.items() if k != 'sample_seed'})
        chosen.update({k: int(v) for k, v in capped.items() if k in ('max_discovery_molecules', 'max_quantification_molecules') and v})
    if chosen:
        policy['caps'] = chosen
    return policy


# ------------------------------------------------------------------ units
def _reference_of(paths: Sequence[str]) -> Dict[str, int]:
    import pysam
    with pysam.AlignmentFile(paths[0], 'rb', check_sq=False) as bam:
        return {n: int(l) for n, l in zip(bam.references, bam.lengths)}


def _resolve_chrom(reference: Dict[str, int], chrom: str) -> str:
    if chrom in reference:
        return chrom
    from utils.chrom import normalize_chrom_name
    want = normalize_chrom_name(chrom)
    for name in reference:
        if normalize_chrom_name(name) == want:
            return name
    raise ScanPlanError(f'{chrom} is not in the BAM header')


def view_units(reference: Dict[str, int], chrom: str, start: int, end: int, neighbours: int = VIEW_NEIGHBOURS):
    """Genome-grid units whose zones meet [start, end), plus ``neighbours`` more on each side, and the grid's info."""
    from fiberhmm.scan.units import plan
    units, info = plan(reference, genome=True, contigs=[chrom])
    hit = [i for i, u in enumerate(units) if u.zone_start < end and start < u.zone_end]
    if not hit:
        raise ScanPlanError(f'No scan unit meets {chrom}:{start:,}-{end:,}')
    lo, hi = max(0, hit[0] - neighbours), min(len(units) - 1, hit[-1] + neighbours)
    chosen = units[lo:hi + 1]
    if len(chosen) > MAX_VIEW_UNITS:
        raise ScanPlanError(f'The view needs {len(chosen)} units; zoom in, or scan a BED file or the genome with fiberhmm-scan')
    return list(chosen), info


def _grid_neighbours(reference: Dict[str, int], chrom: str, units) -> Dict[str, list]:
    """Each unit's left and right genome-grid neighbours (unit json, None at a contig end)."""
    from fiberhmm.scan.units import plan
    grid, _info = plan(reference, genome=True, contigs=[chrom])
    by_id = {u.unit_id: u.to_json() for u in grid}
    return {u.unit_id: [by_id.get(u.left) if u.left else None, by_id.get(u.right) if u.right else None] for u in units}


def union_units(previous: Sequence, new: Sequence, contig_order: Optional[Dict[str, int]] = None):
    """The cumulative grid plan of a browser scan directory: earlier units plus new ones, in genome order (contigs
    in header order, then zones), numbered again from 0 as a genome plan numbers them."""
    from fiberhmm.scan.types import ScanUnit
    by_id = {u.unit_id: u for u in previous}
    for u in new:
        by_id.setdefault(u.unit_id, u)
    rank = contig_order or {}
    ordered = sorted(by_id.values(), key=lambda u: (rank.get(u.chrom, len(rank)), u.zone_start, u.zone_end))
    return [ScanUnit(**{**u.to_json(), 'index': i}) for i, u in enumerate(ordered)]


def _gene_bed(state, genes: Sequence[str], flank: int, out_dir: Path, reference: Optional[Dict[str, int]] = None) -> Path:
    from services.files_endpoint import search_gene_payload
    rows, missing = [], []
    for g in genes:
        g = str(g).strip()
        if not g:
            continue
        hit = search_gene_payload(state, g)
        if not hit.get('found'):
            missing.append(g)
            continue
        tss = int(hit['tss'])
        # The annotation's contig name may be an alias of the BAM's (chr1 / 1): the BED uses the BAM's.
        chrom = _resolve_chrom(reference, hit['chrom']) if reference else hit['chrom']
        rows.append((chrom, max(0, tss - flank), tss + flank, hit.get('gene_name') or g))
    if missing:
        raise ScanPlanError(f'Not in the loaded gene annotation: {", ".join(missing[:8])}')
    if not rows:
        raise ScanPlanError('Give at least one gene name')
    out_dir.mkdir(parents=True, exist_ok=True)
    text = ''.join(f'{c}\t{a}\t{b}\t{n}\n' for c, a, b, n in sorted(rows))
    path = out_dir / f'genes_{hashlib.sha256(text.encode()).hexdigest()[:12]}.bed'
    if not path.exists():
        path.write_text(text)
    return path


# ------------------------------------------------------------------ the plan
def cache_root() -> Path:
    env = os.environ.get('FIBERBROWSER_SCAN_CACHE_DIR')
    return Path(env).expanduser() if env else Path.home() / '.fiberhmm' / 'scan_cache'


def _digest(value, n=16) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()[:n]


def build_plan(state, request: dict) -> dict:
    """Everything a live scan needs: datasets, read policy, modules and settings, units, cache directories,
    coverage by open scans, and the equivalent command line. ``request``: {datasets, scope, chrom/start/end |
    bed | genes (+flank) | regions, modules, parameters?, caps?, include_duplicates?, workers?}.

    The read policy is captured once and planning runs under it (Codex r2 M6: a server quality-filter change while
    coverage was computed left the key at the old value and the provenance at the new one)."""
    from services.read_policy import ReadPolicy
    with ReadPolicy.capture(state).applied(state):
        try:
            return _build_plan(state, request)
        except ScanPlanError:
            raise
        except (TypeError, AttributeError, ValueError, OverflowError) as error:
            # A malformed setting that reached a module's own conversion is still a plan error in words, never a
            # server error (Codex r4 M5).
            raise ScanPlanError(f'Settings: a value has the wrong type ({error})') from None


def _build_plan(state, request: dict) -> dict:
    scan_engine()
    from fiberhmm.scan import identity as I
    from fiberhmm.scan.reads import resolve_read_policy
    from fiberhmm.scan.runner import base_key, resolve_modules
    from fiberhmm.scan.units import plan as fh_plan
    if request.get('parameters') is not None and not isinstance(request.get('parameters'), dict):
        raise ScanPlanError('Settings must be a JSON object of module groups')   # ([] too: Codex r5 M6)
    params = copy.deepcopy(request.get('parameters') or {})
    # Malformed nested settings are a plan error in words, before anything merges or converts them (Codex r3 M12).
    for group, value in params.items():
        if group == 'read_policy':
            continue
        if not isinstance(value, dict):
            raise ScanPlanError(f'Settings: the {group} group must be an object')
        for sub, inner in value.items():
            if sub in ('input', 'params') and not isinstance(inner, dict):
                raise ScanPlanError(f'Settings: {group}.{sub} must be an object')
    # read_policy and its nested objects (Codex r4 M5: [] was silently discarded, caps errors escaped as plain ones).
    raw_file_policy = params.get('read_policy')
    if raw_file_policy is not None and not isinstance(raw_file_policy, dict):
        raise ScanPlanError('Settings: read_policy must be an object')
    for sub in ('filters', 'caps'):
        inner = (raw_file_policy or {}).get(sub)
        if inner is not None and not isinstance(inner, dict):
            raise ScanPlanError(f'Settings: read_policy.{sub} must be an object')
    import re as _re
    from fiberhmm.scan.reads import DEFAULT_READ_POLICY as _FH_POLICY

    def whole(value) -> bool:
        # ASCII digits with ASCII spaces, under Python's int conversion limit (a 16-digit seed is valid: Codex r7 M3)
        return (isinstance(value, int) and not isinstance(value, bool) and value >= 0) or \
            (isinstance(value, str) and _re.fullmatch(r'[ \t]*[0-9]{1,4000}[ \t]*', value) is not None)
    if 'caps' in request and request.get('caps') is not None and not isinstance(request.get('caps'), dict):
        raise ScanPlanError('Settings: the dialog caps must be an object')   # ([] too: Codex r6 M4)
    file_filters = (raw_file_policy or {}).get('filters') or {}
    if 'min_mapq' in file_filters and not whole(file_filters['min_mapq']):
        raise ScanPlanError(f"Settings: read_policy.filters.min_mapq must be a whole number "
                            f"(got {file_filters['min_mapq']!r})")
    known_caps = set(_FH_POLICY.get('caps') or {})
    for source, caps in (('read_policy.caps', (raw_file_policy or {}).get('caps') or {}),
                         ('the dialog caps', request.get('caps') or {})):
        if not isinstance(caps, dict):
            raise ScanPlanError(f'Settings: {source} must be an object')
        for name, value in caps.items():
            if known_caps and name not in known_caps:
                # A misspelt cap would be dropped with the caps object below: refused, not an unlimited scan.
                raise ScanPlanError(f'Settings: {source}: unknown cap {name!r} (known: {", ".join(sorted(known_caps))})')
            if value in (None, ''):
                continue
            if not whole(value):
                raise ScanPlanError(f'Settings: {source}.{name} must be a whole number (got {value!r})')
    for name in ('callable_min_molecules',):
        if raw_file_policy and name in raw_file_policy and not whole(raw_file_policy[name]):
            raise ScanPlanError(f'Settings: read_policy.{name} must be a whole number (got {raw_file_policy[name]!r})')
    datasets = _dataset_inputs(state, request.get('datasets') or [])
    # As fiberhmm-scan: the parameter file's read_policy, with the browser's own controls (the dialog's caps, shown
    # duplicates, the Low-memory cap) on top, as the CLI's cap flags override the file.
    file_policy = params.pop('read_policy', None) or {}
    if not isinstance(file_policy, dict):
        raise ScanPlanError('Settings: read_policy must be an object')
    # Explicit caps (the file's, then the dialog's on top) come first; the Low-memory machine cap is only a ceiling
    # over them (it never raises a smaller explicit cap).
    explicit_caps = {**(file_policy.get('caps') or {}),
                     **{k: v for k, v in (request.get('caps') or {}).items() if v not in (None, '')}}
    # (duplicates and QC-fail reads: the browser's filters below)
    browser_policy = read_policy(state, caps=explicit_caps)
    raw_policy = copy.deepcopy(file_policy)
    raw_policy.pop('caps', None)
    for key, value in browser_policy.items():
        raw_policy[key] = {**(raw_policy.get(key) or {}), **value} if isinstance(value, dict) else value
    # The read track's read filters (the request's), each where this FiberHMM's read policy has it (feature-detected);
    # part of the scan key and the manifest. Only the ones that differ from FiberHMM's default are written, so a view
    # at FiberHMM's defaults (All reads) keeps the key of a CLI scan and reuses it. The browser's filters win over a
    # parameter file's (owner, 13 Dec 2026): a file value that disagrees is reported (``read_filter_conflicts``), not
    # used, unless the request opts in with ``parameter_file_filters_win``. A filter this FiberHMM cannot apply refuses
    # the scan unless the request opts in with ``allow_unapplied_filters`` (then the plan names it).
    if not isinstance(raw_policy.get('filters', {}) or {}, dict):
        raise ScanPlanError('Settings: read_policy.filters must be an object')
    try:
        raw_policy, conflicts, missing = _browser_filters_over(state, raw_policy, request)
        params, module_conflicts = _browser_module_membership(state, params, request, raw_policy.get('filters') or {})
    except (TypeError, ValueError) as error:
        if isinstance(error, ScanPlanError):
            raise
        raise ScanPlanError(f'Settings: {error}') from None
    conflicts = conflicts + module_conflicts
    min_footprints_note = scan_filters_note(missing)
    try:
        policy = resolve_read_policy(raw_policy)
    except ValueError as error:
        raise ScanPlanError(str(error)) from None
    modules = [m for m in MODULE_ORDER if m in set(request.get('modules') or [])] + \
        [m for m in (request.get('modules') or []) if m not in MODULE_ORDER]
    if not modules:
        raise ScanPlanError('Choose at least one module')
    scope = request.get('scope') or 'view'
    if 'peaks' in modules and scope != 'view':
        # Owner, 26 Oct (DESIGN §16): FiberBrowser uses the local Rare rule, which doesn't depend on the view, and
        # counts every record. Grid units (the view scope) get it from FiberHMM's 'auto'; BED-like units would get
        # the window rule, so it is set explicitly (and shown on the command line). The window rule stays reachable
        # for one release: {"peaks": {"tier_rule": "window", "row_rule": "view"}}.
        peaks = dict(params.get('peaks') or {})
        peaks.setdefault('tier_rule', 'local')
        peaks.setdefault('row_rule', 'records')
        params = {**params, 'peaks': peaks}
    try:
        # One at a time: the first resolve imports FiberHMM's module code (NFR imports scikit-learn), and two plan
        # requests importing it at once in worker threads fail on a partially initialised module.
        with _RESOLVE_LOCK:
            resolved_mods = resolve_modules(modules, params, dict(raw_policy.get('caps') or {}))
    except ValueError as error:
        raise ScanPlanError(str(error)) from None
    # Each module scans into its own cache directory, so a module subset never rewrites another module's
    # results (module subsets give the same rows per module, S1).
    for name, mod, settings in resolved_mods:
        if mod.needs(settings):
            raise ScanPlanError(f'{name} with these settings uses {", ".join(sorted(mod.needs(settings)))} results: '
                                'run it with fiberhmm-scan and open the scan here')
    if datasets[0].get('live_lift'):
        config = state.datasets[datasets[0]['browser_id']].live_lift
        reference = {t['name']: int(t['size']) for t in config.handle.map.m['targets']}
    else:
        reference = _reference_of(datasets[0]['paths'])
    contigs = list(reference.items())
    gene_dir = cache_root() / 'inputs'
    if scope == 'view':
        chrom = _resolve_chrom(reference, str(request.get('chrom') or ''))
        start, end = int(request.get('start') or 0), int(request.get('end') or 0)
        if end <= start:
            raise ScanPlanError('The view is empty')
        units, info = view_units(reference, chrom, start, end)
        neighbours = _grid_neighbours(reference, chrom, units)
        # fiberhmm-scan --genome --zones plans exactly these genome-grid units (their ids, spans, zones and keys are
        # the genome scan's), so the line computes what the browser computes (CONTRACTS §5.1, v1.9).
        cli_where = ['--genome', '--zones', f'{chrom}:{units[0].zone_start}-{units[-1].zone_end}']
        where_label = f'{len(units)} grid units (the view\'s and one more each side)'
    else:
        try:
            if scope == 'bed':
                bed = Path(str(request.get('bed') or '')).expanduser()
                if not bed.is_file():
                    raise ScanPlanError(f'BED file not found: {bed}')
                units, info = fh_plan(reference, bed=str(bed))
                cli_where = ['--bed', str(bed)]
            elif scope == 'genes':
                flank = int(request.get('flank') or DEFAULT_GENE_FLANK)
                bed = _gene_bed(state, request.get('genes') or [], flank, gene_dir, reference)
                units, info = fh_plan(reference, bed=str(bed))
                cli_where = ['--bed', str(bed)]
            elif scope == 'regions':
                regions = [(_resolve_chrom(reference, str(r[0])), int(r[1]), int(r[2])) for r in request.get('regions') or []]
                if not regions:
                    raise ScanPlanError('Give at least one region')
                units, info = fh_plan(reference, regions=regions)
                cli_where = [x for c, a, b in regions for x in ('--region', f'{c}:{a}-{b}')]
            else:
                raise ScanPlanError(f'Unknown scope {scope!r} (view, bed, genes or regions)')
        except ValueError as error:
            if isinstance(error, ScanPlanError):
                raise
            raise ScanPlanError(str(error)) from None
        units = list(units)
        by_id = {u.unit_id: u.to_json() for u in units}
        neighbours = {u.unit_id: [by_id.get(u.left), by_id.get(u.right)] for u in units}
        where_label = f'{len(units)} {"BED" if info.get("mode") == "bed" else "grid"} unit{"s" if len(units) != 1 else ""}'
    base_datasets = [(i, d['dataset_id'], d['chemistry'], d['content_ids']) for i, d in enumerate(datasets)]
    contigs_sha = I.contigs_sha256(contigs)
    module_plans = []
    for name, mod, settings in resolved_mods:
        sh = I.settings_hash(settings)
        key = _digest(dict(contigs=contigs_sha, datasets=base_datasets, policy=policy, mode=info.get('mode'),
                           grid=[info.get('unit_bp'), info.get('stride_bp'), info.get('grid_offset')],
                           plan=None if scope == 'view' else _digest([u.to_json() for u in units], 32),
                           module=name, version=mod.version, settings=sh))
        module_plans.append(dict(name=name, version=mod.version, settings_hash=sh, experimental=bool(mod.experimental),
                                 cache_dir=str(cache_root() / key), settings=settings))
    plan = dict(
        scope=scope, datasets=datasets, read_policy=policy, raw_read_policy=raw_policy, modules=module_plans,
        module_names=[m['name'] for m in module_plans], parameters=params, units=[u.to_json() for u in units],
        units_info=info, where=where_label, contigs_sha256=contigs_sha, neighbours=neighbours,
        contig_order={c: i for i, c in enumerate(reference)},
        workers=max(1, min(4, int(request.get('workers') or default_workers()), os.cpu_count() or 1)),
    )
    plan['coverage'] = coverage(state, plan)
    plan['cli'] = command_line(plan, cli_where)
    plan['signal_filters_note'] = _signal_note(state)
    plan['min_footprints_note'] = min_footprints_note
    plan['read_filter_conflicts'] = conflicts
    plan['browser_read_policy'] = _provenance(state, request, conflicts, missing)
    return plan


#: The read-policy filters the browser decides (its toolbar, and the alignments the read track shows): a parameter
#: file's value for one of these is replaced.
BROWSER_FILTER_KEYS = ('duplicates', 'chimeras', 'min_footprints', 'uncalled', 'min_fp_quality', 'signal', 'quality',
                       'secondary', 'min_mapq', 'supplementary', 'max_terminal_gap')
#: Request body switches (JSON booleans; absent: the request context's).
SCAN_BODY_SWITCHES = ('include_duplicates', 'include_qcfail')
#: The opt-ins a scan request may give (top-level booleans; default False).
SCAN_OPT_INS = ('allow_overlapping_reads', 'parameter_file_filters_win', 'allow_unapplied_filters')


def opt_in(request: dict, key: str) -> bool:
    """A scan opt-in: True or False (absent: False). Anything else is refused (Codex r1 M7: the string "false"
    read as yes)."""
    value = request.get(key)
    if value is None or value is False:
        return False
    if value is True:
        return True
    raise ScanPlanError(f'"{key}" must be true or false')


def body_switch(request: dict, key: str):
    """A body switch (include_duplicates, include_qcfail): True, False, or None when absent. A string or number is
    refused (Codex r2 M9: "false" read as true)."""
    value = request.get(key)
    if value is None or isinstance(value, bool):
        return value
    raise ScanPlanError(f'"{key}" must be true or false')
SPANNING_SCAN_REFUSAL = ('Spanning reads only is on, and scans read every read overlapping a unit (FiberHMM has no '
                         'spanning filter). Turn Spanning reads only off to scan, or scan anyway with '
                         '"allow_overlapping_reads"')


def _browser_filter_values(state, request: dict) -> list:
    """(key, label, value, active) for every browser-decided filter: duplicates and QC-fail from the request (the
    dialog's toggles), the rest from the read track (``browser_scan_filters``)."""
    from services.signal_evidence import request_include_duplicates, request_include_qcfail
    dups = body_switch(request, 'include_duplicates')
    qcfail = body_switch(request, 'include_qcfail')
    dups = request_include_duplicates() if dups is None else dups
    qcfail = request_include_qcfail() if qcfail is None else qcfail
    # The read track shows reads at any MAPQ, never secondary alignments, and supplementary ones (a local
    # supplementary can stand for its molecule): FiberHMM's defaults, so a file's other value is a conflict (Codex r1
    # H4, r2 H3), never active.
    shown = [('secondary', 'secondary alignments', 'exclude', False), ('min_mapq', 'MAPQ', 0, False),
             ('supplementary', 'supplementary alignments', 'include', False)]
    return [('duplicates', 'duplicates', 'include' if dups else 'exclude', dups),
            ('chimeras', 'QC-fail reads', 'include' if qcfail else 'exclude', qcfail)] + shown + browser_scan_filters(state)


def _canonical(key: str, value):
    """A filter value in FiberHMM's canonical form (so equal filters compare equal), else the value."""
    try:
        from fiberhmm.scan.read_filters import FILTER_DEFAULTS, normalize_filters
        if key in FILTER_DEFAULTS:
            return normalize_filters({key: value})[key]
    except Exception:   # an older FiberHMM, or a value it refuses (resolve_read_policy reports it)
        pass
    return value


def _browser_filters_over(state, raw_policy: dict, request: dict):
    """``raw_policy`` with the browser's filters in force; (policy, conflicts, filters this FiberHMM lacks)."""
    from services.signal_evidence import request_spanning
    file_wins = opt_in(request, 'parameter_file_filters_win')
    allow_missing = opt_in(request, 'allow_unapplied_filters')
    if request_spanning() and not scan_filter_supported('spanning') and not opt_in(request, 'allow_overlapping_reads'):
        raise ScanPlanError(SPANNING_SCAN_REFUSAL)
    filters = dict(raw_policy.get('filters') or {})
    conflicts, missing = [], []
    for key, label, value, active in _browser_filter_values(state, request):
        supported = key in ('duplicates', 'chimeras', 'secondary', 'min_mapq', 'supplementary') or scan_filter_supported(key)
        if key in filters:
            theirs = filters[key]
            ours = value if supported else None
            if not supported or _canonical(key, theirs) != _canonical(key, value):
                conflicts.append(dict(key=key, label=label, file=theirs, browser=ours,
                                      used='file' if file_wins else 'browser'))
            if file_wins:
                continue
            filters.pop(key)
        if not supported:
            if active:
                missing.append(label)
            continue
        if active:
            filters[key] = value
    if missing and not allow_missing:
        if missing == [MAX_GAP_LABEL]:
            raise ScanPlanError(MAX_GAP_SCAN_REFUSAL)
        raise ScanPlanError(f"This FiberHMM cannot apply the read filters {', '.join(missing)} to a scan (needs "
                            f'FiberHMM {_needs(missing)} or later): update FiberHMM, set the filters to their '
                            'defaults, or scan anyway with "allow_unapplied_filters"')
    out = {k: v for k, v in raw_policy.items() if k != 'filters'}
    if filters:
        out['filters'] = filters
    return out, conflicts, missing


#: Module settings that decide which records a module reads (fiberhmm.scan.modules.peaks: its own row loader; fp and
#: nfr: the consensus loader's input MAPQ), each with the shared read-policy filter it must agree with, that
#: filter's FiberHMM default, and how the filter's value reads as the setting's.
MODULE_MEMBERSHIP = {
    'peaks': ((('include_duplicates',), 'duplicates', 'exclude', lambda v: v == 'include'),
              (('include_chimeras',), 'chimeras', 'exclude', lambda v: v == 'include')),
    'fp': ((('input', 'minimum_mapq'), 'min_mapq', 0, int),),
    'nfr': ((('input', 'minimum_mapq'), 'min_mapq', 0, int),),
}


def _get_path(group: dict, path: tuple):
    for k in path[:-1]:
        group = group.get(k) if isinstance(group, dict) else None
    return group.get(path[-1], _ABSENT) if isinstance(group, dict) else _ABSENT


def _set_path(group: dict, path: tuple, value) -> dict:
    out = dict(group)
    if len(path) == 1:
        if value is _ABSENT:
            out.pop(path[0], None)
        else:
            out[path[0]] = value
        return out
    inner = _set_path(dict(out.get(path[0]) or {}), path[1:], value)
    if inner:
        out[path[0]] = inner
    else:
        out.pop(path[0], None)
    return out


_ABSENT = object()


def _browser_module_membership(state, params: dict, request: dict, effective_filters: dict):
    """``params`` with each selected module's record-membership settings following the scan's one effective read
    policy (``effective_filters``: the shared filters after the browser-or-file decision), so the shared policy and
    the module's loader never disagree (Codex r2 H3, H4). A module's own file value that disagrees with the browser
    is a conflict: the browser's wins, the file's only with ``parameter_file_filters_win`` (then an explicit module
    value that contradicts an explicit shared file value is refused). A setting at its default is not written, so a
    default scan keeps its key. Returns (params, conflicts)."""
    file_wins = opt_in(request, 'parameter_file_filters_win')
    browser = {key: value for key, _label, value, _active in _browser_filter_values(state, request)}
    out, conflicts = dict(params), []
    selected = set(request.get('modules') or [])
    for module, settings in MODULE_MEMBERSHIP.items():
        if module not in selected:
            continue
        group = out.get(module) or {}
        if not isinstance(group, dict):
            raise ScanPlanError(f'"{module}" settings must be an object')
        for path, key, default, as_setting in settings:
            effective = as_setting(effective_filters.get(key, default))
            ours = as_setting(browser.get(key, default))
            theirs = _get_path(group, path)
            name = '.'.join(path)
            if theirs is not _ABSENT:
                valid = isinstance(theirs, bool) if isinstance(effective, bool) else (
                    isinstance(theirs, int) and not isinstance(theirs, bool))
                if not valid:
                    raise ScanPlanError(f'"{module}.{name}" must be {"true or false" if isinstance(effective, bool) else "a whole number"}')
                if theirs != ours:
                    conflicts.append(dict(key=f'{module}.{name}', label=f'{module} {name}', file=theirs, browser=ours,
                                          used='file' if file_wins else 'browser'))
                if file_wins:
                    if key in effective_filters and theirs != effective:
                        raise ScanPlanError(f'The parameter file sets {module}.{name} = {theirs!r} but its read policy '
                                            f'sets {key} = {effective_filters[key]!r}: make them agree')
                    continue
            # The module reads what the effective policy reads: written only when it is not the module's default.
            group = _set_path(group, path, _ABSENT if effective == as_setting(default) else effective)
        if group:
            out[module] = group
        else:
            out.pop(module, None)
    if 'peaks' in selected:
        out, gap_conflicts = _peaks_terminal_gap(out, effective_filters, file_wins)
        conflicts = conflicts + gap_conflicts
    return out, conflicts


#: The peaks module's own terminal-gap cutoff (fiberhmm.scan.modules.peaks READ_OPTIONS: on, 500 bp).
PEAKS_TERMINAL_GAP_DEFAULTS = (True, 500)


def _peaks_terminal_gap(params: dict, effective_filters: dict, file_wins: bool):
    """``params`` with the peaks module's own row loader following Max gap (Codex r11 H1: its default 500 bp cutoff
    left out reads a wider Max gap shows): Hide terminal gaps off is ``hide_terminal_gaps`` false, a Max gap its
    ``terminal_gap_threshold``. Max gap comes from the effective policy, else the request (a FiberHMM without the
    filter scans only with allow_unapplied_filters). Written only off the module's default; a parameter file's other
    value is a conflict as for the shared filters."""
    gap = effective_filters.get('max_terminal_gap')
    if gap is None and 'max_terminal_gap' not in effective_filters:
        gap = scan_max_terminal_gap()
    gap = max(0, int(gap or 0))
    want = {('hide_terminal_gaps',): gap > 0, ('terminal_gap_threshold',): gap if gap > 0 else None}
    defaults = dict(zip((('hide_terminal_gaps',), ('terminal_gap_threshold',)), PEAKS_TERMINAL_GAP_DEFAULTS))
    out, conflicts = dict(params), []
    group = out.get('peaks') or {}
    for path, ours in want.items():
        theirs = _get_path(group, path)
        name = '.'.join(path)
        if theirs is not _ABSENT and ours is not None and theirs != ours:
            if file_wins and 'max_terminal_gap' in effective_filters:
                # The file's own shared Max gap and its peaks setting disagree (Codex r12 M1), as for the others.
                raise ScanPlanError(f'The parameter file sets peaks.{name} = {theirs!r} but its read policy sets '
                                    f'max_terminal_gap = {effective_filters["max_terminal_gap"]!r}: make them agree')
            conflicts.append(dict(key=f'peaks.{name}', label=f'peaks {name}', file=theirs, browser=ours,
                                  used='file' if file_wins else 'browser'))
            if file_wins:
                continue
        if ours is None:        # Hide terminal gaps off: the threshold is not used
            continue
        group = _set_path(group, path, _ABSENT if ours == defaults[path] else ours)
    if group:
        out['peaks'] = group
    else:
        out.pop('peaks', None)
    return out, conflicts


def _provenance(state, request: dict, conflicts: list, missing: list) -> dict:
    """The browser's read policy for this scan, as provenance (the plan, the job and the scan directory)."""
    from services.read_policy import ReadPolicy
    from services.signal_evidence import request_spanning
    policy = ReadPolicy.capture(state).as_dict()
    # The effective toggles: the request body's shown duplicates / QC-fail win over the request context's (Codex r1
    # M8: provenance said hidden for a body-only include_duplicates).
    for body_key, key in (('include_duplicates', 'include_duplicates'), ('include_qcfail', 'include_qcfail')):
        if body_switch(request, body_key) is not None:
            policy[key] = body_switch(request, body_key)
    return dict(policy=policy, filters_source='file' if opt_in(request, 'parameter_file_filters_win') else 'browser',
                opt_ins={k: opt_in(request, k) for k in SCAN_OPT_INS},
                conflicts=conflicts, not_applied=missing,
                spanning_not_applied=bool(request_spanning() and not scan_filter_supported('spanning')))


MIN_FOOTPRINTS_SCAN_NOTE = 'Min footprints not applied to this scan: needs FiberHMM 3.3.1 or later'


MAX_GAP_LABEL = 'Max gap (Hide terminal gaps)'
MAX_GAP_SCAN_REFUSAL = ('Hide terminal gaps is on (Max gap), and this FiberHMM cannot leave out the reads it hides from a '
                        'scan (needs FiberHMM 3.3.2 or later): update FiberHMM, turn Hide terminal gaps off, or scan '
                        'anyway with "allow_unapplied_filters"')


def _needs(missing: list) -> str:
    """The FiberHMM release that applies every filter in ``missing`` to a scan."""
    return '3.3.2' if MAX_GAP_LABEL in missing else '3.3.1'


def scan_max_terminal_gap() -> int:
    """The request's terminal-gap rule as a scan filter: Max gap in bp while Hide terminal gaps is on, else 0 (off,
    FiberHMM 3.3.2's default for its opt-in ``filters.max_terminal_gap``)."""
    from services.signal_evidence import request_max_terminal_gap
    return max(0, int(request_max_terminal_gap()))


def scan_filter_supported(key: str) -> bool:
    """Whether the installed FiberHMM's scan read policy takes ``filters.<key>`` (feature-detected)."""
    try:
        from fiberhmm.scan.reads import DEFAULT_READ_POLICY
        return key in (DEFAULT_READ_POLICY.get('filters') or {})
    except Exception:
        return False


def scan_supports_min_footprints() -> bool:
    return scan_filter_supported('min_footprints')


def browser_scan_filters(state) -> list:
    """The read track's read filters as FiberHMM scan read-policy filters (the extended 3.3.1 contract):
    (key, label, value, active: differs from FiberHMM's default, so a scan without it reads other reads)."""
    from services.signal_evidence import (active_signal_filters, request_hide_uncalled, request_min_footprints,
                                          request_min_fp_quality)
    from services.read_quality_filters import active_quality_filters
    hide, mf, mfq = request_hide_uncalled(), request_min_footprints(), request_min_fp_quality()
    signal = {k: v for k, v in active_signal_filters(state).items() if v}
    from services.read_policy import fiberhmm_effective_quality_filters
    effective = fiberhmm_effective_quality_filters(active_quality_filters(state))
    quality = [dict(layer=q.get('layer'), quality_name=q.get('quality_name'), min_value=q.get('min_value'))
               for q in effective]
    gap = scan_max_terminal_gap()
    return [('min_footprints', 'Min footprints', mf if hide else 0, bool(hide and mf)),
            ('uncalled', 'reads without footprint calls', 'exclude' if hide else 'include', bool(hide)),
            ('min_fp_quality', 'footprint quality', mfq, mfq > 0),
            ('signal', 'signal filters', signal, bool(signal)),
            ('quality', 'quality filters', quality, bool(quality)),
            # FiberHMM 3.3.2's opt-in filter, matching the read loader's rule (compact_read_loader); the read track
            # hides these reads by default, so a scan without the filter reads other reads (refused, as above).
            ('max_terminal_gap', MAX_GAP_LABEL, gap, gap > 0)]


def scan_filters_note(missing: list) -> Optional[str]:
    """The read filters a scan cannot apply with this FiberHMM, in one line (None: every one applies)."""
    if not missing:
        return None
    if missing == ['Min footprints'] or missing == ['Min footprints', 'reads without footprint calls']:
        return MIN_FOOTPRINTS_SCAN_NOTE
    return f"Not applied to this scan: {', '.join(missing)} (needs FiberHMM {_needs(missing)} or later)"


def plan_note(plan: dict) -> Optional[str]:
    """The plan's notes on read filters a scan does not apply, in one line."""
    notes = [n for n in (plan.get('signal_filters_note'), plan.get('min_footprints_note')) if n]
    conflicts = plan.get('read_filter_conflicts') or []
    if conflicts:
        labels = ', '.join(c['label'] for c in conflicts)
        notes.append(f"The settings' read filters ({labels}) differ from the browser's: the settings' are used"
                     if conflicts[0].get('used') == 'file' else
                     f"The settings' read filters ({labels}) differ from the browser's: the browser's are used")
    if (plan.get('browser_read_policy') or {}).get('spanning_not_applied'):
        notes.append('Spanning reads only not applied to this scan')
    return '; '.join(notes) or None


def default_workers() -> int:
    return max(1, min(4, (os.cpu_count() or 2) // 2))


def _signal_note(state) -> Optional[str]:
    """(Folded into the read-filter note, scan_filters_note.)"""
    return None


def _home_short(path: str) -> str:
    home = str(Path.home())
    return '~' + path[len(home):] if path == home or path.startswith(home + os.sep) else path


def command_line(plan: dict, where: List[str]) -> dict:
    """The fiberhmm-scan command computing the same units with the same inputs, policy and settings."""
    def q(text: str) -> str:
        text = _home_short(str(text))
        return text if all(c.isalnum() or c in '/._-:~,=+' for c in text) else "'" + text.replace("'", "'\\''") + "'"
    preparations = []
    scan_paths = {}
    for dataset in plan['datasets']:
        paths = list(dataset['paths'])
        if dataset.get('live_lift'):
            paths = [f'lifted_{dataset["dataset_id"]}_{i}.bam' for i in range(len(paths))]
            for source, target in zip(dataset['paths'], paths):
                preparations.append(' '.join(['fiberhmm-lift', '-i', q(source), '--map', q(dataset['lift_map']),
                                              '--split-gap', str(dataset.get('split_gap', 10000)), '-o', q(target)]))
        scan_paths[dataset['dataset_id']] = paths
    args = ['fiberhmm-scan']
    chems = {d['chemistry'] for d in plan['datasets'] if d['chemistry']}
    # A dataset of several BAMs (or datasets of different chosen chemistries) needs --datasets: repeated --bam flags
    # would make each BAM a dataset of its own.
    grouped = any(len(d['paths']) > 1 for d in plan['datasets']) or len(chems) > 1 or \
        (chems and any(not d['chemistry'] for d in plan['datasets']))
    datasets_json = None
    if grouped:
        datasets_json = [dict(dataset_id=d['dataset_id'], paths=[_home_short(p) for p in scan_paths[d['dataset_id']]],
                              **({'chemistry': d['chemistry']} if d['chemistry'] else {})) for d in plan['datasets']]
        args += ['--datasets', 'scan_datasets.json']
    else:
        for d in plan['datasets']:
            for p in scan_paths[d['dataset_id']]:
                args += ['--bam', q(p)]
        if chems:
            args += ['--chemistry', next(iter(chems))]
    args += [q(w) for w in where]
    args += ['--modules', ','.join(plan['module_names'])]
    caps = (plan['raw_read_policy'] or {}).get('caps') or {}
    for name, flag in (('max_discovery_molecules', '--max-discovery-molecules'),
                       ('max_quantification_molecules', '--max-quantification-molecules'), ('sample_seed', '--sample-seed')):
        if name in caps:
            args += [flag, str(caps[name])]
    extra = dict(plan['parameters'] or {})
    policy = {k: v for k, v in (plan['raw_read_policy'] or {}).items() if k != 'caps'}
    if policy:
        extra['read_policy'] = policy
    if extra:
        args += ['--parameters', 'scan_parameters.json']
    args += ['--no-annotate', '-o', 'scan_dir']
    notes = []
    if any(d.get('live_lift') for d in plan['datasets']):
        notes.append('For each live-lift dataset, run fiberhmm-lift first with its map and scan the resulting target BAM.')
    if plan['scope'] == 'view':
        notes.append('--genome --zones plans the same genome-grid units as the browser (the view\'s and one more each '
                     'side); a genome scan of the contig has them too, and opening either makes them precomputed.')
    if datasets_json:
        notes.append('scan_datasets.json lists the datasets (several BAMs in one dataset, or chosen chemistries)')
    notes.append('Drop --no-annotate to write per-molecule results into annotated BAMs (the default for genome scans). '
                 '--cores and --window-jobs never change a row.')
    return dict(args=args, text=' && '.join(preparations + [' '.join(args)]), parameters=extra or None, datasets=datasets_json, notes=notes)


# ------------------------------------------------------------------ coverage by open scans
#: FiberHMM's per-unit record of the largest terminal gap among the records a scan kept (bp; owner, 15 Dec: CLI scan
#: reuse, option A), and the Min footprint quality it was measured at: the manifest's ``units`` block
#: ({unit_id: bp | null}, FiberHMM 3.3.2 finalize._record_gap_seen). Each value folds in the unit's two planned
#: neighbours. Absent: a FiberHMM before the record. null: not reusable (a record every Max gap rejects, one an active
#: read filter would read otherwise, one two files of a dataset share, or a unit not measured).
GAP_SEEN_FIELD = 'max_terminal_gap_seen'
GAP_SEEN_FLOOR_FIELD = 'max_terminal_gap_seen_min_fp_quality'
#: {module: bp | null}: the same measure over the records a module's own calibration regions read (nuc, data-wide).
GAP_SEEN_CALIBRATION_FIELD = 'max_terminal_gap_seen_calibration'


#: FiberHMM 3.3.2's ``fiberhmm-scan --parameters`` preset that scans with the browser's default read filters: a scan
#: made with it has the read policy of a view at the browser's defaults, so that view reuses it (owner, 15 Dec).
BROWSER_DEFAULTS_PRESET = 'browser_defaults'


def browser_default_scan_filters() -> dict:
    """The read track's filters at the browser's defaults, as scan read-policy filters: Min footprints, uncalled reads
    hidden, Max gap (Hide terminal gaps on). FiberHMM's ``browser_defaults`` preset must hold exactly these (drift
    test: test_scan_reuse_max_gap)."""
    from services.signal_evidence import DEFAULT_MAX_TERMINAL_GAP, DEFAULT_MIN_FOOTPRINTS
    return dict(min_footprints=DEFAULT_MIN_FOOTPRINTS, uncalled='exclude', max_terminal_gap=DEFAULT_MAX_TERMINAL_GAP)


def _is_browser_default_policy(policy: Optional[dict]) -> bool:
    """Whether a resolved read policy is the one a view at the browser's defaults scans with."""
    try:
        from fiberhmm.scan.reads import resolve_read_policy
        return resolve_read_policy({'filters': browser_default_scan_filters()}) == policy
    except Exception:
        return False


def _rescan_hint(plan: dict) -> str:
    """How to make a CLI scan this view reuses."""
    if _is_browser_default_policy(plan['read_policy']):
        return (f'to reuse a CLI scan at the browser\'s defaults, run it with '
                f'"fiberhmm-scan --parameters {BROWSER_DEFAULTS_PRESET}"')
    return ("to reuse a CLI scan here, run it as the command line below does (its scan_parameters.json holds this "
            "view's read policy)")


def _gap_rule(policy: Optional[dict]) -> Optional[int]:
    """A read policy's Max gap (bp), None when off (FiberHMM's None and 0 both mean off)."""
    gap = ((policy or {}).get('filters') or {}).get('max_terminal_gap')
    return int(gap) if isinstance(gap, int) and not isinstance(gap, bool) and gap > 0 else None


def _without_gap(policy: Optional[dict]) -> dict:
    p = copy.deepcopy(policy or {})
    if isinstance(p.get('filters'), dict):
        p['filters'].pop('max_terminal_gap', None)
    return p


def _policy_match(scan, plan: dict):
    """'exact' when the read policies are the same; 'max_gap' when they differ only in Max gap, the plan's is on and
    the scan's is off (it kept every record, and its record of their gaps can show that Max gap leaves none out);
    ('other_gap', bp) when the scan was made at another Max gap; None otherwise."""
    theirs, ours = scan.manifest.get('read_policy'), plan['read_policy']
    if theirs == ours:
        return 'exact'
    want, had = _gap_rule(ours), _gap_rule(theirs)
    if want is None or _without_gap(theirs) != _without_gap(ours):
        return None
    if had is not None:
        # Made at another Max gap: never reused. A narrower one left out reads this view keeps; a wider one still
        # set the peaks rows' own terminal-gap rule (Codex sr-r1 H1: a supplementary exempt from the record rule is
        # tiled differently at 1000 and 500).
        return ('other_gap', had)
    return 'max_gap'


def _scan_matches(scan, plan: dict, module: dict):
    """Whether an open scan computed this module with the plan's key: 'exact', 'max_gap' (the same but for Max gap,
    see _policy_match; reusable unit by unit, _gap_reuse), or a tuple naming why it is never reused (the reason is
    reported): ('other_gap', bp), ('nuc_fdr',), ('not_grid',), ('live_lift',), ('policy', [settings]); False: another scan."""
    m = scan.manifest
    if (m.get('reference') or {}).get('contigs_sha256') != plan['contigs_sha256']:
        return False
    theirs = [(d.get('ordinal'), d.get('dataset_id'), d.get('chemistry'), [f.get('content_id') for f in d.get('files') or []])
              for d in sorted(m.get('datasets') or [], key=lambda d: d.get('ordinal', 0))]
    ours = [(i, d['dataset_id'], d['chemistry'], d['content_ids']) for i, d in enumerate(plan['datasets'])]
    if theirs != ours:
        return False
    policy = _policy_match(scan, plan)
    block = (m.get('modules') or {}).get(module['name']) or {}
    if block.get('version') != module['version'] or block.get('settings_hash') != module['settings_hash']:
        return False
    info, units = m.get('units') or {}, plan['units_info']
    # The unit mode decides rules the settings leave on 'auto' (peaks: window rules for BED units, local for grid).
    if not all(info.get(k) == units.get(k) for k in ('mode', 'unit_bp', 'stride_bp', 'grid_offset')):
        return False
    if module['name'] == 'peaks' and _effective_peak_rules(module['settings'], plan['units']) != _scan_peak_rules(scan):
        # 'auto' rules resolve by the plan (window rules only when every unit is a lone BED unit).
        return False
    if block.get('calibration') and module['name'] != 'peaks' and _calibration_scope(scan, module['name']) != 'data':
        # A dataset-level calibration drawn from the scanned territory (nuc before module 2.1, or
        # calibration_scope 'territory'): only the same plan has the same one. With scope 'data' (nuc's default
        # since CONTRACTS v1.9) the record depends on the inputs and settings only, so any plan shares it.
        same = {k: v for k, v in info.items() if k != 'count'} == {k: v for k, v in units.items() if k != 'count'}
        if not same or int(info.get('count') or -1) != len(plan['units']):
            return False
    if policy is None:
        # The same inputs, units and settings but another read policy: never reused; the plan says which filters
        # differ (a scan at FiberHMM's defaults beside the browser's Min footprints, for example).
        return ('policy', _policy_differences(m.get('read_policy'), plan['read_policy']))
    if policy == 'max_gap' and module['name'] == 'nuc':
        # nuc's recurrence calls are corrected over every window the scan tested (FDR): reads Max gap would leave out
        # elsewhere in the scan change the test population, so its calls may differ even where no read here is
        # left out. Reused on the same read policy only, as in 3.1.3 (final audit #4).
        return ('nuc_fdr',)
    if policy == 'max_gap' and any((u.get('mode') if isinstance(u, dict) else getattr(u, 'mode', None)) != 'grid'
                                   for u in plan['units']):
        # FiberHMM 3.3.2 measures a unit's gaps over the unit's span; nuc reads up to reach past a BED unit's end
        # (Codex sr-r1 H4). A grid unit's span runs half a zone past its zone, which covers that; a BED unit (or a
        # short --regions interval) ends at its zone.
        return ('not_grid',)
    if policy == 'max_gap' and any(d.get('live_lift') for d in plan['datasets']):
        # The browser judges a live-lift row's terminal gap on its source record; a scan's record of the gaps it kept
        # describes the records it read, so it cannot vouch for that judgement.
        return ('live_lift',)
    return policy


def _policy_differences(theirs: Optional[dict], ours: Optional[dict]) -> List[str]:
    """The read-policy settings two policies set differently ('filters.min_footprints', 'caps', ...)."""
    out = []
    theirs, ours = theirs or {}, ours or {}
    for key in sorted(set(theirs) | set(ours)):
        a, b = theirs.get(key), ours.get(key)
        if isinstance(a, dict) and isinstance(b, dict) and key == 'filters':
            out += [f'{key}.{k}' for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
        elif a != b:
            out.append(key)
    return out


def _unit_gap(scan, uid: str):
    """(recorded, bp): a unit's ``max_terminal_gap_seen``; recorded False when the manifest has no such record (a
    FiberHMM before 3.3.2), bp None when the unit is null (not reusable) or absent."""
    block = (scan.manifest.get('units') or {}).get(GAP_SEEN_FIELD)
    if not isinstance(block, dict):
        return False, None
    value = block.get(uid)
    return True, value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _gap_floor(scan) -> Optional[int]:
    """The Min footprint quality the scan measured its terminal gaps at (None: not recorded)."""
    floor = (scan.manifest.get('units') or {}).get(GAP_SEEN_FLOOR_FIELD)
    return floor if isinstance(floor, int) and not isinstance(floor, bool) else None


def _gap_reuse(scan, plan: dict, unit_ids: Sequence[str], module: Optional[str] = None):
    """(reuse, reason): whether a scan made without Max gap gives the plan's rows for these units
    at its Max gap. It does when every unit's largest kept terminal gap is <= Max gap, measured at the plan's Min
    footprint quality: then the plan keeps exactly the records the scan kept (owner, 15 Dec: option A)."""
    want = _gap_rule(plan['read_policy'])
    quality = int(((plan['read_policy'] or {}).get('filters') or {}).get('min_fp_quality') or 0)
    label = getattr(scan, 'label', None) or scan.scan_id
    largest, unknown = 0, []
    for uid in unit_ids:
        recorded, gap = _unit_gap(scan, uid)
        if not recorded:
            return None, (f'{label} was made without Max gap and records no terminal gaps (FiberHMM before 3.3.2): '
                          f'scanned again at Max gap {want} bp')
        if gap is None:
            unknown.append(uid)
            continue
        if gap > want:
            return None, (f'{label}: a read in {uid} has a terminal gap of {gap} bp, above Max gap {want} bp: '
                          'scanned again')
        largest = max(largest, gap)
    if unknown:
        return None, f'{label} records no terminal gap for {", ".join(unknown[:3])}: scanned again at Max gap {want} bp'
    # A module whose calibration reads records over its own regions (nuc, data-wide) has its own value: Max gap must
    # keep those records too. Such a calibration without a value was not measured: not reusable.
    calibration = (scan.manifest.get('units') or {}).get(GAP_SEEN_CALIBRATION_FIELD)
    block = (scan.manifest.get('modules') or {}).get(module) or {} if module else {}
    if isinstance(calibration, dict) and module in calibration:
        cal = calibration.get(module)
        if cal is None or isinstance(cal, bool) or not isinstance(cal, int):
            return None, f'{label} records no terminal gap for {module}\'s calibration: scanned again at Max gap {want} bp'
        if cal > want:
            return None, (f'{label}: a read {module}\'s calibration uses has a terminal gap of {cal} bp, above Max gap '
                          f'{want} bp: scanned again')
        largest = max(largest, cal)
    elif module and module != 'peaks' and block.get('calibration') and _calibration_scope(scan, module) == 'data':
        return None, f'{label} records no terminal gap for {module}\'s calibration: scanned again at Max gap {want} bp'
    floor = _gap_floor(scan)
    if floor != quality:
        return None, (f'{label} measured its terminal gaps at Min footprint quality {floor}, not {quality}: '
                      'scanned again')
    had = _gap_rule(scan.manifest.get('read_policy'))
    made = 'without Max gap' if had is None else f'at Max gap {had} bp'
    text = (f'Opened scan {label} reused: it was made {made}, and no read it kept in these {len(unit_ids)} '
            f'units has a terminal gap above Max gap {want} bp (largest {largest} bp, at Min footprint quality '
            f'{quality}), so Max gap leaves out no read here')
    return dict(scan_id=scan.scan_id, rule='max_terminal_gap', max_gap=want, largest_gap=largest,
                min_fp_quality=quality, units=len(unit_ids), text=text), None


def _calibration_scope(scan, module: str) -> Optional[str]:
    """The ``scope`` of an open scan's module calibration record ('data' | 'territory'), None when unknown."""
    from .registry import _inside
    rel = ((scan.module(module) or {}).get('calibration') or {}).get('path') or f'{module}/extra/calibration.json'
    p = _inside(scan.path, rel)
    if p is None or not p.is_file():
        return None
    try:
        return json.loads(p.read_text()).get('scope')
    except (OSError, ValueError, AttributeError):
        return None


def _effective_peak_rules(settings: dict, units: List[dict]) -> tuple:
    """The peaks module's tier and row rules for a plan, as its calibrate() resolves 'auto'."""
    single = all(u.get('mode') == 'bed' and u.get('left') is None and u.get('right') is None for u in units)
    tier = settings.get('tier_rule', 'auto')
    rows = settings.get('row_rule', 'auto')
    return (('window' if single else 'local') if tier == 'auto' else tier,
            ('view' if single else 'records') if rows == 'auto' else rows)


def _scan_peak_rules(scan) -> Optional[tuple]:
    """The rules an open scan's peaks used (its peaks/extra/calibration.json), else None."""
    from .registry import _inside
    rel = ((scan.module('peaks') or {}).get('calibration') or {}).get('path') or 'peaks/extra/calibration.json'
    p = _inside(scan.path, rel)
    if p is None or not p.is_file():
        return None
    try:
        cal = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    return (cal.get('tier_rule'), cal.get('row_rule'))


def coverage(state, plan: dict) -> dict:
    """Per module: the planned units already computed by an open scan with the same key (precomputed: never
    recomputed) and by the browser's own cache directory (reused by run_units)."""
    from .registry import list_scans
    from .tables import iter_rows
    want = {u['unit_id']: u for u in plan['units']}
    neighbours = plan.get('neighbours') or {}
    out = {}
    for module in plan['module_names']:
        mplan = next(m for m in plan['modules'] if m['name'] == module)
        covered: Dict[str, str] = {}
        reuse, not_reused = None, []
        # Exact matches first: a scan made without Max gap is considered only when no exact one covers the view
        # (Codex sr-r1 M1).
        candidates = [(scan, _scan_matches(scan, plan, mplan)) for scan in list_scans(state)
                      if str(scan.path) != mplan['cache_dir']]
        candidates.sort(key=lambda c: 0 if c[1] == 'exact' else 1)
        for scan, match in candidates:
            if not match:
                continue
            if isinstance(match, tuple):
                label = getattr(scan, 'label', None) or scan.scan_id
                if match[0] == 'nuc_fdr':
                    reason = (f'{label} differs from this view only in Max gap; nucleosome calls are corrected over '
                              'every window a scan tests, so nuc is reused only from a scan with the same read policy: '
                              'scanned again')
                elif match[0] == 'not_grid':
                    reason = (f'{label} differs from this view only in Max gap, but its record of terminal gaps covers '
                              'grid units only (view and genome scans), not BED, gene or region units: scanned again')
                elif match[0] == 'live_lift':
                    reason = (f'{label} differs from this view only in Max gap, but a live-lift dataset judges Max gap '
                              "on its source records, which the scan's record of terminal gaps does not describe: "
                              'scanned again')
                elif match[0] == 'policy':
                    reason = (f'{label} was made with another read policy ({", ".join(match[1][:6])} differ from '
                              f"this view's): scanned again; {_rescan_hint(plan)}")
                else:
                    reason = (f'{label} was made at Max gap {match[1]} bp, not {_gap_rule(plan["read_policy"])} bp; only '
                              'a scan made without Max gap is reused at another one: scanned again')
                not_reused.append(dict(scan_id=scan.scan_id, reason=reason))
                continue
            done: Dict[str, dict] = {}
            for chrom in {u['chrom'] for u in want.values()}:
                for row in scan.tables.fetch('units.tsv.bgz', chrom):
                    if row.get('status') in ('done', 'empty'):
                        done[row.get('unit_id')] = row
            def same(uid, unit):
                row = done.get(uid)
                return row is not None and unit is not None and int(row['start']) == unit['start'] \
                    and int(row['end']) == unit['end'] and int(row.get('zone_start', -1)) == unit['zone_start'] \
                    and int(row.get('zone_end', -1)) == unit['zone_end']
            # All or nothing, with every unit's grid neighbours computed there too: then the open scan reconciled
            # each seam as a full run does. Otherwise the cache computes the whole plan (no seam between sources).
            if all(same(uid, u) for uid, u in want.items()) and \
                    all(same(n['unit_id'], n) for uid in want for n in neighbours.get(uid, ()) if n):
                if match == 'max_gap':
                    # Each view unit's value already folds in its two planned neighbours (whose results the seams and
                    # the peaks stitch read; FiberHMM 3.3.2 finalize._record_gap_seen), and the neighbours were
                    # computed by this scan (above), so the view's units are the scope.
                    found, reason = _gap_reuse(scan, plan, list(want), mplan['name'])
                    if found is None:
                        not_reused.append(dict(scan_id=scan.scan_id, reason=reason))
                        continue
                    reuse = found
                covered = {uid: scan.scan_id for uid in want}
                break
        cached = set()
        units_tsv = Path(mplan['cache_dir']) / 'units.tsv.bgz'
        if units_tsv.is_file():
            try:
                for row in iter_rows(units_tsv):
                    if row.get('unit_id') in want and row.get('status') in ('done', 'empty'):
                        cached.add(row['unit_id'])
            except (OSError, ValueError):
                pass
        out[module] = dict(total=len(want), precomputed=covered, cached=sorted(cached - set(covered)),
                           to_compute=sorted(set(want) - set(covered) - cached))
        if reuse is not None:
            out[module]['reuse'] = reuse
        if not_reused and not covered:
            out[module]['not_reused'] = not_reused
    return out
