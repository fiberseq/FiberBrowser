"""Tests for shared session-core serialization, full cluster + refill + read-settings capture, and explicit Phase 1 refusals."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from models.requests import SessionExportRequest, SessionImportRequest
from realpath_helpers import DEMO_BAM, state_client
from services.checkpoint_schema import CheckpointRefusalError
from services.checkpoints import create_checkpoint, restore_checkpoint
from services.clustering_endpoint import fit_assignments, refill_snapshot
from services.jupyter_endpoint import get_clusters_payload
from services.sessions_endpoint import build_session_export_for_request, import_session_for_request

Q = "chrom=chr19&start=47514500&end=47518500"


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_shared_session_core_round_trips_combinatorial_element_info_and_refill(standalone_app, tmp_path, monkeypatch):
    """Both session export and checkpoints use the same core serializer:
    - cluster_element_info (patterns, n_elements, element_read_ids, method) survives reopen & Python get_clusters().
    - fit assignments stay in `assignments` (fit-only) while refill persists separately in `refill`.
    - workspace read_settings (quality_filters, legacy_layer_inference, read_end_footprints) round-trip atomically.
    """
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        # Configure non-default read settings on workspace
        r = client.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 120}]})
        assert r.status_code == 200
        r = client.post("/api/legacy_layer_inference", json={"enabled": False, "nuc_min_size": 115})
        assert r.status_code == 200
        r = client.post("/api/read_end_footprints", json={"hide_short": False})
        assert r.status_code == 200

        # Scan peaks and run combinatorial clustering so cluster_element_info is populated
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:3]
        assert len(regions) >= 2
        fit = client.post(
            f"/api/cluster_all?{Q}&min_footprints=0&spanning=false",
            json={"dataset_ids": ["demo"], "peak_regions": regions, "k": 3, "method": "combinatorial", "max_reads": 80, "sample_seed": "ck1"},
        ).json()
        fitted = dict(fit["results"]["demo"]["assignments"])
        assert 0 < len(fitted) <= 80

        before_clusters = get_clusters_payload(state, "demo", fit_only=True)
        assert before_clusters["n_elements"] == len(regions)
        assert before_clusters["cluster_patterns"]
        assert before_clusters["element_read_ids"]
        assert before_clusters["method"] == "combinatorial"

        # Publish a refill pass over the full working set
        refill_res = client.post(
            f"/api/assign_to_clusters?{Q}&min_footprints=0&spanning=false",
            json={
                "dataset_ids": ["demo"],
                "peak_regions": fit["peak_regions"],
                "cluster_patterns": fit["cluster_patterns"],
                "sample_seed": "ck1",
                "max_distance": 0.5,
            },
        ).json()["results"]["demo"]
        assert len(refill_res["assignments"]) > len(fitted)
        live_before = dict(state.datasets["demo"].cluster_assignments)
        assert fit_assignments(state.datasets["demo"]) == fitted
        assert refill_snapshot(state.datasets["demo"]) is not None

        # 1) Session export -> mutate -> session import preserves fit, refill, element_info, and read_settings!
        exported = build_session_export_for_request(
            state,
            SessionExportRequest(chrom="chr19", start=47514500, end=47518500),
        )["session"]
        assert exported["clustering"]["demo"]["assignments"] == fitted  # fit-only contract preserved!
        assert exported["clustering"]["demo"]["element_info"]["n_elements"] == len(regions)
        assert exported["clustering"]["demo"]["refill"]["added_assignments"]
        assert exported["read_settings"]["legacy_layer_inference"]["enabled"] is False
        assert exported["read_settings"]["legacy_layer_inference"]["nuc_min_size"] == 115
        assert exported["read_settings"]["read_end_footprints"]["hide_short"] is False

        # Save a checkpoint too (uses the exact same session core)
        cp = create_checkpoint(state, name="Combo + Refill", chrom="chr19", start=47514500, end=47518500)["checkpoint"]

        # Clobber workspace state completely
        state.set_quality_filters([])
        state.set_legacy_layer_inference(True, 90)
        state.set_short_terminal_footprints(True)
        state.datasets["demo"].cluster_assignments = {}
        state.datasets["demo"].cluster_element_info = None
        state.datasets["demo"].cluster_refill_added = None
        state.datasets["demo"].cluster_refill_meta = None

        # Reopen session JSON (staying in current project so checkpoint restore test below targets the same project)
        imp = import_session_for_request(state, SessionImportRequest(session=exported, import_checkpoints=False))
        assert imp["success"] is True
        assert imp["results"]["refill_restored"] is True
        assert imp["results"]["read_settings_restored"] is True
        assert fit_assignments(state.datasets["demo"]) == fitted
        assert state.datasets["demo"].cluster_assignments == live_before
        after_session_clusters = get_clusters_payload(state, "demo", fit_only=True)
        assert after_session_clusters["n_elements"] == before_clusters["n_elements"]
        assert after_session_clusters["cluster_patterns"] == before_clusters["cluster_patterns"]
        assert after_session_clusters["element_read_ids"] == before_clusters["element_read_ids"]
        assert after_session_clusters["method"] == "combinatorial"
        assert state.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 120}]
        assert state.infer_legacy_layers is False and state.legacy_nuc_min_size == 115
        assert state.drop_short_terminal_footprints is False

        # Clobber again and restore via checkpoint!
        state.datasets["demo"].cluster_assignments = {}
        state.datasets["demo"].cluster_element_info = None
        state.set_quality_filters([])
        rest = restore_checkpoint(state, cp["id"])
        assert rest["success"] is True
        assert fit_assignments(state.datasets["demo"]) == fitted
        assert state.datasets["demo"].cluster_assignments == live_before
        after_cp_clusters = get_clusters_payload(state, "demo", fit_only=True)
        assert after_cp_clusters["cluster_patterns"] == before_clusters["cluster_patterns"]
        assert after_cp_clusters["element_read_ids"] == before_clusters["element_read_ids"]
        assert state.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 120}]
        assert state.infer_legacy_layers is False and state.legacy_nuc_min_size == 115
        assert state.drop_short_terminal_footprints is False


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_explicit_phase1_capture_refusals(standalone_app, tmp_path, monkeypatch):
    """Every feature not yet exactly restorable in Phase 1 returns an explicit, tested refusal."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        # 1. Active state-rule derived layers
        state.datasets["demo"].derived_layers = {"my_rule": {"kind": "state-rules", "label": "Rule"}}
        r = client.post("/api/checkpoints", json={"name": "Bad state rules"})
        assert r.status_code == 409 and r.json()["code"] == "unsupported_state_rule_layers"
        state.datasets["demo"].derived_layers = {}

        # 2. Active nucleosome panel configurations
        state.nuc_active = {"demo": {"id": "nuc-cfg-1"}}
        r = client.post("/api/checkpoints", json={"name": "Bad nuc"})
        assert r.status_code == 409 and r.json()["code"] == "unsupported_nuc_configuration"
        state.nuc_active = {}

        # 3. Temporary tracks (e.g. sequence search hits)
        state.orthogonal_tracks = [{"path": "temp://hits", "label": "Search", "temporary": True}]
        r = client.post("/api/checkpoints", json={"name": "Bad temp track"})
        assert r.status_code == 409 and r.json()["code"] == "unsupported_temporary_tracks"
        state.orthogonal_tracks = []

        # 4. Provisional meta-locus pool
        r = client.post(
            "/api/checkpoints",
            json={"name": "Bad meta", "frontend_state": {"metaLocus": {"pool_id": "p1", "provisional": True}}},
        )
        assert r.status_code == 409 and r.json()["code"] == "provisional_meta_locus_pool"

        # 5. Oversized/unembedded cached Hub scan
        r = client.post(
            "/api/checkpoints",
            json={
                "name": "Bad hub scan",
                "frontend_state": {
                    "featureHub": {
                        "scans": [{"scanId": "s1", "path": "/tmp/s1", "embedding": "reference", "rescanPrompt": "too large"}]
                    }
                },
            },
        )
        assert r.status_code == 409 and r.json()["code"] == "unsupported_unembedded_hub_scan"

        # 6. Running analysis job on workspace (consensus / scan / nuc)
        from services import consensus_workflow as cw
        cw_jobs, cw_lock = cw._session(state)
        with cw_lock:
            cw_jobs["job-1"] = {"status": "running"}
        r = client.post("/api/checkpoints", json={"name": "Running job"})
        assert r.status_code == 409 and r.json()["code"] == "active_jobs_running"
        with cw_lock:
            cw_jobs.clear()

        # 7. Headless require_displayed_scope=True without browser or explicit scope
        r = client.post("/api/checkpoints", json={"name": "Exact headless", "require_displayed_scope": True})
        assert r.status_code == 409 and r.json()["code"] == "no_displayed_read_scope"
        assert "No displayed read scope" in r.json()["message"]

        # 8. Cross-workspace contact map on independent workspace
        from services import runtime
        with runtime.workspace_context("ws-testworkspace123456"):
            with pytest.raises(CheckpointRefusalError) as exc_cm:
                create_checkpoint(
                    state,
                    name="Cross workspace dafc",
                    dafc_state=SimpleNamespace(cool_file="/tmp/c.mcool", bigbed_file=None, current_resolution=5000),
                )
            assert exc_cm.value.code == "unsupported_shared_contact_map"

        # 9. Tour sandbox refusal (403)
        with runtime.sandbox_context("sb-testsandbox12345678"):
            with pytest.raises(CheckpointRefusalError) as exc_sb:
                create_checkpoint(state, name="Sandbox")
            assert exc_sb.value.status_code == 403
            assert exc_sb.value.code == "checkpoints_unavailable_in_mode"

        # 10. Public mode refusal (403)
        monkeypatch.setattr(runtime, "_public_mode", True)
        with pytest.raises(CheckpointRefusalError) as exc_pub:
            create_checkpoint(state, name="Public")
        assert exc_pub.value.status_code == 403
        assert exc_pub.value.code == "checkpoints_unavailable_in_mode"
        monkeypatch.setattr(runtime, "_public_mode", False)

        # 11. Ambiguous multi-window capture refusal
        from services.checkpoints import note_browser_tab
        note_browser_tab(state, "tab-1", window_id="win-1", visible=True)
        note_browser_tab(state, "tab-2", window_id="win-2", visible=True)
        r = client.post("/api/checkpoints", json={"name": "Ambiguous", "wait_for_browser": True})
        assert r.status_code == 409 and r.json()["code"] == "ambiguous_browser_window"


def test_explicit_empty_fit_round_trips_in_session_core():
    """An explicitly published empty fit (assignments={}, fit_id set) is preserved rather than dropped."""
    ds = SimpleNamespace(
        id="ds1",
        label="Empty fit",
        paths=["/tmp/empty.bb"],
        color="#123456",
        data_type="bigbed",
        is_remote=False,
        layer_type="footprint",
        available_layers={"footprint": True},
        derived_layers={},
        cluster_assignments={},
        cluster_fit_id="fit-empty-1",
        cluster_fit_revision="rev-empty-1",
        cluster_peak_regions=[],
        cluster_feature_settings=None,
        cluster_element_info=None,
        cluster_model=None,
    )
    state = SimpleNamespace(
        chroms=[SimpleNamespace(name="chr1")],
        datasets={"ds1": ds},
        dataset_order=["ds1"],
        modification_overlays={},
        orthogonal_tracks=[],
        gtf_data=None,
        current_genome=None,
        fasta_path=None,
    )
    session = build_session_export_for_request(state, SessionExportRequest())["session"]
    assert "clustering" in session
    assert session["clustering"]["ds1"]["assignments"] == {}
    assert session["clustering"]["ds1"]["fit_id"] == "fit-empty-1"
    assert session["clustering"]["ds1"]["fit_revision"] == "rev-empty-1"


def test_index_fingerprint_and_capture_completeness(tmp_path):
    """Verify BAM index fingerprint mismatches and incomplete consensus run capture refusals."""
    from services.checkpoint_schema import check_capture_refusals
    from services.session_files import session_strong_fingerprints, verify_strong_fingerprints

    # #26: modifying .bai index alone is caught by verify_strong_fingerprints
    bam = tmp_path / "sample.bam"
    bai = tmp_path / "sample.bam.bai"
    bam.write_bytes(b"BAMDATA" * 100)
    bai.write_bytes(b"INDEX_V1" * 50)
    sess = {"datasets": [{"id": "d1", "paths": [str(bam)]}]}
    fps = session_strong_fingerprints(sess)
    assert fps[str(bam)]["has_index"] is True
    assert verify_strong_fingerprints(sess, fps) == []
    bai.write_bytes(b"INDEX_V2" * 50)
    mismatches = verify_strong_fingerprints(sess, fps)
    assert len(mismatches) == 1 and mismatches[0]["reason"] == "index_sha256_mismatch"

    # #15: footprintGroups referencing an unavailable consensus run is refused on capture
    fake_state = SimpleNamespace(orthogonal_tracks=[])
    with pytest.raises(CheckpointRefusalError) as exc_cw:
        check_capture_refusals(
            fake_state,
            {"datasets": []},
            {"footprintGroups": [{"id": "g1", "consensusJobId": "missing_job_999"}]},
        )
    assert exc_cw.value.code == "incomplete_consensus_export"


def test_state_lock_routes_do_not_block_event_loop(monkeypatch):
    """Routes taking state_lock (live_state & read settings GET/POST) must offload to worker threads
    so a slow reference/annotation load holding state_lock never stalls the asyncio event loop,
    and ContextVar workspace-generation checks propagate across asyncio.to_thread."""
    import asyncio
    import json
    import threading
    from fastapi import Request
    from models.requests import LiveFigureState
    from routers.read_auxiliary import (
        get_legacy_layer_inference,
        get_quality_filters,
        get_read_end_footprints,
        get_read_settings,
        join_read_settings,
        set_legacy_layer_inference,
        set_quality_filters,
        set_read_end_footprints,
    )
    from routers.render import push_live_state
    from services import genome_loading
    from services.genome_loading import state_lock as real_state_lock
    from services.workspace_generation import (
        WorkspaceReplacedError,
        bind_request_generation,
        reset_request_generation,
        workspace_generation,
    )
    from state.browser_state import BrowserState

    st = BrowserState(None)
    st.quality_filters = []
    st.infer_legacy_layers = True
    st.legacy_nuc_min_size = 90
    st.drop_short_terminal_footprints = True

    def _make_json_request(body: dict) -> Request:
        raw = json.dumps(body).encode("utf-8")
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/test",
            "headers": [(b"content-type", b"application/json")],
        }
        return Request(scope, receive)

    async def _verify_offloaded(coro_factory):
        loop_tid = threading.get_ident()
        held = threading.Event()
        worker_entered = threading.Event()
        release = threading.Event()
        acquire_tids: list[int] = []

        class _InstrumentedLock:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                tid = threading.get_ident()
                if tid != holder_tid_box[0]:
                    acquire_tids.append(tid)
                    worker_entered.set()
                self._inner.acquire()
                return self

            def __exit__(self, *exc):
                self._inner.release()
                return False

        holder_tid_box = [None]

        def _hold_lock():
            holder_tid_box[0] = threading.get_ident()
            with real_state_lock(st):
                held.set()
                release.wait(timeout=5.0)

        holder = threading.Thread(target=_hold_lock, daemon=True)
        holder.start()
        assert held.wait(timeout=2.0)
        monkeypatch.setattr(genome_loading, "state_lock", lambda target: _InstrumentedLock(real_state_lock(target)))
        try:
            task = asyncio.create_task(coro_factory())
            # Wait for the handler to reach state_lock() while our holder still holds it;
            # if it ran synchronously on the event loop, this coroutine would never resume.
            deadline = asyncio.get_running_loop().time() + 2.0
            while not worker_entered.is_set():
                assert asyncio.get_running_loop().time() < deadline, "handler never attempted state_lock"
                await asyncio.sleep(0.005)
            assert acquire_tids and all(tid != loop_tid for tid in acquire_tids), (
                f"state_lock acquired on event-loop thread {loop_tid}: {acquire_tids}"
            )
            assert not task.done(), "route should wait in worker thread until state_lock releases"
            release.set()
            res = await asyncio.wait_for(task, timeout=2.0)
            assert isinstance(res, dict)
        finally:
            monkeypatch.setattr(genome_loading, "state_lock", real_state_lock)
            release.set()
            holder.join(timeout=2.0)

    async def _run_all():
        # Every POST and GET route that takes state_lock runs off the event-loop thread.
        for factory in (
            lambda: push_live_state(LiveFigureState(viewport={"chrom": "chr1", "start": 0, "end": 100}, frontend_state={}), state=st),
            lambda: set_quality_filters(_make_json_request({"filters": []}), state=st),
            lambda: set_legacy_layer_inference(_make_json_request({"enabled": True, "nuc_min_size": 90}), state=st),
            lambda: set_read_end_footprints(_make_json_request({"hide_short": True}), state=st),
            lambda: join_read_settings(_make_json_request({"read_end_footprints": {"hide_short": True}}), state=st),
            lambda: get_quality_filters(state=st),
            lambda: get_legacy_layer_inference(state=st),
            lambda: get_read_end_footprints(state=st),
            lambda: get_read_settings(state=st),
        ):
            await _verify_offloaded(factory)

        # ContextVar workspace-generation guard still propagates into asyncio.to_thread across all 5 mutating handlers.
        gen = workspace_generation(st)
        tok = bind_request_generation(gen + 99)
        try:
            for factory in (
                lambda: push_live_state(LiveFigureState(viewport={"chrom": "chr1", "start": 0, "end": 100}, frontend_state={}), state=st),
                lambda: set_quality_filters(_make_json_request({"filters": []}), state=st),
                lambda: set_legacy_layer_inference(_make_json_request({"enabled": False, "nuc_min_size": 90}), state=st),
                lambda: set_read_end_footprints(_make_json_request({"hide_short": False}), state=st),
                lambda: join_read_settings(_make_json_request({"read_end_footprints": {"hide_short": False}}), state=st),
            ):
                with pytest.raises(WorkspaceReplacedError):
                    await factory()
        finally:
            reset_request_generation(tok)

    asyncio.run(_run_all())
