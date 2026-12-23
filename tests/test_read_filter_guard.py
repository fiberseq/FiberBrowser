"""Guard (3.1.2): every analysis uses the reads the read track shows.

The read filters reach the server with each request (services/signal_evidence: Min footprints and the uncalled rule,
signal filters, duplicates / QC-fail, footprint quality, spanning) and are applied by the shared paths: working sets
(AnalysisReadQuery, BrowserState.build_working_set, read_load_token), the record rule
(bam_tags.record_passes_call_rule / record_passes_read_policy), the nucleosome policy (nuc.inputs) and Find classes'
input gate (signal_bam_input.filtered_bam_inputs).

This test reads the server's source: a function that reads BAM records itself (``<bam>.fetch(`` on an alignment file,
or a direct compact-loader call) must resolve the filters through one of those (or sit inside a function that does),
or be listed in ALLOWED with the reason it needs no read filter. A new record loop that skips them fails here.
"""
from __future__ import annotations

import ast
from pathlib import Path

BROWSER = Path(__file__).resolve().parents[1] / "browser"
ROOTS = ("services", "routers", "state", "models", "lab")
OPENERS = {"AlignmentFile", "open_alignment_file", "get_bam_handle", "open_bam_without_index"}
LOADERS = {"build_compact_reads_from_bam", "load_reads_from_bam"}
# Names whose presence shows a function resolves the request's read filters (or takes them as parameters).
RESOLVERS = {
    "record_passes_call_rule", "record_passes_read_policy", "request_hide_uncalled", "request_min_footprints",
    "read_call_key", "read_policy_key", "AnalysisReadQuery", "resolve_min_footprints", "effective_hide_uncalled",
    "policy_passes", "keeps_uncalled", "iter_policy_records", "filtered_bam_inputs", "browser_read_policy",
    "body_hide_uncalled", "body_min_footprints", "loader_options", "call_rule_keeps", "select_cohort", "_scan_loader",
    "_request_hide_uncalled", "_request_hides_uncalled", "hide_uncalled", "min_footprints", "record_exclusion",
}
# Resolvers that count only as a value the function uses (a parameter or variable passed on), never as a keyword
# name or attribute: ``log(min_footprints=0)`` resolves nothing (audit 63 guard finding).
WEAK_RESOLVERS = {"hide_uncalled", "min_footprints"}

# "module::function" -> why it reads records without the read filters.
ALLOWED = {
    "services/bam_diagnostics.py::_sample_random_window_reads": "tag diagnostics: describes the file, not an analysis",
    "services/bam_diagnostics.py::diagnose_bam_tags": "tag diagnostics: describes the file, not an analysis",
    "services/bam_tags.py::_frame_unverifiable_in": "header/tag frame probe of the file",
    "services/legacy_frame.py::reads_legacy_frame": "header/tag frame probe of the file",
    "services/fire_quality.py::file_fire_status": "FIRE tag probe of the file",
    "services/pipeline_jobs.py::_count_bam": "record count of a pipeline output",
    "services/nuc/record_count.py::count_records": "a budget estimate before a nucleosome job (the job filters)",
    "services/plasmid_reconcile.py::offset_from_reads": "contig offset from alignments (geometry, not an analysis)",
    "services/random_window.py::_sample_bam_anchor": "a random place to go (navigation; the window search filters)",
    "services/random_window.py::_first_read": "a random place to go (navigation; the window search filters)",
    "services/read_locate.py::_scan_bam_records": "go to a read by name (the user names the read)",
    "services/read_edge_cache.py::iter_edge_records": "loader internals: the callers pass the filters",
    "services/record_offsets.py::capturing_fetch": "loader internals (byte offsets; compact_read_loader filters the records)",
    "services/record_offsets.py::region_records": "loader internals (byte offsets; compact_read_loader filters the records)",
    "services/parallel_reads.py::decode_bam_partition": "loader internals: the callers pass the filters",
    "services/read_route_helpers.py::build_direct_bam_reads": "the display loader: the read routes pass the filters",
    "services/lift/live_lift.py::lookup_primary": "live-lift internals: a named record's primary",
    "services/read_stats.py::_lifted_source_record": "Read Stats counts hidden reads itself (by reason)",
    "services/consensus_workflow.py::load_payload": "Find classes: inputs gated by filtered_bam_inputs (load_signal_bam_payload)",
    "services/consensus_lattice_view.py::lattice_payload": "a Find classes run's own reads",
    "services/differences/projected_service.py::_hydrate_bundle": "the records a Differences bundle names",
    "services/differences/workspace.py::_lifted_lens_records": "the records a Differences lens selected",
    "services/hub/layer_cohort.py::layer_cohort": "records chosen by the nucleosome policy (nuc.observations.resolve)",
    "services/scan/legacy_execution.py::native_inputs": "fiberhmm-scan inputs: its read policy (scan/planning)",
    "services/scan/live_evidence.py::run_live_units": "fiberhmm-scan live-lift inputs: the scan's read policy (scan/planning)",
    "services/sv_endpoint.py::_filter_molecules_by_daf_strand": "classifies DAF strand of molecules already filtered by select_cohort and _drop_terminal_gap_molecules",
    "services/scan/live_evidence.py::provider": "fiberhmm-scan live-lift inputs: the scan's read policy (scan/planning)",
    "services/scan/states.py::_records_in": "a scan's own records (its read policy)",
    "services/scan/states.py::states_from_annotated": "a scan's own records (its read policy)",
    "services/sv_endpoint.py::_bam_records": "SV evidence entries carry the flags; select_cohort filters them",
    "services/signal_bam_input.py::_loader_gap_rejected": "terminal_gap_rejected's loader pass: the terminal-gap "
                                                          "decision itself, for record loops that apply the rest "
                                                          "(record_exclusion's gap_rejected)",
    "services/signal_bam_input.py::_screened_gap_rejected": "terminal_gap_rejected's screened pass: the same decision "
                                                            "(services/gap_screen only clears records)",
}


def _name(f):
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None


def _reads_records(fn) -> bool:
    handles = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.withitem) and isinstance(n.context_expr, ast.Call) \
                and _name(n.context_expr.func) in OPENERS and isinstance(n.optional_vars, ast.Name):
            handles.add(n.optional_vars.id)
        if isinstance(n, ast.Assign) and isinstance(n.value, ast.Call) and _name(n.value.func) in OPENERS:
            handles.update(t.id for t in n.targets if isinstance(t, ast.Name))
    for n in ast.walk(fn):
        # Direct iteration of an alignment handle: ``for read in bam:``.
        if isinstance(n, (ast.For, ast.comprehension)) and isinstance(n.iter, ast.Name) \
                and n.iter.id in handles:
            return True
        if not isinstance(n, ast.Call):
            continue
        f = n.func
        if isinstance(f, ast.Attribute) and f.attr == "fetch":
            v = f.value
            # ``bam.fetch``, ``open_bam(...).fetch`` and ``self.bam.fetch`` (an attribute receiver; audit 63).
            recv = (v.id if isinstance(v, ast.Name) else _name(v.func) if isinstance(v, ast.Call)
                    else v.attr if isinstance(v, ast.Attribute) else None)
            if recv and (recv in handles or "bam" in recv.lower() or recv in OPENERS):
                return True
        elif _name(f) in LOADERS:
            return True
    return False


LOGGING = {"log", "print", "debug", "info", "warning", "error", "exception", "log_read_stats_diagnostic"}


def _names(fn) -> set:
    """The names a function uses. A weak resolver counts only when read (not assigned: ``min_footprints = 0``) and
    not only inside a logging call (``log(min_footprints)``): Codex r2 M10."""
    parents = {}
    for p in ast.walk(fn):
        for c in ast.iter_child_nodes(p):
            parents[c] = p

    def logged(node) -> bool:
        p = parents.get(node)
        while p is not None and p is not fn:
            if isinstance(p, ast.Call) and _name(p.func) in LOGGING:
                return True
            p = parents.get(p)
        return False
    out = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Name):
            if n.id in WEAK_RESOLVERS and (not isinstance(n.ctx, ast.Load) or logged(n)):
                continue
            out.add(n.id)
        elif isinstance(n, ast.Attribute) and n.attr not in WEAK_RESOLVERS:
            out.add(n.attr)
        elif isinstance(n, ast.alias):
            out.add(n.asname or n.name)
        elif isinstance(n, ast.keyword) and n.arg and n.arg not in WEAK_RESOLVERS:
            out.add(n.arg)
    # A parameter counts only when the body uses it (an ast.Name above), never by being declared.
    return out


def _unfiltered_record_readers() -> set:
    found = set()
    for root in ROOTS:
        for path in sorted((BROWSER / root).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            rel = path.relative_to(BROWSER).as_posix()

            def visit(node, ancestors_ok: bool):
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        ok = ancestors_ok or bool(_names(child) & RESOLVERS)
                        if not ok and _reads_records(child):
                            found.add(f"{rel}::{child.name}")
                        visit(child, ok)
                    else:
                        visit(child, ancestors_ok)
            visit(tree, False)
    return found


def test_every_record_reader_applies_the_read_filters_or_says_why_not():
    found = _unfiltered_record_readers()
    missing = sorted(found - set(ALLOWED))
    assert not missing, ("These read BAM records without the read filters (signal_evidence / record_passes_call_rule / "
                         "AnalysisReadQuery): apply them, or list them in ALLOWED with why: " + ", ".join(missing))
    stale = sorted(set(ALLOWED) - found)
    assert not stale, "ALLOWED entries that no longer read records unfiltered (remove them): " + ", ".join(stale)


def test_the_shared_paths_resolve_the_request():
    """The shared entry points default to the request's filters (a None sentinel), so their callers follow them."""
    import inspect
    from services.analysis_query import AnalysisReadQuery
    from services.bam_tags import record_passes_call_rule
    from state.browser_state import BrowserState
    params = inspect.signature(AnalysisReadQuery.from_request).parameters
    assert params["min_footprints"].default is None and params["spanning"].default is None
    assert params["hide_uncalled"].default is None
    assert inspect.signature(BrowserState.build_working_set).parameters["min_footprints"].default is None
    rule = inspect.signature(record_passes_call_rule).parameters
    assert all(rule[k].default is None for k in ("hide_uncalled", "min_footprints", "min_fp_quality"))


# Paths that apply every read filter but Min footprints' threshold, on purpose (file -> why; the file must name
# min_footprints=0 where it reads records).
THRESHOLD_EXEMPT = {
    "services/region_detect.py": "the Regions scan is navigation (where the data is): amplicon reads often carry fewer "
                                 "calls than the default, and opening a region applies the view's filters",
}


def test_threshold_exemptions_are_explicit():
    for rel, why in THRESHOLD_EXEMPT.items():
        assert why and "min_footprints=0" in (BROWSER / rel).read_text(encoding="utf-8"), rel



def _flags(source: str) -> bool:
    """Whether the guard flags the only function in ``source`` (as _unfiltered_record_readers decides)."""
    fn = ast.parse(source).body[0]
    return not (_names(fn) & RESOLVERS) and _reads_records(fn)


def test_the_guard_flags_its_known_bypasses():
    """Audit 63: a min_footprints mention is not filtering, and an attribute receiver is a record read."""
    assert _flags("def reader(bam):\n    log(min_footprints=0)\n    return list(bam.fetch())\n")
    assert _flags("def reader(self):\n    return list(self.bam.fetch())\n")
    assert _flags("def reader(state):\n    x = state.min_footprints\n    return list(state.bam.fetch())\n")
    assert not _flags("def reader(bam, min_footprints):\n    return [r for r in bam.fetch() if keep(r, min_footprints)]\n")
    assert not _flags("def reader(bam):\n    return [r for r in bam.fetch() if record_passes_call_rule(r)]\n")
    # Codex r2 M10: an assigned or merely logged threshold applies nothing.
    assert _flags("def reader(self):\n    min_footprints = 0\n    return list(self.bam.fetch())\n")
    assert _flags("def reader(bam, min_footprints):\n    log(min_footprints)\n    return list(bam.fetch())\n")


def test_cluster_popout_materializer_enforces_read_policy_and_excludes_parent_only(tmp_path, monkeypatch):
    """Pop-out guard case (3.2): private BAM materialization applies the shared ReadPolicy gate
    (excluding uncalled, duplicate, and QC-fail reads) and never writes parent-only reads."""
    import pysam
    from services.read_policy import ReadPolicy
    from services.read_pools import materialize_read_pool_bams

    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools"))
    bam_path = tmp_path / "src.bam"
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chr1", "LN": 20_000}]}

    def _rec(name, flag=0, called=True):
        a = pysam.AlignedSegment()
        a.query_name = name
        a.query_sequence = "A" * 2000
        a.flag = flag
        a.reference_id = 0
        a.reference_start = 1000
        a.mapping_quality = 60
        a.cigar = ((0, 2000),)
        a.query_qualities = pysam.qualitystring_to_array("I" * 2000)
        if called:
            a.set_tag("ns", [100, 350, 600, 850, 1100, 1350, 1600, 1800])
            a.set_tag("nl", [150, 150, 150, 150, 150, 150, 150, 150])
        return a

    with pysam.AlignmentFile(str(bam_path), "wb", header=header) as out:
        for r in [
            _rec("member_ok"),
            _rec("member_dup", flag=0x400),
            _rec("member_qcfail", flag=0x200),
            _rec("member_uncalled", called=False),
            _rec("parent_only_ok"),
        ]:
            out.write(r)
    pysam.index(str(bam_path))

    policy = ReadPolicy(hide_uncalled=True, min_footprints=5, include_duplicates=False, include_qcfail=False)
    mat = materialize_read_pool_bams(
        None,
        [str(bam_path)],
        [{"chrom": "chr1", "start": 1000, "end": 3000}],
        ["member_ok", "member_dup", "member_qcfail", "member_uncalled"],
        policy=policy,
    )
    with pysam.AlignmentFile(mat["paths"][0], "rb") as fh:
        written = [r.query_name for r in fh.fetch(until_eof=True)]
    assert written == ["member_ok"]
    assert mat["matched_members"] == ["member_ok"]


# ---------------------------------------------------------------------------
# Workspace quality-filter & compact-loader guard (3.2.1 Variants filter parity):
# Every Variants / Differences / Insertion / SV analysis module that reads BAM
# records or decodes compact reads directly must resolve the workspace quality
# filters (active_quality_filters / apply_quality_filters /
# quality_filter_surviving_read_ids / AnalysisReadQuery / displayed_lifted_rows),
# and every direct compact-loader call outside loader internals must also carry
# infer_legacy_layers and short_terminal_footprint_bp.

WORKSPACE_QUALITY_RESOLVERS = {
    "quality_filter_surviving_read_ids",
    "apply_quality_filters",
    "active_quality_filters",
    "AnalysisReadQuery",
    "build_working_set",
    "displayed_lifted_rows",
    "display_molecules",
}

VARIANTS_ANALYSIS_MODULES = (
    "services/variants_endpoint.py",
    "services/sv_endpoint.py",
    "services/insertion_lens.py",
    "services/variant_quant.py",
    "services/differences/workspace.py",
    "services/differences/projected_service.py",
    "services/lift/reads.py",
    "services/lift/differences.py",
    "services/fiberhmm_variant_layers.py",
    "services/hub/provider_states.py",
)

DIRECT_COMPACT_LOADERS = {"_build_compact_reads_from_bam_region", "build_compact_reads_from_bam"}
DIRECT_COMPACT_LOADER_INTERNALS = {
    "services/compact_read_loader.py",
    "services/read_route_helpers.py",
    "services/parallel_reads.py",
    "services/working_sets.py",
    "services/read_endpoint.py",
    "services/read_stats.py",
    "services/signal_bam_input.py",
    "services/lift/live_lift.py",
    # Non-Variants internal callers whose upstream callers manage read policy / quality filters:
    "services/hub/layer_cohort.py",    # nucleosome job records resolved by nuc.observations.resolve
    "services/meta_locus_decode.py",   # meta-locus worker; working_sets applies quality filters & options
}


def _func_names(tree: ast.AST, func_name: str) -> set[str]:
    """All identifier/attribute names referenced inside a top-level function ``func_name``."""
    for node in tree.body if isinstance(tree, ast.Module) else []:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func_name:
            return _names(node)
    raise AssertionError(f"Function {func_name!r} not found")


# Per-function guard (Codex r1 #18): verifying each record-consuming function individually
# ensures removing a survivor/quality check from one path cannot be masked by another function
# in the same module.
REQUIRED_FUNCTION_GUARDS: tuple[tuple[str, str, set[str]], ...] = (
    ("services/variants_endpoint.py", "_records", {"quality_filter_surviving_read_ids", "allows_record"}),
    ("services/sv_endpoint.py", "scan_view", {"quality_filter_surviving_read_ids", "allows_entry"}),
    ("services/sv_endpoint.py", "sv_insert_seq_payload", {"quality_filter_surviving_read_ids", "allows_record"}),
    ("services/insertion_lens.py", "_insertion_clusters_payload", {"quality_filter_surviving_read_ids"}),
    ("services/insertion_lens.py", "_insertion_lens_payload", {"quality_filter_surviving_read_ids"}),
    ("services/insertion_lens.py", "build_lens", {"apply_quality_filters"}),
    ("services/alt_allele.py", "open_alt_allele", {"quality_filter_surviving_read_ids"}),
    ("services/differences/workspace.py", "_query_annotations", {"apply_quality_filters"}),
    ("services/differences/workspace.py", "_alternate_blocks", {"quality_filter_surviving_read_ids", "allows_record"}),
    ("services/differences/workspace.py", "sequence", {"quality_filter_surviving_read_ids", "allows_record"}),
    ("services/differences/projected_service.py", "native_bundles", {"quality_filter_surviving_read_ids", "allows_record"}),
    ("services/differences/projected_service.py", "display_molecules", {"active_quality_filters", "displayed_lifted_rows"}),
    ("services/lift/differences.py", "difference_reads", {"active_quality_filters", "apply_quality_filters"}),
    ("services/fiberhmm_variant_layers.py", "_visible", {"quality_filter_surviving_read_ids"}),
    ("services/fiberhmm_variant_layers.py", "_msp_fraction", {"active_quality_filters", "AnalysisReadQuery"}),
    ("services/variant_quant.py", "_deletion_rows", {"active_quality_filters", "apply_quality_filters"}),
)


def test_variants_and_differences_apply_workspace_quality_filters():
    """Every Variants / Differences / Insertion / SV analysis module and each individual
    record-consuming function resolves workspace quality filters."""
    missing = []
    for rel in VARIANTS_ANALYSIS_MODULES:
        tree = ast.parse((BROWSER / rel).read_text(encoding="utf-8"))
        names = _names(tree)
        if not (names & WORKSPACE_QUALITY_RESOLVERS):
            missing.append(rel)
    assert not missing, (
        "These Variants/Differences modules read records or rows without resolving workspace quality filters "
        "(quality_filter_surviving_read_ids / apply_quality_filters / active_quality_filters / AnalysisReadQuery): "
        + ", ".join(missing)
    )
    fn_missing = []
    for rel, fn_name, required in REQUIRED_FUNCTION_GUARDS:
        tree = ast.parse((BROWSER / rel).read_text(encoding="utf-8"))
        used = _func_names(tree, fn_name)
        lacks = sorted(required - used)
        if lacks:
            fn_missing.append(f"{rel}::{fn_name} (missing: {', '.join(lacks)})")
    assert not fn_missing, (
        "These individual Variants/Differences functions bypass workspace quality filters: "
        + "; ".join(fn_missing)
    )


def test_direct_compact_read_builders_apply_workspace_read_settings_and_quality_filters():
    """Outside the shared loader internals, calling _build_compact_reads_from_bam_region directly
    must apply workspace quality filters and pass infer_legacy_layers + short_terminal_footprint_bp."""
    offenders = []
    for root in ROOTS:
        for path in sorted((BROWSER / root).rglob("*.py")):
            rel = path.relative_to(BROWSER).as_posix()
            if rel in DIRECT_COMPACT_LOADER_INTERNALS:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = _names(tree)
            if not (names & DIRECT_COMPACT_LOADERS):
                continue
            tokens = names | {
                n.value for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            }
            lacks = []
            if not (names & {"apply_quality_filters", "active_quality_filters"}):
                lacks.append("quality_filters")
            if "infer_legacy_layers" not in tokens:
                lacks.append("infer_legacy_layers")
            if "short_terminal_footprint_bp" not in tokens and "short_terminal_footprint_bp_for" not in tokens:
                lacks.append("short_terminal_footprint_bp")
            if lacks:
                offenders.append(f"{rel} (missing: {', '.join(lacks)})")
    assert not offenders, (
        "Direct compact-read loader callers must apply workspace quality filters and read settings: "
        + "; ".join(offenders)
    )
