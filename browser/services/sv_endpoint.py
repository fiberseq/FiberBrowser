"""SV allele split and inserted-sequence lookups (fb-n9-sv).

Both read the dataset's BAM records directly: the allele of a read depends on
its whole alignment (bounds, CIGAR, SA tag), not on the calls the display
cache holds, and a fetch without tag parsing is cheap.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import os
import re
from typing import Iterator, Optional

_SV_MG_OVERRIDE: ContextVar[Optional[tuple]] = ContextVar("_SV_MG_OVERRIDE", default=None)


@contextmanager
def _using_sv_mg_override(mg):
    if mg is None:
        yield
        return
    tok = _SV_MG_OVERRIDE.set(mg)
    try:
        yield
    finally:
        _SV_MG_OVERRIDE.reset(tok)

from services.bam_tags import read_has_footprint_calls, record_footprint_count, record_footprint_qualities, record_is_legacy_quality_gated

from services.sv_events import (
    SV_MIN_LEN_DEFAULT,
    SV_MIN_LEN_LOWEST,
    SV_SPAN_MARGIN,
    allele_label,
    classify_molecules,
    sv_extraction_floor,
    extract_sv_events,
    normalize_min_sv_len,
    alignment_evidence,
)

_SEGMENT_SUFFIX = re.compile(r"_\d+$")


class SvRequestError(ValueError):
    """A request the endpoints refuse (HTTP 400/404)."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _dataset(state, dataset_id):
    """Resolve the default before BAM validation or cache access, including direct service calls."""
    from services.query_params import resolve_dataset_id
    from services.lift.capability import require
    dataset_id = resolve_dataset_id(state, dataset_id)
    dataset = state.get_dataset(dataset_id) if dataset_id else None
    require(dataset, "sv_summary")
    return dataset_id, dataset


def _bam_records(state, dataset_id: str, chrom: str, start: int, end: int,
                 with_handle: bool = False, checkpoint_fn=None) -> Iterator[tuple]:
    """(record, file chromosome[, path, handle]) of the dataset's primary
    alignments in ``[start, end)``."""
    from services.bam_handles import get_bam_handle
    from services.plasmid_reconcile import contig_links
    from services.signal_evidence import signal_header, record_keeps_signal
    from utils.chrom import resolve_reference_name

    dataset_id, dataset = _dataset(state, dataset_id)
    if dataset is None:
        raise SvRequestError(f"Dataset '{dataset_id}' not found", 404)
    if getattr(dataset, "data_type", None) != "bam":
        raise SvRequestError("SV events need a BAM dataset")
    for path in dataset.paths:
        if checkpoint_fn is not None:
            checkpoint_fn()
        bam = get_bam_handle(path)
        if bam is None:
            raise OSError(f"Failed to open BAM file: {path}")
        actual = resolve_reference_name(chrom, bam.references, getattr(state, "chrom_map", None) or {},
                                        links=contig_links(state, path=path))
        if actual is None:
            continue
        provenance = signal_header(bam.header)
        from services.graph_lift import lift_hidden_predicate
        hidden = lift_hidden_predicate(bam.header)  # an unrepaired lift's ex-supplementaries, as the read track
        from services.sv_molecules import molecule_bundles
        def eligible(read):
            if checkpoint_fn is not None:
                checkpoint_fn()
            if read.is_unmapped or read.is_secondary:
                return None
            if hidden is not None and hidden(read):
                return None
            return record_keeps_signal(read, provenance)
        # Closed here, on this thread, however the read stops (a cancelled job, a budget check): a half-read fetch
        # iterator kept alive by the exception's traceback and finalized on another thread stranded the BAM's
        # reader lock, and every later read of that BAM on another worker waited for ever.
        from contextlib import closing
        with closing(bam.fetch(actual, max(0, int(start)), int(end))) as records, \
                closing(molecule_bundles(records, eligible)) as bundles:
            for bundle in bundles:
                if checkpoint_fn is not None:
                    checkpoint_fn()
                for read in bundle:
                    yield (read, actual, path, bam) if with_handle else (read, actual)


def allele_floor(length: int) -> int:
    """The same evidence floor as summaries and the lens."""
    return sv_extraction_floor(length)


def _compact_record(read, file_chrom: str, floor: int, reference=None) -> dict:
    return {
        "id": read.query_name,
        "reference_start": int(read.reference_start),
        "reference_end": int(read.reference_end),
        "sv": extract_sv_events(read, floor, reference=reference) or [],
        "duplicate": bool(read.is_duplicate),
        "qcfail": bool(getattr(read, "is_qcfail", False)),
        # A primary without footprint calls (bam_tags.read_has_footprint_calls): Min footprints hides its molecule
        # unless "All reads, including uncalled" (sv_evidence.call_rule_keeps; supplementaries follow the primary).
        "uncalled": not read.is_supplementary and not read_has_footprint_calls(read),
        # Its footprint calls (bam_tags.record_footprint_count), for Min footprints' threshold on the primaries.
        "fp_calls": None if read.is_supplementary else record_footprint_count(read),
        # And their qualities, for a footprint-quality gate (None: no quality bytes, every call counts).
        "fp_quals": None if read.is_supplementary else record_footprint_qualities(read),
        # A legacy record the loader drops when no call reaches the footprint quality (B-H4), at any threshold.
        "legacy_q_gated": (not read.is_supplementary) and record_is_legacy_quality_gated(read),
        "file_chrom": file_chrom,
        **alignment_evidence(read),
    }


def classify_compact(entries, *, t: str, ref: int, length: int, margin: int = SV_SPAN_MARGIN,
                     include_duplicates: bool = False, include_qcfail: bool = False, include_putative: bool = True, include_ambiguous: bool = False, include_conflicting: bool = False, conflict_options=None, targets=None, target_end=None,
                     hide_uncalled=None) -> dict:
    """``classify_records`` over compact entries (``_compact_record``); each
    entry's ``record`` is the entry itself (or what ``item`` carried).
    ``hide_uncalled``: Min footprints' uncalled-read rule on the primaries (None: as the request asked)."""
    from services.sv_evidence import call_rule_keeps, resolve_hide_uncalled
    hide_uncalled = resolve_hide_uncalled(hide_uncalled)
    entries = list(entries)
    # Duplicate and QC-fail eligibility belong to each source file. Merge QNAME calls
    # only after this decision, matching native BAM spooling and select_cohort.
    def molecule(c):
        return (c.get('_key', (None,))[0], c['id'])
    primaries = {molecule(c) for c, _ in entries if not c.get('supplementary')}
    kept_primaries = {molecule(c) for c, _ in entries if not c.get('supplementary') and (include_duplicates or not c.get('duplicate')) and (include_qcfail or not c.get('qcfail'))
                      and call_rule_keeps(c, hide_uncalled)}
    return classify_molecules(
        ((compact, item) for compact, item in entries if (include_duplicates or not compact.get('duplicate')) and (include_qcfail or not compact.get('qcfail'))
         and call_rule_keeps(compact, hide_uncalled)
         and (molecule(compact) not in primaries or molecule(compact) in kept_primaries)),
        t=t, ref=ref, length=length, margin=margin, include_putative=include_putative, include_ambiguous=include_ambiguous, include_conflicting=include_conflicting, conflict_options=conflict_options, targets=targets, target_end=target_end)


def classify_records(records, *, t: str, ref: int, length: int, margin: int = SV_SPAN_MARGIN,
                     include_duplicates: bool = False, include_qcfail: bool = False, include_putative: bool = True, include_ambiguous: bool = False, include_conflicting: bool = False, conflict_options=None, reference=None,
                     molecule_groups=None, dataset_id: Optional[str] = None, paths: Optional[list[str]] = None) -> dict:
    """Every primary record as carrier (0), reference (1) or not informative
    (2) for one SV: ``{name: {'allele', 'evidence', 'record'}}``. A name seen
    twice (merged files) keeps its most informative call. The allele split
    and plugin packs' insertion views classify through here, so their carrier
    sets are the same reads.

    ``records``: (pysam record, file chromosome, ...) tuples; each tuple is
    kept in ``record``."""
    import hashlib
    floor = allele_floor(length)
    from services.sv_alleles import reference_session
    reference = reference_session(reference)  # one resolved FASTA handle for every record
    compact_entries = []
    items_list = []
    occ_by_path: dict[str, dict[str, int]] = {}
    for item in records:
        read, file_chrom = item[0], item[1]
        src_path = item[2] if len(item) > 2 else None
        entry = _compact_record(read, file_chrom, floor, reference=reference)
        if src_path is not None:
            serialize = getattr(read, 'to_string', None)
            sha = hashlib.sha256(serialize().encode('utf-8')).hexdigest() if callable(serialize) else None
            occ = 0
            if sha is not None:
                p_occ = occ_by_path.setdefault(src_path, {})
                occ = p_occ.get(sha, 0)
                p_occ[sha] = occ + 1
            entry = {**entry, '_path': src_path, '_key': (src_path, read.query_name, int(read.reference_start), int(read.flag)),
                     **({'_sha': sha, '_occ': occ} if sha is not None else {})}
        compact_entries.append(entry)
        items_list.append(item)
    if molecule_groups:
        from types import SimpleNamespace
        all_paths = list(paths) if paths is not None else list(dict.fromkeys(
            e['_path'] for e in compact_entries if e.get('_path')
        ))
        ds_stub = SimpleNamespace(id=dataset_id or 'dataset', paths=all_paths, molecule_groups=molecule_groups)
        compact_entries = _attach_qualified_sv_identities(compact_entries, ds_stub, molecule_groups_override=molecule_groups)
    return classify_compact(zip(compact_entries, items_list), t=t, ref=ref, length=length, margin=margin,
                            include_duplicates=include_duplicates, include_qcfail=include_qcfail, include_putative=include_putative, include_ambiguous=include_ambiguous, include_conflicting=include_conflicting, conflict_options=conflict_options)


# ---------------------------------------------------------------------------
# The split's scan of the view, cached: a deep view (24k PacBio reads over
# 150 kb) takes ~10 s to read from the BAM, and a split is refreshed on every
# pan. The scan keeps each record's bounds and SV events (not its calls), per
# dataset, chromosome and event floor, with exact region/cohort ownership.
# Variants and splits share these tiles, never their policy-specific calls.

# Compatibility names for embedding clients; both APIs use this provider.
from services.sv_evidence import SCAN_CACHE as _SCAN_CACHE, SCAN_LOCK as _SCAN_LOCK


def _path_stamps(paths) -> Optional[tuple]:
    stamps = []
    for path in paths:
        try:
            st = os.stat(path)
        except OSError:
            return None  # remote or missing: never cached
        stamps.append((path, st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_ino))
    return tuple(stamps)


def _scan(state, dataset_id: str, chrom: str, start: int, end: int, floor: int, checkpoint_fn=None) -> list[dict]:
    import time
    from services.background_work import checkpoint
    from services.reconstruction_budget import DEFAULT_LIMITS, RESERVATIONS, ResourceResult
    deadline = time.monotonic() + DEFAULT_LIMITS.deadline_s
    def check():
        (checkpoint_fn or checkpoint)()
        if time.monotonic() >= deadline:
            raise ResourceResult('budget_exceeded', 'native_scan_deadline', seconds=DEFAULT_LIMITS.deadline_s)
    # Raw molecule spooling plus retained compact records share the numerical
    # process budget. Cache hits allocate no second extraction reservation.
    size = DEFAULT_LIMITS.job_bytes
    RESERVATIONS.acquire(size, False, deadline, check)
    try:
        return _scan_records(state, dataset_id, chrom, start, end, floor, check)
    finally:
        RESERVATIONS.release(size, False)


def _scan_records(state, dataset_id, chrom, start, end, floor, check):
    import hashlib
    from services.sv_alleles import reference_session
    reference = reference_session(getattr(state, 'fasta', None) or getattr(state, 'fasta_path', None))
    out = []
    from services import sv_evidence
    from services.reconstruction_budget import ResourceResult
    retained = 0
    occurrences_by_path: dict[str, dict[str, int]] = {}
    for read, file_chrom, path, _bam in _bam_records(state, dataset_id, chrom, start, end, with_handle=True, checkpoint_fn=check):
        check()
        if len(out) >= sv_evidence.SCAN_MAX_RECORDS:
            raise ResourceResult('budget_exceeded', 'native_scan_records', max_records=sv_evidence.SCAN_MAX_RECORDS)
        serialize = getattr(read, 'to_string', None)
        sha = hashlib.sha256(serialize().encode('utf-8')).hexdigest() if callable(serialize) else None
        occ = 0
        if sha is not None:
            path_occ = occurrences_by_path.setdefault(path, {})
            occ = path_occ.get(sha, 0)
            path_occ[sha] = occ + 1
        # All sequence-free geometry inputs participate in reuse identity.
        # A reference-normalized record additionally retains its complete SAM
        # digest so sequence-distinct records with identical CIGAR cannot merge.
        key = (path, read.query_name, int(read.reference_start), int(read.flag), read.cigarstring,
               int(read.mapping_quality), int(read.query_length), read.get_tag('SA') if read.has_tag('SA') else None)
        if reference is not None and sha is not None:
            key += (sha,)
        entry = sv_evidence.reusable_record(key)
        if entry is None:
            entry = _compact_record(read, file_chrom, floor, reference=reference)
            entry['_key'] = key
            # A primary's DAF strand: a strand panel's molecules (3.1.4 merge Codex #5); supplementaries follow it.
            from services.read_strand import record_strand
            entry['_strand'] = None if read.is_supplementary else record_strand(read)
            entry['_scan_bytes'] = sv_evidence.compact_bytes(entry, floor,
                reusable=getattr(state, 'fasta', None) is None and not getattr(state, 'fasta_path', None))
        if sha is not None:
            entry = {**entry, '_sha': sha, '_occ': occ, '_path': path, '_tile_key': (path, sha, occ)}
        retained += entry['_scan_bytes']
        if retained > sv_evidence.SCAN_MAX_BYTES:
            raise ResourceResult('budget_exceeded', 'native_scan_bytes', max_bytes=sv_evidence.SCAN_MAX_BYTES)
        out.append(entry)
    return out


def _attach_qualified_sv_identities(entries: list[dict], dataset, *, molecule_groups_override=None) -> list[dict]:
    """Attach fresh declared-source-library ``alignment-record:v1`` analysis_ids and canonical
    ``library_id`` labels dynamically from ``dataset.molecule_groups`` (or an explicit request
    snapshot override) so multi-library SV scope matching, geometry envelopes, and SNP-SV linkage
    share one consistent provenance identity (Round 38 H7 / Round 41 H5 & H8)."""
    from collections.abc import Mapping
    from pathlib import Path
    raw_mg = (
        getattr(dataset, 'molecule_groups', None) if dataset is not None else None
    ) if molecule_groups_override is None else molecule_groups_override
    if isinstance(raw_mg, Mapping):
        labels = dict(raw_mg)
    elif isinstance(raw_mg, (list, tuple)) and all(isinstance(x, (list, tuple)) and len(x) == 2 for x in raw_mg):
        labels = dict(raw_mg)
    else:
        labels = {}
    if not labels or not entries:
        return entries
    groups = {
        str(Path(p).expanduser().resolve()): labels.get(p) or f'{dataset.id}#{i}'
        for i, p in enumerate(dataset.paths)
    }
    if len(set(groups.values())) < 2:
        return entries
    from services.differences.calls import MoleculeId
    from services.differences.identity import content_id
    out = []
    for entry in entries:
        src_path = entry.get('_path') or (entry.get('_key', (None,))[0])
        sha = entry.get('_sha')
        if src_path and sha:
            lib = groups.get(str(Path(src_path).expanduser().resolve()))
            if lib is not None:
                mol = MoleculeId('declared_source_library', lib, entry['id'])
                aid = content_id('alignment-record:v1', [mol.key, sha, int(entry.get('_occ', 0))])
                out.append({**entry, 'analysis_id': aid, 'library_id': lib, 'declared_library_id': lib})
                continue
        out.append(entry)
    return out


def scan_view(state, dataset_id: str, chrom: str, start: int, end: int, floor: int, *,
              cancelled=None, molecule_groups_override=None,
              include_duplicates: Optional[bool] = None, include_qcfail: Optional[bool] = None,
              hide_uncalled: Optional[bool] = None, quality_window: Optional[tuple] = None,
              spanning: bool = False) -> list[dict]:
    """Compact entries of the dataset's primary records overlapping ``[start, end)``."""
    dataset_id, dataset = _dataset(state, dataset_id)
    from services.analysis_query import quality_filter_surviving_read_ids
    from services.sv_evidence import scan_region, select_cohort, ScanCancelled
    from services.background_work import checkpoint
    import time
    from services.reconstruction_budget import DEFAULT_LIMITS, ResourceResult
    deadline = time.monotonic() + DEFAULT_LIMITS.deadline_s
    def check():
        checkpoint()
        if cancelled is not None and cancelled():
            raise ScanCancelled()
        if time.monotonic() >= deadline:
            raise ResourceResult('budget_exceeded', 'native_scan_deadline', seconds=DEFAULT_LIMITS.deadline_s)
    scanner = lambda *args: _scan(*args, checkpoint_fn=check)
    stamps = _path_stamps(getattr(dataset, "paths", None) or []) if dataset is not None else None
    entries = scan_region(state, dataset, dataset_id, chrom, start, end, floor,
                          stamps=stamps, scanner=scanner, check=check)
    eff_mg = molecule_groups_override if molecule_groups_override is not None else _SV_MG_OVERRIDE.get()
    entries = _attach_qualified_sv_identities(entries, dataset, molecule_groups_override=eff_mg)
    read_ids = getattr(state, '_variant_read_ids', None)
    read_scope = getattr(state, '_variant_read_scope', None)
    if read_scope is None and not getattr(state, '_variant_notebook_snapshot', False):
        from services.analysis_query import notebook_read_filters
        nb_ids = notebook_read_filters().get(dataset_id)
        if nb_ids is not None:
            from services.read_selection import compile_scope_predicate, validate_scope_dict
            eff = {'filter_groups': [[str(x) for x in nb_ids if x]]}
            if read_ids is not None:
                eff['read_ids'] = list(read_ids)
            read_scope = compile_scope_predicate(validate_scope_dict(eff))
            read_ids = None
    out = _drop_terminal_gap_molecules(
        select_cohort(
            entries,
            read_ids=read_ids,
            read_scope=read_scope,
        ),
        state, dataset_id, chrom, start, end,
    )
    hidden = getattr(state, '_variant_hidden_ids', None)
    # (the reads hidden with Hide read, a molecule with its primary: Codex audit 63 G4 #3)
    out = [c for c in out if c['id'] not in hidden] if hidden else out
    mol = lambda c: ((c.get('_key') or (None,))[0], c['id'])  # noqa: E731
    strand = getattr(state, '_variant_strand', None)
    if strand and out:
        if any('_strand' in c for c in out):
            # A DAF panel's strand: the molecules whose primary is of it, per source file (3.1.4 merge Codex #5).
            keep = {mol(c) for c in out if c.get('_strand') == strand}
            out = [c for c in out if mol(c) in keep]
        else:
            out = _filter_molecules_by_daf_strand(out, state, dataset_id, chrom, start, end, strand)
    q0, q1 = quality_window if quality_window is not None else (int(start), int(end))
    surviving = quality_filter_surviving_read_ids(
        state, dataset_id, chrom, q0, q1,
        include_duplicates=include_duplicates, include_qcfail=include_qcfail,
        hide_uncalled=hide_uncalled,
        spanning=bool(spanning),
        read_ids=getattr(state, '_variant_read_ids', None),
        exclude_read_ids=hidden,
        strand=strand,
    )
    if surviving is not None:
        keep_mols = {mol(c) for c in out if not c.get('supplementary') and surviving.allows_entry(c)}
        out = [c for c in out if mol(c) in keep_mols]
    return out


_REAL_SCAN_VIEW = scan_view


def _filter_molecules_by_daf_strand(entries, state, dataset_id, chrom, start, end, strand: str):
    """Filter compact SV entries to molecules whose primary BAM record matches DAF strand ('CT'/'GA').

    A molecule's supplementaries follow its primary, keyed by ``(path, query_name)`` (matching
    ``_drop_terminal_gap_molecules``; Round 44 H8).
    """
    from services.bam_handles import get_bam_handle
    from services.plasmid_reconcile import contig_links
    from services.read_strand import record_strand
    from utils.chrom import resolve_reference_name

    _, dataset = _dataset(state, dataset_id)
    if dataset is None or getattr(dataset, "data_type", None) != "bam":
        return entries
    wanted_names = {c["id"] for c in entries}
    kept_molecules: set[tuple[Optional[str], str]] = set()
    kept_names: set[str] = set()
    for path in dataset.paths:
        bam = get_bam_handle(path)
        if bam is None:
            continue
        actual = resolve_reference_name(chrom, bam.references, getattr(state, "chrom_map", None) or {},
                                        links=contig_links(state, path=path))
        if actual is None:
            continue
        for read in bam.fetch(actual, max(0, int(start)), max(int(end), int(start) + 1)):
            if read.is_unmapped or read.is_secondary or read.is_supplementary:
                continue
            qname = read.query_name
            if qname not in wanted_names:
                continue
            if record_strand(read) == strand:
                kept_molecules.add((path, qname))
                kept_names.add(qname)
    return [
        c for c in entries
        if ((((c.get("_key") or (None,))[0], c["id"]) in kept_molecules)
            if c.get("_key") else (c["id"] in kept_names))
    ]


def _drop_terminal_gap_molecules(entries, state, dataset_id, chrom, start, end, max_terminal_gap=None):
    """``entries`` without the molecules whose primary record the read track hides for a terminal gap (Hide terminal
    gaps / Max gap; None: the request's, off outside a request): the read loader's own decision over the window
    (signal_bam_input.terminal_gap_rejected), the molecule's supplementaries following its primary as for the
    uncalled-read rule (select_cohort). The scan cache keeps every record; this runs per request."""
    if max_terminal_gap is None:
        from services.signal_evidence import given_max_terminal_gap
        max_terminal_gap = given_max_terminal_gap()
    gap = max(0, int(max_terminal_gap or 0))
    if gap <= 0 or not entries:
        return entries
    from services.signal_bam_input import terminal_gap_rejected
    from services.signal_evidence import request_min_fp_quality
    gone_by_path: dict = {}
    def gone(path, file_chrom):
        if path not in gone_by_path:
            # (Primary records: name, flag, start and end name one; the decision's key also holds the CIGAR.)
            gone_by_path[path] = {k[:4] for k in terminal_gap_rejected(
                path, file_chrom, max(0, int(start)), max(int(end), int(start) + 1), gap,
                min_fp_quality=request_min_fp_quality())}
        return gone_by_path[path]
    hidden = set()
    for c in entries:
        key = c.get('_key')
        if c.get('supplementary') or not key:
            continue
        path, flag = key[0], int(key[3])
        if (c['id'], flag, int(c['reference_start']), int(c['reference_end'])) in gone(path, c.get('file_chrom') or chrom):
            hidden.add((path, c['id']))
    if not hidden:
        return entries
    return [c for c in entries if ((c.get('_key') or (None,))[0], c['id']) not in hidden]


def sv_split_payload(state, *, dataset_id: str, chrom: str, start: int, end: int, t: str, ref: int,
                     length: int, margin: Optional[int] = None, include_duplicates: bool = False, include_qcfail: bool = False,
                     include_putative: bool = True, include_ambiguous: bool = False, include_conflicting: bool = False, conflict_options=None, target_end=None, payload_version=1, allele_target=None,
                     hide_uncalled=None, spanning=None, quality_window=None,
                     molecule_groups_override=None, include_molecule_meta: bool = False) -> dict:
    """Every primary read in ``[start, end)`` as carrier (0), reference (1) or
    not informative (2) for the SV ``t``/``ref``/``length`` (an insertion's
    clipped reads are carriers: sv_events.carrier_evidence). ``hide_uncalled``: Min footprints'
    uncalled-read rule (None: as the request asked, default hide). ``spanning``: a view ``(start, end)``: only
    molecules whose primary spans it (Spanning reads only, judged on the displayed view; Codex audit 63 G3 #10). Off
    by default: callers reading a padded window (the carrier façade, associations) never judge Spanning on it."""
    from services.sv_evidence import resolve_hide_uncalled
    hide_uncalled = resolve_hide_uncalled(hide_uncalled)
    if payload_version not in (1, 2):
        raise SvRequestError("payload_version must be 1 or 2")
    if allele_target is not None and payload_version != 2:
        raise SvRequestError("allele_target requires payload_version 2")
    if t not in ("D", "I"):
        raise SvRequestError("t must be 'D' or 'I'")
    if int(end) <= int(start):
        raise SvRequestError("empty region")
    length = int(length)
    ref = int(ref)
    if ref < 0 or (target_end is not None and target_end < ref):
        raise SvRequestError("invalid target reference span")
    if length <= 0:
        raise SvRequestError("len must be positive")
    margin = SV_SPAN_MARGIN if margin is None else max(0, int(margin))
    from services.query_params import resolve_dataset_id
    dataset_id = resolve_dataset_id(state, dataset_id)
    from services import fiberhmm_variant_layers as fvl
    # (Callers with a state stub, e.g. the Differences adapters, have no dataset registry: native path.)
    dataset = state.get_dataset(dataset_id) if dataset_id and callable(getattr(state, "get_dataset", None)) else None
    if dataset is not None and fvl.has_layer(dataset, fvl.SV_LAYER):
        # (the same contract as the BAM path: the evidence policy, read scope, Spanning view and the evidence
        # levels and kinds the carrier façade reads; Codex audit 63 G4 #17)
        return fvl.sv_split_payload(state, dataset, chrom=chrom, start=int(start), end=int(end), t=t, ref=ref,
                                    length=length, margin=margin, include_duplicates=include_duplicates,
                                    include_qcfail=include_qcfail, include_putative=include_putative,
                                    include_ambiguous=include_ambiguous, include_conflicting=include_conflicting,
                                    conflict_options=conflict_options, target_end=target_end, spanning=spanning)
    # Freeze canonical molecule_groups once for both SV scan and optional sequence enrichment (Round 41 H8 + M1).
    from services.variants_endpoint import _canonical_molecule_groups
    from services.sv_evidence import select_cohort
    mg_snapshot = (
        _canonical_molecule_groups(getattr(dataset, "molecule_groups", None))
        if molecule_groups_override is None
        else _canonical_molecule_groups(molecule_groups_override)
    )
    with _using_sv_mg_override(mg_snapshot if dataset is not None else None):
        if scan_view is _REAL_SCAN_VIEW:
            entries = scan_view(state, dataset_id, chrom, int(start), int(end), allele_floor(length),
                                include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                                hide_uncalled=hide_uncalled, quality_window=quality_window or spanning or (int(start), int(end)),
                                spanning=bool(spanning is not None))
        else:
            entries = scan_view(state, dataset_id, chrom, int(start), int(end), allele_floor(length))
    # Apply visibility/call-rule policy ONCE so classification, geometry membership, and sequence
    # enrichment all see the exact same eligible evidence population (Round 43 H7).
    eligible_entries = select_cohort(
        entries,
        include_duplicates=include_duplicates,
        include_qcfail=include_qcfail,
        hide_uncalled=hide_uncalled,
    )
    if spanning:
        vs, ve = (int(spanning[0]), int(spanning[1]))
        mol = lambda c: (c.get('library_id') or c.get('_path') or c.get('_key', (None,))[0], c["id"])  # noqa: E731
        spans = {mol(c) for c in eligible_entries if not c.get("supplementary")
                 and c["reference_start"] <= vs and c["reference_end"] >= ve}
        eligible_entries = [c for c in eligible_entries if mol(c) in spans]
    by_name = classify_compact(((c, c) for c in eligible_entries), t=t, ref=ref, length=length,
                               margin=margin, include_duplicates=include_duplicates, include_qcfail=include_qcfail, include_putative=include_putative, include_ambiguous=include_ambiguous, include_conflicting=include_conflicting, conflict_options=conflict_options,
                               target_end=target_end, hide_uncalled=hide_uncalled)
    assignments: dict[str, int] = {}
    evidence_levels: dict[str, Optional[str]] = {}
    evidence_reasons: dict[str, str] = {}
    molecule_assignments: dict[str, int] = {}
    molecule_rows: dict[str, list[str]] = {}
    molecule_evidence_levels: dict[str, Optional[str]] = {}
    counts = [0, 0, 0]
    by_kind = {"cigar": 0, "sa": 0, "clip": 0}
    for name, entry in by_name.items():
        allele = entry["allele"]
        ev = entry.get("evidence") or {}
        counts[allele] += 1
        molecule_assignments[name] = allele
        molecule_evidence_levels[name] = ev.get("level")
        if allele == 0:
            by_kind[ev["kind"]] += 1
        # Assign every displayed primary alignment of this physical molecule to the molecule's
        # reconciled call while keeping counts strictly per physical molecule (Round 42 H3).
        row_keys = [name]
        for bcall in (entry.get("evidence_bundle") or ()):
            bread = bcall.get("read") or {}
            if not bread.get("supplementary"):
                rk = bread.get("analysis_id") or bread.get("id")
                if rk and rk not in row_keys:
                    row_keys.append(rk)
        molecule_rows[name] = row_keys
        for rk in row_keys:
            assignments[rk] = allele
            evidence_levels[rk] = ev.get("level")
            if ev.get("reason"):
                evidence_reasons[rk] = ev["reason"]
    payload = {
        "assignments": assignments,
        "counts": counts,
        "carriers_by": by_kind,
        "evidence_counts": {level: sum((entry['evidence'] or {}).get('level') == level for entry in by_name.values())
                            for level in ('confirmed', 'putative', 'conflicting', 'ambiguous')},
        "evidence_levels": evidence_levels,
        "evidence_reasons": evidence_reasons,
        # each read's evidence kind (another allele: 'other'), so the carrier façade tells another allele from no
        # coverage (Codex audit 63 D-22)
        "evidence_kinds": {rk: (entry["evidence"] or {}).get("kind")
                           for name, entry in by_name.items()
                           if (entry["evidence"] or {}).get("kind")
                           for rk in molecule_rows.get(name, [name])},
        "include_conflicting": include_conflicting,
        "include_putative": include_putative, "include_ambiguous": include_ambiguous,
        "label": allele_label(t, ref, length, chrom),
        "margin": margin,
        "groups": ["carriers", "reference", "not informative"],
    }
    if include_molecule_meta:
        payload["_molecule_assignments"] = molecule_assignments
        payload["_molecule_rows"] = molecule_rows
        payload["_molecule_evidence_levels"] = molecule_evidence_levels
    if payload_version == 2:
        from services.differences.native import native_geometry_envelope
        from services.sv_conflicts import normalize_conflict_options
        payload["differences"] = native_geometry_envelope(
            by_name, eligible_entries, dataset_id=dataset_id, chrom=chrom, start=start, end=end,
            t=t, ref=ref, length=length, target_end=target_end, include_duplicates=include_duplicates,
            policy={"include_duplicates": include_duplicates, "include_putative": include_putative,
                    "include_ambiguous": include_ambiguous, "include_conflicting": include_conflicting,
                    "conflict_options": normalize_conflict_options(conflict_options)})
        if allele_target is not None:
            from services.differences.enrichment import enrich_native
            payload["differences"]["enrichment"] = enrich_native(
                state, payload["differences"], dataset_id=dataset_id, chrom=chrom, ref=ref,
                target_end=target_end if target_end is not None else ref + length if t == "D" else ref,
                specification=allele_target, include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                molecule_groups_override=mg_snapshot)
    return payload


def sv_insert_seq_payload(state, *, dataset_id: str, chrom: str, ref: int, read_id: str, q: int,
                          length: int, analysis_id: Optional[str] = None,
                          include_duplicates: bool = False, include_qcfail: bool = False,
                          source_path: Optional[str] = None, record_sha256: Optional[str] = None,
                          view: Optional[tuple] = None) -> dict:
    """Inserted source pieces at ``q``; length selects the displayed allele.

    A merged/minimized allele can have a different size from its original I
    pieces. The response length counts the returned bases, excluding M bridges.
    When declared source libraries exist, ``analysis_id`` selects the exact
    alignment record and ambiguous legacy lookups across libraries are rejected
    (Round 41 H7). Candidates are validated against the active read/quality
    policy and optional source-file / alignment digest so copied bases never
    come from a filtered-out or different-file record sharing the same QNAME.
    """
    import hashlib
    from collections.abc import Mapping
    from pathlib import Path
    from services.analysis_query import _norm_library_path, quality_filter_surviving_read_ids
    from services.bam_tags import record_passes_call_rule
    from services.compact_read_loader import gap_record_key
    from services.signal_bam_input import window_gap_rejected
    from services.signal_evidence import request_spanning
    q = int(q)
    length = int(length)
    if q < 0 or length <= 0 or length > 1_000_000:
        raise SvRequestError("bad query interval")
    if state is not None and callable(getattr(state, "get_dataset", None)):
        _, dataset = _dataset(state, dataset_id)
    else:
        dataset = None
    raw_mg = getattr(dataset, "molecule_groups", None) if dataset is not None else None
    if isinstance(raw_mg, Mapping):
        lib_labels = dict(raw_mg)
    elif isinstance(raw_mg, (list, tuple)) and all(isinstance(x, (list, tuple)) and len(x) == 2 for x in raw_mg):
        lib_labels = dict(raw_mg)
    else:
        lib_labels = {}
    lib_groups: dict[str, str] = {}
    if lib_labels and dataset is not None:
        cand_groups = {
            str(Path(p).expanduser().resolve()): lib_labels.get(p) or f"{dataset.id}#{i}"
            for i, p in enumerate(dataset.paths)
        }
        if len(set(cand_groups.values())) >= 2:
            lib_groups = cand_groups
    if lib_groups:
        from services.differences.calls import MoleculeId
        from services.differences.identity import content_id

    view_span = (int(view[0]), int(view[1])) if view is not None and len(view) == 2 and int(view[1]) > int(view[0]) else None
    spanning_view = view_span if view_span is not None and request_spanning() else None
    q0, q1 = view_span if view_span is not None else (max(0, int(ref) - 1), int(ref) + 1)
    surviving = quality_filter_surviving_read_ids(
        state, dataset_id, chrom, q0, q1,
        include_duplicates=include_duplicates, include_qcfail=include_qcfail,
        spanning=bool(spanning_view is not None),
    )
    want_lib = _norm_library_path(source_path) if source_path else None
    want_sha = str(record_sha256) if record_sha256 else None
    gap_gone: dict = {}
    base = _SEGMENT_SUFFIX.sub("", read_id)
    exact, by_base = [], []
    all_fetched: list[tuple] = []
    occ_by_path: dict[str, dict[str, int]] = {}
    for item in _bam_records(state, dataset_id, chrom, max(0, int(ref) - 1), int(ref) + 1, with_handle=True):
        if len(item) >= 3:
            read, actual, path = item[0], item[1], item[2]
        else:
            read, actual, path = item[0], item[1], None
        rec_aid = None
        rec_lib = None
        rec_sha = None
        if (lib_groups and path) or want_sha is not None:
            serialize = getattr(read, "to_string", None)
            if callable(serialize):
                rec_sha = hashlib.sha256(serialize().encode("utf-8")).hexdigest()
        if lib_groups and path and rec_sha is not None:
            path_occ = occ_by_path.setdefault(path, {})
            occ = path_occ.get(rec_sha, 0)
            path_occ[rec_sha] = occ + 1
            rec_lib = lib_groups.get(str(Path(path).expanduser().resolve()))
            if rec_lib is not None:
                mol = MoleculeId("declared_source_library", rec_lib, read.query_name)
                rec_aid = content_id("alignment-record:v1", [mol.key, rec_sha, occ])
        if getattr(read, "is_duplicate", False) and not include_duplicates:
            continue
        if getattr(read, "is_qcfail", False) and not include_qcfail:
            continue
        if path is not None:
            if not record_passes_call_rule(read):
                continue
            if spanning_view is not None and (read.reference_start > spanning_view[0] or (read.reference_end or 0) < spanning_view[1]):
                continue
            if (path, actual) not in gap_gone:
                gap_gone[(path, actual)] = window_gap_rejected(path, actual, q0, q1)
            if gap_gone[(path, actual)] and gap_record_key(read) in gap_gone[(path, actual)]:
                continue
            if want_lib is not None and _norm_library_path(path) != want_lib:
                continue
        if surviving is not None and not surviving.allows_record(read, path):
            continue
        if want_sha is not None and rec_sha != want_sha:
            continue
        all_fetched.append((read, path, rec_aid, rec_lib))
        if analysis_id:
            if rec_aid == analysis_id:
                exact.append((read, path, rec_lib))
            continue
        if read.query_name == read_id:
            exact.append((read, path, rec_lib))
        elif base != read_id and read.query_name == base:
            by_base.append((read, path, rec_lib))
    # The exact name first (a QNAME may itself end in _N); then the record
    # that has this insertion, so a name shared across files resolves right.
    candidates = exact or by_base

    lookup = {}
    from services.sv_alleles import reference_session
    fasta = reference_session(getattr(state, 'fasta', None))
    def events_for(read):
        if id(read) not in lookup:
            # Older raw glyphs remain addressable after allele minimization.
            lookup[id(read)] = (extract_sv_events(read, SV_MIN_LEN_LOWEST, reference=fasta) or [])
            lookup[id(read)] += extract_sv_events(read, SV_MIN_LEN_LOWEST) or []
        return lookup[id(read)]

    target_ref = int(ref)

    def _event_matches_insertion(ev: dict) -> bool:
        if ev.get("t") != "I" or ev.get("q") != q:
            return False
        raw_pieces = ev.get("raw_pieces")
        raw_i_len = sum(int(p["len"]) for p in raw_pieces if p.get("t") == "I") if raw_pieces else None
        len_ok = (
            ev.get("len") == length
            or ev.get("inserted_len") == length
            or (raw_i_len is not None and raw_i_len == length)
        )
        if not len_ok:
            return False
        u = ev.get("uncertainty")
        ref_ok = (
            ev.get("ref") == target_ref
            or ev.get("raw_ref") == target_ref
            or (isinstance(u, (tuple, list)) and len(u) == 2 and int(u[0]) <= target_ref <= int(u[1]))
        )
        return ref_ok

    def has_insertion(read) -> bool:
        return any(e.get("t") == "I" and e.get("q") == q for e in events_for(read))

    def has_exact_insertion(read) -> bool:
        return any(_event_matches_insertion(e) for e in events_for(read))

    if analysis_id:
        # Strict qualified lookup (Round 42 H1 / Round 43 H2):
        # 1. The requested analysis_id must exist in this dataset window (never fall back to
        #    another library's supplementary when analysis_id is unmatched).
        # 2. The insertion event must verify (q, len, ref) — never return an arbitrary query slice.
        if not candidates:
            raise SvRequestError(f"Alignment '{analysis_id}' not found at {chrom}:{target_ref + 1}", 404)
        matching = [(read, path) for read, path, _lib in candidates if has_exact_insertion(read)]
        if not matching:
            matched_mols = {(lib, read.query_name) for read, _path, lib in candidates if lib is not None}
            if matched_mols:
                matching = [
                    (read, path) for read, path, _aid, lib in all_fetched
                    if getattr(read, "is_supplementary", False)
                    and lib is not None
                    and (lib, read.query_name) in matched_mols
                    and has_exact_insertion(read)
                ]
        if not matching:
            raise SvRequestError(f"Insertion not found on alignment '{analysis_id}' at {chrom}:{target_ref + 1}", 404)
    else:
        matching = [(read, path) for read, path, _lib in candidates if has_insertion(read)] or [(read, path) for read, path, _lib in candidates]
    resolved_payloads: list[tuple[Optional[str], dict]] = []
    for read, path in matching:
        seq = read.query_sequence or ""
        event = next((ev for ev in events_for(read)
                      if ev.get('t') == 'I' and ev['q'] == q and ev['len'] == length and ev.get('raw_pieces')
                      and (not analysis_id or _event_matches_insertion(ev))), None)
        if event is not None:
            pieces = [p for p in event['raw_pieces'] if p['t'] == 'I']
            if any(p['q'] < 0 or p['q'] + p['len'] > len(seq) for p in pieces):
                continue
            inserted = ''.join(seq[p['q']:p['q'] + p['len']] for p in pieces)
            if len(inserted) > 1_000_000:
                raise SvRequestError('inserted sequence exceeds the export limit')
            if inserted:
                resolved_payloads.append((path, {'read_id': read.query_name, 'q': q, 'len': len(inserted), 'seq': inserted,
                                                 'strand': '-' if read.is_reverse else '+'}))
                continue
        if analysis_id:
            exact_ev = next((ev for ev in events_for(read) if _event_matches_insertion(ev)), None)
            if exact_ev is None:
                continue
        if q + length > len(seq):
            continue
        resolved_payloads.append((path, {"read_id": read.query_name, "q": q, "len": length, "seq": seq[q:q + length],
                                         "strand": "-" if read.is_reverse else "+"}))
    if resolved_payloads:
        if lib_groups and len(resolved_payloads) > 1:
            distinct_seqs = {(pl["seq"], pl["strand"]) for _, pl in resolved_payloads}
            if analysis_id:
                if len(distinct_seqs) >= 2:
                    raise SvRequestError("Ambiguous supplementary insertion sequence for alignment; supply event source_analysis_id", 409)
            else:
                distinct_libs = {lib_groups.get(str(Path(p).expanduser().resolve())) for p, _ in resolved_payloads if p}
                if len(distinct_libs) >= 2 and len(distinct_seqs) >= 2:
                    raise SvRequestError("Ambiguous read identity across declared source libraries; supply analysis_id", 409)
        return resolved_payloads[0][1]
    if candidates:
        raise SvRequestError("query interval outside the read")
    raise SvRequestError(f"Read '{analysis_id or read_id}' not found at {chrom}:{int(ref) + 1}", 404)
