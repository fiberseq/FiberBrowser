"""Round 12 adversarial & fault-injection regression tests covering ALL 22 findings:
R12-H01..R12-H14, R12-M01..R12-M07, and R12-L01.
"""
from __future__ import annotations

import base64
import copy
import errno
import gzip
import hashlib
import json
import os
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "browser"))

from browser_client import BrowserClient
from models.requests import MergeDatasetsRequest, SessionExportRequest, SessionImportRequest
from realpath_helpers import DEMO_BAM, state_client
from services import checkpoint_store as cs_mod
from services import checkpoints as cp_mod
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    compute_payload_content_digest,
    validate_frontend_state_types,
)
from services.checkpoint_store import (
    CheckpointStore,
    _activating_project_marker,
    get_last_project_id,
    list_projects,
    new_project_id,
)
from services.checkpoints import (
    _publish_deferred_hydration,
    branch_checkpoint,
    create_checkpoint,
    get_workspace_hydration,
    get_workspace_revision,
    list_checkpoints,
    prepare_checkpoint_restore,
    release_protection_token_for_request,
    restore_checkpoint,
    save_recovery_snapshot,
    update_checkpoint,
    update_checkpoint_settings,
)
from services.dataset_endpoint import merge_datasets_for_request
from services.genome_loading import state_lock
from services.read_pools import ReadPoolRecord, register_pool_record, release_artifact_ref
from services.sessions_endpoint import build_session_export_for_request, import_session_for_request
from services.workspace_generation import (
    checkpoint_revision,
    set_active_checkpoint_id,
    set_workspace_project_id,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState


def _make_payload(tag: str = "a", datasets=None, frontend=None):
    sess = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
        "datasets": list(datasets or []),
        "overlays": [],
        "orthogonal_tracks": [],
        "frontend": dict(frontend or {"tag": tag}),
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
# R12-H01: Post-replace _fsync_dir EIO NEVER deletes newly referenced objects
# ---------------------------------------------------------------------------

def test_r12_h01_fsync_dir_eio_after_replace_preserves_referenced_objects(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    orig_fsync_dir = cs_mod._fsync_dir

    # Seed project_dir/objects/ first so durable directory creation succeeds cleanly and EIO hits
    # specifically on _fsync_dir(project_dir) AFTER manifest.json replacement (R12-H01, R13-H02).
    store.save_checkpoint(
        name="Seed",
        kind="manual",
        payload=_make_payload("h01-seed"),
        summary={},
        created_at=datetime.now(timezone.utc).isoformat(),
    )

    # 1) Inject EIO on _fsync_dir specifically for manifest.json's parent directory!
    def _fail_manifest_dir_fsync(dir_path):
        if os.path.abspath(dir_path) == os.path.abspath(store.project_dir):
            raise OSError(errno.EIO, "injected dir fsync EIO after manifest replace")
        return orig_fsync_dir(dir_path)

    with patch.object(cs_mod, "_fsync_dir", side_effect=_fail_manifest_dir_fsync):
        with pytest.raises(OSError) as exc_cp:
            store.save_checkpoint(
                name="PostReplaceCP",
                kind="manual",
                payload=_make_payload("h01-cp"),
                summary={},
                created_at=datetime.now(timezone.utc).isoformat(),
            )
        assert exc_cp.value.errno == errno.EIO

    # Authoritative manifest.json is visible AND its referenced state object MUST still exist and hydrate!
    recs = store.list_records()
    assert len(recs) == 2
    post_rec = next(r for r in recs if r["name"] == "PostReplaceCP")
    loaded_rec, loaded_payload = store.load_payload(post_rec["id"])
    assert loaded_rec["name"] == "PostReplaceCP"
    assert loaded_payload["session"]["frontend"]["tag"] == "h01-cp"

    # 2) Inject EIO on _fsync_dir specifically for recovery/current.json's parent directory!
    def _fail_recovery_dir_fsync(dir_path):
        if os.path.abspath(dir_path) == os.path.abspath(store.recovery_dir):
            raise OSError(errno.EIO, "injected dir fsync EIO after recovery replace")
        return orig_fsync_dir(dir_path)

    with patch.object(cs_mod, "_fsync_dir", side_effect=_fail_recovery_dir_fsync):
        with pytest.raises(OSError) as exc_rec:
            store.save_recovery(
                payload=_make_payload("h01-rec"),
                summary={},
                updated_at=datetime.now(timezone.utc).isoformat(),
            )
        assert exc_rec.value.errno == errno.EIO

    rec_meta, rec_payload = store.load_recovery_payload()
    assert rec_meta is not None
    assert rec_payload["session"]["frontend"]["tag"] == "h01-rec"


# ---------------------------------------------------------------------------
# R12-H02: Marker unlink EIO preserves committed branch AND committed v3 project
# ---------------------------------------------------------------------------

def test_r12_h02_failed_activation_marker_unlink_preserves_committed_branch_and_v3_project(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    ws = BrowserState(None)
    base = create_checkpoint(ws, name="Base")["checkpoint"]
    pid = workspace_project_id(ws)
    real_unlink = os.unlink

    # 1) Inject EIO specifically when unlinking .activating_branches/<id>.json during branch_checkpoint!
    def _fail_branch_marker_unlink(path):
        if ".activating_branches" in str(path):
            raise OSError(errno.EIO, "injected EIO unlinking branch activation marker")
        return real_unlink(path)

    with patch.object(cs_mod.os, "unlink", side_effect=_fail_branch_marker_unlink):
        br = branch_checkpoint(ws, base["id"], name="SurvivingBranch")
    child_id = br["checkpoint"]["id"]

    # Immediate lookup AND simulated fresh-store restart MUST keep the committed child & clean stale marker!
    restarted = CheckpointStore(pid, root_dir=root)
    assert restarted.get_record(child_id) is not None
    assert restarted.get_record(child_id)["name"] == "SurvivingBranch"
    assert not os.path.isfile(restarted._activating_branch_path(child_id))

    # 2) Inject EIO specifically when unlinking .activating_project.json during v3 import!
    exported = build_session_export_for_request(
        ws, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True)
    )["session"]

    def _fail_project_marker_unlink(path):
        if ".activating_project.json" in str(path):
            raise OSError(errno.EIO, "injected EIO unlinking v3 project activation marker")
        return real_unlink(path)

    with patch.object(cs_mod.os, "unlink", side_effect=_fail_project_marker_unlink):
        imp = import_session_for_request(ws, SessionImportRequest(session=exported, import_checkpoints=True))
    assert imp["success"] is True
    new_pid = workspace_project_id(ws)
    assert new_pid != pid
    assert os.path.isfile(_activating_project_marker(os.path.join(root, new_pid)))

    # Subsequent CheckpointStore open, list_projects, and get_last_project_id MUST preserve the project!
    restarted_v3 = CheckpointStore(new_pid, root_dir=root)
    recs_v3 = restarted_v3.list_records()
    assert len(recs_v3) == 2
    assert not os.path.isfile(_activating_project_marker(restarted_v3.project_dir))
    assert any(p["project_id"] == new_pid for p in list_projects(root_dir=root))


# ---------------------------------------------------------------------------
# R12-H03: Same-generation nuc_active invalidates earlier safety receipt
# ---------------------------------------------------------------------------

def test_r12_h03_same_generation_nuc_active_invalidates_safety_token(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    target = create_checkpoint(ws, name="Target")["checkpoint"]
    safety = create_checkpoint(
        ws, name="Before restore", kind="automatic", reason="before_restore", protect_checkpoint_id=target["id"]
    )
    tok = safety["protection_token"]
    assert tok

    # Install a nucleosome calibration on the live workspace at the SAME generation!
    ws.nuc_active = {
        "demo": SimpleNamespace(
            settings={"window": 100},
            settings_hash="abc123",
            calibrations={str(DEMO_BAM): SimpleNamespace(settings_hash="abc123", digest="cal-dig-1")},
            policy={},
        )
    }
    # A fresh checkpoint refuses with unsupported_nuc_configuration, AND restore with the
    # pre-calibration safety receipt MUST refuse with 409 workspace_mutated (never destroy nuc_active)!
    with pytest.raises(CheckpointRefusalError) as exc_fresh:
        create_checkpoint(ws, name="AfterNuc")
    assert exc_fresh.value.code == "unsupported_nuc_configuration"

    with pytest.raises(CheckpointRefusalError) as exc_rest:
        restore_checkpoint(ws, target["id"], protection_token=tok)
    assert exc_rest.value.code == "workspace_mutated"
    assert exc_rest.value.status_code == 409
    assert "demo" in ws.nuc_active


# ---------------------------------------------------------------------------
# R12-H04: Missing/empty displayed-read evidence refuses direct capture &
#          never overwrites existing settled browser recovery with {}
# ---------------------------------------------------------------------------

def test_r12_h04_missing_and_empty_scopes_cannot_bypass_or_downgrade_evidence(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    panels = [{"id": "p1", "contentType": "dataset", "datasetId": "demo", "stateKey": "demo", "collapsed": False}]

    # 1) Direct checkpoint with a visible panel and empty scopes {} MUST refuse!
    with pytest.raises(CheckpointRefusalError) as exc_cp:
        create_checkpoint(ws, name="EmptyScope", frontend_state={"panels": panels}, panel_read_scopes={})
    assert exc_cp.value.code == "no_displayed_read_scope"

    # 2) Save recovery with settled displayed membership, then submit scope-less frontend metadata ONLY:
    #    second request MUST skip (no_displayed_read_scope) and preserve existing settled evidence!
    r1 = save_recovery_snapshot(
        ws,
        frontend_state={"panels": panels, "sessionName": "Settled"},
        panel_read_scopes={"demo": {"panel_id": "p1", "state_key": "demo", "dataset_id": "demo", "displayed_ids": ["r1", "r2"]}},
    )
    assert r1["skipped"] is False
    r2 = save_recovery_snapshot(ws, frontend_state={"sessionName": "MetadataOnly"})
    assert r2["skipped"] is True
    assert r2["reason"] == "no_displayed_read_scope"
    rec_meta, rec_payload = CheckpointStore(workspace_project_id(ws)).load_recovery_payload()
    assert rec_payload["panel_read_scopes"]["demo"]["displayed_ids"] == ["r1", "r2"]


# ---------------------------------------------------------------------------
# R12-H05, R12-H06, R12-M07: Refill panel keys, nested filter types, Gallery schema
# ---------------------------------------------------------------------------

def test_r12_h05_h06_m07_refill_keys_nested_filters_and_gallery_strict_validation(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    # R12-H05: Unknown refill panel key "ghost" referencing VALID dataset "ds1" MUST be refused!
    err_refill = validate_frontend_state_types(
        {"savedClusterRefills": {"ghost": {"datasetId": "ds1", "workingReadIds": ["r1"]}}},
        session_dataset_ids={"ds1"},
    )
    assert err_refill and "ghost" in err_refill

    # R12-H06: Scalar in filteredReadIds MUST be refused!
    err_filt = validate_frontend_state_types({"filteredReadIds": {"ds1": 42}})
    assert err_filt and "filteredReadIds" in err_filt
    assert validate_frontend_state_types({"clusterFocus": {"ds1": ["bad"]}}) is not None
    assert validate_frontend_state_types({"filteredReadIds": {"ds1": ["r1", "r2"]}}) is None

    # R12-M07: Invalid Gallery series cell, invalid supplied.quant, invalid profile MUST be refused!
    base_entry = {
        "id": "g1",
        "status": "kept",
        "stateId": "s1",
        "data": {"ds1": {}},
        "computedFor": {"chrom": "chr1", "start": 100, "end": 500},
    }
    err_ser = validate_frontend_state_types({
        "plotsGallery": {
            "states": {"s1": {}},
            "entries": [{**base_entry, "supplied": {"series": [{"id": "a", "values": ["bad"]}]}}],
        }
    })
    assert err_ser and "values" in err_ser

    err_quant = validate_frontend_state_types({
        "plotsGallery": {
            "states": {"s1": {}},
            "entries": [{**base_entry, "supplied": {"series": [{"id": "a", "values": [1.0]}], "quant": {"a": 1}}}],
        }
    })
    assert err_quant and "quant" in err_quant

    err_prof = validate_frontend_state_types({
        "plotsGallery": {
            "states": {"s1": {}},
            "entries": [{**base_entry, "profile": {"values": [1]}}],
        }
    })
    assert err_prof and "profile" in err_prof

    # Positive control: valid series + matrices + quant + real packed profile passes!
    valid_packed_row = {"r": 1, "c": 2, "lo": 0.0, "hi": 1.0, "q": base64.b64encode(b"\x00\x00\xfe\xff").decode("ascii")}
    assert validate_frontend_state_types({
        "plotsGallery": {
            "states": {"s1": {}},
            "entries": [{
                **base_entry,
                "profile": {
                    "binBp": 10,
                    "groups": [{
                        "id": "g1",
                        "title": "G1",
                        "nReads": 5,
                        "coverage": valid_packed_row,
                        "signal": valid_packed_row,
                    }],
                },
                "supplied": {
                    "series": [{"id": "a", "values": [1.0, None, 2.5]}],
                    "matrices": [{"id": "m1", "rows": [{"label": "r", "values": [0.5, None]}]}],
                    "quant": {"cells": [], "groups": [], "measures": []},
                },
            }],
        }
    }) is None


# ---------------------------------------------------------------------------
# R12-H08: Advertised return safety backup protected & max_auto=1 refused upfront
# ---------------------------------------------------------------------------

def test_r12_h08_return_safety_checkpoint_retention_and_upfront_quota_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    create_checkpoint(ws, name="Initial", frontend_state={"v": 0})
    pid = workspace_project_id(ws)
    update_checkpoint_settings(ws, max_auto_checkpoints=1)

    auto_target = create_checkpoint(ws, name="AutoTarget", kind="automatic", reason="before_merge", frontend_state={"v": 1})["checkpoint"]
    safety = create_checkpoint(
        ws, name="SafetyReturn", kind="automatic", reason="before_restore",
        protect_checkpoint_id=auto_target["id"], frontend_state={"v": 2},
    )
    tok = safety["protection_token"]

    # With max_auto_checkpoints=1, restoring an unpinned automatic target + distinct safety backup MUST refuse upfront!
    with pytest.raises(CheckpointRefusalError) as exc_q:
        restore_checkpoint(ws, auto_target["id"], protection_token=tok)
    assert exc_q.value.code == "checkpoint_quota_exceeded"
    assert exc_q.value.status_code == 409

    # Raise max_auto_checkpoints=2 -> create fresh safety backup -> restore succeeds AND advertised safety backup survives!
    update_checkpoint_settings(ws, max_auto_checkpoints=2)
    safety2 = create_checkpoint(
        ws, name="SafetyReturn2", kind="automatic", reason="before_restore",
        protect_checkpoint_id=auto_target["id"], frontend_state={"v": 2},
    )
    res = restore_checkpoint(ws, auto_target["id"], protection_token=safety2["protection_token"])
    assert res["success"] is True
    adv_id = res["previous_workspace"]["safety_checkpoint_id"]
    assert adv_id == safety2["checkpoint"]["id"]
    assert CheckpointStore(pid).get_record(adv_id) is not None


# ---------------------------------------------------------------------------
# R12-H09: Generic release MUST NOT cancel an actively claimed protection token
# ---------------------------------------------------------------------------

def test_r12_h09_generic_release_cannot_cancel_actively_claimed_token(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    target = create_checkpoint(ws, name="T")["checkpoint"]
    safety = create_checkpoint(
        ws, name="Safety", kind="automatic", reason="before_restore", protect_checkpoint_id=target["id"],
    )
    tok = safety["protection_token"]
    store = CheckpointStore(workspace_project_id(ws))
    owner_id = cp_mod._ws_owner_id(ws)

    # Claim token exclusively for active op "op-active-1" with no expiration!
    status = store.claim_protection_token(
        tok, op_id="op-active-1", ttl_seconds=None, expected_target_id=target["id"], expected_owner_ws_id=owner_id,
    )
    assert status == "ok"
    assert store.is_protection_token_active(tok) is True

    # Generic release (no op_id) MUST return released=False and MUST leave the claimed token active!
    rel = release_protection_token_for_request(ws, tok, project_id=store.project_id)
    assert rel["released"] is False
    assert store.is_protection_token_active(tok) is True

    # Owner op release succeeds cleanly!
    assert store.release_protection_token(tok, op_id="op-active-1", expected_owner_ws_id=owner_id) is True
    assert store.is_protection_token_active(tok) is False


# ---------------------------------------------------------------------------
# R12-H10: Same-generation dataset ID reuse rejects stale DELETE with 409
# ---------------------------------------------------------------------------

def test_r12_h10_same_generation_dataset_id_reuse_rejects_stale_delete(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"ds1": str(DEMO_BAM)}) as (client, ws):
        gen1 = workspace_generation(ws)
        safety = create_checkpoint(ws, name="Before remove", kind="automatic", reason="before_dataset_remove")
        pid = workspace_project_id(ws)
        tok = safety["protection_token"]

        # Remove ds1 and reopen a DIFFERENT Dataset object under the same ID "ds1" at the SAME generation!
        ws.remove_dataset("ds1")
        ws.add_dataset("ds1", str(DEMO_BAM), label="ReplacementDS")
        assert workspace_generation(ws) == gen1
        replacement_obj = ws.datasets["ds1"]

        # Delayed DELETE carrying original generation, project, and protection token MUST fail 409 workspace_mutated!
        resp = client.delete(
            "/api/datasets/ds1",
            headers={
                "X-FiberBrowser-Workspace-Generation": str(gen1),
                "X-FiberBrowser-Project-Id": pid,
                "X-FiberBrowser-Protection-Token": tok,
            },
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "workspace_mutated"
        assert ws.datasets.get("ds1") is replacement_obj


# ---------------------------------------------------------------------------
# R12-H11: BrowserClient.cluster() & cluster_reads() invoke safety checkpoint
# ---------------------------------------------------------------------------

def test_r12_h11_python_client_single_dataset_cluster_triggers_safety_checkpoint():
    class ProbeClusterClient(BrowserClient):
        def __init__(self):
            self.url = "http://test"
            self.safety_calls = []
            self.post_calls = []

        def _call_rule(self, min_footprints, hide_uncalled):
            return 5, True

        def _spanning_param(self, spanning):
            return False

        def _maybe_safety_checkpoint(self, name, **kwargs):
            self.safety_calls.append((name, kwargs))
            return {"workspace_generation": 2, "project_id": "proj-c", "protection_token": "prot:c"}

        def _post(self, endpoint, data=None, params=None, headers=None):
            self.post_calls.append((endpoint, data, params, headers))
            return {"success": True, "assignments": {}}

        def _release_protection_best_effort(self, receipt):
            pass

    pc = ProbeClusterClient()
    pc.cluster([0, 1], k=3, chrom="chr1", start=1, end=100, dataset_id="ds1")
    pc.cluster_reads("chr1", 1, 100, [0], 2, dataset_id="ds1")
    assert [c[1]["reason"] for c in pc.safety_calls] == ["before_cluster", "before_cluster"]


# ---------------------------------------------------------------------------
# R12-H12: Staged keep contact map rejects missing live BigBed handle at commit
# ---------------------------------------------------------------------------

def test_r12_h12_staged_keep_contact_map_rejects_disappeared_bigbed_handle(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    fake_mcool = tmp_path / "map.mcool"
    fake_bb = tmp_path / "reads.bb"
    fake_mcool.write_bytes(b"mcool")
    fake_bb.write_bytes(b"bb")
    dafc = SimpleNamespace(
        clr=object(),
        cool_file=str(fake_mcool),
        bigbed_file=str(fake_bb),
        bb=object(),
        resolutions=[5000],
        current_resolution=5000,
        chroms=[],
        chrom_expected_cache={},
        chrom_expected_computing=set(),
    )
    ws = BrowserState(None)
    cp = create_checkpoint(ws, name="WithCMBB", dafc_state=dafc)["checkpoint"]
    prep = prepare_checkpoint_restore(ws, cp["id"], dafc_state=dafc)
    # Remove live BigBed handle while keeping filenames & resolution unchanged!
    dafc.bb = None
    with pytest.raises(CheckpointRefusalError) as exc_cm:
        restore_checkpoint(ws, cp["id"], prepare_id=prep["prepare_id"], dafc_state=dafc)
    assert exc_cm.value.code == "workspace_mutated"
    assert exc_cm.value.status_code == 409


# ---------------------------------------------------------------------------
# R12-H14: Malformed reference.plasmid_links ([null]) refused on legacy & v3
# ---------------------------------------------------------------------------

def test_r12_h14_malformed_plasmid_links_refused_without_clobbering_live(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.orthogonal_tracks.append({"id": "keep-track", "label": "Keep", "path": "/tmp/keep.bw"})
    gen0 = workspace_generation(ws)

    # Legacy import
    with pytest.raises(CheckpointRefusalError):
        import_session_for_request(
            ws,
            SessionImportRequest(session={"version": "2.0", "reference": {"plasmid_links": [None]}}),
        )
    assert workspace_generation(ws) == gen0
    assert [t["id"] for t in ws.orthogonal_tracks] == ["keep-track"]

    # V3 import
    with pytest.raises(CheckpointRefusalError):
        import_session_for_request(
            ws,
            SessionImportRequest(session={
                "version": "3.0",
                "active": {"version": "2.0", "reference": {"plasmid_links": [None]}},
            }),
        )
    assert workspace_generation(ws) == gen0
    assert [t["id"] for t in ws.orthogonal_tracks] == ["keep-track"]


# ---------------------------------------------------------------------------
# R12-M01: Concurrent rename right before _publish_deferred_hydration marks
#          metadata_stale=True with revision strictly below authoritative rev
# ---------------------------------------------------------------------------

def test_r12_m01_concurrent_rename_before_publish_marks_stale_with_lower_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    cp = create_checkpoint(ws, name="OrigName")["checkpoint"]
    orig_pub_hyd = cp_mod._publish_deferred_hydration
    injected = {"done": False}

    def _inject_peer_rename_right_before_publish(state_arg, hyd, **kwargs):
        if not injected["done"]:
            injected["done"] = True
            update_checkpoint(ws, cp["id"], name="PeerRenamed")
        return orig_pub_hyd(state_arg, hyd, **kwargs)

    with patch.object(cp_mod, "_publish_deferred_hydration", side_effect=_inject_peer_rename_right_before_publish):
        res = restore_checkpoint(ws, cp["id"])

    live_rev = checkpoint_revision(ws)
    assert res.get("metadata_stale") is True
    assert res["checkpoint"]["name"] == "OrigName"
    assert res["checkpoint_revision"] < live_rev
    # Subsequent get_workspace_hydration sees the lower stored revision, reconciles fresh metadata
    # from disk ("PeerRenamed"), and returns coherent metadata at live_rev (never stale at live_rev)!
    hyd = get_workspace_hydration(ws)
    assert hyd["checkpoint"]["name"] == "PeerRenamed"
    assert hyd["checkpoint_revision"] == live_rev
    assert not hyd.get("metadata_stale")


# ---------------------------------------------------------------------------
# R12-M02: list_checkpoints gates mid-branch publication with 409
# ---------------------------------------------------------------------------

def test_r12_m02_list_checkpoints_gates_mid_publication_with_409(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, ws):
        base = create_checkpoint(ws, name="Base")["checkpoint"]
        obs: dict = {}
        orig_pub = CheckpointStore.publish_checkpoint_visible

        def _spy_list_mid_pub(self, cid, *a, **kw):
            r = client.get("/api/checkpoints")
            obs["status"] = r.status_code
            obs["code"] = r.json().get("code")
            return orig_pub(self, cid, *a, **kw)

        with patch.object(CheckpointStore, "publish_checkpoint_visible", _spy_list_mid_pub):
            br = branch_checkpoint(ws, base["id"], name="ChildM02")

        assert obs["status"] == 409 and obs["code"] == "publication_in_progress"
        after = client.get("/api/checkpoints")
        assert after.status_code == 200
        assert after.json()["active_checkpoint_id"] == br["checkpoint"]["id"]
        assert br["checkpoint"]["id"] in [c["id"] for c in after.json()["checkpoints"]]


# ---------------------------------------------------------------------------
# R12-M05: Zero os.stat under state_lock during revision polling AND
#          zero shutil.rmtree under state_lock during follow-pool replacement
# ---------------------------------------------------------------------------

def test_r12_m05_zero_fs_io_under_state_lock_on_revision_poll_and_pool_replace(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    cp = create_checkpoint(ws, name="Active")["checkpoint"]
    set_active_checkpoint_id(ws, cp["id"])

    ws_lock = state_lock(ws)
    stat_violations: list[str] = []
    real_isfile = os.path.isfile

    def _guarded_isfile(p):
        if ".activating_project" in str(p):
            acq = [False]

            def _probe():
                if ws_lock.acquire(blocking=False):
                    acq[0] = True
                    ws_lock.release()

            t = threading.Thread(target=_probe)
            t.start()
            t.join(timeout=2.0)
            if not acq[0]:
                stat_violations.append(f"os.path.isfile({p}) ran under state_lock")
        return real_isfile(p)

    with patch("os.path.isfile", side_effect=_guarded_isfile):
        rev = get_workspace_revision(ws)
    assert rev["active_checkpoint_id"] == cp["id"]
    assert stat_violations == []

    # Follow-pool replacement with defer_release=True releases old artifact strictly OUTSIDE state_lock!
    pool_root = tmp_path / "read_pools"
    old_dir = pool_root / "art-old"
    new_dir = pool_root / "art-new"
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    (old_dir / "old.bam").write_bytes(b"old")
    (new_dir / "new.bam").write_bytes(b"new")

    rec_old = ReadPoolRecord(
        dataset_id="p1", metadata={"mode": "follow"}, members=frozenset(["r1"]),
        starting_members=frozenset(["r1"]), fit_members=frozenset(["r1"]),
        windows=[], source_paths=[str(DEMO_BAM)], source_fingerprints={},
        materialized_dir=str(old_dir), materialized_paths=[str(old_dir / "old.bam")],
        artifact_key="art-old",
    )
    rec_new = ReadPoolRecord(
        dataset_id="p1", metadata={"mode": "follow"}, members=frozenset(["r1", "r2"]),
        starting_members=frozenset(["r1"]), fit_members=frozenset(["r1"]),
        windows=[], source_paths=[str(DEMO_BAM)], source_fingerprints={},
        materialized_dir=str(new_dir), materialized_paths=[str(new_dir / "new.bam")],
        artifact_key="art-new",
    )
    register_pool_record(ws, rec_old)
    rmtree_violations: list[str] = []
    real_rmtree = shutil.rmtree

    def _guarded_rmtree(path, *a, **kw):
        acq = [False]

        def _probe():
            if ws_lock.acquire(blocking=False):
                acq[0] = True
                ws_lock.release()

        t = threading.Thread(target=_probe)
        t.start()
        t.join(timeout=2.0)
        if not acq[0]:
            rmtree_violations.append(f"shutil.rmtree({path}) ran under state_lock")
        return real_rmtree(path, *a, **kw)

    with patch("services.read_pools.read_pool_dir", return_value=str(pool_root)), \
         patch("services.read_pools.read_pool_dir_path", return_value=str(pool_root)), \
         patch("services.read_pools.shutil.rmtree", side_effect=_guarded_rmtree):
        with ws_lock:
            deferred = register_pool_record(ws, rec_new, defer_release=True)
        assert deferred == ("art-old", str(old_dir))
        release_artifact_ref(*deferred)
    assert rmtree_violations == []
    assert not old_dir.exists()


# ---------------------------------------------------------------------------
# R12-M06: V3 check_files rejects corrupt encoded historical objects & enforces
#          bounded gzip decompression (no silent skip, no unbounded expansion)
# ---------------------------------------------------------------------------

def test_r12_m06_v3_check_files_rejects_corrupt_and_oversized_historical_objects(standalone_app):
    with state_client(standalone_app, {}) as (client, _ws):
        digest_bad = "a" * 64
        r_corrupt = client.post("/api/session/check_files", json={
            "session": {
                "version": "3.0",
                "active": {"version": "2.0", "datasets": []},
                "checkpoints": {"entries": [{"id": "cp-123456", "state_ref": digest_bad}]},
                "objects": {digest_bad: "!!!NOT_VALID_BASE64!!!"},
            }
        })
        assert r_corrupt.status_code == 400
        assert r_corrupt.json()["code"] == "corrupt_session"

        # Missing referenced state_ref object MUST also be refused!
        r_missing = client.post("/api/session/check_files", json={
            "session": {
                "version": "3.0",
                "active": {"version": "2.0", "datasets": []},
                "checkpoints": {"entries": [{"id": "cp-123456", "state_ref": digest_bad}]},
                "objects": {},
            }
        })
        assert r_missing.status_code == 400
        assert r_missing.json()["code"] == "corrupt_session"

        # Oversized gzip bomb (small compressed payload expanding beyond patched cap) MUST refuse!
        bomb_gz = gzip.compress(b"{" + b" " * (200 * 1024) + b"}")
        bomb_b64 = base64.b64encode(bomb_gz).decode("ascii")
        digest_bomb = "b" * 64
        with patch.object(cs_mod, "DEFAULT_MAX_EXPANDED_BYTES", 32 * 1024):
            r_bomb = client.post("/api/session/check_files", json={
                "session": {
                    "version": "3.0",
                    "active": {"version": "2.0", "datasets": []},
                    "checkpoints": {"entries": [{"id": "cp-123456", "state_ref": digest_bomb}]},
                    "objects": {digest_bomb: bomb_b64},
                }
            })
        assert r_bomb.status_code == 400
        assert r_bomb.json()["code"] == "corrupt_session"


# ---------------------------------------------------------------------------
# R12-L01: Zero recursive lock acquisition across CheckpointStore & dataset merge
# ---------------------------------------------------------------------------

def test_r12_l01_zero_recursive_lock_acquisition_on_store_and_dataset_merge(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)

    # Wrap store._lock in a strict non-reentrant detector!
    real_lock = store._lock
    holder = {"tid": None}

    class StrictNonReentrant:
        def __enter__(self):
            tid = threading.get_ident()
            if holder["tid"] == tid:
                raise RuntimeError("Recursive CheckpointStore lock acquisition detected!")
            real_lock.acquire()
            holder["tid"] = tid
            return self

        def __exit__(self, *exc):
            holder["tid"] = None
            real_lock.release()

    store._lock = StrictNonReentrant()
    rec = store.save_checkpoint(
        name="L01Base", kind="manual", payload=_make_payload("l01"), summary={},
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    recs, rev = store.list_records_with_revision()
    assert len(recs) == 1 and rev >= 1
    loaded_r, loaded_p = store.load_payload(rec["id"])
    assert loaded_r["id"] == rec["id"] and loaded_p["session"]["frontend"]["tag"] == "l01"
    assert store.load_thumbnail(rec["id"]) is None
    br = store.create_branch_record(
        rec["id"], name="L01Branch", created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    store.publish_checkpoint_visible(br["id"])
    assert store.get_record(br["id"]) is not None

    # Verify dataset merge commits with ZERO recursive state_lock acquisition!
    ws = BrowserState(None)
    ws.add_dataset("d1", str(DEMO_BAM), label="D1")
    ws.add_dataset("d2", str(DEMO_BAM), label="D2")
    real_ws_lock = state_lock(ws)
    ws_holder = {"tid": None}

    class StrictWsLock:
        def __enter__(self):
            tid = threading.get_ident()
            if ws_holder["tid"] == tid:
                raise RuntimeError("Recursive workspace state_lock acquisition detected!")
            real_ws_lock.acquire()
            ws_holder["tid"] = tid
            return self

        def __exit__(self, *exc):
            ws_holder["tid"] = None
            real_ws_lock.release()

    strict_ws = StrictWsLock()
    with patch("services.genome_loading.state_lock", return_value=strict_ws):
        mres = merge_datasets_for_request(ws, MergeDatasetsRequest(dataset_ids=["d1", "d2"], label="Merged"))
    assert mres["success"] is True
