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
    "_request_hide_uncalled", "_request_hides_uncalled", "hide_uncalled", "min_footprints",
}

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
    "services/read_bam_subset.py::write_read_subset_bam": "exports the reads the caller names",
    "services/read_edge_cache.py::iter_edge_records": "loader internals: the callers pass the filters",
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
    "services/scan/live_evidence.py::provider": "fiberhmm-scan live-lift inputs: the scan's read policy (scan/planning)",
    "services/scan/states.py::_records_in": "a scan's own records (its read policy)",
    "services/scan/states.py::states_from_annotated": "a scan's own records (its read policy)",
    "services/sv_endpoint.py::_bam_records": "SV evidence entries carry the flags; select_cohort filters them",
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
            recv = v.id if isinstance(v, ast.Name) else _name(v.func) if isinstance(v, ast.Call) else None
            if recv and (recv in handles or "bam" in recv.lower() or recv in OPENERS):
                return True
        elif _name(f) in LOADERS:
            return True
    return False


def _names(fn) -> set:
    out = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
        elif isinstance(n, ast.alias):
            out.add(n.asname or n.name)
        elif isinstance(n, ast.keyword) and n.arg:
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

