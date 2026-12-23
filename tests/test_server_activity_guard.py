"""Server activity coverage guard: every long server operation must register with
``services.server_activity``, and ``GET /api/activity`` must remain lock-free and
non-blocking on the asyncio event loop.

If you add a new slow server endpoint to ``services.public_protection.HEAVY_ROUTES``
or a new long-running backend service, register it with ``track_activity`` or
``track_phase_or_activity`` (and classify it here) so the UI always shows what the
server is doing.
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

from services.public_protection import HEAVY_ROUTES
from services.server_activity import CORE_OPERATION_KINDS

REPO_ROOT = Path(__file__).resolve().parent.parent
BROWSER_ROOT = REPO_ROOT / "browser"

# Core long server operations and the modules/kinds that MUST register them.
REQUIRED_SERVER_LONG_OPS: dict[str, tuple[str, str]] = {
    "startup / initial position": ("routers/genome.py", "initial_position"),
    "initial data position": ("state/browser_state.py", "initial_position"),
    "genome load": ("services/genome_loading.py", "genome_load"),
    "FASTA load": ("routers/genome.py", "genome_load"),
    "panel genome FASTA load": ("services/panel_genomes.py", "genome_load"),
    "GTF load": ("services/gene_annotations.py", "gtf_load"),
    "GTF route": ("routers/tracks.py", "gtf_load"),
    "BAM open / index": ("services/bam_handles.py", "bam_open"),
    "dataset registration": ("services/dataset_registration.py", "bam_open"),
    "working-set build": ("services/working_sets.py", "working_set"),
    "compact read loads": ("services/read_endpoint.py", "reads_compact"),
    "SV summary": ("services/sv_events.py", "sv_summary"),
    "scan peaks": ("services/clustering_endpoint.py", "scan_peaks"),
    "clustering fit": ("services/clustering_endpoint.py", "cluster_fit"),
    "matched-view clustering": ("services/matched_view_clustering.py", "cluster_fit"),
    "refill pass": ("services/clustering_endpoint.py", "refill"),
    "pop-out materialization": ("services/read_pools.py", "popout_materialize"),
    "sort reads": ("services/filtering_endpoint.py", "sort_reads"),
    "BAM subset export": ("routers/read_stats.py", "export"),
    "lifted BAM export": ("routers/lift.py", "export"),
    "track export": ("routers/tracks.py", "export"),
    "session export": ("routers/sessions.py", "export"),
    "figure render export": ("routers/render.py", "export"),
    "consensus export": ("routers/footprint.py", "export"),
    "derived layer export": ("routers/derived_layers.py", "export"),
    "hub scan": ("services/scan/jobs.py", "hub_scan"),
    "hub association": ("services/hub/assoc.py", "hub_assoc"),
    "nucleosome job": ("services/nuc/jobs.py", "nuc_job"),
    "consensus job": ("services/consensus_workflow.py", "consensus_job"),
    "pipeline job": ("services/pipeline_jobs.py", "pipeline_job"),
    "read locate": ("services/read_locate.py", "analysis"),
    "contact matrix (Micro-C)": ("routers/microc.py", "analysis"),
    "contact matrix (DAF-C)": ("routers/dafc.py", "analysis"),
    "library scan": ("services/library_scan.py", "library_scan"),
}

# Every route in HEAVY_ROUTES must either directly/indirectly register with
# server_activity (via its own route/service or working_sets/reads/clustering/
# exports) or be explicitly accounted for below. Adding a new route to
# HEAVY_ROUTES without wiring server_activity fails test_heavy_routes_are_tracked.
HEAVY_ROUTES_COVERAGE: dict[tuple[str, str], str] = {
    ("POST", "/api/scan_peaks"): "services/clustering_endpoint.py:scan_peaks",
    ("POST", "/api/detect_peaks"): "services/working_sets.py:working_set",
    ("POST", "/api/cluster"): "services/clustering_endpoint.py:cluster_fit",
    ("POST", "/api/cluster_all"): "services/clustering_endpoint.py:cluster_fit",
    ("POST", "/api/cluster_all/staged"): "services/clustering_endpoint.py:cluster_fit",
    ("POST", "/api/cluster_expand"): "services/clustering_endpoint.py:cluster_fit",
    ("POST", "/api/cluster_matched_views"): "services/matched_view_clustering.py:cluster_fit",
    ("POST", "/api/cluster_projection"): "services/clustering_endpoint.py:cluster_fit",
    ("POST", "/api/cluster_molecules"): "services/working_sets.py:working_set",
    ("POST", "/api/cluster/vplot"): "services/working_sets.py:working_set",
    ("POST", "/api/assign_to_clusters"): "services/clustering_endpoint.py:refill",
    ("POST", "/api/dissolve_cluster"): "services/clustering_endpoint.py:cluster_fit",
    ("POST", "/api/auto_cull_clusters"): "services/clustering_endpoint.py:cluster_fit",
    ("POST", "/api/filter"): "services/working_sets.py:working_set",
    ("POST", "/api/filter_by_analysis_rule"): "services/working_sets.py:working_set",
    ("POST", "/api/filter_by_transcription_state"): "services/working_sets.py:working_set",
    ("POST", "/api/sort_reads"): "services/filtering_endpoint.py:sort_reads",
    ("POST", "/api/pol2_com"): "services/working_sets.py:working_set",
    ("POST", "/api/autozoom"): "services/working_sets.py:working_set",
    ("POST", "/api/footprint/analyze"): "services/working_sets.py:working_set",
    ("POST", "/api/footprint/consensus/lattice"): "services/working_sets.py:working_set",
    ("POST", "/api/footprint/consensus/jobs"): "services/consensus_workflow.py:consensus_job",
    ("POST", "/api/reads/stats"): "services/working_sets.py:working_set",
    ("POST", "/api/reads/compile"): "services/working_sets.py:working_set",
    ("POST", "/api/render/compile"): "services/working_sets.py:working_set",
    ("POST", "/api/quality/impact"): "services/working_sets.py:working_set",
    ("POST", "/api/render"): "routers/render.py:export",
    ("POST", "/api/reads/locate"): "services/read_locate.py:analysis",
    ("POST", "/api/tracks/export"): "routers/tracks.py:export",
    ("POST", "/api/annotations/cluster"): "services/working_sets.py:working_set",
    ("POST", "/api/tracks/add_motif_sequence"): "services/genome_loading.py:genome_load",
    ("POST", "/api/tracks/add_motif_pwm"): "services/genome_loading.py:genome_load",
    ("POST", "/api/tracks/add_motif_jaspar"): "services/genome_loading.py:genome_load",
    ("GET", "/api/session-links/{link_id}"): "services/bam_handles.py:bam_open",
    ("POST", "/api/session-links/{link_id}/open"): "services/dataset_registration.py:bam_open",
    ("GET", "/api/coacc/arcs"): "services/working_sets.py:working_set",
    ("GET", "/api/coacc/matrix/data"): "services/working_sets.py:working_set",
    ("GET", "/api/coacc/matrix/image"): "services/working_sets.py:working_set",
    ("GET", "/api/coacc/metadata"): "services/working_sets.py:working_set",
    ("GET", "/api/coacc/slice"): "services/working_sets.py:working_set",
    ("GET", "/api/coacc/strip"): "services/working_sets.py:working_set",
    ("GET", "/api/reads/top_windows"): "routers/reads.py:analysis",
    ("GET", "/api/reads/random_window"): "routers/reads.py:analysis",
    ("GET", "/api/reads/compact_all"): "services/read_endpoint.py:reads_compact",
    ("GET", "/api/meta_all"): "services/working_sets.py:working_set",
    ("GET", "/api/insertions/lens"): "services/working_sets.py:working_set",
    ("GET", "/api/insertions/clusters"): "services/working_sets.py:working_set",
    ("GET", "/api/tracks/{track_idx}/export"): "routers/tracks.py:export",
    ("GET", "/api/annotations/profile"): "services/working_sets.py:working_set",
    ("GET", "/api/footprint/consensus/jobs/{job_id}/export"): "routers/footprint.py:export",
    ("GET", "/api/microc/virtual4c"): "routers/microc.py:analysis",
    ("GET", "/api/microc/matrix/data"): "routers/microc.py:analysis",
    ("GET", "/api/dafc/matrix/data"): "routers/dafc.py:analysis",
    ("GET", "/api/dafc/matrix/image"): "routers/dafc.py:analysis",
}


def _registered_kinds_in_file(rel_path: str) -> set[str]:
    """Return literal `kind` arguments passed to track_activity / track_phase_or_activity in `rel_path`."""
    source = (BROWSER_ROOT / rel_path).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=rel_path)
    kinds: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name not in ("track_activity", "track_phase_or_activity", "begin"):
            # Also match `run_background(..., activity={"kind": ...})`
            if name == "run_background":
                for kw in node.keywords:
                    if kw.arg == "activity" and isinstance(kw.value, ast.Dict):
                        for k, v in zip(kw.value.keys, kw.value.values):
                            if isinstance(k, ast.Constant) and k.value == "kind" and isinstance(v, ast.Constant) and isinstance(v.value, str):
                                kinds.add(v.value)
            continue
        if name == "begin":
            # Only count get_registry().begin(...)
            if not (isinstance(func, ast.Attribute) and isinstance(func.value, ast.Call)):
                continue
        kind_node = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "kind"), None)
        if isinstance(kind_node, ast.Constant) and isinstance(kind_node.value, str):
            kinds.add(kind_node.value)
        elif isinstance(kind_node, ast.Name):
            # e.g. act_kind = "sv_summary" if summary_only else "reads_compact"
            for assign in ast.walk(tree):
                if isinstance(assign, ast.Assign):
                    for target in assign.targets:
                        if isinstance(target, ast.Name) and target.id == kind_node.id:
                            for sub in ast.walk(assign.value):
                                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                                    kinds.add(sub.value)
    return kinds


def test_every_core_long_server_operation_registers_activity():
    missing: list[str] = []
    for name, (rel_path, expected_kind) in REQUIRED_SERVER_LONG_OPS.items():
        assert expected_kind in CORE_OPERATION_KINDS, f"Unknown kind {expected_kind!r} for {name}"
        found = _registered_kinds_in_file(rel_path)
        if expected_kind not in found:
            missing.append(f"{name}: expected {expected_kind!r} in {rel_path}, found {sorted(found)}")
    assert missing == [], "Unregistered core server long operations:\n" + "\n".join(missing)


def test_every_heavy_route_is_covered_by_server_activity():
    """New routes added to HEAVY_ROUTES must register with server_activity and be listed in HEAVY_ROUTES_COVERAGE."""
    uncovered = sorted(HEAVY_ROUTES - set(HEAVY_ROUTES_COVERAGE))
    assert uncovered == [], (
        "New HEAVY_ROUTES must register with services.server_activity and be documented in "
        f"HEAVY_ROUTES_COVERAGE: {uncovered}"
    )
    stale = sorted(set(HEAVY_ROUTES_COVERAGE) - HEAVY_ROUTES)
    assert stale == [], f"Stale entries in HEAVY_ROUTES_COVERAGE: {stale}"
    # Verify every cited file:kind target really registers that kind.
    for route, target in HEAVY_ROUTES_COVERAGE.items():
        rel_path, kind = target.split(":", 1)
        assert kind in _registered_kinds_in_file(rel_path), f"{route} points to {target}, which does not register {kind!r}"


def test_activity_endpoint_is_nonblocking_and_lock_free():
    """GET /api/activity must be async def, never call asyncio.to_thread, never depend on
    get_state, and never touch state_lock, reference_lock, or BAM handles."""
    import routers.activity as activity_router

    handler = activity_router.get_server_activity
    assert inspect.iscoroutinefunction(handler), "/api/activity must be async def (never run on threadpool)"
    sig = inspect.signature(handler)
    assert "state" not in sig.parameters, "/api/activity must not Depend on get_state (may acquire locks or mint sessions)"
    src = (BROWSER_ROOT / "routers" / "activity.py").read_text(encoding="utf-8")
    for forbidden in ("to_thread", "state_lock", "reference_lock", "get_bam_handle", "get_state", "handles."):
        assert forbidden not in src, f"routers/activity.py must not use {forbidden!r}"

    # Verify PublicProtection routes /api/activity directly on the main loop (pool=None).
    pp_src = (BROWSER_ROOT / "services" / "public_protection.py").read_text(encoding="utf-8")
    assert 'ACTIVITY_PATH = "/api/activity"' in pp_src
    assert "pool = None if path == ACTIVITY_PATH" in pp_src
