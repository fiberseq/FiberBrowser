"""Filtered regional inputs for inference loaders that do not accept a predicate."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from pathlib import Path
import tempfile
import weakref

from services.signal_evidence import active_signal_filters, signal_header


def _lift_hidden_by_path(datasets) -> dict:
    """Each input BAM's ex-supplementary rule (services.graph_lift), for unrepaired lifts only."""
    from services.graph_lift import lift_hidden_predicate
    from services.remote_sources.opening import open_alignment_file
    hidden = {}
    for dataset in datasets:
        paths = dataset["paths"]
        for path in ([paths] if isinstance(paths, str) else paths):
            try:
                with open_alignment_file(path, "rb") as bam:
                    predicate = lift_hidden_predicate(bam.header)
            except Exception:
                predicate = None
            if predicate is not None:
                hidden[str(path)] = predicate
    return hidden


class EmptyCohortError(ValueError):
    """No read in the region passes the read filters: an empty result, not a failure (owner decision 2, audit 63
    B-M11). ``counts``: the reads each filter left out."""

    def __init__(self, message, counts=None):
        super().__init__(message)
        self.counts = dict(counts or {})


def loader_matches_display(policy) -> bool:
    """Whether FiberHMM's consensus loader, given the original BAM, reads exactly the reads the view shows under
    ``policy`` (a ReadPolicy). Its candidate scan keeps duplicates and plain QC-fail records and every record's
    footprints, and never knows the window a read must span: only a policy that shows duplicates and QC-fail
    reads, every read (no Min footprints, no uncalled rule, no footprint quality) and no signal, quality or spanning
    filter matches it (audit 63 B-H8). The marked chimeras the loader always drops are a FiberHMM difference (the
    toolbar's Show QC-fail reads cannot bring them back)."""
    return bool(policy.include_duplicates and policy.include_qcfail and not policy.hide_uncalled
                and policy.min_footprints <= 0 and policy.min_fp_quality <= 0 and not any(policy.signal)
                and not policy.quality and not policy.spanning and int(policy.max_terminal_gap) <= 0)


class _RecordsHandle:
    """A BAM handle (the loader's ``bam_handle_getter``) whose fetch yields given records."""

    def __init__(self, records, header):
        self._records = records
        self.header = header
        self.references = tuple(header.references)
        self.lengths = tuple(header.lengths)

    def fetch(self, *args, **kwargs):
        return iter(self._records)

    def get_reference_length(self, name):
        return self.header.get_reference_length(name)


_GAP_LOAD = dict(spanning_only=False, include_layers=False, include_methylation=False, hide_terminal_gaps=False,
                 include_duplicates=True, include_qcfail=True, include_supplementary=True, min_footprints=0,
                 hide_uncalled=False)


def terminal_gap_rejected(path, chrom, start, end, threshold, records=None, min_fp_quality=0, *,
                          screen=True) -> frozenset:
    """The records of ``path`` over ``chrom:start-end`` that the read track's terminal-gap rule ("Hide terminal gaps"
    with its "Max gap", ``threshold`` bp; 0: off) hides, as ``compact_read_loader.gap_record_key``s: decided by the
    read loader itself (its first and last call of any kind, MA and read-end calls included), so a record path and
    the read track never disagree. ``records``: only these (pysam records on ``chrom``), else every record there.
    ``min_fp_quality``: Min footprint quality, which decides the read's first and last call as on the read track.

    ``screen``: records ``services.gap_screen`` proves the loader keeps are not decoded, and a verdict the loader
    recorded before (``gap_screen`` verdict cache) is reused; only the rest are decoded. False: the loader decodes
    every record (the reference the screen is tested against)."""
    threshold = int(threshold or 0)
    if threshold <= 0 or path is None:
        return frozenset()
    quality = max(0, int(min_fp_quality or 0))
    if records is not None:
        records = [r for r in records if not r.is_unmapped and r.reference_end is not None]
        if not records:
            return frozenset()
    if screen and _screen_applies(path, chrom, records):
        try:
            return _screened_gap_rejected(path, chrom, start, end, threshold, records, quality)
        except Exception:
            pass        # an input the screen cannot read (a test double, a handle that failed): the loader decides
    return _loader_gap_rejected(path, chrom, start, end, threshold, records, quality)


def _loader_gap_rejected(path, chrom, start, end, threshold, records, quality, header=None) -> frozenset:
    """``terminal_gap_rejected`` by the loader, every record decoded (``header``: the records' file header, when
    they carry none)."""
    from services.compact_read_loader import build_compact_reads_from_bam
    out: set = set()
    opts = dict(_GAP_LOAD, min_fp_quality=quality)
    if records is not None:
        records = sorted(records, key=lambda r: r.reference_start)
        handle = _RecordsHandle(records, header if header is not None else records[0].header)
        opts["bam_handle_getter"] = lambda _path: handle
        start = min(r.reference_start for r in records)
        end = max(r.reference_end for r in records)
    start, end = int(start), max(int(end), int(start) + 1)
    # A wide window (a whole chromosome's coverage) in steps, so only one step's rows are held at a time (Codex r11
    # M4); a record across a step boundary is judged in each, the same way.
    step = GAP_WINDOW_STEP_BP if records is None else end - start
    for lo in range(start, end, max(1, step)):
        build_compact_reads_from_bam(path, chrom, lo, min(end, lo + step), terminal_gap_rule=threshold,
                                     terminal_gap_rejected_out=out, **opts)
    return frozenset(out)


def _screen_applies(path, chrom, records, header=None) -> bool:
    """Whether the screen may stand in for the loader: a local file on a linear contig, outside a sampled or
    partitioned decode (whose record choices the loader makes as it walks every record)."""
    from services.packed_reads import decode_partition
    from services.read_sampling import active_sampler
    from utils.validation import is_url
    if is_url(str(path)) or active_sampler() is not None or decode_partition.get() is not None:
        return False
    if header is None and records:
        header = getattr(records[0], "header", None)
    if header is not None:
        from services.circular_genome import header_circular_contigs
        from utils.chrom import resolve_reference_name
        refs = getattr(header, "references", None)
        actual = resolve_reference_name(chrom, refs, {}) if refs else chrom
        return not (actual is not None and actual in header_circular_contigs(header))
    from services.compact_read_loader import _bam_wrap_length_for
    return not _bam_wrap_length_for(path, chrom, False, None, None)


class GapJudge:
    """Max gap verdicts for one BAM, a record at a time (a caller that already walks the records, as coverage does):
    ``clears(read)`` without decoding when ``services.gap_screen`` can; ``resolve(records)`` the
    ``gap_record_key``s, among records it could not clear, that the loader rejects."""

    def __init__(self, path, header, chrom, threshold, min_fp_quality=0):
        from services.gap_screen import GapScreen
        self.path, self.chrom = path, chrom
        self.threshold = int(threshold or 0)
        self.quality = max(0, int(min_fp_quality or 0))
        try:
            self.screen = GapScreen(header) if _screen_applies(path, chrom, None, header=header) else None
        except Exception:
            self.screen = None      # the loader's verdicts over each pass, as before

    def clears(self, read) -> bool:
        return self.threshold <= 0 or (self.screen is not None and self.screen.clears(read, self.threshold,
                                                                                         self.quality))

    def resolve(self, records) -> frozenset:
        return terminal_gap_rejected(self.path, self.chrom, 0, 0, self.threshold, records=list(records),
                                     min_fp_quality=self.quality)


def _screened_gap_rejected(path, chrom, start, end, threshold, records, quality) -> frozenset:
    """``terminal_gap_rejected`` through the screen and the verdict cache; the loader decodes only the rest."""
    from services.compact_read_loader import gap_record_key
    from services.gap_screen import GapScreen, file_identity, verdict_bucket, verdict_kept
    from utils.chrom import resolve_reference_name
    owned = None
    if records is None:
        from services.bam_handles import get_bam_handle
        bam = get_bam_handle(path)
        if bam is None:
            return _loader_gap_rejected(path, chrom, start, end, threshold, records, quality)
        actual = resolve_reference_name(chrom, bam.references, {})
        if actual is None:
            return frozenset()
        header = bam.header
        owned = bam.fetch(actual, max(0, int(start)), max(int(end), int(start) + 1))
        source = owned
    else:
        header = records[0].header
        actual = records[0].reference_name
        source = records
    screen = GapScreen(header)
    bucket = verdict_bucket(file_identity(path), actual, threshold, quality)
    out: set = set()
    pending = []
    try:
        for read in source:
            if screen.clears(read, threshold, quality):
                continue
            if verdict_kept(bucket, gap_record_key(read)):
                continue        # a load judged it and kept it (the cache never rejects: the loader does)
            pending.append(read)
    finally:
        close = getattr(owned, "close", None)
        if callable(close):
            close()
    if pending:
        out |= _loader_gap_rejected(path, chrom, start, end, threshold, pending, quality, header=header)
    return frozenset(out)


#: terminal_gap_rejected's step over a wide window (bp).
GAP_WINDOW_STEP_BP = 250_000


def window_gap_rejected(path, chrom, start, end, max_terminal_gap=None, min_fp_quality=None) -> frozenset:
    """The ``gap_record_key``s of ``path``'s records over ``chrom:start-end`` that Hide terminal gaps (Max gap) hides
    from the read track (``max_terminal_gap``; None: the request's, off outside a request), at Min footprint quality
    (None: the request's): ``terminal_gap_rejected``'s decision with the request's defaults filled in."""
    from services.signal_evidence import given_max_terminal_gap, request_min_fp_quality
    gap = given_max_terminal_gap() if max_terminal_gap is None else max_terminal_gap
    gap = max(0, int(gap or 0))
    if gap <= 0:
        return frozenset()
    quality = request_min_fp_quality() if min_fp_quality is None else int(min_fp_quality)
    return terminal_gap_rejected(path, chrom, max(0, int(start)), max(int(end), int(start) + 1), gap,
                                 min_fp_quality=quality)


def records_gap_rejected(path, records, max_terminal_gap=None, min_fp_quality=None) -> frozenset:
    """The ``gap_record_key``s of ``records`` (pysam records of ``path``, any chromosomes) that Hide terminal gaps (Max
    gap) hides from the read track: the loader's own decision per record (``terminal_gap_rejected(records=)``), at the
    request's rule and Min footprint quality unless given (off outside a request). For record loops that judge the
    other read filters themselves (merge audit 63: 3.2's graph carriers, State BAM export, hub haplotypes)."""
    from services.signal_evidence import given_max_terminal_gap, request_min_fp_quality
    gap = given_max_terminal_gap() if max_terminal_gap is None else max_terminal_gap
    gap = max(0, int(gap or 0))
    if gap <= 0 or not records:
        return frozenset()
    quality = request_min_fp_quality() if min_fp_quality is None else int(min_fp_quality)
    by_chrom: dict = {}
    for r in records:
        if not r.is_unmapped and r.reference_end is not None:
            by_chrom.setdefault(r.reference_name, []).append(r)
    out: set = set()
    for chrom, recs in by_chrom.items():
        out |= terminal_gap_rejected(path, chrom, 0, 0, gap, records=recs, min_fp_quality=quality)
    return frozenset(out)


def record_exclusion(read, provenance, region, policy, gate_keeps=None, legacy_frame=None, gap_rejected=None):
    """Why the view hides this record under ``policy`` (a ReadPolicy), or None when it shows it: 'policy'
    (duplicate / QC-fail), 'uncalled', 'fewer' (Min footprints, after footprint quality), 'signal', 'spanning',
    'terminal_gap' (Hide terminal gaps / Max gap: ``gap_rejected``, the ``terminal_gap_rejected`` keys of the
    record's window under the policy's ``max_terminal_gap``; None: not judged here).
    ``region``: the analysis window a read must span under Spanning reads only."""
    from services.bam_tags import read_has_footprint_calls, record_passes_call_rule, record_passes_read_policy
    if not record_passes_read_policy(read, policy.include_duplicates, policy.include_qcfail):
        return 'policy'
    if policy.spanning and region is not None:
        end = read.reference_end if read.reference_end is not None else read.reference_start
        if read.reference_start > int(region['start']) or end < int(region['end']):
            return 'spanning'
    # The display's order (Codex r3 H1): Min footprints counts calls at Min footprint quality; the layer rules then
    # transform the admitted row without recounting and without removing it: its accessible intervals stay on the
    # read track (Codex r4 H1, L4).
    floor = int(policy.min_fp_quality or 0)
    if not record_passes_call_rule(read, policy.hide_uncalled, policy.min_footprints, floor, legacy_frame):
        if not read_has_footprint_calls(read):
            return 'uncalled'
        # Hidden only because its calls fall below the footprint quality floor (at Min -1 too): not "fewer calls".
        if floor > 0 and record_passes_call_rule(read, policy.hide_uncalled, policy.min_footprints, 0,
                                                 legacy_frame):
            return 'quality'
        return 'fewer'
    if any(policy.signal):
        from services.signal_evidence import signal_keeps, record_signal
        if not signal_keeps(record_signal(read, provenance), policy.signal_filters):
            return 'signal'
    if gap_rejected:
        from services.compact_read_loader import gap_record_key
        if gap_record_key(read) in gap_rejected:
            return 'terminal_gap'
    return None


EMPTY_LABELS = dict(policy='duplicate or QC-fail', uncalled='without footprint calls',
                    fewer='with fewer footprint calls than Min footprints', signal='hidden by the signal filters',
                    spanning='not spanning the window', quality='whose calls fall below Min footprint quality',
                    terminal_gap='with a terminal gap longer than Max gap')


def empty_cohort_message(counts) -> str:
    parts = [f"{n:,} {EMPTY_LABELS[k]}" for k, n in counts.items() if n and k in EMPTY_LABELS]
    return ('No reads pass the current filters in this region'
            + (f" ({', '.join(parts)})" if parts else '') + '.')


@contextmanager
def filtered_bam_inputs(datasets, region, policy=None):
    """Preserve complete records in scratch BAMs, before the engine samples them, holding exactly the records the
    view shows (``policy``, a services.read_policy.ReadPolicy; the request's when None): duplicates and QC-fail
    reads unless shown, Min footprints after footprint quality, the signal filters, Spanning reads only (over
    ``region``), and the footprint- and layer-quality filters applied to each record's calls. An unrepaired graph
    lift's ex-supplementaries are left out too (hidden from the read track, so never inference evidence either), and
    a dataset's ``exclude_read_names`` (molecules deduplicated into another dataset,
    services/consensus_molecules.py). The original BAM goes to the engine only when its loader reads the same
    records (``loader_matches_display``). A region the filters leave empty raises ``EmptyCohortError``."""
    from services.read_policy import ReadPolicy
    policy = policy or ReadPolicy.capture()
    lift_hidden = _lift_hidden_by_path(datasets)
    if loader_matches_display(policy) and not lift_hidden and not any(d.get("exclude_read_names") for d in datasets):
        yield datasets, {}
        return
    import pysam
    from services.remote_sources.opening import open_alignment_file
    from services.background_work import checkpoint
    from utils.chrom import resolve_reference_name

    with tempfile.TemporaryDirectory(prefix="fiberbrowser-signal-") as folder:
        replacements, inputs = {}, []
        kept = 0
        counts = dict(policy=0, spanning=0, uncalled=0, fewer=0, quality=0, signal=0, terminal_gap=0)
        for dataset in datasets:
            paths = dataset["paths"]
            paths = [paths] if isinstance(paths, str) else paths
            excluded = dataset.get("exclude_read_names") or ()
            selected = []
            for path in paths:
                # The resolved folder: loaders record resolved paths (/var is /private/var on macOS).
                target = str(Path(folder).resolve() / f"input-{len(replacements)}.bam")
                hidden = lift_hidden.get(str(path))
                with open_alignment_file(path, "rb") as bam:
                    provenance = signal_header(bam.header)
                    from services.legacy_frame import bam_legacy_frame_for
                    legacy_frame = bam_legacy_frame_for(path, bam.header)   # the read loader's (audit 63 D-9)
                    chrom = resolve_reference_name(region["chrom"], bam.references)
                    if chrom is None:
                        raise ValueError(f"Chromosome {region['chrom']} is not in the signal input")
                    gap_rejected = terminal_gap_rejected(path, chrom, max(0, region["start"]), region["end"],
                                                         policy.max_terminal_gap,
                                                         min_fp_quality=policy.min_fp_quality)
                    with pysam.AlignmentFile(target, "wb", header=bam.header) as out:
                        for i, read in enumerate(bam.fetch(chrom, max(0, region["start"]), region["end"])):
                            if not i & 255:
                                checkpoint()
                            if hidden is not None and hidden(read):
                                continue
                            if excluded and read.query_name in excluded:
                                continue
                            why = record_exclusion(read, provenance, region, policy, legacy_frame=legacy_frame,
                                                   gap_rejected=gap_rejected)
                            if why is not None:
                                counts[why] += 1
                                continue
                            # Written as the file has it (its SHA-256 is its identity: the class overlay projects
                            # back onto the original record); the quality gates are applied by the engine's record
                            # gate after hashing (load_signal_bam_payload; Codex r1 H1).
                            kept += 1
                            out.write(read)
                pysam.index(target)
                replacements[target] = str(path) if "://" in str(path) else str(Path(path).resolve())
                selected.append(target)
            inputs.append({k: v for k, v in dataset.items() if k != "exclude_read_names"} | {"paths": selected})
        if not kept:
            raise EmptyCohortError(empty_cohort_message(counts), counts)
        yield inputs, replacements


def restore_source_paths(value, replacements):
    """Keep provenance tied to the original files after a temporary input load."""
    if isinstance(value, dict):
        return {k: restore_source_paths(v, replacements) for k, v in value.items()}
    if isinstance(value, list):
        return [restore_source_paths(v, replacements) for v in value]
    if isinstance(value, tuple):
        return tuple(restore_source_paths(v, replacements) for v in value)
    if isinstance(value, str):
        for temporary, original in replacements.items():
            if value == temporary or value.endswith(":" + temporary):
                return value[:-len(temporary)] + original
    return value


def quality_record_gate(policy, paths):
    """FiberHMM's record gate applying the footprint- and layer-quality filters to each record's calls after it is
    hashed (None when neither filter is set). Raises ``QualityGateUnavailable`` when a filter is set and this FiberHMM
    cannot apply it (never silently reads calls the display drops)."""
    if not policy.quality and policy.min_fp_quality <= 0:
        return None
    rules = policy.fiberhmm_quality_filters
    try:
        from fiberhmm.scan.reads import record_gate
        gate = record_gate({'min_fp_quality': int(policy.min_fp_quality), 'quality': rules},
                           tuple(str(p) for p in paths))
    except Exception as exc:
        raise QualityGateUnavailable(f"This FiberHMM cannot apply the footprint-quality filters ({exc}); "
                                     "clear Min footprint quality and the layer-quality filters, or update FiberHMM.")
    if gate is None or not gate.transforms:
        raise QualityGateUnavailable("This FiberHMM's record gate does not apply the footprint-quality filters; "
                                     "clear them, or update FiberHMM.")
    return _TransformOnly(gate)


class _TransformOnly:
    """FiberHMM's record gate with admission left to the browser: the records handed over were already selected by
    ``record_exclusion`` (the read track's file-frame decision), so the engine only applies the quality transforms to
    each record's calls after hashing. Its own ``keeps`` uses its own legacy-frame reading and could drop a record
    the view shows (Codex r2 H6)."""

    def __init__(self, gate):
        self._gate = gate
        self.transforms = gate.transforms

    def keeps(self, read, *args, **kwargs) -> bool:
        return True

    def __call__(self, read, *args, **kwargs) -> bool:
        return True

    def __getattr__(self, name):
        return getattr(self._gate, name)


class QualityGateUnavailable(ValueError):
    """An active quality filter this FiberHMM cannot apply to Find classes' records."""


def load_signal_bam_payload(loader, datasets, region, options, progress, policy=None):
    """The native loader sees only retained records; source identity stays original. ``policy``: the run's read
    policy (``ReadPolicy.capture(state)`` at submission, so the server's layer-quality filters are in it); the
    request's when None."""
    from services.read_policy import ReadPolicy
    policy = policy or ReadPolicy.capture()
    stack = ExitStack()
    try:
        inputs, replacements = stack.enter_context(filtered_bam_inputs(datasets, region, policy))
        paths = [p for d in inputs for p in ([d["paths"]] if isinstance(d["paths"], str) else d["paths"])]
        gate = quality_record_gate(policy, paths)
        payload = (loader(inputs, region, options, progress, record_gate=gate) if gate is not None
                   else loader(inputs, region, options, progress))
        if not replacements:
            return payload
        filters = active_signal_filters()
        from services.signal_evidence import request_hide_uncalled, request_min_footprints
        def decorate(body):
            body = restore_source_paths(body, replacements)
            for source in body.get("input_files", []):
                if "://" not in source["path"]:
                    stat = Path(source["path"]).stat()
                    source.update(size=stat.st_size, mtime_ns=stat.st_mtime_ns)
            body["signal_filters"] = filters
            # Min footprints as the run read its records (recorded with the result, part of its identity).
            body["read_call_rule"] = {"hide_uncalled": request_hide_uncalled(), "min_footprints": request_min_footprints()}
            body["read_policy"] = policy.as_dict()
            return body
        if hasattr(payload, "refine"):
            from fiberhmm.inference.consensus.loader_sampling import SampledPayload
            def refine(requirements):
                payload.refine(requirements)
                return decorate(payload)
            wrapped = SampledPayload(decorate(payload), refine)
            # Refinement opens the same filtered files again. Keep them for the
            # lifetime of this payload, including pooled member refinements.
            cleanup = stack.pop_all()
            weakref.finalize(wrapped, cleanup.close)
            return wrapped
        return decorate(payload)
    finally:
        stack.close()


_EMPTY_INPUTS: "contextvars.ContextVar" = None


def collect_empty_inputs():
    """Start collecting the counts of mixed-run inputs the filters leave empty (``load_signal_region_evidence``) in
    this context; returns the dict they are added to."""
    global _EMPTY_INPUTS
    import contextvars
    if _EMPTY_INPUTS is None:
        _EMPTY_INPUTS = contextvars.ContextVar("fiberbrowser_empty_inputs", default=None)
    counts: dict = {}
    _EMPTY_INPUTS.set(counts)
    return counts


def load_signal_region_evidence(loader, path, chrom, start, end, policy=None, **options):
    """The same record gate for an individual evidence loader in a mixed run (the quality gates through the engine's
    record gate, after hashing). An input the filters leave empty adds no reads (its counts go to
    ``collect_empty_inputs``): the other inputs still run (Codex r1 M3)."""
    from services.read_policy import ReadPolicy
    policy = policy or ReadPolicy.capture()
    try:
        return _load_region_evidence(loader, path, chrom, start, end, policy, **options)
    except EmptyCohortError as empty:
        sink = _EMPTY_INPUTS.get() if _EMPTY_INPUTS is not None else None
        if sink is None:
            raise
        for key, n in empty.counts.items():
            sink[key] = sink.get(key, 0) + int(n)
        return []


def load_windows_skipping_empty(rows, load_one):
    """Load each pooled window with ``load_one(row)``; a window the read filters leave empty is skipped (its counts
    to the run's empty-input sink), the others still load (Codex r2 H10: the first empty window ended the run).
    Returns (kept rows, payloads), positionally matched; every window empty raises one ``EmptyCohortError`` with
    the summed counts."""
    kept, payloads, counts = [], [], {}
    for row in rows:
        try:
            payload = load_one(row)
        except EmptyCohortError as empty:
            for key, n in empty.counts.items():
                counts[key] = counts.get(key, 0) + int(n)
            continue
        kept.append(row)
        payloads.append(payload)
    if not payloads and rows:
        raise EmptyCohortError(empty_cohort_message(counts), counts)
    add_empty_input_counts(counts)
    return kept, payloads


def add_empty_input_counts(counts) -> bool:
    """Add a filtered-empty input's counts (by exclusion reason) to the run's ``collect_empty_inputs`` sink; False
    when no run collects them."""
    sink = _EMPTY_INPUTS.get() if _EMPTY_INPUTS is not None else None
    if sink is None:
        return False
    for key, n in dict(counts).items():
        sink[key] = sink.get(key, 0) + int(n)
    return True


def _load_region_evidence(loader, path, chrom, start, end, policy, **options):
    with filtered_bam_inputs([dict(paths=[path])], dict(chrom=chrom, start=start, end=end), policy) as (inputs,
                                                                                                        replacements):
        scratch = inputs[0]["paths"][0]
        gate = quality_record_gate(policy, [scratch])
        reads = loader(scratch, chrom, start, end, **options, **({"record_gate": gate} if gate is not None else {}))
        for read in reads:
            if replacements:
                read.library_id = restore_source_paths(read.library_id, replacements)
        return reads
