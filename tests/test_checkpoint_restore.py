"""Tests for staged all-or-nothing checkpoint restore, workspace generations, pop-outs, consensus revisions, and isolation."""
from __future__ import annotations

import shutil
import threading
import time

import pytest

from realpath_helpers import DEMO_BAM, state_client
from services.checkpoint_schema import CheckpointRefusalError, compute_displayed_digest
from services.checkpoints import (
    create_checkpoint,
    prepare_checkpoint_restore,
    restore_checkpoint,
)
from services.clustering_endpoint import fit_assignments
from services.workspace_generation import (
    WORKSPACE_GENERATION_HEADER,
    WorkspaceReplacedError,
    bump_workspace_generation,
    workspace_generation,
)

Q = "chrom=chr19&start=47514500&end=47518500"


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_checkpoint_change_restore_roundtrip_with_clusters_refill_and_popout(standalone_app, tmp_path, monkeypatch):
    """Capture checkpoint A (clusters + refill + pop-out v2.1 read_pool + displayed read scope),
    heavily mutate workspace & capture B, restore A, switch to B, switch back to A, verifying exact
    dataset order, pop-out membership_digest/count, fit & refill assignments, and read settings."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools"))

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        # 1) Configure read settings, fit clusters, publish refill, pop out a cluster
        client.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 100}]})
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:3]
        fit = client.post(
            f"/api/cluster_all?{Q}&min_footprints=0&spanning=false",
            json={"dataset_ids": ["demo"], "peak_regions": regions, "k": 3, "method": "kmeans", "max_reads": 100, "sample_seed": "rt"},
        ).json()
        fitted_a = dict(fit["results"]["demo"]["assignments"])
        refill_res = client.post(
            f"/api/assign_to_clusters?{Q}&min_footprints=0&spanning=false",
            json={
                "dataset_ids": ["demo"],
                "peak_regions": fit["peak_regions"],
                "cluster_patterns": {},
                "cluster_centroids": fit["cluster_centroids"],
                "cluster_peak_widths": fit["cluster_peak_widths"],
                "sample_seed": "rt",
                "max_distance": 0.5,
            },
        ).json()["results"]["demo"]
        live_a = dict(state.datasets["demo"].cluster_assignments)
        assert len(live_a) > len(fitted_a)

        # Pick a non-empty cluster and pop it out
        counts = {}
        for cid in live_a.values():
            if cid >= 0:
                counts[cid] = counts.get(cid, 0) + 1
        target_cid = max(counts, key=counts.get)
        pop_resp = client.post(
            "/api/datasets/pop_out_clusters",
            json={
                "sources": [{
                    "source_dataset_id": "demo",
                    "cluster_ids": [target_cid],
                    "combine": "union",
                    "mode": "freeze",
                    "membership": "current",
                    "origin": {"chrom": "chr19", "start": 47514500, "end": 47518500},
                }],
            },
        )
        assert pop_resp.status_code == 200, pop_resp.text
        created_ds = pop_resp.json()["datasets"][0]
        pop_id = created_ds["id"]
        pop_digest = created_ds["read_pool"]["membership_digest"]
        pop_count = created_ds["read_pool"]["count"]
        assert pop_count > 0

        # Capture ordered displayed IDs for both panels
        pop_reads = client.get(f"/api/reads/compact?{Q}&dataset_id={pop_id}&max_reads=50&min_footprints=0").json()["reads"]
        pop_displayed = [r["id"] for r in pop_reads]
        assert len(pop_displayed) > 0
        scopes_a = {
            "demo": {
                "panel_id": "demo",
                "state_key": "demo",
                "dataset_id": "demo",
                "chrom": "chr19",
                "start": 47514500,
                "end": 47518500,
                "included_ids": None,
                "excluded_ids": [],
                "displayed_ids": sorted(live_a.keys())[:40],
                "sample_seed": "rt",
                "display_mode": "all",
            },
            pop_id: {
                "panel_id": pop_id,
                "state_key": pop_id,
                "dataset_id": pop_id,
                "chrom": "chr19",
                "start": 47514500,
                "end": 47518500,
                "included_ids": [],  # verify empty vs None distinction preserved on another panel later
                "excluded_ids": [],
                "displayed_ids": pop_displayed,
                "sample_seed": "rt",
                "display_mode": "all",
            },
        }
        # Keep included_ids=None on pop_id for realistic scope, test empty separately below.
        scopes_a[pop_id]["included_ids"] = None

        cp_a = client.post(
            "/api/checkpoints",
            json={
                "name": "Checkpoint A",
                "chrom": "chr19",
                "start": 47514500,
                "end": 47518500,
                "frontend_state": {"analysisSampleSeed": "rt", "clusterRefill": True},
                "panel_read_scopes": scopes_a,
            },
        ).json()["checkpoint"]
        assert cp_a["summary"]["popout_count"] == 1
        assert cp_a["summary"]["refill_active"] is True
        gen_after_a = workspace_generation(state)

        # 2) Heavily change workspace: delete pop-out, change read settings, wipe clustering
        client.delete(f"/api/datasets/{pop_id}")
        client.post("/api/quality_filters", json={"filters": []})
        state.datasets["demo"].cluster_assignments = {"synthetic_other": 0}
        state.datasets["demo"].cluster_refill_added = None
        state.datasets["demo"].cluster_refill_meta = None

        cp_b = client.post(
            "/api/checkpoints",
            json={"name": "Checkpoint B", "chrom": "chr19", "start": 47515000, "end": 47517000},
        ).json()["checkpoint"]
        assert cp_b["summary"]["popout_count"] == 0

        # 3) Restore A (via two-step prepare -> restore)
        prep = client.post(f"/api/checkpoints/{cp_a['id']}/prepare", json={}).json()
        assert prep["success"] is True and prep["prepare_id"]
        # Preparing MUST NOT have changed active state!
        assert pop_id not in state.datasets
        assert workspace_generation(state) == gen_after_a

        rest_a = client.post(
            f"/api/checkpoints/{cp_a['id']}/restore",
            json={"prepare_id": prep["prepare_id"]},
        ).json()
        assert rest_a["success"] is True
        assert rest_a["workspace_generation"] == gen_after_a + 1
        assert state.dataset_order == ["demo", pop_id]
        assert state.datasets[pop_id].read_pool["membership_digest"] == pop_digest
        assert state.datasets[pop_id].read_pool["count"] == pop_count
        assert fit_assignments(state.datasets["demo"]) == fitted_a
        assert state.datasets["demo"].cluster_assignments == live_a
        assert state.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 100}]
        # Displayed read scope digest matches exact order
        scope_res = client.get(f"/api/checkpoints/{cp_a['id']}/read_scope?panel_id={pop_id}").json()
        assert scope_res["scope"]["displayed_ids"] == pop_displayed
        assert scope_res["scope"]["displayed_digest"] == compute_displayed_digest(pop_displayed)

        # 4) Switch to B, then back to A
        rest_b = client.post(f"/api/checkpoints/{cp_b['id']}/restore", json={}).json()
        assert rest_b["success"] is True
        assert state.dataset_order == ["demo"]
        assert state.quality_filters == []

        rest_a2 = client.post(f"/api/checkpoints/{cp_a['id']}/restore", json={}).json()
        assert rest_a2["success"] is True
        assert state.dataset_order == ["demo", pop_id]
        assert state.datasets[pop_id].read_pool["membership_digest"] == pop_digest
        assert fit_assignments(state.datasets["demo"]) == fitted_a
        assert state.datasets["demo"].cluster_assignments == live_a


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_missing_or_changed_input_leaves_active_workspace_untouched(standalone_app, tmp_path, monkeypatch):
    """Preflight & staging are strictly all-or-nothing: a missing or modified BAM refuses cleanly
    without altering datasets, clustering, read settings, or workspace_generation."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    bam_copy = tmp_path / "temp_copy.bam"
    bai_copy = tmp_path / "temp_copy.bam.bai"
    shutil.copy2(DEMO_BAM, bam_copy)
    shutil.copy2(str(DEMO_BAM) + ".bai", bai_copy)

    with state_client(standalone_app, {"copy": str(bam_copy)}) as (client, state):
        cp = client.post("/api/checkpoints", json={"name": "With copy"}).json()["checkpoint"]

        # Switch active workspace to DEMO_BAM under a different id so we can prove it's untouched
        state.datasets.clear()
        state.dataset_order.clear()
        state.add_dataset("active_keep", str(DEMO_BAM), "Keep Me")
        state.datasets["active_keep"].cluster_assignments = {"keep_read": 7}
        gen_before = workspace_generation(state)

        # Case 1: file changed on disk (same size, flipped byte in tail) -> 409 changed_input_files
        raw = bytearray(bam_copy.read_bytes())
        raw[-1] ^= 0xFF
        bam_copy.write_bytes(bytes(raw))
        r_changed = client.post(f"/api/checkpoints/{cp['id']}/restore", json={})
        assert r_changed.status_code == 409
        assert r_changed.json()["code"] == "changed_input_files"
        assert state.dataset_order == ["active_keep"]
        assert state.datasets["active_keep"].cluster_assignments == {"keep_read": 7}
        assert workspace_generation(state) == gen_before

        # Case 2: file removed -> 409 missing_input_files
        bam_copy.unlink()
        r_missing = client.post(f"/api/checkpoints/{cp['id']}/restore", json={})
        assert r_missing.status_code == 409
        assert r_missing.json()["code"] == "missing_input_files"
        assert state.dataset_order == ["active_keep"]
        assert state.datasets["active_keep"].cluster_assignments == {"keep_read": 7}
        assert workspace_generation(state) == gen_before

        # Case 3: relinking via path_mapping to untouched DEMO_BAM succeeds!
        r_relinked = client.post(
            f"/api/checkpoints/{cp['id']}/restore",
            json={"path_mapping": {str(bam_copy): str(DEMO_BAM)}},
        )
        assert r_relinked.status_code == 200
        assert state.dataset_order == ["copy"]
        assert workspace_generation(state) == gen_before + 1


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_workspace_generation_blocks_stale_mutations_live_state_and_late_cluster_publish(standalone_app, tmp_path, monkeypatch):
    """A late job or stale mutation computed under generation N must never publish into generation N+1."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        cp = client.post("/api/checkpoints", json={"name": "Gen1"}).json()["checkpoint"]
        gen1 = workspace_generation(state)
        assert gen1 == 1

        # Restore bumps generation to 2
        rest = client.post(f"/api/checkpoints/{cp['id']}/restore", json={}).json()
        gen2 = rest["workspace_generation"]
        assert gen2 == gen1 + 1

        # 1. Stale X-FiberBrowser-Workspace-Generation header on a mutation -> 409 workspace_replaced
        stale_qf = client.post(
            "/api/quality_filters",
            json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 200}]},
            headers={WORKSPACE_GENERATION_HEADER: str(gen1)},
        )
        assert stale_qf.status_code == 409
        assert stale_qf.json()["code"] == "workspace_replaced"
        assert state.quality_filters == []

        # 2. Stale live_state push -> 409 workspace_replaced
        stale_live = client.post(
            "/api/render/live_state",
            json={"viewport": {"chrom": "chr19", "start": 0, "end": 1000}, "frontend_state": {}, "workspace_generation": gen1},
        )
        assert stale_live.status_code == 409
        assert stale_live.json()["code"] == "workspace_replaced"

        # 3. Delayed cluster fit that finishes AFTER a workspace generation bump cannot publish!
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:2]
        state.datasets["demo"].cluster_assignments = {"sentinel": 99}

        import services.clustering_endpoint as ce
        orig_cluster = ce.cluster_compact_reads

        def slow_cluster(*args, **kwargs):
            out = orig_cluster(*args, **kwargs)
            # Simulate a concurrent checkpoint restore advancing the workspace generation before publish!
            bump_workspace_generation(state)
            return out

        monkeypatch.setattr(ce, "cluster_compact_reads", slow_cluster)
        late = client.post(
            f"/api/cluster_all?{Q}&min_footprints=0&spanning=false",
            json={"dataset_ids": ["demo"], "peak_regions": regions, "k": 2, "method": "kmeans", "max_reads": 50, "sample_seed": "late"},
        )
        assert late.status_code == 409
        assert late.json()["code"] == "workspace_replaced"
        # Sentinel clustering in the replacement workspace MUST NOT have been overwritten!
        assert state.datasets["demo"].cluster_assignments == {"sentinel": 99}


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_concurrent_restores_commit_only_one(standalone_app, tmp_path, monkeypatch):
    """Two concurrent restores prepared against the same workspace generation: only one commits,
    the other fails with 409 workspace_replaced and disposes its candidate cleanly."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, state):
        cp1 = create_checkpoint(state, name="One")["checkpoint"]
        cp2 = create_checkpoint(state, name="Two")["checkpoint"]

        prep1 = prepare_checkpoint_restore(state, cp1["id"])
        prep2 = prepare_checkpoint_restore(state, cp2["id"])
        assert prep1["workspace_generation"] == prep2["workspace_generation"]

        results = []
        errors = []
        barrier = threading.Barrier(2)

        def worker(cp_id, pid):
            barrier.wait()
            try:
                results.append(restore_checkpoint(state, cp_id, prepare_id=pid))
            except (WorkspaceReplacedError, CheckpointRefusalError) as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=(cp1["id"], prep1["prepare_id"]))
        t2 = threading.Thread(target=worker, args=(cp2["id"], prep2["prepare_id"]))
        t1.start()
        t2.start()
        t1.join(timeout=30)
        t2.join(timeout=30)

        assert len(results) == 1
        assert len(errors) == 1
        assert errors[0].code in ("workspace_replaced", "invalid_prepare_id")


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_consensus_revision_switching_restores_earlier_curation(standalone_app, tmp_path, monkeypatch):
    """Two checkpoints sharing the same consensus job_id with different manual curation revisions:
    restoring the earlier checkpoint reverts to rev 1 instead of keeping rev 2."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from services import consensus_curation as cc
    from services import consensus_workflow as cw

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, state):
        # Install a real schema-valid frozen consensus run (exercises export_session_runs + restore_session_runs + _install_result)
        snapshot = cw._snapshot(state, ["demo"])
        result_v1 = {
            "manifest": {
                "mode": "consensus",
                "parameters": {},
                "region": {"chrom": "chr19", "start": 47514500, "end": 47518500},
                "datasets": [{"dataset_id": "demo", "chemistry": "DddA"}],
            },
            "cross": {"status": "skipped", "edges": []},
            "datasets": {
                "demo": {
                    "units": [
                        {
                            "unit_id": "u1",
                            "read_name": "r1",
                            "strand": "CT",
                            "native_intervals": [[47515000, 47515050], [47515100, 47515150]],
                        }
                    ],
                    "sr": {"status": "skipped", "records": []},
                    "cr": {
                        "status": "complete",
                        "catalog": [
                            {"family": "C1", "consensus_start": 47515000, "consensus_end": 47515050},
                            {"family": "C2", "consensus_start": 47515100, "consensus_end": 47515150},
                        ],
                        "records": [
                            {
                                "unit_id": "u1",
                                "strand": "CT",
                                "proposals": [
                                    {"source_call_id": "sc1", "family": "C1", "interval": [47515000, 47515050], "source_interval": [47515000, 47515050]},
                                    {"source_call_id": "sc2", "family": "C2", "interval": [47515100, 47515150], "source_interval": [47515100, 47515150]},
                                ],
                            }
                        ],
                    },
                    "rescue": {"status": "skipped", "records": []},
                    "split": {"status": "skipped", "records": []},
                }
            },
        }
        job_id = "cons_job_rev_test_1"
        cw._install_result(
            state,
            result_v1,
            snapshot,
            job_id=job_id,
            activate=True,
            message="Rev 1",
            filters={"minimum_model_q": 2.0},
        )
        # Apply Rev 1 curation (merge C1+C2 -> "Rev1")
        cur_v1 = cc.update_curation(state, job_id, {
            "dataset_id": "demo",
            "operation": "merge",
            "family_ids": ["C1", "C2"],
            "label": "Rev1",
            "expected_revision": 0,
        })
        assert cur_v1["manual_groups"][0]["label"] == "Rev1"

        cp_v1 = create_checkpoint(state, name="Consensus Rev 1")["checkpoint"]

        # Mutate the SAME job_id to curation Rev 2 (reset + merge as "Rev2") and change display filter
        cur_reset = cc.update_curation(state, job_id, {
            "dataset_id": "demo",
            "operation": "reset",
            "expected_revision": cur_v1["revision"],
        })
        cur_v2 = cc.update_curation(state, job_id, {
            "dataset_id": "demo",
            "operation": "merge",
            "family_ids": ["C1", "C2"],
            "label": "Rev2",
            "expected_revision": cur_reset["revision"],
        })
        assert cur_v2["manual_groups"][0]["label"] == "Rev2"
        cw.set_filters(state, job_id, {"minimum_model_q": 10.0})

        cp_v2 = create_checkpoint(state, name="Consensus Rev 2")["checkpoint"]

        # Restore Rev 1 -> MUST have Rev1 curation & minimum_model_q=2.0, NOT Rev2!
        restore_checkpoint(state, cp_v1["id"])
        assert cc.get_curation(state, job_id)["manual_groups"][0]["label"] == "Rev1"
        assert state.consensus_workflow_jobs[job_id]["filters"]["minimum_model_q"] == 2.0

        # Switch to Rev 2 -> Rev2 returns!
        restore_checkpoint(state, cp_v2["id"])
        assert cc.get_curation(state, job_id)["manual_groups"][0]["label"] == "Rev2"
        assert state.consensus_workflow_jobs[job_id]["filters"]["minimum_model_q"] == 10.0


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_popout_displayed_read_leak_rejected_on_stage(standalone_app, tmp_path, monkeypatch):
    """If a checkpoint's pop-out displayed_ids contain a read outside its restored read_pool,
    staging refuses with read_identity_mismatch without changing the active workspace."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools"))

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:2]
        fit = client.post(
            f"/api/cluster_all?{Q}&min_footprints=0&spanning=false",
            json={"dataset_ids": ["demo"], "peak_regions": regions, "k": 2, "method": "kmeans", "max_reads": 60, "sample_seed": "lk"},
        ).json()
        cid = next(iter(fit["results"]["demo"]["assignments"].values()))
        pop_id = client.post(
            "/api/datasets/pop_out_clusters",
            json={"sources": [{"source_dataset_id": "demo", "cluster_ids": [cid], "mode": "freeze", "membership": "fit",
                               "origin": {"chrom": "chr19", "start": 47514500, "end": 47518500}}]},
        ).json()["datasets"][0]["id"]

        # Record a bogus parent-only read ID in displayed_ids for the pop-out panel
        cp = create_checkpoint(
            state,
            name="Bad scope",
            panel_read_scopes={
                "demo": {
                    "panel_id": "demo",
                    "state_key": "demo",
                    "dataset_id": "demo",
                    "chrom": "chr19",
                    "start": 47514500,
                    "end": 47518500,
                    "displayed_ids": [],
                },
                pop_id: {
                    "panel_id": pop_id,
                    "state_key": pop_id,
                    "dataset_id": pop_id,
                    "chrom": "chr19",
                    "start": 47514500,
                    "end": 47518500,
                    "displayed_ids": ["parent_only_leaked_read_999999"],
                },
            },
        )["checkpoint"]

        gen_before = workspace_generation(state)
        with pytest.raises(CheckpointRefusalError) as exc_info:
            restore_checkpoint(state, cp["id"])
        assert exc_info.value.code == "read_identity_mismatch"
        assert workspace_generation(state) == gen_before


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_independent_workspaces_and_lab_members_have_isolated_checkpoint_stores(standalone_app, tmp_path, monkeypatch):
    """Restoring a checkpoint on ws-A must never mutate main or ws-B, and lab members keep separate stores."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from types import SimpleNamespace
    from services import runtime
    from services.checkpoint_store import checkpoint_store_root
    from state.browser_state import BrowserState

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, main_state):
        ws_a = BrowserState.fork_for_session(main_state, copy_shared=True, include_data=True)
        ws_b = BrowserState.fork_for_session(main_state, copy_shared=True, include_data=True)

        # Configure distinct read settings on ws-A vs ws-B vs main
        main_state.quality_filters = [{"layer": "nuc", "quality_name": "nq", "min_value": 10}]
        ws_a.quality_filters = [{"layer": "nuc", "quality_name": "nq", "min_value": 111}]
        ws_b.quality_filters = [{"layer": "nuc", "quality_name": "nq", "min_value": 222}]

        with runtime.workspace_context("ws-aaaaaaaaaaaa1111"):
            cp_a = create_checkpoint(ws_a, name="WS-A snapshot")["checkpoint"]
            ws_a.quality_filters = []
            gen_main_before = workspace_generation(main_state)
            gen_b_before = workspace_generation(ws_b)

            restore_checkpoint(ws_a, cp_a["id"])
            assert ws_a.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 111}]
            assert main_state.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 10}]
            assert ws_b.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 222}]
            assert workspace_generation(main_state) == gen_main_before
            assert workspace_generation(ws_b) == gen_b_before

        # Lab member isolation: separate member subdirs when FIBERBROWSER_CHECKPOINT_DIR is unset
        monkeypatch.delenv("FIBERBROWSER_CHECKPOINT_DIR", raising=False)
        monkeypatch.setattr("services.runtime.get_lab_mode", lambda: True)
        monkeypatch.setattr("services.lab.get_config", lambda: SimpleNamespace(state_dir=str(tmp_path / "lab_state")))
        monkeypatch.setattr("services.runtime.current_lab_user", lambda: SimpleNamespace(name="member_a"))
        root_a = checkpoint_store_root()
        monkeypatch.setattr("services.runtime.current_lab_user", lambda: SimpleNamespace(name="member_b"))
        root_b = checkpoint_store_root()
        assert root_a != root_b
        assert root_a.startswith(str(tmp_path / "lab_state"))
        assert root_b.startswith(str(tmp_path / "lab_state"))


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_restore_invariants_contact_map_idempotency_prepare_and_bridge(standalone_app, tmp_path, monkeypatch):
    """Verify independent workspace contact-map refusal, prepared token TTL expiry,
    restore idempotency conflict detection, restore_ack verification handling,
    targeted visible-window capture, and strict pop-out suffix membership."""
    import time as _time
    from types import SimpleNamespace
    from services import runtime
    from services.checkpoints import (
        PREPARED_RESTORE_TTL_S,
        acknowledge_browser_capture,
        acknowledge_browser_restore,
        note_browser_tab,
        pending_checkpoint_op,
        register_restore_op,
        wait_for_restore_ack,
    )

    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools"))

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        cp_a = create_checkpoint(state, name="A")["checkpoint"]
        cp_b = create_checkpoint(state, name="B")["checkpoint"]

        # #2: independent ws-* refuses restoring even a map-free checkpoint if shared dafc_state has a map loaded
        shared_dafc = SimpleNamespace(cool_file="/tmp/main.mcool", bigbed_file=None, bb=None)
        with runtime.workspace_context("ws-sharedmaptest123"):
            with pytest.raises(CheckpointRefusalError) as exc_ws:
                restore_checkpoint(state, cp_a["id"], dafc_state=shared_dafc)
            assert exc_ws.value.code == "unsupported_shared_contact_map"

        # #5: prepared token expired past TTL is refused and disposed
        prep = prepare_checkpoint_restore(state, cp_a["id"])
        pid = prep["prepare_id"]
        state.__dict__["_checkpoint_runtime"]["prepared"][pid]["created_at"] = _time.monotonic() - (PREPARED_RESTORE_TTL_S + 60)
        with pytest.raises(CheckpointRefusalError) as exc_exp:
            restore_checkpoint(state, cp_a["id"], prepare_id=pid)
        assert exc_exp.value.code == "invalid_prepare_id"
        assert pid not in state.__dict__["_checkpoint_runtime"]["prepared"]

        # #28: idempotency key bound to request fingerprint rejects conflicting checkpoint reuse
        r1 = restore_checkpoint(state, cp_a["id"], idempotency_key="idem-restore-1")
        assert r1["success"] is True
        with pytest.raises(CheckpointRefusalError) as exc_idem:
            restore_checkpoint(state, cp_b["id"], idempotency_key="idem-restore-1")
        assert exc_idem.value.code == "idempotency_key_conflict"

        # #20: wrong-generation ack rejected; verified=False reports status='verification_failed' & hydrated=False
        note_browser_tab(state, "tab-vis", window_id="win-vis", visible=True)
        op_id = register_restore_op(state, checkpoint_id=cp_a["id"], new_generation=99)
        bad_gen = acknowledge_browser_restore(state, op_id=op_id, workspace_gen=50, verification={"verified": True})
        assert bad_gen["success"] is False
        ok_fail = acknowledge_browser_restore(state, op_id=op_id, workspace_gen=99, verification={"verified": False})
        assert ok_fail["success"] is True
        res_wait = wait_for_restore_ack(state, op_id, timeout=1.0)
        assert res_wait["hydrated"] is False
        assert res_wait["status"] == "verification_failed"

        # #21: capture with 1 visible + 1 hidden tab targets the visible window and rejects the hidden tab's ack
        note_browser_tab(state, "tab-hid", window_id="win-hid", visible=False)
        cap_result = {}

        def _run_cap():
            cap_result["res"] = create_checkpoint(state, name="Targeted", wait_for_browser=True, browser_timeout=5.0)

        t = threading.Thread(target=_run_cap)
        t.start()
        deadline = _time.monotonic() + 3.0
        op = None
        while _time.monotonic() < deadline:
            op = pending_checkpoint_op(state)
            if op and op["type"] == "capture":
                break
            _time.sleep(0.02)
        assert op is not None and op["target_window_id"] == "win-vis"
        # Hidden tab attempting to hijack the capture ack is rejected!
        hijack = acknowledge_browser_capture(
            state, op_id=op["op_id"],
            payload={
                "window_id": "win-hid",
                "workspace_generation": op["workspace_generation"],
                "viewport": {},
                "frontend_state": {"darkMode": False},
                "panel_read_scopes": {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": ["r1"]}},
            },
        )
        assert hijack["success"] is False
        # Visible target tab succeeds!
        good = acknowledge_browser_capture(
            state, op_id=op["op_id"],
            payload={
                "window_id": "win-vis",
                "workspace_generation": op["workspace_generation"],
                "viewport": {"chrom": "chr19", "start": 47514500, "end": 47518500},
                "frontend_state": {"darkMode": False},
                "panel_read_scopes": {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": ["r1"]}},
            },
        )
        assert good["success"] is True
        t.join(timeout=5.0)
        assert cap_result["res"]["success"] is True

        # #31: non-numeric suffix (e.g. 'read_bogus') is NOT accepted against pool containing only 'read'
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:2]
        fit = client.post(
            f"/api/cluster_all?{Q}&min_footprints=0&spanning=false",
            json={"dataset_ids": ["demo"], "peak_regions": regions, "k": 2, "method": "kmeans", "max_reads": 40, "sample_seed": "s31"},
        ).json()
        cid = next(iter(fit["results"]["demo"]["assignments"].values()))
        pop_ds = client.post(
            "/api/datasets/pop_out_clusters",
            json={"sources": [{"source_dataset_id": "demo", "cluster_ids": [cid], "mode": "freeze", "membership": "fit",
                               "origin": {"chrom": "chr19", "start": 47514500, "end": 47518500}}]},
        ).json()["datasets"][0]
        pop_id = pop_ds["id"]
        from services.read_pools import get_pool_record
        first_member = sorted(get_pool_record(state, pop_id).members)[0]
        cp_bad_suffix = create_checkpoint(
            state,
            name="Bad suffix",
            panel_read_scopes={
                "demo": {
                    "panel_id": "demo", "state_key": "demo", "dataset_id": "demo",
                    "chrom": "chr19", "start": 47514500, "end": 47518500,
                    "displayed_ids": [],
                },
                pop_id: {
                    "panel_id": pop_id, "state_key": pop_id, "dataset_id": pop_id,
                    "chrom": "chr19", "start": 47514500, "end": 47518500,
                    "displayed_ids": [f"{first_member}_bogus"],
                },
            },
        )["checkpoint"]
        with pytest.raises(CheckpointRefusalError) as exc_suf:
            restore_checkpoint(state, cp_bad_suffix["id"])
        assert exc_suf.value.code == "read_identity_mismatch"
