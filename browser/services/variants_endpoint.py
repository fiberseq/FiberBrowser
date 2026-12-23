"""SNPs and SNP combinations in a view: the Variants panel's endpoints.

``snps_payload`` scans the dataset's BAM over the view (services/snp_scan.py)
and calls SNPs; ``alleles_payload`` groups the view's reads by their alleles
at chosen SNPs (or by HP tag). Both read the BAM records directly (bases and
CIGAR, not the display cache) and share one cache entry per (dataset, view,
read filters, file identity): the pileup, and the per-read allele matrix for
the scan's candidates, so changing the MAF/depth thresholds or the SNPs of a
combination re-uses the reads already read.
"""
from __future__ import annotations

from services.bam_handles import closing_iter as closing
import threading
import time
from typing import Callable, Iterator, Optional

import numpy as np

from services import snp_scan
from services.bam_tags import record_passes_call_rule
from services.signal_evidence import body_hide_uncalled, body_min_footprints

MAX_SPAN = 300_000
from services.byte_cache import shared_cache
_CACHE = shared_cache('profiles')
_LOCK = threading.Lock()


class VariantsRequestError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class VariantsCancelled(RuntimeError):
    """The client went away mid-scan: nothing is cached."""


def _dataset(state, dataset_id: str):
    from services.query_params import resolve_dataset_id
    from services.lift.capability import require
    dataset_id = resolve_dataset_id(state, dataset_id)
    dataset = state.get_dataset(dataset_id) if dataset_id else None
    require(dataset, "variants")
    if dataset is None:
        raise VariantsRequestError(f"Dataset '{dataset_id}' not found", 404)
    if getattr(dataset, "data_type", None) != "bam":
        raise VariantsRequestError("SNP discovery needs a BAM dataset (its bases)")
    return dataset


def _variant_layer_dataset(state, body: dict, layer: str):
    """The bigBed dataset whose FiberHMM ``var`` / ``sv`` layer answers this request, or None
    (services/fiberhmm_variant_layers.py)."""
    from services import fiberhmm_variant_layers as fvl
    dataset = state.get_dataset(str(body.get("dataset_id") or "")) if body.get("dataset_id") else None
    return dataset if dataset is not None and fvl.has_layer(dataset, layer) else None


def _from_variant_layer(fn, state, body: dict, layer: str):
    from services import fiberhmm_variant_layers as fvl
    dataset = _variant_layer_dataset(state, body, layer)
    if dataset is None:
        return None
    try:
        return fn(state, dataset, body)
    except fvl.VariantLayerError as exc:
        raise VariantsRequestError(str(exc), exc.status) from None


# FiberHMM var / sv layers (services/fiberhmm_variant_layers.py): what they don't do yet.
VARIANT_LAYER_NEEDS_BAM = ("Combining SNPs with SVs, and SV–SNP linkage, need the BAM for now: with the FiberHMM "
                           "var / sv layers, group by the SNPs or by the SVs.")


def _refuse_mixed_on_variant_layers(state, body: dict) -> None:
    from services import fiberhmm_variant_layers as fvl
    if _variant_layer_dataset(state, body, fvl.VAR_LAYER) or _variant_layer_dataset(state, body, fvl.SV_LAYER):
        raise VariantsRequestError(VARIANT_LAYER_NEEDS_BAM, 409)


def _dataset_or_layers(state, body: dict):
    """The request's BAM dataset, or a bigBed dataset whose FiberHMM var / sv layers answer it."""
    from services import fiberhmm_variant_layers as fvl
    layered = _variant_layer_dataset(state, body, fvl.SV_LAYER) or _variant_layer_dataset(state, body, fvl.VAR_LAYER)
    return layered if layered is not None else _dataset(state, body.get("dataset_id"))


def _scoped_state(state, body):
    from copy import copy
    import json
    from services.analysis_query import notebook_read_filters
    from services.panel_genomes import for_datasets
    from services.read_selection import compile_scope_predicate, validate_scope_dict
    # Resolve and classify before panel scoping, cache lookup or BAM-only validation.
    dataset = _dataset_or_layers(state, body)
    scoped = copy(for_datasets(state, [dataset.id]))
    # The reads hidden with Hide read (a request's own list; Genotype's per-dataset hidden_reads), left out before any
    # scan, grouping or counting (merge audit 63 Codex 32 r3 #3; 3.2.1 G4 #3).
    hidden = body.get("hidden_read_ids")
    if hidden is not None and (not isinstance(hidden, list) or not all(isinstance(x, str) for x in hidden)):
        raise VariantsRequestError("hidden_read_ids must be a list of read names")
    scoped._variant_hidden_ids = frozenset(hidden) if hidden else None
    raw_scope = {}
    for k in ("read_ids", "exact_read_ids", "filter_groups", "exclude_read_ids", "union_scopes"):
        if k in body and body[k] is not None:
            raw_scope[k] = body[k]
    # Independently enforce any active server-side notebook restriction for this dataset (Round 38 H6).
    nb_ids = notebook_read_filters().get(dataset.id)
    if nb_ids is not None:
        raw_fg = list(raw_scope.get("filter_groups") or ())
        raw_fg.append([str(x) for x in nb_ids if x])
        raw_scope["filter_groups"] = raw_fg
    if raw_scope:
        try:
            validated = validate_scope_dict(raw_scope)
        except ValueError as exc:
            raise VariantsRequestError(str(exc)) from None
        scoped._variant_read_scope = compile_scope_predicate(validated)
        # Keep the serialized scope cache key separate from legacy _variant_read_ids so
        # SV cohort filtering never performs substring checks on JSON text (Round 37 H3).
        scoped._variant_read_scope_key = json.dumps(validated, sort_keys=True)
        scoped._variant_read_ids = None
    else:
        scoped._variant_read_scope = None
        scoped._variant_read_scope_key = None
        scoped._variant_read_ids = None
    # A DAF panel's strand (CT / GA): only its records are scanned, grouped, listed or linked, as its read track shows
    # only them (3.1.4 merge Codex #5 / Round 44 H8).
    from services.read_strand import normalize_strand
    try:
        scoped._variant_strand = normalize_strand(body.get("strand"))
    except ValueError as exc:
        raise VariantsRequestError(str(exc), 400) from None
    # Mark that this request explicitly captured the notebook read filter snapshot (even when unrestricted)
    # so downstream SV helpers do not re-read live notebook filters mid-request (Round 41 H8).
    scoped._variant_notebook_snapshot = True
    return scoped


def _canonical_molecule_groups(raw_mg) -> tuple[tuple[str, str], ...]:
    """Canonical immutable snapshot of declared molecule_groups (Round 41 H8)."""
    from collections.abc import Mapping
    if not raw_mg:
        return ()
    if isinstance(raw_mg, Mapping):
        return tuple(sorted((str(k), str(v)) for k, v in raw_mg.items()))
    if isinstance(raw_mg, (list, tuple)):
        pairs = []
        for item in raw_mg:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                pairs.append((str(item[0]), str(item[1])))
        return tuple(sorted(pairs))
    return ()


def _request_min_fp_quality() -> int:
    from services.signal_evidence import request_min_fp_quality
    return request_min_fp_quality()


def _request_max_terminal_gap() -> int:
    from services.signal_evidence import request_max_terminal_gap
    return request_max_terminal_gap()


def _request_spanning() -> bool:
    from services.signal_evidence import request_spanning
    return request_spanning()


def _records(state, dataset, chrom: str, start: int, end: int, hide_uncalled=None, min_footprints=None,
             min_fp_quality=None, spanning=None, max_terminal_gap=None, *,
             molecule_groups_override=None, include_duplicates=None, include_qcfail=None,
             quality_window=None) -> Iterator:
    """The view's records for the SNP scan and allele reads: the panel's signal, uncalled-read and workspace
    quality-filter rules (bam_tags.record_passes_call_rule, analysis_query.quality_filter_surviving_read_ids;
    None: as the request asked; QC-fail and duplicates are the scan's own options)."""
    from pathlib import Path
    import hashlib
    from services.analysis_query import quality_filter_surviving_read_ids
    from services.bam_handles import get_bam_handle
    from services.signal_evidence import record_keeps_signal, signal_header
    from services.plasmid_reconcile import contig_links
    from utils.chrom import resolve_reference_name

    ids = getattr(state, "_variant_read_ids", None)
    read_scope = getattr(state, "_variant_read_scope", None)
    hidden_ids = getattr(state, "_variant_hidden_ids", None)
    strand = getattr(state, "_variant_strand", None)
    q_start, q_end = quality_window if quality_window is not None else (int(start), int(end))
    surviving = quality_filter_surviving_read_ids(
        state,
        getattr(dataset, "id", None),
        chrom,
        q_start,
        q_end,
        include_duplicates=include_duplicates,
        include_qcfail=include_qcfail,
        hide_uncalled=hide_uncalled,
        min_footprints=min_footprints,
        min_fp_quality=min_fp_quality,
        spanning=bool(spanning),
        max_terminal_gap=max_terminal_gap,
        read_ids=ids,
        exclude_read_ids=hidden_ids,
        strand=strand,
    )
    if surviving is not None and not surviving:
        return
    # Multi-library native BAM datasets disambiguate colliding QNAMEs via declared_source_library
    # alignment-record:v1 identities (matching differences/native.qualified_display_rows; Round 37 M6 / Round 38 H8).
    from collections.abc import Mapping
    raw_mg = getattr(dataset, "molecule_groups", None) if molecule_groups_override is None else molecule_groups_override
    if isinstance(raw_mg, Mapping):
        lib_labels = dict(raw_mg)
    elif isinstance(raw_mg, (list, tuple)) and all(isinstance(x, (list, tuple)) and len(x) == 2 for x in raw_mg):
        lib_labels = dict(raw_mg)
    else:
        lib_labels = {}
    lib_groups: dict[str, str] = {}
    if lib_labels:
        cand_groups = {
            str(Path(p).expanduser().resolve()): lib_labels.get(p) or f"{dataset.id}#{i}"
            for i, p in enumerate(dataset.paths)
        }
        if len(set(cand_groups.values())) >= 2:
            lib_groups = cand_groups
    if lib_groups:
        from services.differences.calls import MoleculeId
        from services.differences.identity import content_id

    for path in dataset.paths:
        bam = get_bam_handle(path)
        if bam is None:
            raise OSError(f"Failed to open BAM file: {path}")
        actual = resolve_reference_name(chrom, bam.references, getattr(state, "chrom_map", None) or {},
                                        links=contig_links(state, path=path))
        if actual is None:
            continue
        from services.read_strand import record_strand
        from services.read_selection import read_matches_compiled_scope
        provenance = signal_header(bam.header)
        from services.graph_lift import lift_hidden_predicate
        hidden = lift_hidden_predicate(bam.header)  # an unrepaired lift's ex-supplementaries, as the read track
        # Hide terminal gaps / Max gap (None: the request's), decided by the read loader over the view.
        from services.compact_read_loader import gap_record_key
        from services.signal_bam_input import terminal_gap_rejected
        from services.signal_evidence import request_max_terminal_gap
        from services.signal_evidence import request_min_fp_quality
        gone = terminal_gap_rejected(path, actual, max(0, int(start)), int(end),
                                     request_max_terminal_gap() if max_terminal_gap is None else max_terminal_gap,
                                     min_fp_quality=request_min_fp_quality() if min_fp_quality is None
                                     else min_fp_quality)
        lib_name = lib_groups.get(str(Path(path).expanduser().resolve())) if lib_groups else None
        occurrences: dict[str, int] = {}
        # Closed here, on this thread, however the read stops (as sv_endpoint._bam_records): a half-read fetch
        # iterator finalized on another thread strands the BAM's reader lock.
        with closing(bam.fetch(actual, max(0, int(start)), int(end))) as fetched:
            for read in fetched:
                if ids is not None and read.query_name not in ids:
                    continue
                if hidden_ids and read.query_name in hidden_ids:
                    continue
                if strand is not None and record_strand(read) != strand:
                    continue
                if surviving is not None and not surviving.allows_record(read, path):
                    continue
                qual_id: Optional[str] = None
                mol_key: Optional[str] = None
                if lib_name is not None:
                    serialize = getattr(read, "to_string", None)
                    if callable(serialize):
                        sha = hashlib.sha256(serialize().encode("utf-8")).hexdigest()
                        occ = occurrences.get(sha, 0)
                        occurrences[sha] = occ + 1
                        mol = MoleculeId("declared_source_library", lib_name, read.query_name)
                        mol_key = mol.key
                        qual_id = content_id("alignment-record:v1", [mol.key, sha, occ])
                if read_scope is not None:
                    candidate = {"id": read.query_name, "analysis_id": qual_id} if qual_id is not None else read.query_name
                    if not read_matches_compiled_scope(candidate, read_scope):
                        continue
                if (record_keeps_signal(read, provenance)
                        and (not gone or gap_record_key(read) not in gone)
                        and (hidden is None or not hidden(read))
                        and record_passes_call_rule(read, hide_uncalled, min_footprints, min_fp_quality)
                        and (not spanning or (read.reference_start <= int(start) and (read.reference_end or 0) >= int(end)))):
                    yield (read, qual_id, mol_key) if qual_id is not None else read


def _reference(state, chrom: str, start: int, end: int) -> Optional[np.ndarray]:
    fasta = getattr(state, "fasta", None)
    if fasta is None:
        return None
    try:
        refs = list(fasta.references)
    except Exception:
        return None
    alt = chrom[3:] if chrom.startswith("chr") else "chr" + chrom
    name = chrom if chrom in refs else alt if alt in refs else None
    if name is None:
        try:
            from utils.chrom import resolve_reference_name
            name = resolve_reference_name(chrom, refs, getattr(state, "chrom_map", None) or {})
        except Exception:
            name = None
    if name is None:
        return None
    try:
        seq = fasta.fetch(name, int(start), int(end))
    except Exception:
        return None
    if len(seq) != end - start:
        return None
    return snp_scan.encode(seq)


def _stamps(paths) -> Optional[tuple]:
    from services.sv_endpoint import _path_stamps
    return _path_stamps(paths)


def _chemistry(dataset) -> Optional[str]:
    from services.chemistry_metadata import dataset_consensus_chemistry
    chem = dataset_consensus_chemistry(dataset)
    if not chem:
        meta = getattr(dataset, "chemistry_metadata", None) or {}
        chem = meta.get("chemistry")
    return chem


def _int(value, default: int, lo: int, hi: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def _float(value, default: float, lo: float, hi: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = default
    if v != v:
        v = default
    return max(lo, min(hi, v))


def scan_params(body: dict) -> dict:
    mode = str(body.get("mode") or "auto").lower()
    if mode not in ("auto", "daf", "basecall"):
        raise VariantsRequestError("mode must be auto, daf or basecall")
    raw_strand = body.get("strand")
    strand = None
    if raw_strand is not None:
        from services.read_strand import normalize_strand
        try:
            strand = normalize_strand(str(raw_strand))
        except ValueError as exc:
            raise VariantsRequestError(str(exc), 400) from None
    return {
        "min_maf": _float(body.get("min_maf"), 0.1, 0.0, 0.5),
        "min_depth": _int(body.get("min_depth"), 20, 1, 1_000_000),
        "both_strands": bool(body.get("both_strands", True)),
        "min_bq": _int(body.get("min_bq"), 20, 0, 93),
        "min_mapq": _int(body.get("min_mapq"), 0, 0, 255),
        "max_indel": _int(body.get("max_indel"), 30, 1, 1000),
        "mode": mode,
        "include_duplicates": bool(body.get("include_duplicates", False)),
        "include_qcfail": bool(body.get("include_qcfail", False)),
        # Min footprints' uncalled-read rule (body, else min_footprints -1, else the query; default hide).
        "hide_uncalled": body_hide_uncalled(body),
        # Min footprints' threshold (body, else the query; default 5), and the request's footprint quality and
        # Spanning reads only: part of the scan's identity.
        "min_footprints": body_min_footprints(body),
        "min_fp_quality": _request_min_fp_quality(),
        "spanning": _request_spanning(),
        # Insertion calls (audit 63 D-26; today's defaults): the share of an insertion's reads that must agree on its
        # bases for them to be named, and how a read whose inserted bases are not known is read ("length": by its
        # length; "other": another allele).
        "inserted_min_fraction": _float(body.get("inserted_min_fraction"), snp_scan.INSERTED_MIN_FRACTION, 0.0, 1.0),
        "unknown_read_bases": _choice(body.get("unknown_read_bases"), snp_scan.UNKNOWN_READ_BASES,
                                      snp_scan.UNKNOWN_READ_BASES_CHOICES, "unknown_read_bases"),
        # Off its default only (default scan identities unchanged); _records applies the request's otherwise.
        **({} if _request_max_terminal_gap() == 500 else {"max_terminal_gap": _request_max_terminal_gap()}),
        **({} if not strand else {"strand": strand}),
    }


def _choice(value, default: str, choices, name: str) -> str:
    if value is None or value == "":
        return default
    v = str(value).lower()
    if v not in choices:
        raise VariantsRequestError(f"{name} must be one of: {', '.join(choices)}")
    return v


def _region(body: dict) -> tuple[str, int, int]:
    chrom = str(body.get("chrom") or "")
    if not chrom:
        raise VariantsRequestError("missing chrom")
    try:
        start, end = int(body.get("start")), int(body.get("end"))
    except (TypeError, ValueError):
        raise VariantsRequestError("start and end must be integers") from None
    start = max(0, start)
    if end <= start:
        raise VariantsRequestError("end must be after start")
    if end - start > MAX_SPAN:
        raise VariantsRequestError(f"Zoom in to {MAX_SPAN // 1000} kb or less to find SNPs "
                                   f"(the view is {(end - start) / 1000:.0f} kb)", 413)
    return chrom, start, end


def _entry(state, dataset_id: str, chrom: str, start: int, end: int, params: dict,
           cancelled: Optional[Callable[[], bool]]) -> dict:
    """The cached pileup of a view (read once per view and read filters)."""
    dataset = _dataset(state, dataset_id)
    stamps = _stamps(dataset.paths)
    # Snapshot declared molecule_groups once as immutable sorted (path, label) pairs before building
    # the cache key and scanning records, and verify it did not change mid-scan before caching (Round 41 H8).
    mg_snapshot = _canonical_molecule_groups(getattr(dataset, "molecule_groups", None))
    mol_groups_key = mg_snapshot or None
    key = _entry_key(state, dataset_id, chrom, start, end, params, stamps) + (mol_groups_key,)
    with _LOCK:
        hit = _CACHE.get(key) if stamps is not None else None
        if hit is not None:
            _CACHE.move_to_end(key)
            hit["hits"] = hit.get("hits", 0) + 1
            return hit
    t0 = time.perf_counter()
    ref = _reference(state, chrom, start, end)
    # The records are closed on this thread when the pileup stops part-way (an error, a cancel): see _records.
    with closing(_records(state, dataset, chrom, start, end, params["hide_uncalled"], params.get("min_footprints"),
                          params.get("min_fp_quality"), params.get("spanning"), params.get("max_terminal_gap"),
                          molecule_groups_override=mg_snapshot,
                          include_duplicates=params["include_duplicates"],
                          include_qcfail=params["include_qcfail"])) as records:
        pile = snp_scan.pileup(records, chrom, start, end, ref=ref,
                               min_bq=params["min_bq"], min_mapq=params["min_mapq"], max_indel=params["max_indel"],
                               include_duplicates=params["include_duplicates"], include_qcfail=params["include_qcfail"], cancelled=cancelled)
    if pile.cancelled:
        raise VariantsCancelled()
    entry = {"key": key, "pile": pile, "dataset": dataset, "chemistry": _chemistry(dataset),
             "mg_snapshot": mg_snapshot,
             "mol_groups_key": mol_groups_key,
             "elapsed": time.perf_counter() - t0, "hits": 0, "matrix": None, "matrix_ids": None, "lock": threading.Lock()}
    cur_mg = _canonical_molecule_groups(getattr(dataset, "molecule_groups", None))
    if stamps is not None and cur_mg == mg_snapshot:
        with _LOCK:
            _CACHE[key] = entry
            _CACHE.move_to_end(key)
    return entry


def _entry_key(state, dataset_id: str, chrom: str, start: int, end: int, params: dict, stamps) -> tuple:
    fasta_name = getattr(getattr(state, "fasta", None), "filename", None)
    if isinstance(fasta_name, bytes):
        fasta_name = fasta_name.decode("utf-8", "replace")
    # The reference's identity: its path and, for a local file, its size and mtime (a reload of new content).
    fasta_id = (str(fasta_name), _stamps([fasta_name]) if fasta_name else None)
    from services.read_policy import workspace_read_settings_key
    from services.signal_evidence import signal_filter_key
    return (dataset_id, chrom, start, end, params["min_bq"], params["min_mapq"], params["max_indel"],
            params["include_duplicates"], params["include_qcfail"], stamps, str(fasta_id),
            getattr(state, "_variant_read_scope_key", getattr(state, "_variant_read_ids", None)),
            getattr(state, "_variant_hidden_ids", None), signal_filter_key(state),
            params["hide_uncalled"], params.get("min_footprints"), params.get("min_fp_quality"), params.get("spanning"),
            params.get("max_terminal_gap"), params.get("strand") or getattr(state, "_variant_strand", None),
            workspace_read_settings_key(state))


def peek_entry(state, dataset_id: str, chrom: str, start: int, end: int, params: dict) -> Optional[dict]:
    """The cached pileup of exactly this view, else of a cached view on the same files and read filters that
    contains it; None when there is none. Never reads the BAM (Variants › Find shows cached scans only)."""
    from services.read_quality_filters import active_quality_filters, quality_filters_require_full_projection
    dataset = _dataset(state, dataset_id)
    stamps = _stamps(dataset.paths)
    if stamps is None:
        return None
    mol_groups_key = _canonical_molecule_groups(getattr(dataset, "molecule_groups", None)) or None
    key = _entry_key(state, dataset_id, chrom, start, end, params, stamps) + (mol_groups_key,)
    narrow_sensitive = bool(params.get("spanning")) or quality_filters_require_full_projection(active_quality_filters(state))
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            return hit
        if narrow_sensitive:
            return None
        for other, entry in list(_CACHE.items()):
            if (isinstance(other, tuple) and len(other) == len(key) and other[:2] == key[:2]
                    and other[2] <= start and end <= other[3] and other[4:] == key[4:]):
                return entry
    return None


def _called(entry: dict, params: dict) -> dict:
    pile = entry["pile"]
    mode = params["mode"]
    if mode == "auto":
        mode = snp_scan.detect_mode(pile, entry["chemistry"])
    return snp_scan.call_snps(pile, min_maf=params["min_maf"], min_depth=params["min_depth"],
                              both_strands=params["both_strands"], mode=mode,
                              inserted_min_fraction=params.get("inserted_min_fraction", snp_scan.INSERTED_MIN_FRACTION))


def scan_key(dataset_id: str, chrom: str, start: int, end: int, params: dict, identity=None) -> str:
    """The scan's identity for the client: view, settings and (a digest of) the files' and reference's identity."""
    import hashlib
    digest = hashlib.sha1(repr(identity).encode()).hexdigest()[:10]
    return "|".join(str(x) for x in (dataset_id, chrom, start, end, params["min_maf"], params["min_depth"],
                                     params["both_strands"], params["min_bq"], params["min_mapq"],
                                     params["max_indel"], params["mode"], params["include_duplicates"], params["include_qcfail"],
                                     *(() if params.get("hide_uncalled", True) else ("uncalled-shown",)),
                                     *(() if params.get("min_footprints", 5) == 5 else (f"min-footprints-{params['min_footprints']}",)),
                                     *(() if not params.get("min_fp_quality") else (f"fp-quality-{params['min_fp_quality']}",)),
                                     *(() if not params.get("spanning") else ("spanning",)),
                                     *(() if params.get("inserted_min_fraction", snp_scan.INSERTED_MIN_FRACTION) == snp_scan.INSERTED_MIN_FRACTION
                                       else (f"inserted-{params['inserted_min_fraction']}",)),
                                     *(() if params.get("unknown_read_bases", snp_scan.UNKNOWN_READ_BASES) == snp_scan.UNKNOWN_READ_BASES
                                       else (f"unknown-bases-{params['unknown_read_bases']}",)),
                                     *(() if params.get("max_terminal_gap", 500) == 500
                                       else (f"max-gap-{params['max_terminal_gap']}",)),
                                     *(() if not params.get("strand")
                                       else (f"strand-{params['strand']}",)), digest))


def snps_payload(state, body: dict, cancelled: Optional[Callable[[], bool]] = None) -> dict:
    from services import fiberhmm_variant_layers as fvl
    layered = _from_variant_layer(fvl.snps_payload, state, body, fvl.VAR_LAYER)
    if layered is not None:
        return layered
    state = _scoped_state(state, body)
    dataset_id = _dataset(state, body.get("dataset_id")).id
    chrom, start, end = _region(body)
    params = scan_params(body)
    t0 = time.perf_counter()
    entry = _entry(state, dataset_id, chrom, start, end, params, cancelled)
    called = _called(entry, params)
    pile = entry["pile"]
    hp = {k: v for k, v in pile.hp.items() if k != "untagged"}
    return {
        "scan_key": scan_key(dataset_id, chrom, start, end, params, entry["key"]),
        "dataset_id": dataset_id, "region": {"chrom": chrom, "start": start, "end": end},
        "params": params, "mode": called["mode"], "chemistry": entry["chemistry"],
        "reference": "fasta" if pile.ref is not None else "none",
        "n_reads": pile.n_reads, "median_depth": called["median_depth"], "fixed": called["fixed"],
        "snps": called["snps"],
        "directions": {"CT": pile.directions.get(snp_scan.DIR_CT, 0), "GA": pile.directions.get(snp_scan.DIR_GA, 0),
                       "none": pile.directions.get(snp_scan.DIR_NONE, 0)},
        "hp": {"tagged": sum(hp.values()), "values": hp, "untagged": pile.hp.get("untagged", 0)},
        "daf_policy": snp_scan.DAF_POLICY,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
        "cached": entry["hits"] > 0,
    }


def _matrix(state, entry: dict, candidates: list[dict], params: dict,
            cancelled: Optional[Callable[[], bool]]) -> snp_scan.AlleleMatrix:
    """Per-read alleles for ``candidates`` (the cached matrix when it has them all)."""
    ids = [c["id"] for c in candidates]
    pile = entry["pile"]
    # DAF reads compare an insertion's bases by conversion class (a deaminated C reads as T): the matrix depends on the
    # mode, which the pileup's cache key does not hold, so a matrix is reused only for the same mode.
    daf = daf_mode(params, pile, entry["chemistry"])
    urb = params.get("unknown_read_bases", snp_scan.UNKNOWN_READ_BASES)
    with entry["lock"]:
        # (reused only for the same mode and unknown-bases rule: neither is in the pileup's key, D-26)
        have = (entry.get("matrix_ids") if entry.get("matrix_daf", False) == daf
                and entry.get("matrix_urb", snp_scan.UNKNOWN_READ_BASES) == urb else None)
        if have is not None and set(ids) <= set(have):
            return entry["matrix"]
        # Keep the columns already read (a later request may want them again).
        if have is not None:
            known = set(ids)
            candidates = list(candidates) + [c for c in entry["matrix_cands"] if c["id"] not in known]
            ids = [c["id"] for c in candidates]
    if pile.reads is not None:
        # The reads' differences from the reference, kept by the scan: no second pass over the BAM.
        matrix = snp_scan.alleles_from_pileup(pile, candidates, unknown_read_bases=urb, daf=daf)
    else:
        mg_override = entry.get("mg_snapshot", ())
        with closing(_records(state, entry["dataset"], pile.chrom, pile.start, pile.end, params["hide_uncalled"],
                              params.get("min_footprints"), params.get("min_fp_quality"), params.get("spanning"),
                              params.get("max_terminal_gap"),
                              molecule_groups_override=mg_override,
                              include_duplicates=params["include_duplicates"],
                              include_qcfail=params["include_qcfail"])) as records:
            matrix = snp_scan.read_alleles(records, pile.chrom, pile.start, pile.end, candidates,
                                           min_bq=params["min_bq"], min_mapq=params["min_mapq"],
                                           include_duplicates=params["include_duplicates"], include_qcfail=params["include_qcfail"], cancelled=cancelled,
                                           unknown_read_bases=urb, daf=daf)
        if matrix.cancelled:
            raise VariantsCancelled()
    cur_mg = _canonical_molecule_groups(getattr(entry["dataset"], "molecule_groups", None))
    if cur_mg == entry.get("mg_snapshot", ()):
        with entry["lock"]:
            entry["matrix"], entry["matrix_ids"], entry["matrix_cands"], entry["matrix_daf"] = matrix, ids, list(candidates), daf
            entry["matrix_urb"] = urb
        with _LOCK:
            if _CACHE.get(entry['key']) is entry:
                _CACHE[entry['key']] = entry  # Re-account the additional matrix allocation.
    return matrix


def daf_mode(params: dict, pile=None, chemistry: Optional[str] = None) -> bool:
    """Whether reads are DAF data (an insertion's bases then compare by conversion class): the scan's mode when set,
    else (auto) the scan's rule (``snp_scan.detect_mode``: declared chemistry, else the reads' conversion directions);
    without a pileup, declared chemistry only."""
    mode = params.get("mode") or "auto"
    if mode != "auto":
        return mode == "daf"
    if pile is not None:
        return snp_scan.detect_mode(pile, chemistry) == "daf"
    chem = (chemistry or "").lower()
    return chem in ("ddda", "dddb")


def dataset_daf_mode(state, dataset, chrom: str, start: int, end: int, params: dict) -> bool:
    """``daf_mode`` for a dataset's view without scanning it: the scan's mode when set, else a cached scan's pileup of
    this view (the alleles engine's rule), else the dataset's declared chemistry."""
    if (params.get("mode") or "auto") != "auto":
        return params["mode"] == "daf"
    chem = _chemistry(dataset)
    try:
        entry = peek_entry(state, getattr(dataset, "id", None), chrom, int(start), int(end), params)
    except Exception:  # noqa: BLE001 - no cached scan: declared chemistry only
        entry = None
    return daf_mode(params, entry["pile"] if entry else None, chem)


def _columns(entry: dict, matrix: snp_scan.AlleleMatrix, candidates: list[dict]) -> list[dict]:
    """The candidate behind each matrix column: this request's call where there is one (its flags), else the one the
    column was read for."""
    by_id = {c["id"]: c for c in candidates}
    read_for = {c["id"]: c for c in entry.get("matrix_cands") or []}
    return [by_id.get(sid) or read_for.get(sid) or {"id": sid, "kind": k, "alleles": ["?", "?"], "pos": p, "depth": 0,
                                                    "passes": False}
            for sid, k, p in zip(matrix.ids, matrix.kinds, matrix.positions)]


def alleles_payload(state, body: dict, cancelled: Optional[Callable[[], bool]] = None) -> dict:
    """Group the view's reads by allele (one SNP), by allele combination (several), or by HP tag."""
    from services import fiberhmm_variant_layers as fvl
    if not body.get("svs") and body.get("source") != "lift_hap":
        layered = _from_variant_layer(fvl.alleles_payload, state, body, fvl.VAR_LAYER)
        if layered is not None:
            return layered
    elif body.get("svs") and body.get("snps"):
        _refuse_mixed_on_variant_layers(state, body)  # SNPs + SVs together: not from the layers yet
    if body.get("source") == "lift_hap":
        from services.query_params import resolve_dataset_id
        from services.lift.capability import is_lifted
        did = resolve_dataset_id(state, body.get("dataset_id"))
        ds = state.get_dataset(did)
        if not is_lifted(ds):
            raise VariantsRequestError("Haplotype grouping requires a live-lift dataset")
        chrom, start, end = _region(body)
        labels = list(ds.live_lift.labels().values())
        return dict(dataset_id=did, region=dict(chrom=chrom, start=start, end=end), source="lift_hap",
                    mode="lift_hap", assignments={}, n_reads=0, covering=0, threshold=0, distinct=len(labels),
                    groups=[dict(id=i, key=label, label=label, alleles=[label], count=0, kind="combo") for i, label in enumerate(labels)],
                    phase=None, tags=None, snps=[], scan_key=ds.live_lift.key())
    state = _scoped_state(state, body)
    dataset_id = _dataset_or_layers(state, body).id
    chrom, start, end = _region(body)
    params = scan_params(body)
    svs = body.get("svs")
    if svs and not (isinstance(body.get("snps"), list) and body.get("snps")):
        # SVs only: no SNP scan of the view (a deep capture's pileup takes long), just the SV calls.
        return _genotype_payload(state, body, None, None, None, None, {}, [], svs, dataset_id, chrom, start, end,
                                 params, cancelled)
    entry = _entry(state, dataset_id, chrom, start, end, params, cancelled)
    called = _called(entry, params)
    candidates = called["snps"]
    source = str(body.get("source") or "snps")
    matrix = _matrix(state, entry, candidates, params, cancelled)
    # The matrix may carry more columns (an earlier, looser scan): index by id.
    col_of = {sid: j for j, sid in enumerate(matrix.ids)}
    by_id = {c["id"]: c for c in candidates}
    mcands = _columns(entry, matrix, candidates)
    if source == "hp":
        result = snp_scan.hp_groups(matrix)
        _expand_molecule_assignments(result, getattr(matrix, "molecule_aliases", None))
        result["tags"] = None
        return _finish(result, dataset_id, chrom, start, end, params, called, entry)
    wanted = body.get("snps")
    tags_info = None
    if svs:
        return _genotype_payload(state, body, entry, called, matrix, mcands, col_of, candidates, svs,
                                 dataset_id, chrom, start, end, params, cancelled)
    if wanted == "informative" or wanted is None:
        cols = snp_scan.informative_columns(
            [mcands[col_of[c["id"]]] for c in candidates if c["id"] in col_of], called["median_depth"],
            min_depth_fraction=_float(body.get("min_depth_fraction"), 0.5, 0.0, 1.0),
            include_indels=bool(body.get("include_indels", False)))
        base = [col_of[c["id"]] for c in candidates if c["id"] in col_of]
        cols = [base[k] for k in cols]
        if bool(body.get("collapse_linked", True)) and len(cols) > 1:
            tags, members = snp_scan.ld_tags(matrix, mcands, cols,
                                             r2_min=_float(body.get("r2_min"), 0.8, 0.1, 1.0))
            # Blocks of linked SNPs carry the haplotypes; a lone SNP (private, or noise) would only split them
            # further. Lone SNPs count when fewer than two blocks have several.
            multi = [t for t in tags if len(members[t]) >= 2]
            if len(multi) >= 2 and not body.get("all_tags"):
                tags = multi
            tags_info = [{"tag": mcands[t]["id"], "members": [mcands[m]["id"] for m in members[t]]} for t in tags]
            cols = tags
    else:
        if not isinstance(wanted, list) or not wanted:
            raise VariantsRequestError("snps must be a list of SNP ids or 'informative'")
        missing = [s for s in wanted if s not in col_of]
        if missing:
            # SNPs this scan's thresholds did not call (another dataset's, a session's, a looser scan's): read the
            # alleles there anyway.
            extra = [_parse_snp_id(s, start, end) for s in missing]
            matrix = _matrix(state, entry, candidates + extra, params, cancelled)
            col_of = {sid: j for j, sid in enumerate(matrix.ids)}
            mcands = _columns(entry, matrix, candidates)
        cols = sorted((col_of[s] for s in wanted), key=lambda j: (mcands[j]["pos"], mcands[j]["kind"]))
    max_snps = _int(body.get("max_snps"), 64, 1, 512)
    if len(cols) > max_snps:
        raise VariantsRequestError(f"{len(cols)} SNPs: choose {max_snps} or fewer for a combination", 413)
    if not cols:
        result = {"groups": [], "assignments": {}, "n_reads": len(matrix.names), "covering": 0, "snps": [],
                  "phase": None, "partial_assigned": 0, "threshold": 0, "distinct": 0}
    elif len(cols) == 1 and not body.get("as_combination"):
        result = snp_scan.single_snp_groups(matrix, mcands, cols[0])
    else:
        result = snp_scan.combinations(
            matrix, mcands, cols, partial=bool(body.get("partial", False)),
            min_fraction=_float(body.get("min_fraction"), 0.02, 0.0, 0.5),
            min_reads=_int(body.get("min_reads"), 3, 1, 1_000_000),
            auto_phase=bool(body.get("auto_phase", True)))
    _expand_molecule_assignments(result, getattr(matrix, "molecule_aliases", None))
    result["tags"] = tags_info
    return _finish(result, dataset_id, chrom, start, end, params, called, entry)


def _expand_molecule_assignments(result: dict, molecule_aliases: Optional[dict]) -> None:
    """Expand per-molecule assignments to all displayed duplicate primary alignment IDs without
    changing any physical-molecule counts, thresholds, or frequencies (Round 43 H6)."""
    if not molecule_aliases:
        return
    assignments = result.get("assignments")
    if isinstance(assignments, dict) and assignments:
        expanded = dict(assignments)
        for canon, group_id in assignments.items():
            for alias in molecule_aliases.get(canon) or ():
                expanded.setdefault(alias, group_id)
        result["assignments"] = expanded
    ev_levels = result.get("sv_evidence_levels")
    if isinstance(ev_levels, dict) and ev_levels:
        expanded_ev = dict(ev_levels)
        for canon, level in ev_levels.items():
            for alias in molecule_aliases.get(canon) or ():
                expanded_ev.setdefault(alias, level)
        result["sv_evidence_levels"] = expanded_ev


MAX_GENOTYPE_SVS = 4


def _parse_svs(svs) -> list[dict]:
    if not isinstance(svs, list) or not svs:
        raise VariantsRequestError("svs must be a list of {t, ref, len}")
    if len(svs) > MAX_GENOTYPE_SVS:
        raise VariantsRequestError(f"{len(svs)} SVs: combine {MAX_GENOTYPE_SVS} or fewer", 413)
    out = []
    for sv in svs:
        if not isinstance(sv, dict) or sv.get("t") not in ("D", "I"):
            raise VariantsRequestError("each SV needs t (D or I), ref and len")
        try:
            ref, length = int(sv.get("ref")), int(sv.get("len"))
        except (TypeError, ValueError):
            raise VariantsRequestError("each SV needs integer ref and len") from None
        if length <= 0:
            raise VariantsRequestError("an SV's len must be positive")
        name = str(sv.get("name") or "").strip() or f"{'INS' if sv['t'] == 'I' else 'DEL'} {length:,} bp"
        entry = {"t": sv["t"], "ref": ref, "len": length, "name": name[:40], "id": f"{sv['t']}:{ref}:{length}"}
        if sv.get("end") is not None:
            # An explicit target end (a replacement's span, a deletion's own end): the split's target_end.
            try:
                end = int(sv["end"])
            except (TypeError, ValueError):
                raise VariantsRequestError("an SV's end must be an integer") from None
            if end < ref:
                raise VariantsRequestError("an SV's end is before its ref")
            entry["end"] = end
        out.append(entry)
    return out


def _genotype_payload(state, body, entry, called, matrix, mcands, col_of, candidates, svs, dataset_id, chrom, start,
                      end, params, cancelled) -> dict:
    """Reads grouped by their genotype at 1-4 SVs (carrier / reference / not informative, as the single-SV split
    classifies them, clipped carriers included), with the selected SNPs' alleles if any: ``roo+ · hobo− · jockey+``."""
    from services.sv_endpoint import SvRequestError, sv_split_payload

    parsed = _parse_svs(svs)
    if str(body.get("source") or "snps") == "hp":
        raise VariantsRequestError("HP tags can't be combined with SVs")
    wanted = body.get("snps")
    wanted = wanted if isinstance(wanted, list) else []
    if entry is None:
        from services import fiberhmm_variant_layers as fvl
        if _variant_layer_dataset(state, body, fvl.SV_LAYER) is None:
            ds_sv_only = _dataset(state, dataset_id)
            sv_only_mg = _canonical_molecule_groups(getattr(ds_sv_only, "molecule_groups", None))
        else:
            sv_only_mg = None
        cols, snp_letters, row_of, matrix_names = [], [], {}, []
    else:
        sv_only_mg = entry.get("mg_snapshot", ())
        missing = [s for s in wanted if s not in col_of]
        if missing:
            extra = [_parse_snp_id(s, start, end) for s in missing]
            matrix = _matrix(state, entry, candidates + extra, params, cancelled)
            col_of = {sid: j for j, sid in enumerate(matrix.ids)}
            mcands = _columns(entry, matrix, candidates)
        cols = sorted((col_of[s] for s in wanted), key=lambda j: (mcands[j]["pos"], mcands[j]["kind"]))
        snp_letters = snp_scan.allele_letters(matrix, mcands, cols) if cols else [[] for _ in matrix.names]
        row_of = {name: r for r, name in enumerate(matrix.names)}
        matrix_names = list(matrix.names)
    # Keep voting strictly per physical molecule (1 row per physical molecule) and expand
    # addressable duplicate primary alignment IDs into assignments only after grouping (Round 43 H6).
    alias_by_canon: dict[str, list[str]] = {}
    canon_by_row: dict[str, str] = {}
    matrix_aliases = getattr(matrix, "molecule_aliases", None) if matrix is not None else None
    for m_canon in matrix_names:
        rows_for_m = list(dict.fromkeys([m_canon, *((matrix_aliases or {}).get(m_canon) or ())]))
        alias_by_canon[m_canon] = rows_for_m
        for rk in rows_for_m:
            canon_by_row[rk] = m_canon

    calls, evidence_calls = [], []
    for sv in parsed:
        if cancelled is not None and cancelled():
            raise VariantsCancelled()
        try:
            res = sv_split_payload(state, dataset_id=dataset_id, chrom=chrom, start=start, end=end, t=sv["t"],
                                   ref=sv["ref"], length=sv["len"], **({"target_end": sv["end"]} if sv.get("end") is not None else {}),
                                   include_duplicates=params["include_duplicates"], include_qcfail=params["include_qcfail"],
                                   hide_uncalled=params["hide_uncalled"],
                                   include_putative=bool(body.get("include_putative", True)),
                                   include_ambiguous=bool(body.get("include_ambiguous", False)),
                                   include_conflicting=bool(body.get("include_conflicting", False)), conflict_options=body.get("conflict_options"),
                                   # Spanning reads only on this view, as the SNP reader judges it (G3 #10)
                                   spanning=(start, end) if params.get("spanning") else None,
                                   include_molecule_meta=True,
                                   **({"molecule_groups_override": sv_only_mg} if sv_only_mg is not None else {}))
        except SvRequestError as exc:
            raise VariantsRequestError(str(exc)) from None
        raw_mol_assign = res.get("_molecule_assignments")
        raw_mol_rows = res.get("_molecule_rows")
        raw_mol_ev = res.get("_molecule_evidence_levels")
        if raw_mol_assign is None:
            calls.append(res["assignments"])
            evidence_calls.append(res.get("evidence_levels", {}))
            continue
        mapped_assign: dict[str, int] = {}
        mapped_ev: dict[str, Optional[str]] = {}
        for s_canon, allele in raw_mol_assign.items():
            s_rows = list(dict.fromkeys([s_canon, *((raw_mol_rows or {}).get(s_canon) or ())]))
            canon = next((canon_by_row[rk] for rk in s_rows if rk in canon_by_row), s_canon)
            merged = alias_by_canon.setdefault(canon, [canon])
            for rk in s_rows:
                if rk not in merged:
                    merged.append(rk)
                canon_by_row[rk] = canon
            mapped_assign[canon] = allele
            if raw_mol_ev and raw_mol_ev.get(s_canon) is not None:
                mapped_ev[canon] = raw_mol_ev[s_canon]
        calls.append(mapped_assign)
        evidence_calls.append(mapped_ev)
    names = list(dict.fromkeys([*matrix_names, *(n for c in calls for n in c)]))
    letters = []
    for name in names:
        r = row_of.get(name)
        row = list(snp_letters[r]) if r is not None else [None] * len(cols)
        for c in calls:
            a = c.get(name, 2)
            row.append("+" if a == 0 else "-" if a == 1 else None)
        letters.append(row)
    columns = [{"id": mcands[j]["id"], "name": f"{int(mcands[j]['pos']) + 1:,}", "kind": "snv"} for j in cols]
    columns += [{"id": sv["id"], "name": sv["name"], "kind": "sv"} for sv in parsed]
    result = snp_scan.genotype_groups(names, letters, columns, partial=bool(body.get("partial", False)),
                                      min_fraction=_float(body.get("min_fraction"), 0.02, 0.0, 0.5),
                                      min_reads=_int(body.get("min_reads"), 3, 1, 1_000_000))
    rank = {'confirmed': 0, 'putative': 1, 'conflicting': 2, 'ambiguous': 3}
    evidence_levels = {}
    for name in names:
        levels = [tiers.get(name) for assignments, tiers in zip(calls, evidence_calls)
                  if assignments.get(name) == 0 and tiers.get(name) in rank]
        if levels:
            evidence_levels[name] = max(levels, key=rank.get)
    result['sv_evidence_levels'] = evidence_levels
    result['include_putative'] = bool(body.get('include_putative', True))
    result['include_conflicting'] = bool(body.get('include_conflicting', False))
    result['include_ambiguous'] = bool(body.get('include_ambiguous', False))
    for group in result['groups']:
        levels = [level for name, level in evidence_levels.items() if result['assignments'].get(name) == group['id']]
        counts = {level: levels.count(level) for level in rank}
        group['evidence_counts'] = counts
        if group['kind'] == 'combo' and (counts['putative'] or counts['conflicting'] or counts['ambiguous']):
            group['label'] += f" ({counts['confirmed']} confirmed, {counts['putative']} putative, {counts['conflicting']} conflicting, {counts['ambiguous']} ambiguous carriers)"
    _expand_molecule_assignments(result, alias_by_canon)
    result["tags"] = None
    if entry is None:
        result.update({"dataset_id": dataset_id, "region": {"chrom": chrom, "start": start, "end": end},
                       # (with the identity a SNP scan's key has: files, reference, read subset, hidden reads, signal
                       # filters and read rules; no pileup is built for it. Codex 321 r1 #12)
                       "scan_key": scan_key(dataset_id, chrom, start, end, params,
                                            _entry_key(state, dataset_id, chrom, start, end, params,
                                                       _stamps(_dataset_or_layers(state, body).paths))), "mode": "sv"})
        return result
    return _finish(result, dataset_id, chrom, start, end, params, called, entry)


def _parse_snp_id(sid: str, start: int, end: int) -> dict:
    """A SNP id ("<pos0>:<kind>:<a1>/<a2>", an insertion's with its known bases: "<pos0>:ins:ref/+1:T") as a
    candidate, by the one decoder (variant_identity.parse_snp_id); a 3.2.0 insertion id (no bases) reads every
    insertion of its length. An indel's ``alt`` is its event allele whichever side of the id it is on (Codex audit 63
    D-10: an insertion-major id is ``+1/ref``)."""
    from services.variant_identity import parse_snp_id
    try:
        p = parse_snp_id(sid)
    except ValueError as exc:
        raise VariantsRequestError(str(exc)) from None
    a1, a2 = p["alleles"]
    if p["kind"] == "snv" and not (a1 in "ACGT" and a2 in "ACGT" and len(a1) == len(a2) == 1):
        raise VariantsRequestError(f"not a SNP id: {sid!r}")
    if not (start <= p["pos"] < end):
        raise VariantsRequestError(f"SNP {sid!r} is not in this view", 409)
    length = 0 if p["kind"] == "snv" else p["length"]
    return {"id": sid, "pos": p["pos"], "kind": p["kind"], "alleles": [a1, a2], "ref": None, "depth": 0, "length": length,
            "passes": True, "alt": p["alt"] or a2, **({"inserted": p["inserted"]} if p["inserted"] else {})}


def _finish(result: dict, dataset_id, chrom, start, end, params, called, entry) -> dict:
    result.update({
        "dataset_id": dataset_id, "region": {"chrom": chrom, "start": start, "end": end},
        "scan_key": scan_key(dataset_id, chrom, start, end, params, entry["key"]), "mode": called["mode"],
    })
    return result


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


# ---------------------------------------------------------------------------
# SVs in view, and how an SV's carriers line up with the SNP alleles

def _sv_compact(state, dataset_id, chrom, start, end, floor, include_duplicates, cancelled=None, include_qcfail=False,
                hide_uncalled=None, spanning_view=None, *, molecule_groups_override=None):
    """``spanning_view``: the displayed view (start, end) Spanning reads only is judged on; None never judges it (a
    fetch window is not a view: Codex audit 63 G4 #7)."""
    from services import sv_endpoint
    from services.sv_evidence import select_cohort
    # The provider checks the server cancel scope during collection and spool
    # replay as well as on warm hits. Explicit callers keep their old callback.
    if cancelled is not None and cancelled():
        raise VariantsCancelled()
    from services.sv_evidence import ScanCancelled, resolve_hide_uncalled
    hide = resolve_hide_uncalled(hide_uncalled)
    try:
        with sv_endpoint._using_sv_mg_override(molecule_groups_override):
            compact = sv_endpoint.scan_view(state, dataset_id, chrom, start, end, floor, cancelled=cancelled,
                                            include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                                            hide_uncalled=hide, quality_window=spanning_view or (start, end),
                                            spanning=bool(spanning_view is not None and _request_spanning()))
    except ScanCancelled:
        raise VariantsCancelled() from None
    if cancelled is not None and cancelled():
        raise VariantsCancelled()
    out = select_cohort(compact, include_duplicates=include_duplicates, include_qcfail=include_qcfail,
                        hide_uncalled=hide)
    if spanning_view is not None and _request_spanning():
        # Spanning reads only, judged on the displayed view (the SV list and linkage pass theirs): the SNP matrix's
        # reads (audit 63 M2 #7 / G3 #10). A molecule goes with its primary.
        vs, ve = int(spanning_view[0]), int(spanning_view[1])
        # (per source file: (path, QNAME), as select_cohort keeps molecules; Codex 321 r1 #13)
        mol = lambda c: (c.get('_key', (None,))[0], c["id"])  # noqa: E731
        spans = {mol(c) for c in out if not c.get("supplementary")
                 and c["reference_start"] <= vs and c["reference_end"] >= ve}
        out = [c for c in out if mol(c) in spans]
    return out


def svs_payload(state, body: dict, cancelled: Optional[Callable[[], bool]] = None) -> dict:
    """SV clusters (deletions and insertions of at least ``min_len``) in the view, as the SV band clusters them."""
    from services.sv_events import normalize_min_sv_len, sv_summary_for_reads, sv_extraction_floor
    from services import fiberhmm_variant_layers as fvl

    layered = _from_variant_layer(fvl.svs_payload, state, body, fvl.SV_LAYER)
    if layered is not None:
        return layered
    state = _scoped_state(state, body)
    dataset_id = _dataset(state, body.get("dataset_id")).id
    chrom, start, end = _region(body)
    min_len = normalize_min_sv_len(body.get("min_len"))
    include_duplicates = bool(body.get("include_duplicates", False))
    compact = _sv_compact(state, dataset_id, chrom, start, end, sv_extraction_floor(min_len),
                          include_duplicates, cancelled, include_qcfail=bool(body.get("include_qcfail", False)),
                          hide_uncalled=body_hide_uncalled(body), spanning_view=fvl.body_spanning_view(body, start, end))
    summary = sv_summary_for_reads(compact, start, end, min_len, chrom=chrom, conflict_options=body.get("conflict_options"))
    if summary is None:
        from services.sv_events import _sv_molecule_key, _sv_molecule_key_map
        mol_map = _sv_molecule_key_map(compact)
        summary = {"clusters": [], "n_reads": len({_sv_molecule_key(c, mol_map) for c in compact})}
    clusters = [c for c in summary["clusters"] if c["len"] >= min_len]
    clusters.sort(key=lambda c: (c["ref"], c["t"]))
    return {"dataset_id": dataset_id, "region": {"chrom": chrom, "start": start, "end": end}, "min_len": min_len,
            "n_reads": int(summary.get("n_reads", 0)), "clusters": clusters}


def sv_linkage_payload(state, body: dict, cancelled: Optional[Callable[[], bool]] = None) -> dict:
    """An SV's carriers vs its reference reads at each informative SNP: the minor allele's fraction in each, and
    how many SNPs separate them (>= 0.9 in one, <= 0.1 in the other)."""
    from services.sv_endpoint import classify_compact, allele_floor

    _refuse_mixed_on_variant_layers(state, body)  # not from the FiberHMM layers yet
    state = _scoped_state(state, body)
    dataset_id = _dataset(state, body.get("dataset_id")).id
    chrom, start, end = _region(body)
    params = scan_params(body)
    t = str(body.get("t") or "")
    if t not in ("D", "I"):
        raise VariantsRequestError("t must be D or I")
    try:
        ref, length = int(body.get("ref")), int(body.get("len"))
    except (TypeError, ValueError):
        raise VariantsRequestError("ref and len must be integers") from None
    entry = _entry(state, dataset_id, chrom, start, end, params, cancelled)
    called = _called(entry, params)
    candidates = called["snps"]
    matrix = _matrix(state, entry, candidates, params, cancelled)
    col_of = {sid: j for j, sid in enumerate(matrix.ids)}
    mcands = _columns(entry, matrix, candidates)
    compact = _sv_compact(state, dataset_id, chrom, start, end, allele_floor(length), params["include_duplicates"], cancelled, include_qcfail=params["include_qcfail"],
                          hide_uncalled=params["hide_uncalled"], spanning_view=(start, end),
                          molecule_groups_override=entry.get("mg_snapshot", ()))
    classified = classify_compact(((c, c) for c in compact), t=t, ref=ref, length=length,
                                  include_duplicates=params["include_duplicates"], include_qcfail=params["include_qcfail"],
                                  hide_uncalled=params["hide_uncalled"],
                                  include_putative=bool(body.get("include_putative", True)),
                                  include_ambiguous=bool(body.get("include_ambiguous", False)),
                                  include_conflicting=bool(body.get("include_conflicting", False)), conflict_options=body.get("conflict_options"))
    allele = {name: v["allele"] for name, v in classified.items()}
    allele_by_row = dict(allele)
    for _name, v in classified.items():
        for bcall in (v.get("evidence_bundle") or ()):
            bread = bcall.get("read") or {}
            if not bread.get("supplementary"):
                rk = bread.get("analysis_id") or bread.get("id")
                if rk:
                    allele_by_row[rk] = v["allele"]
    counts = {"carriers": sum(1 for a in allele.values() if a == 0),
              "reference": sum(1 for a in allele.values() if a == 1),
              "not_informative": sum(1 for a in allele.values() if a == 2)}
    cols = [col_of[c["id"]] for c in candidates if c["id"] in col_of and c["kind"] == "snv" and c.get("passes", True)]
    letters = snp_scan.allele_letters(matrix, mcands, cols)
    group = np.array([allele_by_row.get(name, 2) for name in matrix.names], dtype=np.int8)
    rows = []
    min_reads = _int(body.get("min_reads"), 10, 1, 1_000_000)
    for k, j in enumerate(cols):
        minor = mcands[j]["alleles"][1]
        tab = {0: [0, 0], 1: [0, 0]}
        for r, g in enumerate(group.tolist()):
            if g not in (0, 1):
                continue
            a = letters[r][k]
            if a is None or a == "x":
                continue
            tab[g][0] += 1
            tab[g][1] += a == minor
        if min(tab[0][0], tab[1][0]) < min_reads:
            continue
        f0, f1 = tab[0][1] / tab[0][0], tab[1][1] / tab[1][0]
        rows.append({"id": mcands[j]["id"], "pos": mcands[j]["pos"], "alleles": mcands[j]["alleles"],
                     "carriers": {"n": tab[0][0], "minor": tab[0][1], "fraction": round(f0, 4)},
                     "reference": {"n": tab[1][0], "minor": tab[1][1], "fraction": round(f1, 4)},
                     "diff": round(abs(f0 - f1), 4),
                     "linked": (f0 >= 0.9 and f1 <= 0.1) or (f0 <= 0.1 and f1 >= 0.9)})
    rows.sort(key=lambda r: (-r["diff"], r["pos"]))
    return {"dataset_id": dataset_id, "region": {"chrom": chrom, "start": start, "end": end},
            "sv": {"t": t, "ref": ref, "len": length}, "counts": counts,
            "carrier_evidence_counts": {level: sum(v['allele'] == 0 and (v['evidence'] or {}).get('level') == level
                                                    for v in classified.values())
                                        for level in ('confirmed', 'putative', 'conflicting', 'ambiguous')},
            "tested": len(rows),
            "linked": sum(1 for r in rows if r["linked"]), "snps": rows[:200],
            "scan_key": scan_key(dataset_id, chrom, start, end, params, entry["key"])}
