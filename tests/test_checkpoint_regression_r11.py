"""Round 11 adversarial regression tests for Checkpoints Phase 2 (15 HIGH + 9 MED)."""
from __future__ import annotations

import base64
import copy
import errno
import gc
import gzip
import json
import os
import shutil
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "browser"))

from browser_client import BrowserClient
from models.requests import SessionImportRequest
from services import checkpoint_store as cs_mod
from services import workspace_generation as wg_mod
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    compute_payload_content_digest,
    validate_frontend_state_types,
)
from services.checkpoint_store import (
    CheckpointStore,
    _activating_project_marker,
    _fsync_dir,
    is_checkpoint_publishing,
    is_project_publishing,
    list_projects,
    new_project_id,
)
from services.checkpoints import (
    _live_mutation_signature_locked,
    _stage_contact_map,
    acknowledge_browser_capture,
    branch_checkpoint,
    create_checkpoint,
    get_workspace_hydration,
    get_workspace_revision,
    note_browser_tab,
    pending_checkpoint_op,
    request_browser_capture,
    restore_checkpoint,
    restore_recovery_snapshot,
    save_recovery_snapshot,
    update_checkpoint,
    wait_for_restore_ack,
)
from services.genome_loading import state_lock
from services.oriented_regions import display_regions, validate_result
from services.read_pools import ReadPoolRecord, register_pool_record
from services.sessions_endpoint import (
    build_session_export_for_request,
    import_session_for_request,
    restore_session_into_state,
)
from services.workspace_generation import (
    active_checkpoint_id,
    active_checkpoint_ids_for_project,
    bump_manifest_revision,
    set_active_checkpoint_id,
    set_workspace_project_id,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState
from realpath_helpers import DEMO_BAM, state_client

TEST_FASTA = Path(os.environ.get("FIBERBROWSER_TEST_FASTA", "/nonexistent.fa"))


def _make_payload(tag: str = "a", datasets=None, frontend=None, session_extra=None):
    sess = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
        "datasets": list(datasets or []),
        "overlays": [],
        "orthogonal_tracks": [],
        "frontend": dict(frontend or {"tag": tag}),
        **(session_extra or {}),
    }
    p = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": sess,
        "read_settings": {},
        "panel_read_scopes": {},
        "strong_fingerprints": {},
        "external_scan_digests": {},
        "capture_mode": "headless",
    }
    p["content_digest"] = compute_payload_content_digest(p)
    return p


# ---------------------------------------------------------------------------
# R11-H01: Restore never reports precommit refusal after destructive swap
# ---------------------------------------------------------------------------

def test_r11_h01_restore_committed_survives_post_commit_metadata_refresh_error(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    cp = create_checkpoint(ws, name="OrigName")["checkpoint"]
    ws.orthogonal_tracks.append({"id": "live-only", "label": "Live", "path": "/tmp/live.bw"})
    gen_before = workspace_generation(ws)

    orig_get_with_rev = CheckpointStore.get_record_with_revision
    calls = {"n": 0}

    def _inject_rename_and_storage_failure(self, cid):
        calls["n"] += 1
        if calls["n"] == 1:
            rec, rev = orig_get_with_rev(self, cid)
            # Simulate a concurrent peer rename bumping manifest_revision AFTER pre-swap lookup.
            bump_manifest_revision(self.project_id)
            return rec, rev
        raise CheckpointRefusalError("corrupt_checkpoint", "injected transient manifest read refusal")

    with patch.object(CheckpointStore, "get_record_with_revision", _inject_rename_and_storage_failure):
        res = restore_checkpoint(ws, cp["id"], idempotency_key="idem-h01")

    assert res["success"] is True
    assert res["workspace_generation"] == gen_before + 1
    assert res.get("metadata_stale") is True
    assert workspace_generation(ws) == gen_before + 1
    assert not any(t.get("id") == "live-only" for t in ws.orthogonal_tracks)
    # Replaying the same idempotency key returns the committed result cleanly.
    replay = restore_checkpoint(ws, cp["id"], idempotency_key="idem-h01")
    assert replay["workspace_generation"] == res["workspace_generation"]
    assert replay.get("metadata_stale") is True


# ---------------------------------------------------------------------------
# R11-H02: Branch and v3 import gate revision & hydration with 409 mid-publication
# ---------------------------------------------------------------------------

def test_r11_h02_branch_and_v3_import_gate_revision_and_hydration_with_409(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, ws):
        cp = create_checkpoint(ws, name="Base")["checkpoint"]
        observed: dict = {}
        orig_pub = CheckpointStore.publish_checkpoint_visible

        def _spy_branch_pub(self, cp_id, *a, **kw):
            r_rev = client.get("/api/workspace/revision")
            r_hyd = client.get("/api/workspace/hydration")
            observed["branch_rev_status"] = r_rev.status_code
            observed["branch_rev_code"] = r_rev.json().get("code")
            observed["branch_hyd_status"] = r_hyd.status_code
            observed["branch_hyd_code"] = r_hyd.json().get("code")
            return orig_pub(self, cp_id, *a, **kw)

        with patch.object(CheckpointStore, "publish_checkpoint_visible", _spy_branch_pub):
            br = branch_checkpoint(ws, cp["id"], name="Child")

        assert observed["branch_rev_status"] == 409 and observed["branch_rev_code"] == "publication_in_progress"
        assert observed["branch_hyd_status"] == 409 and observed["branch_hyd_code"] == "publication_in_progress"
        # After publication completes, both endpoints expose the complete coherent tuple.
        rev_after = client.get("/api/workspace/revision")
        hyd_after = client.get("/api/workspace/hydration")
        assert rev_after.status_code == 200 and rev_after.json()["active_checkpoint_id"] == br["checkpoint"]["id"]
        assert hyd_after.status_code == 200 and hyd_after.json()["active_checkpoint_id"] == br["checkpoint"]["id"]

        # Same publication gating for v3 import finalization
        from models.requests import SessionExportRequest
        exported = build_session_export_for_request(
            ws, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True)
        )["session"]
        v3_obs: dict = {}
        orig_fin = CheckpointStore.finalize_staged_project_bundle

        def _spy_v3_fin(self, staged, *args, **kwargs):
            r_rev = client.get("/api/workspace/revision")
            r_hyd = client.get("/api/workspace/hydration")
            v3_obs["rev_status"] = r_rev.status_code
            v3_obs["rev_code"] = r_rev.json().get("code")
            v3_obs["hyd_status"] = r_hyd.status_code
            v3_obs["hyd_code"] = r_hyd.json().get("code")
            return orig_fin(self, staged, *args, **kwargs)

        with patch.object(CheckpointStore, "finalize_staged_project_bundle", _spy_v3_fin):
            imp = import_session_for_request(ws, SessionImportRequest(session=exported, import_checkpoints=True))

        assert imp["success"] is True
        assert v3_obs["rev_status"] == 409 and v3_obs["rev_code"] == "publication_in_progress"
        assert v3_obs["hyd_status"] == 409 and v3_obs["hyd_code"] == "publication_in_progress"


# ---------------------------------------------------------------------------
# R11-H03: Durable activation markers survive crash, rollback preserves evidence,
#          and _fsync_dir re-raises genuine storage errors (EIO)
# ---------------------------------------------------------------------------

def test_r11_h03_crash_recovery_of_interrupted_branch_and_v3_import_plus_fsync_eio(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    src = store.save_checkpoint(
        name="Src", kind="manual", payload=_make_payload("src"), summary={},
        created_at=datetime.now(timezone.utc).isoformat(),
    )

    # 1) Branch commits manifest with durable .activating_branches/<id>.json, then process "crashes"
    #    before publish_checkpoint_visible (simulated by clearing in-memory _PUBLISHING_CHECKPOINTS).
    br = store.create_branch_record(
        src["id"], name="CrashedBranch", created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    store.commit_hidden_branch_manifest(br["id"])
    assert os.path.isfile(store._activating_branch_path(br["id"]))
    cs_mod._PUBLISHING_CHECKPOINTS.discard((store.project_dir, br["id"]))

    # On restart (fresh CheckpointStore), uncommitted branch is deterministically rolled back!
    restarted = CheckpointStore(pid, root_dir=root)
    ids_after_restart = [r["id"] for r in restarted.list_records()]
    assert ids_after_restart == [src["id"]]
    assert not os.path.isfile(restarted._checkpoint_path(br["id"]))
    assert not os.path.isfile(restarted._activating_branch_path(br["id"]))

    # 2) Rollback failure inside abort_hidden_checkpoint preserves marker, cache, and hidden flag.
    br2 = restarted.create_branch_record(
        src["id"], name="AbortFailBranch", created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    restarted.commit_hidden_branch_manifest(br2["id"])
    real_write = cs_mod._atomic_write_json

    def _fail_rollback_manifest(path, obj):
        if str(path).endswith("manifest.json"):
            raise OSError(errno.EIO, "disk I/O error during rollback")
        return real_write(path, obj)

    with patch.object(cs_mod, "_atomic_write_json", side_effect=_fail_rollback_manifest):
        with pytest.raises(OSError):
            restarted.abort_hidden_checkpoint(br2["id"])
    assert is_checkpoint_publishing(restarted.project_dir, br2["id"])
    assert os.path.isfile(restarted._activating_branch_path(br2["id"]))
    assert os.path.isfile(restarted._checkpoint_path(br2["id"]))
    # Clean up in-memory guard -> next restart rolls it back cleanly.
    cs_mod._PUBLISHING_CHECKPOINTS.discard((restarted.project_dir, br2["id"]))
    assert [r["id"] for r in CheckpointStore(pid, root_dir=root).list_records()] == [src["id"]]

    # 3) Interrupted v3 import (renamed dir still carrying .activating_project.json) cleaned on restart.
    v3_pid = new_project_id()
    v3_store = CheckpointStore(v3_pid, root_dir=root)
    bundle = restarted.export_project_bundle()
    staged = v3_store.stage_import_project_bundle(
        entries=bundle["entries"],
        objects=bundle["objects"],
        thumbnails=bundle["thumbnails"],
        limits=bundle["limits"],
        defer_manifest=False,
        write_activating_marker=True,
    )
    v3_store.begin_project_publication()
    v3_store.publish_staged_project_bundle(staged, record_as_last=False)
    assert os.path.isfile(_activating_project_marker(v3_store.project_dir))
    # Simulate process crash (in-memory guard gone, marker still on disk).
    v3_store.end_project_publication()
    assert not is_project_publishing(v3_pid)
    projs = list_projects(root_dir=root)
    assert all(p["project_id"] != v3_pid for p in projs)
    assert not os.path.exists(v3_store.project_dir)

    # 4) _fsync_dir re-raises genuine storage error (EIO), ignores unsupported EINVAL.
    with patch("services.checkpoint_store.os.fsync", side_effect=OSError(errno.EIO, "I/O error")):
        with pytest.raises(OSError) as eio_exc:
            _fsync_dir(str(tmp_path))
        assert eio_exc.value.errno == errno.EIO
    with patch("services.checkpoint_store.os.fsync", side_effect=OSError(errno.EINVAL, "not supported")):
        _fsync_dir(str(tmp_path))


# ---------------------------------------------------------------------------
# R11-H04: Panel genome & consensus edits change mutation signature AND
#          invalidate safety protection tokens minted before the edit
# ---------------------------------------------------------------------------

def test_r11_h04_mutation_signature_and_protection_token_catch_same_gen_panel_and_consensus_edits(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    cp = create_checkpoint(ws, name="Target")["checkpoint"]

    with state_lock(ws):
        sig0 = _live_mutation_signature_locked(ws)

    # Panel genome assignment mutation changes signature!
    ws.dataset_genomes = {"ds1": "dm6"}
    with state_lock(ws):
        sig1 = _live_mutation_signature_locked(ws)
    assert sig1 != sig0

    # Panel genome start locus mutation changes signature!
    ws.panel_genome_loci = {"ds1": {"key": "dm6", "locus": {"chrom": "chr2L", "start": 1, "end": 100}}}
    with state_lock(ws):
        sig2 = _live_mutation_signature_locked(ws)
    assert sig2 != sig1

    # Consensus filters / curation edits change signature without changing job ID/status/artifact_dir!
    ws.consensus_workflow_lock = threading.Lock()
    ws.consensus_workflow_active = {}
    ws.consensus_workflow_jobs = {
        "job1": {
            "status": "complete",
            "artifact_dir": "/tmp/cw1",
            "filters": {"show_low_conf": False},
            "_curation": {"history": []},
        }
    }
    with state_lock(ws):
        sig3 = _live_mutation_signature_locked(ws)
    ws.consensus_workflow_jobs["job1"]["filters"]["show_low_conf"] = True
    with state_lock(ws):
        sig4 = _live_mutation_signature_locked(ws)
    assert sig4 != sig3
    ws.consensus_workflow_jobs["job1"]["_curation"]["history"].append({"op": "merge", "from": "c1", "to": "c2"})
    with state_lock(ws):
        sig5 = _live_mutation_signature_locked(ws)
    assert sig5 != sig4

    # Safety backup binds its protection_token to the captured mutation signature;
    # an intervening same-generation edit BEFORE restore admission is refused with 409 workspace_mutated!
    ws.consensus_workflow_jobs = {}
    safety = create_checkpoint(
        ws,
        name="Before restore",
        kind="automatic",
        reason="before_restore",
        protect_checkpoint_id=cp["id"],
    )
    tok = safety["protection_token"]
    assert tok
    ws.dataset_genomes = {"ds1": "hg38"}  # intervening same-gen edit AFTER safety backup
    with pytest.raises(CheckpointRefusalError) as exc_mut:
        restore_checkpoint(ws, cp["id"], protection_token=tok)
    assert exc_mut.value.code == "workspace_mutated"
    assert exc_mut.value.status_code == 409


# ---------------------------------------------------------------------------
# R11-H05: Incomplete legacy tracks & contact_map refuse without harming live work
# ---------------------------------------------------------------------------

def test_r11_h05_incomplete_legacy_tracks_and_contact_map_refused_without_clobbering_live(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.orthogonal_tracks.append({"id": "existing", "label": "KeepMe", "path": "/tmp/keep.bw"})
    gen0 = workspace_generation(ws)

    # 1) Legacy `tracks` alias with nonexistent path MUST refuse and preserve existing live track!
    with pytest.raises(CheckpointRefusalError):
        import_session_for_request(
            ws,
            SessionImportRequest(session={"version": "2.0", "tracks": [{"id": "missing", "path": "/nonexistent/test.bw"}]}),
        )
    assert workspace_generation(ws) == gen0
    assert [t["id"] for t in ws.orthogonal_tracks] == ["existing"]

    # 2) Incomplete non-empty contact_map lacking cool_file MUST refuse and preserve existing live track!
    with pytest.raises(CheckpointRefusalError) as cm_exc:
        import_session_for_request(
            ws,
            SessionImportRequest(session={"version": "2.0", "contact_map": {"current_resolution": 5000, "bigbed_file": "/missing.bb"}}),
        )
    assert cm_exc.value.code == "incomplete_contact_map"
    assert workspace_generation(ws) == gen0
    assert [t["id"] for t in ws.orthogonal_tracks] == ["existing"]


# ---------------------------------------------------------------------------
# R11-H06: Capture ACK requires ALL visible panels (allowing collapsed null)
#          and direct recovery rejects unsettled displayed_ids:null
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r11_h06_capture_ack_visible_panel_completeness_and_recovery_unsettled_skip(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"ds1": str(DEMO_BAM), "ds2": str(DEMO_BAM)}) as (_client, ws):
        note_browser_tab(ws, "tab-1", window_id="win-1", visible=True)
        out: dict = {}
        t = threading.Thread(target=lambda: out.setdefault("res", request_browser_capture(ws, timeout=5.0)))
        t.start()
        deadline = time.monotonic() + 2.0
        while pending_checkpoint_op(ws) is None and time.monotonic() < deadline:
            time.sleep(0.01)
        op = pending_checkpoint_op(ws)
        assert op is not None

        two_visible = [
            {"id": "p1", "contentType": "dataset", "datasetId": "ds1", "stateKey": "ds1", "collapsed": False},
            {"id": "p2", "contentType": "dataset", "datasetId": "ds2", "stateKey": "ds2", "collapsed": False},
        ]
        # Omitting visible ds2 MUST be rejected 400!
        bad = acknowledge_browser_capture(
            ws,
            op_id=op["op_id"],
            window_id="win-1",
            payload={
                "workspace_generation": op["workspace_generation"],
                "frontend_state": {"panels": two_visible},
                "panel_read_scopes": {"ds1": {"dataset_id": "ds1", "displayed_ids": ["r1"]}},
            },
        )
        assert bad["success"] is False and bad["status_code"] == 400

        # Collapsing p2 allows null displayed_ids on p2 while p1 is settled -> ACCEPTED!
        one_collapsed = [
            two_visible[0],
            {"id": "p2", "contentType": "dataset", "datasetId": "ds2", "stateKey": "ds2", "collapsed": True},
        ]
        good = acknowledge_browser_capture(
            ws,
            op_id=op["op_id"],
            window_id="win-1",
            payload={
                "workspace_generation": op["workspace_generation"],
                "frontend_state": {"panels": one_collapsed},
                "panel_read_scopes": {
                    "ds1": {"dataset_id": "ds1", "displayed_ids": ["r1"]},
                    "ds2": {"dataset_id": "ds2", "displayed_ids": None},
                },
            },
        )
        assert good["success"] is True
        t.join(timeout=5.0)

        # Direct recovery submission with unsettled displayed_ids:None MUST skip and preserve previous recovery!
        good_rec = save_recovery_snapshot(
            ws,
            frontend_state={"panels": two_visible, "sessionName": "VERIFIED"},
            panel_read_scopes={
                "ds1": {"dataset_id": "ds1", "displayed_ids": ["r1"]},
                "ds2": {"dataset_id": "ds2", "displayed_ids": ["r2"]},
            },
        )
        assert good_rec["skipped"] is False
        unsettled_rec = save_recovery_snapshot(
            ws,
            frontend_state={"panels": two_visible, "sessionName": "UNSETTLED"},
            panel_read_scopes={
                "ds1": {"dataset_id": "ds1", "displayed_ids": None},
                "ds2": {"dataset_id": "ds2", "displayed_ids": ["r2"]},
            },
        )
        assert unsettled_rec["skipped"] is True
        assert unsettled_rec["reason"] == "no_displayed_read_scope"
        # Previous verified recovery remains intact on disk.
        st = CheckpointStore(workspace_project_id(ws))
        assert st.get_recovery_record()["content_digest"] == good_rec["recovery"]["content_digest"]


# ---------------------------------------------------------------------------
# R11-H07, R11-H08, R11-M09: Schema validation for ghost refills, nested lists,
#                            annotationSettings allowlist, Gallery matrices & legacy
# ---------------------------------------------------------------------------

def test_r11_h07_h08_m09_frontend_schema_refills_nested_annotation_and_gallery_contract():
    # R11-H07: Ghost savedClusterRefills rejected against session datasets!
    err_refill = validate_frontend_state_types(
        {"savedClusterRefills": {"ghost": {"datasetId": "ghost", "workingReadIds": ["r1"]}}},
        session_dataset_ids={"real_ds"},
    )
    assert err_refill and "ghost" in err_refill

    # R11-H08: Null item in cooccClusterSelections & unauthorized annotationSettings keys rejected!
    err_coocc = validate_frontend_state_types({"cooccClusterSelections": [None]})
    assert err_coocc and "cooccClusterSelections[0]" in err_coocc

    err_ann = validate_frontend_state_types({"annotationSettings": {"datasets": [{"id": "unrestored"}]}})
    assert err_ann and "annotationSettings" in err_ann

    # Valid allowlisted annotationSettings accepted!
    assert validate_frontend_state_types({
        "annotationSettings": {
            "enabledAnnotationTypes": ["TF"],
            "annotationThresholds": {"TF": 0.8},
            "annotationColors": {"TF": "#ff0000"},
            "annotationOpacityMin": 0.2,
            "annotationOpacityMax": 0.9,
        }
    }) is None

    # R11-M09: Kept Gallery with matrices-only (no series) AND legacy status both accepted; empty supplied refused!
    assert validate_frontend_state_types({
        "plotsGallery": {
            "entries": [
                {
                    "id": "g_mat",
                    "status": "kept",
                    "stateId": "s1",
                    "data": {"ds1": {}},
                    "computedFor": {"chrom": "chr1", "start": 100, "end": 500},
                    "supplied": {"matrices": [{"id": "m1", "rows": [{"label": "r1", "values": [1.0, 2.0]}]}]},
                },
                {
                    "id": "g_leg",
                    "status": "legacy",
                    "stateId": "s1",
                    "data": {"ds1": {}},
                    "computedFor": {"chrom": "chr1", "start": 100, "end": 500},
                },
            ],
            "states": {"s1": {}},
        }
    }) is None
    err_empty_sup = validate_frontend_state_types({
        "plotsGallery": {
            "entries": [{
                "id": "g_empty",
                "status": "kept",
                "stateId": "s1",
                "data": {"ds1": {}},
                "computedFor": {"chrom": "chr1", "start": 100, "end": 500},
                "supplied": {},
            }],
            "states": {"s1": {}},
        }
    })
    assert err_empty_sup and "supplied" in err_empty_sup


# ---------------------------------------------------------------------------
# R11-H10 & R11-M02: Active auto protected from age/count/byte eviction,
#                    v3 early refusal releases protection token (never expires:inf),
#                    and release triggers post-release retention cleanup
# ---------------------------------------------------------------------------

def test_r11_h10_m02_active_age_protection_and_v3_early_refusal_releases_token(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    pid = workspace_project_id(ws, create=True)
    store = CheckpointStore(pid, root_dir=str(tmp_path / "projects"), max_auto_checkpoints=2, auto_retention_days=14)
    old_ts = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
    active_auto = store.save_checkpoint(
        name="ActiveOldAuto", kind="automatic", reason="before_restore",
        payload=_make_payload("active-old"), summary={}, created_at=old_ts,
    )
    set_active_checkpoint_id(ws, active_auto["id"])

    # R11-H10: 15-day-old active automatic checkpoint survives BOTH age sweep and count/byte eviction!
    recs = store.list_records(prune_expired=True)
    assert [r["id"] for r in recs] == [active_auto["id"]]

    # R11-M02: Malformed v3 checkpoints section MUST release claimed protection token (never leave expires=inf)!
    safety = create_checkpoint(ws, name="Safety", kind="automatic", reason="before_session_replace")
    tok = safety["protection_token"]
    assert tok
    with pytest.raises(CheckpointRefusalError) as exc_bad:
        import_session_for_request(
            ws,
            SessionImportRequest(
                session={
                    "version": "3.0",
                    "active": {"version": "2.0", "datasets": []},
                    "checkpoints": "NOT_A_DICT",
                },
                protection_token=tok,
                import_checkpoints=True,
            ),
        )
    assert exc_bad.value.code == "corrupt_checkpoint"
    # Token MUST have been released (no longer active/pinned in _PROJECT_PROTECTIONS)!
    assert store.is_protection_token_active(tok) is False
    prot_bucket = cs_mod._PROJECT_PROTECTIONS.get(store.project_dir) or {}
    assert tok not in prot_bucket


# ---------------------------------------------------------------------------
# R11-H11: Stale-generation DELETE /api/datasets/{id} refused 409 without mutating replacement
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r11_h11_stale_generation_dataset_delete_refused_409(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"ds1": str(DEMO_BAM)}) as (client, ws):
        cp = create_checkpoint(ws, name="Gen1")["checkpoint"]
        gen1 = workspace_generation(ws)
        restore_checkpoint(ws, cp["id"])
        assert workspace_generation(ws) == gen1 + 1

        # Stale DELETE from gen1 MUST fail with 409 workspace_replaced and leave replacement ds1 intact!
        resp = client.delete(
            "/api/datasets/ds1",
            headers={"X-FiberBrowser-Workspace-Generation": str(gen1)},
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "workspace_replaced"
        assert "ds1" in ws.datasets


# ---------------------------------------------------------------------------
# R11-H12: Python client _workspace_has_work fails closed on missing/negative/malformed fields
#          and detects savedClusters; load_genome/load_fasta/set_fasta/cluster_all call safety
# ---------------------------------------------------------------------------

def test_r11_h12_python_client_work_detection_and_reference_cluster_safety():
    class ProbeClient(BrowserClient):
        def __init__(self, responses):
            self.url = "http://test"
            self._responses = dict(responses)
            self.safety_calls = []
            self.post_calls = []

        def _get(self, endpoint, params=None):
            return self._responses[endpoint]

        def _maybe_safety_checkpoint(self, name, **kwargs):
            self.safety_calls.append((name, kwargs))
            return {"workspace_generation": 3, "project_id": "proj-1", "protection_token": "prot:tok"}

        def _post(self, endpoint, data=None, params=None, headers=None):
            self.post_calls.append((endpoint, data, params, headers))
            return {"success": True}

        def _post_response(self, endpoint, data=None, params=None, timeout=30, headers=None):
            self.post_calls.append((endpoint, data, params, headers))
            return SimpleNamespace(json=lambda: {"success": True})

        def _release_protection_best_effort(self, receipt):
            pass

    base_empty = {
        "/api/datasets": {"datasets": []},
        "/api/tracks": {"tracks": []},
        "/api/annotations/files": {"files": []},
        "/api/dafc/status": {"loaded": False},
        "/api/status": {"datasets": 0, "has_fasta": False},
        "/api/render/live_state": {"available": False},
    }
    assert ProbeClient(base_empty)._workspace_has_work() is False

    # Every Review R11-H12 probe case MUST return True!
    assert ProbeClient({**base_empty, "/api/dafc/status": {}})._workspace_has_work() is True
    assert ProbeClient({**base_empty, "/api/status": {"datasets": -1}})._workspace_has_work() is True
    assert ProbeClient({**base_empty, "/api/status": {}})._workspace_has_work() is True
    assert ProbeClient({
        **base_empty,
        "/api/render/live_state": {"available": True, "frontend_state": {"savedClusters": [{"id": "sc1"}]}},
    })._workspace_has_work() is True
    assert ProbeClient({
        **base_empty,
        "/api/render/live_state": {"available": True, "frontend_state": {"plotsGallery": {"entries": 3}}},
    })._workspace_has_work() is True

    # Reference & clustering methods invoke automatic safety checkpoint by default!
    pc = ProbeClient(base_empty)
    pc.load_genome("dm6")
    pc.load_fasta("/tmp/ref.fa")
    pc.set_fasta("/tmp/ref2.fa")
    pc.cluster_all(peak_regions=[], k=2, chrom="chr1", start=1, end=100)
    reasons = [c[1]["reason"] for c in pc.safety_calls]
    assert reasons == [
        "before_reference_change",
        "before_reference_change",
        "before_reference_change",
        "before_cluster",
    ]


# ---------------------------------------------------------------------------
# R11-H13: Staged 'keep' contact map revalidates live identity at commit time
# ---------------------------------------------------------------------------

def test_r11_h13_staged_keep_contact_map_revalidates_at_commit(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    fake_mcool = tmp_path / "map.mcool"
    fake_mcool.write_bytes(b"placeholder")
    dafc = SimpleNamespace(
        clr=object(),
        cool_file=str(fake_mcool),
        bigbed_file=None,
        bb=None,
        resolutions=[5000, 10000],
        current_resolution=5000,
        chroms=[],
        chrom_expected_cache={},
        chrom_expected_computing=set(),
    )
    ws = BrowserState(None)
    cp = create_checkpoint(ws, name="WithCM", dafc_state=dafc)["checkpoint"]
    from services.checkpoints import prepare_checkpoint_restore
    prep = prepare_checkpoint_restore(ws, cp["id"], dafc_state=dafc)
    # Concurrent mutation changes loaded contact-map resolution AFTER staging 'keep'!
    dafc.current_resolution = 10000
    with pytest.raises(CheckpointRefusalError) as cm_exc:
        restore_checkpoint(ws, cp["id"], prepare_id=prep["prepare_id"], dafc_state=dafc)
    assert cm_exc.value.code == "workspace_mutated"
    assert cm_exc.value.status_code == 409


# ---------------------------------------------------------------------------
# R11-H14: active_checkpoint_ids_for_project never self-deadlocks on weakref GC
# ---------------------------------------------------------------------------

def test_r11_h14_live_workspace_registry_no_lock_reentry_deadlock():
    class TrackedWS:
        pass

    pid = f"proj-h14-{os.getpid()}"
    ws1 = TrackedWS()
    ws2 = TrackedWS()
    set_workspace_project_id(ws1, pid)
    set_active_checkpoint_id(ws1, "cp-h14-1")
    set_workspace_project_id(ws2, pid)
    set_active_checkpoint_id(ws2, "cp-h14-2")

    # Instrument _GUARD with a strict non-reentrant detector: any nested acquire raises RuntimeError!
    real_lock = wg_mod._GUARD
    held_by_thread = {"tid": None}

    class NonReentrantDetector:
        def __enter__(self):
            tid = threading.get_ident()
            if held_by_thread["tid"] == tid:
                raise RuntimeError("Self-deadlock detected: _GUARD re-entered on same thread!")
            real_lock.acquire()
            held_by_thread["tid"] = tid
            return self

        def __exit__(self, *exc):
            held_by_thread["tid"] = None
            real_lock.release()

    with patch.object(wg_mod, "_GUARD", NonReentrantDetector()):
        assert active_checkpoint_ids_for_project(pid) == {"cp-h14-1", "cp-h14-2"}
        # Drop external references & trigger GC while querying registry repeatedly.
        del ws1
        gc.collect()
        assert active_checkpoint_ids_for_project(pid) == {"cp-h14-2"}
        del ws2
        gc.collect()
        assert active_checkpoint_ids_for_project(pid) == set()


# ---------------------------------------------------------------------------
# R11-M01: Zero filesystem I/O under state_lock during candidate FASTA load
#          and live last-reference read-pool dataset removal
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r11_m01_zero_fs_io_under_state_lock_on_candidate_fasta_and_pool_remove(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    pool_root = tmp_path / "read_pools"
    pool_dir = pool_root / "art-m01"
    pool_dir.mkdir(parents=True)
    (pool_dir / "dummy.bam").write_bytes(b"bam")

    ws = BrowserState(None)
    ws.datasets["pool_ds"] = SimpleNamespace(id="pool_ds", paths=[str(pool_dir / "dummy.bam")], read_pool={"mode": "frozen"})
    ws.dataset_order = ["pool_ds"]
    rec = ReadPoolRecord(
        dataset_id="pool_ds",
        metadata={"mode": "frozen"},
        members=frozenset(["r1"]),
        starting_members=frozenset(["r1"]),
        fit_members=frozenset(["r1"]),
        windows=[],
        source_paths=[str(DEMO_BAM)],
        source_fingerprints={},
        materialized_dir=str(pool_dir),
        materialized_paths=[str(pool_dir / "dummy.bam")],
        artifact_key="art-m01",
        source_policy={},
        admissions=[],
        library_indices=[0],
        source_molecule_groups=[],
    )
    register_pool_record(ws, rec)

    violations: list[str] = []
    real_rmtree = shutil.rmtree
    ws_lock = state_lock(ws)

    def _guarded_rmtree(path, *a, **kw):
        # Probe whether ws's state_lock is currently held from another thread!
        other_acquired = [False]

        def _probe():
            if ws_lock.acquire(blocking=False):
                other_acquired[0] = True
                ws_lock.release()

        t = threading.Thread(target=_probe)
        t.start()
        t.join(timeout=2.0)
        if not other_acquired[0]:
            violations.append(f"shutil.rmtree({path}) ran under state_lock")
        return real_rmtree(path, *a, **kw)

    with patch("services.read_pools.read_pool_dir", return_value=str(pool_root)), \
         patch("services.read_pools.read_pool_dir_path", return_value=str(pool_root)), \
         patch("services.read_pools.shutil.rmtree", side_effect=_guarded_rmtree):
        ws.remove_dataset("pool_ds")

    assert violations == [], f"Filesystem I/O occurred under state_lock: {violations}"
    assert not pool_dir.exists()

    # Candidate FASTA reconstruction MUST NOT hold candidate's state_lock during os.stat!
    if TEST_FASTA.exists():
        cand = BrowserState(None)
        cand_lock = state_lock(cand)
        stat_violations: list[str] = []
        real_exists = os.path.exists

        def _guarded_exists(p):
            if str(p) == str(TEST_FASTA):
                acq = [False]

                def _probe_c():
                    if cand_lock.acquire(blocking=False):
                        acq[0] = True
                        cand_lock.release()

                t = threading.Thread(target=_probe_c)
                t.start()
                t.join(timeout=2.0)
                if not acq[0]:
                    stat_violations.append("os.path.exists(fasta) ran under candidate state_lock")
            return real_exists(p)

        with patch("state.browser_state.os.path.exists", side_effect=_guarded_exists):
            res = restore_session_into_state(
                cand,
                {"version": "2.0", "datasets": [], "reference": {"fasta_path": str(TEST_FASTA)}},
                bump_generation=False,
                is_staged_candidate=True,
            )
        assert res["success"] is True
        assert stat_violations == [], f"Candidate FASTA load ran under state_lock: {stat_violations}"


# ---------------------------------------------------------------------------
# R11-M03: Empty companion_layers explicitly serialized; mapped companion paths verified
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r11_m03_companion_layers_explicit_empty_and_path_mapped_verification(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from services.sessions_endpoint import build_session_core
    ws = BrowserState(None)
    ws.datasets["d1"] = SimpleNamespace(
        id="d1", label="D1", paths=[str(DEMO_BAM)], color="#000", data_type="bam",
        is_remote=False, layer_type="nuc", available_layers={"nuc": True},
        derived_layers={}, companion_layers={},
    )
    ws.dataset_order = ["d1"]
    sess = build_session_core(ws, compute_file_fingerprints=False, export_hub_scans=False)
    assert "companion_layers" in sess["datasets"][0]
    assert sess["datasets"][0]["companion_layers"] == {}

    # Relinked companion path verified against post-path_mapping effective_session!
    bam_copy = tmp_path / "moved.bam"
    shutil.copy2(DEMO_BAM, bam_copy)
    bai_src = Path(str(DEMO_BAM) + ".bai")
    if bai_src.exists():
        shutil.copy2(bai_src, tmp_path / "moved.bam.bai")
    comp_new = tmp_path / "moved_fire.bb"
    comp_new.write_bytes(b"bb-placeholder")
    cand = BrowserState(None)
    orig_session = {
        "version": "2.0",
        "datasets": [{
            "id": "d1",
            "label": "D1",
            "paths": ["/old/demo.bam"],
            "companion_layers": {"fire": "/old/fire.bb"},
        }],
    }
    res = restore_session_into_state(
        cand,
        copy.deepcopy(orig_session),
        path_mapping={"/old/demo.bam": str(bam_copy), "/old/fire.bb": str(comp_new)},
        bump_generation=False,
        is_staged_candidate=True,
    )
    assert res["success"] is True
    assert res["effective_session"]["datasets"][0]["companion_layers"]["fire"] == str(comp_new)
    from services.checkpoints import _validate_staged_candidate
    v = _validate_staged_candidate(cand, {"session": orig_session, "panel_read_scopes": {}}, res)
    assert v["datasets"] == 1


# ---------------------------------------------------------------------------
# R11-M04: Pooled windows contradicting unit genomic provenance are rejected
# ---------------------------------------------------------------------------

def test_r11_m04_oriented_regions_rejects_window_contradicting_unit_provenance():
    bad_result = {
        "manifest": {
            "region": {"chrom": "oriented_BED", "start": 0, "end": 500},
            "pooling": {"windows": [{"dataset_id": "demo", "chrom": "chr2", "start": 100, "end": 600, "strand": "+"}]},
        },
        "datasets": {
            "demo": {
                "units": [{
                    "unit_id": "u1",
                    "genomic_provenance": {"window": {"chrom": "chr1", "start": 100, "end": 600, "strand": "+"}},
                }],
            },
        },
    }
    with pytest.raises(ValueError, match="contradicts manifest.pooling.windows"):
        validate_result(bad_result)

    # Positive control: matching window validates AND display_regions returns it on chr1!
    good_result = copy.deepcopy(bad_result)
    good_result["manifest"]["pooling"]["windows"][0]["chrom"] = "chr1"
    validate_result(good_result)
    regs = display_regions(good_result, "demo", "chr1")
    assert regs == [{"chrom": "chr1", "start": 100, "end": 600}]


# ---------------------------------------------------------------------------
# R11-M06: /api/session/check_files unwraps v3 active & historical payloads
# ---------------------------------------------------------------------------

def test_r11_m06_check_files_validates_v3_active_and_historical_read_pools(standalone_app):
    with state_client(standalone_app, {}) as (client, _ws):
        r_active = client.post("/api/session/check_files", json={
            "session": {
                "version": "3.0",
                "active": {
                    "version": "2.0",
                    "datasets": [{"id": "d1", "read_pool": {"source_paths": 3}}],
                },
            }
        })
        assert r_active.status_code == 400
        assert r_active.json()["code"] == "corrupt_session"

        bad_hist_obj = base64.b64encode(gzip.compress(json.dumps({
            "session": {"version": "2.0", "datasets": [{"id": "d2", "read_pool": {"source_paths": 99}}]}
        }).encode("utf-8"))).decode("ascii")
        r_hist = client.post("/api/session/check_files", json={
            "session": {
                "version": "3.0",
                "active": {"version": "2.0", "datasets": []},
                "checkpoints": {"entries": []},
                "objects": {"a" * 64: bad_hist_obj},
            }
        })
        assert r_hist.status_code == 400
        assert r_hist.json()["code"] == "corrupt_session"


# ---------------------------------------------------------------------------
# R11-M07: Plasmid link restoration refuses conflicting map_chrom vs map_path
#          and ambiguous duplicate-path datasets
# ---------------------------------------------------------------------------

def test_r11_m07_plasmid_links_refuse_conflicting_map_path_and_ambiguous_datasets(tmp_path):
    from services.plasmid_reconcile import restore_session_links

    map_a = tmp_path / "map_a.gb"
    map_b = tmp_path / "map_b.gb"
    map_a.write_text("A")
    map_b.write_text("B")
    bam = tmp_path / "reads.bam"
    bam.write_bytes(b"bam")

    st = SimpleNamespace(
        plasmid_metadata={
            "pA": {"source": "plasmid_map", "path": str(map_a), "length": 1000},
            "pB": {"source": "plasmid_map", "path": str(map_b), "length": 1000},
        },
        datasets={
            "ds1": SimpleNamespace(id="ds1", paths=[str(bam)]),
            "ds2": SimpleNamespace(id="ds2", paths=[str(bam)]),
        },
    )
    # Conflicting map_chrom ("pA") vs map_path (map_b) MUST raise ValueError!
    with pytest.raises(ValueError, match="conflicts with saved map_path"):
        restore_session_links(st, [{
            "map_chrom": "pA",
            "map_path": str(map_b),
            "paths": [str(bam)],
            "contig": "c1",
            "offset": 0,
        }])

    # Ambiguous duplicate-path datasets without dataset_id MUST raise ValueError!
    with pytest.raises(ValueError, match="Ambiguous dataset match"):
        restore_session_links(st, [{
            "map_chrom": "pA",
            "map_path": str(map_a),
            "paths": [str(bam)],
            "contig": "c1",
            "offset": 0,
        }])


# ---------------------------------------------------------------------------
# R11-M08: Nonblocking restore validates oversized browser_timeout AND
#          active waiters prevent op pruning
# ---------------------------------------------------------------------------

def test_r11_m08_nonblocking_timeout_validated_and_active_waiters_protected(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    cp = create_checkpoint(ws, name="T")["checkpoint"]

    with pytest.raises(CheckpointRefusalError) as exc_to:
        restore_checkpoint(ws, cp["id"], wait_for_browser=False, browser_timeout=1e20)
    assert exc_to.value.code == "invalid_timeout"
    assert exc_to.value.status_code == 400

    # Active waiter keeps its op visible and unpruned even if >64 ops accumulate.
    note_browser_tab(ws, "tab-1", window_id="win-1", visible=True)
    r = restore_checkpoint(ws, cp["id"], wait_for_browser=False, browser_timeout=2.0)
    op_id = r["op_id"]
    from services.checkpoints import _BRIDGE_LOCK, _prune_ops_locked, _runtime_bucket_locked
    wait_res: dict = {}
    t = threading.Thread(target=lambda: wait_res.setdefault("r", wait_for_restore_ack(ws, op_id, timeout=1.0)))
    t.start()
    time.sleep(0.05)
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        assert bucket["ops"][op_id]["active_waiters"] >= 1
        # Artificially expire created_at & add 70 done ops -> active waiter op MUST NOT be pruned!
        bucket["ops"][op_id]["deadline"] = time.monotonic() - 10.0
        for i in range(70):
            bucket["ops"][f"done-{i}"] = {"op_id": f"done-{i}", "done": True, "created_at": 1.0}
        _prune_ops_locked(bucket)
        assert op_id in bucket["ops"]
        bucket["ops"][op_id]["done"] = True
        bucket["ops"][op_id]["result"] = {"hydrated": True}
        bucket["ops"][op_id]["event"].set()
    t.join(timeout=3.0)
    assert wait_res["r"]["hydrated"] is True
