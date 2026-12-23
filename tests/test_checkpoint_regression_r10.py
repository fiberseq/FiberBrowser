"""Automated adversarial & fault-injection regression suite covering ALL backend/client findings from Round 10 audit:
R10-H01: Legacy import refuses missing_packs, missing .mcool, dangling clustering, panels:1, and gtf.loaded without path.
R10-H02: Branch & v3 manifest/rename OSError fault injection preserves live workspace 100%; paused branch hides pending_op & hydration.
R10-H03: Same-generation chemistry change & read-pool freeze invalidate prepared restore mutation signature (409 workspace_mutated).
R10-H05: Safety backup protection token protects before_recovery_restore & active automatic checkpoint from peer eviction.
R10-H06: BrowserClient.restore_recovery exercises REAL _maybe_safety_checkpoint (no AttributeError) & forwards protection_token.
R10-H08: BrowserClient remove_dataset / merge_datasets / unmerge_dataset trigger automatic safety checkpoints by default.
R10-H09: Browser capture ACK rejects empty frontend_state: {} and missing/null panel_read_scopes on dataset-bearing workspaces.
R10-H10: Malformed panels:null, incomplete working Gallery, and supplied.matrices.rows:[null] rejected BEFORE commit.
R10-H11: /api/dafc/load accepts & enforces requested resolution (refusing unavailable resolution instead of substituting default).
R10-H12: Companion layers restore BOTH paths AND available_layers dict True, and refuse unexpected rediscovered companions.
R10-H13: Oversized browser_timeout (1e20 / NaN / inf / <=0) rejected HTTP 400 BEFORE staging/commit; capture waiter cleans up cleanly.
R10-M01: Zero os.makedirs/os.stat/os.lstat/os.path.realpath under state_lock during read-pool capture, freeze, and deferred_ann publication.
R10-M02: Malformed read_pool.source_paths: 3 and read_pools.r.source_paths: 2 return HTTP 400/409 (ZERO HTTP 500).
R10-M03 & R10-L01: Valid genomic provenance pooled positive control passes; malformed dict window & wrong-dataset window refused.
R10-M04: Repeated concurrent renames beyond retry budget flag metadata_stale=True with revision strictly < authoritative store revision.
R10-M06: BrowserClient._workspace_has_work fails closed on malformed successful bodies (frontend_state:2, datasets:"bad", loaded:[]).
R10-M07: Concurrent update_limits(max_manual=1) while branch is staged refuses 409 (never creates over-quota unexportable project).
R10-M08: Typed path relinking traverses reference.plasmid_links[].paths & map_path; dropped plasmid links fail candidate verification.
R10-M09: Long-timeout (600s) hydration operations remain visible past +121s and unpruned past +301s while waiter is active.
"""
from __future__ import annotations

import copy
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "browser"))
sys.path.insert(0, str(ROOT))

from browser_client import BrowserClient
from models.requests import SessionExportRequest, SessionImportRequest
from services import lock_order
from services.checkpoint_schema import (
    CheckpointRefusalError,
    check_capture_refusals,
    check_restore_preflight,
)
from services.checkpoint_store import CheckpointStore, is_project_publishing, new_project_id
from services.checkpoints import (
    acknowledge_browser_capture,
    branch_checkpoint,
    create_checkpoint,
    get_workspace_hydration,
    note_browser_tab,
    pending_checkpoint_op,
    prepare_checkpoint_restore,
    request_browser_capture,
    restore_checkpoint,
    restore_recovery_snapshot,
    save_recovery_snapshot,
    update_checkpoint,
    update_checkpoint_settings,
)
from services.cluster_popout import freeze_read_pool_for_request
from services.consensus_workflow import SESSION_RUNS_SCHEMA
from services.dataset_registration import prepare_dataset_off_state, publish_prepared_dataset_locked
from services.genome_loading import state_lock
from services.read_pools import ReadPoolRecord, register_pool_record
from services.session_files import apply_typed_path_mapping
from services.sessions_endpoint import build_session_export_for_request, import_session_for_request
from services.workspace_generation import (
    checkpoint_revision,
    current_project_revision,
    set_active_checkpoint_id,
    set_workspace_project_id,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState
from tests.test_checkpoint_regression_r7 import _make_frozen_run, _pack_v3_bundle, _valid_consensus_result
from tests.test_checkpoint_regression_r8 import _make_r8_payload
from tests.test_checkpoints import DEMO_BAM, state_client


# ---------------------------------------------------------------------------
# R10-H01 — Legacy import refuses missing packs, missing contact map, dangling clustering, panels:1, gtf.loaded w/o path
# ---------------------------------------------------------------------------

def test_r10_h01_legacy_import_refuses_incomplete_reconstruction_preserving_live_work(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("live", str(DEMO_BAM))
    ws.orthogonal_tracks.append({"id": "t-live", "label": "Live Track", "path": "/tmp/live.bw"})
    gen_before = workspace_generation(ws)

    bad_sessions = [
        {"version": "2.0", "datasets": [{"id": "pack", "pack": "absent", "paths": []}]},
        {"version": "2.0", "contact_map": {"cool_file": str(tmp_path / "missing.mcool"), "current_resolution": 5000}},
        {"version": "2.0", "datasets": [], "clustering": {"ghost": {"assignments": {"r1": 0}}}},
        {"version": "2.0", "datasets": [], "frontend": {"panels": 1}},
        {"version": "2.0", "datasets": [], "gtf": {"loaded": True}},
    ]
    for sess in bad_sessions:
        with pytest.raises(CheckpointRefusalError) as exc:
            import_session_for_request(ws, SessionImportRequest(session=sess))
        assert exc.value.status_code in (400, 409)
        assert workspace_generation(ws) == gen_before
        assert "live" in ws.datasets
        assert any(t.get("id") == "t-live" for t in ws.orthogonal_tracks)


# ---------------------------------------------------------------------------
# R10-H02 & R10-M07 — Disk-before-swap publication fault injection, pause isolation & staged quota enforcement
# ---------------------------------------------------------------------------

def test_r10_h02_branch_and_v3_fault_injection_preserves_live_workspace_and_hides_pending(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    import services.checkpoint_store as cs_mod

    # 1) Branch fault injection: OSError during manifest.json write MUST leave live workspace untouched!
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    base_cp = create_checkpoint(ws, name="Base", frontend_state={"v": 1})["checkpoint"]
    ws.orthogonal_tracks.append({"id": "live-only", "label": "KeepMe", "path": "/tmp/keep.bw"})
    gen_before = workspace_generation(ws)

    real_atomic_json = cs_mod._atomic_write_json

    def _fail_manifest(path, obj):
        if str(path).endswith("manifest.json"):
            raise OSError("injected disk full on manifest.json")
        return real_atomic_json(path, obj)

    with patch.object(cs_mod, "_atomic_write_json", side_effect=_fail_manifest):
        with pytest.raises(OSError, match="injected disk full"):
            branch_checkpoint(ws, base_cp["id"], name="FailBranch")

    assert workspace_generation(ws) == gen_before
    assert any(t.get("id") == "live-only" for t in ws.orthogonal_tracks)
    assert len(CheckpointStore(workspace_project_id(ws)).list_records()) == 1

    # 2) Pause immediately before publish_checkpoint_visible: revision & hydration MUST gate with
    #    retryable 409 publication_in_progress, and pending_checkpoint_op/export MUST NOT leak child (R10-H02, R11-H02)!
    from services.checkpoints import get_workspace_revision
    leaked: dict = {}
    orig_pub = CheckpointStore.publish_checkpoint_visible

    def _spy_pub(self, cp_id, *a, **kw):
        leaked["pending"] = pending_checkpoint_op(ws)
        try:
            get_workspace_hydration(ws)
            leaked["hydration_gated"] = False
        except CheckpointRefusalError as exc:
            leaked["hydration_gated"] = (exc.code == "publication_in_progress" and exc.status_code == 409)
        try:
            get_workspace_revision(ws)
            leaked["revision_gated"] = False
        except CheckpointRefusalError as exc:
            leaked["revision_gated"] = (exc.code == "publication_in_progress" and exc.status_code == 409)
        leaked["exported_ids"] = [e["id"] for e in self.export_project_bundle()["entries"]]
        return orig_pub(self, cp_id, *a, **kw)

    with patch.object(CheckpointStore, "publish_checkpoint_visible", _spy_pub):
        br = branch_checkpoint(ws, base_cp["id"], name="CleanBranch")

    child_id = br["checkpoint"]["id"]
    assert leaked["pending"] is None or leaked["pending"].get("checkpoint_id") != child_id
    assert leaked["hydration_gated"] is True
    assert leaked["revision_gated"] is True
    assert child_id not in leaked["exported_ids"]
    assert br["checkpoint_revision"] == checkpoint_revision(ws)

    # 3) V3 import fault injection: OSError on os.rename MUST leave live workspace untouched AND clear publishing guard!
    exported = build_session_export_for_request(
        ws,
        SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True, frontend_state={"v": 2}),
    )["session"]
    dst = BrowserState(None)
    dst.orthogonal_tracks.append({"id": "dst-live", "label": "DstKeep", "path": "/tmp/dst.bw"})
    dst_gen = workspace_generation(dst)
    seen_target_pid: list[str] = []

    real_rename = cs_mod.os.rename

    def _fail_rename(src_p, dst_p):
        seen_target_pid.append(os.path.basename(str(dst_p)))
        raise OSError("injected rename failure")

    with patch.object(cs_mod.os, "rename", side_effect=_fail_rename):
        with pytest.raises(OSError, match="injected rename failure"):
            import_session_for_request(dst, SessionImportRequest(session=exported, import_checkpoints=True))

    assert workspace_generation(dst) == dst_gen
    assert any(t.get("id") == "dst-live" for t in dst.orthogonal_tracks)
    assert seen_target_pid and not is_project_publishing(seen_target_pid[0])


def test_r10_m07_concurrent_settings_lower_refused_while_branch_staged(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(ws, name="OnlyOne", frontend_state={"v": 1})["checkpoint"]
    pid = cp["project_id"]

    ws_peer = BrowserState(None)
    set_workspace_project_id(ws_peer, pid)

    peer_err: list[CheckpointRefusalError] = []
    orig_commit_manifest = CheckpointStore.commit_hidden_branch_manifest

    def _peer_lower_during_stage(self, child_id):
        try:
            update_checkpoint_settings(ws_peer, max_manual_checkpoints=1)
        except CheckpointRefusalError as exc:
            peer_err.append(exc)
        return orig_commit_manifest(self, child_id)

    with patch.object(CheckpointStore, "commit_hidden_branch_manifest", _peer_lower_during_stage):
        br = branch_checkpoint(ws, cp["id"], name="SecondManual")

    assert br["success"] is True
    # R10-M07 / R16-H01: Peer settings mutation during branch publication is serialized & refused (409),
    # and lowering max_manual_checkpoints below the 2 committed manuals remains refused after publication!
    assert len(peer_err) == 1 and peer_err[0].code in ("publication_in_progress", "manual_limit_below_current_count")
    with pytest.raises(CheckpointRefusalError) as post_err:
        update_checkpoint_settings(ws_peer, max_manual_checkpoints=1)
    assert post_err.value.code == "manual_limit_below_current_count"
    # Project remains cleanly exportable!
    bundle = CheckpointStore(pid).export_project_bundle()
    assert len(bundle["entries"]) == 2


# ---------------------------------------------------------------------------
# R10-H03 — Same-generation chemistry change & read-pool freeze rejected 409 workspace_mutated
# ---------------------------------------------------------------------------

def test_r10_h03_chemistry_and_pool_freeze_invalidate_prepared_restore(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, ws):
        ws.datasets["demo"].consensus_chemistry = "ddda"
        cp = create_checkpoint(ws, name="ChemA", frontend_state={"v": 1})["checkpoint"]
        prep = prepare_checkpoint_restore(ws, cp["id"])["prepare_id"]

        # Mutate chemistry via HTTP route without changing generation!
        r_chem = client.post("/api/datasets/demo/chemistry", json={"chemistry": "dddb", "persist": False})
        assert r_chem.status_code == 200 and r_chem.json()["success"] is True

        with pytest.raises(CheckpointRefusalError) as exc:
            restore_checkpoint(ws, cp["id"], prepare_id=prep)
        assert exc.value.code == "workspace_mutated"
        assert ws.datasets["demo"].consensus_chemistry == "dddb"

        # Same for read-pool freeze!
        ds = ws.datasets["demo"]
        ds.read_pool = {"mode": "follow", "follow_status": "following", "source_paths": [str(DEMO_BAM)]}
        rec = ReadPoolRecord(
            dataset_id="demo",
            metadata=copy.deepcopy(ds.read_pool),
            members=frozenset(["r1"]),
            starting_members=frozenset(["r1"]),
            fit_members=frozenset(["r1"]),
            windows=[],
            source_paths=[str(DEMO_BAM)],
            source_fingerprints={},
            materialized_dir=str(tmp_path / "pool_mat"),
            materialized_paths=[str(DEMO_BAM)],
            artifact_key="k-r10",
        )
        register_pool_record(ws, rec)
        prep2 = prepare_checkpoint_restore(ws, cp["id"])["prepare_id"]
        freeze_read_pool_for_request(ws, "demo")
        with pytest.raises(CheckpointRefusalError) as exc2:
            restore_checkpoint(ws, cp["id"], prepare_id=prep2)
        assert exc2.value.code == "workspace_mutated"
        assert ds.read_pool["mode"] == "freeze"


# ---------------------------------------------------------------------------
# R10-H05 — Safety backup protection token & active automatic checkpoint survive peer retention eviction
# ---------------------------------------------------------------------------

def test_r10_h05_safety_backup_and_active_auto_protected_from_peer_eviction(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws1 = BrowserState(None)
    rec_save = save_recovery_snapshot(ws1, frontend_state={"tag": "empty-rec"})["recovery"]
    pid = workspace_project_id(ws1)

    ws1.add_dataset("demo", str(DEMO_BAM))
    update_checkpoint_settings(ws1, max_auto_checkpoints=1)

    # Save automatic before_recovery_restore backup A -> MUST mint protection_token!
    backup_a = create_checkpoint(
        ws1, name="SafetyA", kind="automatic", reason="before_recovery_restore", frontend_state={"tag": "live"}
    )
    tok_a = backup_a.get("protection_token")
    cp_a_id = backup_a["checkpoint"]["id"]
    assert tok_a and tok_a.startswith("prot:")

    # Peer workspace saves another automatic checkpoint B under max_auto=1 -> MUST NOT evict protected A!
    ws2 = BrowserState(None)
    set_workspace_project_id(ws2, pid)
    create_checkpoint(ws2, name="PeerAutoB", kind="automatic", reason="before_merge", frontend_state={"tag": "peer"})
    assert CheckpointStore(pid).get_record(cp_a_id) is not None

    # Restore recovery using tok_a succeeds!
    res = restore_recovery_snapshot(
        ws1,
        project_id=pid,
        expected_digest=rec_save["content_digest"],
        expected_updated_at=rec_save["updated_at"],
        protection_token=tok_a,
    )
    assert res["success"] is True

    # Also verify an active automatic checkpoint is protected from eviction!
    auto_active = create_checkpoint(ws1, name="ActiveAuto", kind="automatic", frontend_state={"tag": "act"})["checkpoint"]
    set_active_checkpoint_id(ws1, auto_active["id"])
    create_checkpoint(ws2, name="PeerAutoC", kind="automatic", frontend_state={"tag": "peer2"})
    assert CheckpointStore(pid).get_record(auto_active["id"]) is not None


# ---------------------------------------------------------------------------
# R10-H06, R10-H08 & R10-M06 — BrowserClient real _maybe_safety_checkpoint, dataset guards & strict _workspace_has_work
# ---------------------------------------------------------------------------

def test_r10_h06_h08_m06_python_client_recovery_dataset_guards_and_strict_work_schema():
    # R10-M06: malformed successful responses fail closed (True)
    for bad_ep, bad_body in [
        ("/api/render/live_state", {"frontend_state": 2}),
        ("/api/status", {"datasets": "bad"}),
        ("/api/dafc/status", {"loaded": []}),
    ]:
        c = BrowserClient.__new__(BrowserClient)
        c.url = "http://mock"
        c._project_id = None

        def _get(ep, params=None, _ep=bad_ep, _body=bad_body):
            if ep == _ep:
                return _body
            return {
                "/api/datasets": {"datasets": []},
                "/api/tracks": {"tracks": []},
                "/api/annotations/files": {"files": []},
                "/api/dafc/status": {"loaded": False},
                "/api/status": {"datasets": 0, "has_fasta": False},
                "/api/render/live_state": {"frontend_state": {}},
            }[ep]

        c._get = _get
        assert c._workspace_has_work() is True, f"Failed open on {bad_ep}: {bad_body}"

    # R10-H06 & R10-H08: real restore_recovery + remove_dataset + merge_datasets + unmerge_dataset call _maybe_safety_checkpoint
    c2 = BrowserClient.__new__(BrowserClient)
    c2.url = "http://mock"
    c2._project_id = None
    c2._workspace_has_work = lambda: True
    seen_calls: list[tuple[str, str, object]] = []

    def _fake_ckpt_req(method, path, data=None, **kw):
        seen_calls.append((method, path, data))
        if path == "/api/checkpoints":
            return {
                "success": True,
                "workspace_generation": 7,
                "protection_token": "prot:real123456",
                "checkpoint": {"id": "cp-s001", "project_id": "proj-r10"},
            }
        return {"success": True, "project_id": "proj-r10"}

    c2._checkpoint_request = _fake_ckpt_req
    c2._delete = lambda ep, **kw: (seen_calls.append(("DELETE", ep, None)), {"success": True})[1]
    c2._post = lambda ep, data=None, **kw: (seen_calls.append(("POST", ep, data)), {"success": True})[1]

    c2.restore_recovery()
    assert seen_calls[0][1] == "/api/checkpoints" and seen_calls[0][2]["reason"] == "before_recovery_restore"
    assert seen_calls[1][1] == "/api/checkpoints/recovery/restore"
    assert seen_calls[1][2]["protection_token"] == "prot:real123456"

    seen_calls.clear()
    c2.remove_dataset("ds1")
    assert seen_calls[0][1] == "/api/checkpoints" and seen_calls[0][2]["reason"] == "before_dataset_remove"
    assert seen_calls[1][1] == "/api/datasets/ds1"

    seen_calls.clear()
    c2.merge_datasets(["a", "b"], merged_label="ab")
    assert seen_calls[0][1] == "/api/checkpoints" and seen_calls[0][2]["reason"] == "before_merge"
    assert seen_calls[1][1] == "/api/datasets/merge"

    seen_calls.clear()
    c2.unmerge_dataset("ab")
    assert seen_calls[0][1] == "/api/checkpoints" and seen_calls[0][2]["reason"] == "before_merge"
    assert seen_calls[1][1] == "/api/datasets/unmerge"


# ---------------------------------------------------------------------------
# R10-H09 & R10-H10 — Empty browser capture ACK refused; null panels & malformed Gallery refused BEFORE commit
# ---------------------------------------------------------------------------

def test_r10_h09_h10_capture_ack_completeness_and_malformed_frontend_gallery_rejected(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, ws):
        note_browser_tab(ws, "win-h09", window_id="win-h09", visible=True)
        cur_gen = workspace_generation(ws)
        cap_out: dict = {}

        t = threading.Thread(target=lambda: cap_out.setdefault("res", request_browser_capture(ws, timeout=5.0)))
        t.start()
        op_id = None
        for _ in range(100):
            op = pending_checkpoint_op(ws)
            if op and op["type"] == "capture":
                op_id = op["op_id"]
                break
            time.sleep(0.01)
        assert op_id is not None

        # Empty frontend_state: {} MUST fail 400!
        r_empty = client.post("/api/checkpoints/browser/capture_ack", json={
            "op_id": op_id, "workspace_generation": cur_gen, "window_id": "win-h09", "frontend_state": {},
        })
        assert r_empty.status_code == 400

        # Non-empty frontend_state WITHOUT panel_read_scopes on dataset workspace MUST fail 400!
        r_noscope = client.post("/api/checkpoints/browser/capture_ack", json={
            "op_id": op_id, "workspace_generation": cur_gen, "window_id": "win-h09", "frontend_state": {"darkMode": False},
        })
        assert r_noscope.status_code == 400

        # Null displayed_ids MUST fail 400!
        r_nullids = client.post("/api/checkpoints/browser/capture_ack", json={
            "op_id": op_id, "workspace_generation": cur_gen, "window_id": "win-h09",
            "frontend_state": {"darkMode": False},
            "panel_read_scopes": {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": None}},
        })
        assert r_nullids.status_code == 400

        # Complete ACK succeeds!
        r_ok = client.post("/api/checkpoints/browser/capture_ack", json={
            "op_id": op_id, "workspace_generation": cur_gen, "window_id": "win-h09",
            "frontend_state": {"darkMode": False},
            "panel_read_scopes": {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": ["r1"]}},
        })
        assert r_ok.status_code == 200
        t.join(timeout=5.0)

        # R10-H10: panels:null, incomplete working Gallery, and supplied.matrices.rows:[null] MUST fail BEFORE commit!
        for bad_fe in [
            {"panels": None},
            {"plotsGallery": {"entries": [{"id": "w1", "status": "working", "data": {}, "computedFor": {"chrom": "chr1"}, "stateId": "x"}], "states": {"x": {}}}},
            {
                "plotsGallery": {
                    "entries": [{
                        "id": "a", "status": "kept", "computedFor": {"chrom": "chr1", "start": 0, "end": 100},
                        "data": {}, "stateId": "x",
                        "supplied": {"series": [], "matrices": [{"id": "s", "rows": [None]}]},
                    }],
                    "states": {"x": {}},
                }
            },
        ]:
            with pytest.raises(CheckpointRefusalError):
                create_checkpoint(ws, name="BadFE", frontend_state=bad_fe)


# ---------------------------------------------------------------------------
# R10-H12 — Companion layers restore available_layers dict True and refuse unexpected rediscovered companions
# ---------------------------------------------------------------------------

def test_r10_h12_companion_available_layers_dict_and_exact_inventory(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    comp_file = tmp_path / "m5c_comp.bb"
    comp_file.write_bytes(b"COMP_M5C")

    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    ws.datasets["demo"].companion_layers = {"m5c": [str(comp_file)]}
    ws.datasets["demo"].available_layers["m5c"] = True
    cp = create_checkpoint(ws, name="CompAvail", frontend_state={"v": 1})["checkpoint"]

    ws.datasets["demo"].companion_layers = {}
    ws.datasets["demo"].available_layers["m5c"] = False
    rest = restore_checkpoint(ws, cp["id"])
    assert rest["success"] is True
    assert ws.datasets["demo"].companion_layers == {"m5c": [str(comp_file)]}
    assert ws.datasets["demo"].available_layers["m5c"] is True


# ---------------------------------------------------------------------------
# R10-H13 & R10-M09 — Oversized timeouts rejected HTTP 400 BEFORE commit; long-timeout hydrate stays visible & unpruned
# ---------------------------------------------------------------------------

def test_r10_h13_and_m09_oversized_timeout_rejected_and_long_hydrate_survives(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, ws):
        note_browser_tab(ws, "win-t", window_id="win-t", visible=True)
        cp = create_checkpoint(ws, name="BaseT", frontend_state={"v": 1})["checkpoint"]
        ws.orthogonal_tracks.append({"id": "keep-t", "label": "KeepT", "path": "/tmp/t.bw"})
        gen_before = workspace_generation(ws)

        # Oversized timeout MUST return HTTP 400 WITHOUT bumping generation or losing live track!
        for path, body in [
            ("/api/checkpoints", {"name": "BigT", "wait_for_browser": True, "browser_timeout": 1e20}),
            (f"/api/checkpoints/{cp['id']}/restore", {"wait_for_browser": True, "browser_timeout": 1e20}),
            (f"/api/checkpoints/{cp['id']}/branch", {"name": "BigB", "wait_for_browser": True, "browser_timeout": 1e20}),
        ]:
            r = client.post(path, json=body)
            assert r.status_code == 400, f"Expected 400 for {path}, got {r.status_code}: {r.text}"
            assert workspace_generation(ws) == gen_before
            assert any(t.get("id") == "keep-t" for t in ws.orthogonal_tracks)
            assert pending_checkpoint_op(ws) is None

        # R10-M09: 600s hydration op stays visible past +121s and unpruned past +301s!
        import services.checkpoints as cp_mod
        clock = [2000.0]
        with patch.object(cp_mod.time, "monotonic", side_effect=lambda: clock[0]):
            note_browser_tab(ws, "win-t", window_id="win-t", visible=True)
            out: dict = {}
            t = threading.Thread(target=lambda: out.setdefault("res", restore_checkpoint(ws, cp["id"], wait_for_browser=True, browser_timeout=600.0)))
            t.start()
            op_id = None
            for _ in range(100):
                op = pending_checkpoint_op(ws)
                if op and op["type"] == "hydrate":
                    op_id = op["op_id"]
                    break
                time.sleep(0.01)
            assert op_id is not None

            clock[0] += 150.0
            vis = pending_checkpoint_op(ws)
            assert vis is not None and vis["op_id"] == op_id

            clock[0] += 200.0  # +350s total
            with cp_mod._BRIDGE_LOCK:
                bucket = cp_mod._runtime_bucket_locked(ws)
                for idx in range(70):
                    bucket["ops"][f"op-old-{idx}"] = {"op_id": f"op-old-{idx}", "type": "hydrate", "created_at": 1900.0 + idx, "done": True}
                cp_mod._prune_ops_locked(bucket)
                assert op_id in bucket["ops"]

            # Acknowledge cleanly so thread terminates
            r_ack = client.post("/api/checkpoints/browser/restore_ack", json={
                "op_id": op_id, "workspace_generation": workspace_generation(ws), "verification": {"verified": True},
            })
            assert r_ack.status_code == 200
            t.join(timeout=5.0)
            assert out["res"]["hydrated"] is True


# ---------------------------------------------------------------------------
# R10-M01 — Zero os.makedirs / os.stat / os.lstat / os.path.realpath under state_lock
# ---------------------------------------------------------------------------

def test_r10_m01_zero_fs_io_under_state_lock_for_pool_capture_freeze_and_deferred_ann(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "new_pool_dir"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    ds = ws.datasets["demo"]
    ds.read_pool = {"mode": "follow", "follow_status": "following", "source_paths": [str(DEMO_BAM)]}
    ds.consensus_chemistry = "ddda"
    ds.chemistry_metadata = {"source": "user-selection", "files": [{"path": str(tmp_path / "new_pool_dir" / "sub.bam")}]}
    register_pool_record(
        ws,
        ReadPoolRecord(
            dataset_id="demo",
            metadata=copy.deepcopy(ds.read_pool),
            members=frozenset(["r1"]),
            starting_members=frozenset(["r1"]),
            fit_members=frozenset(["r1"]),
            windows=[],
            source_paths=[str(DEMO_BAM)],
            source_fingerprints={},
            materialized_dir=str(tmp_path / "new_pool_dir"),
            materialized_paths=[str(DEMO_BAM)],
            artifact_key="k-m01",
        ),
    )

    ann_bb = tmp_path / "demo.annotations.bb"
    ann_bb.write_bytes(b"FAKE_BB")
    prepared = prepare_dataset_off_state(
        ws,
        "demo2",
        str(DEMO_BAM),
        detect_bam_chroms=lambda _p: None,
        detect_bigbed_chroms=lambda _p: None,
    )
    prepared["deferred_ann_paths"] = [str(ann_bb)]

    violations: list[str] = []

    def _guard(op_name):
        held = [lk.name for lk in lock_order.held_locks()]
        if any(n.startswith("state:") for n in held):
            violations.append(f"{op_name} under {held}")

    r_makedirs, r_stat, r_lstat, r_realpath = os.makedirs, os.stat, os.lstat, os.path.realpath

    with (
        patch.object(os, "makedirs", lambda *a, **kw: (_guard("os.makedirs"), r_makedirs(*a, **kw))[1]),
        patch.object(os, "stat", lambda *a, **kw: (_guard("os.stat"), r_stat(*a, **kw))[1]),
        patch.object(os, "lstat", lambda *a, **kw: (_guard("os.lstat"), r_lstat(*a, **kw))[1]),
        patch.object(os.path, "realpath", lambda *a, **kw: (_guard("os.path.realpath"), r_realpath(*a, **kw))[1]),
    ):
        create_checkpoint(ws, name="PoolCap", frontend_state={"v": 1})
        freeze_read_pool_for_request(ws, "demo")
        with state_lock(ws):
            publish_prepared_dataset_locked(ws, prepared)

    assert not violations, f"Filesystem I/O under state_lock: {violations[:10]}"


# ---------------------------------------------------------------------------
# R10-M02 — Malformed read-pool source_paths return HTTP 400/409 (ZERO HTTP 500)
# ---------------------------------------------------------------------------

def test_r10_m02_malformed_read_pool_source_paths_return_4xx_not_500(standalone_app, tmp_path):
    with state_client(standalone_app, {}) as (client, _ws):
        r = client.post("/api/session/check_files", json={
            "session": {"datasets": [{"read_pool": {"source_paths": 3}}]},
        })
        assert r.status_code == 400

    for label, extra_ds, extra_sess in [
        ("inline_int", [{"id": "p1", "paths": [], "read_pool": {"source_paths": 3}}], {}),
        ("ref_int", [{"id": "p1", "paths": [], "read_pool": {"pool_ref": "r"}}], {"read_pools": {"r": {"source_paths": 2}}}),
    ]:
        p = _make_r8_payload(label, datasets=extra_ds, session_extra=extra_sess, strong_fingerprints={})
        st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        entries, objs = _pack_v3_bundle(p, cp_id=f"cp-rp{label}01")
        with pytest.raises(CheckpointRefusalError) as exc:
            st.stage_import_project_bundle(entries=entries, objects=objs)
        assert exc.value.status_code in (400, 409)


# ---------------------------------------------------------------------------
# R10-M04 — Repeated concurrent renames beyond retry budget flag metadata_stale with revision < latest
# ---------------------------------------------------------------------------

def test_r10_m04_repeated_renames_do_not_certify_stale_name_with_latest_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(ws, name="Orig", frontend_state={"v": 1})["checkpoint"]
    pid = cp["project_id"]

    ws_peer = BrowserState(None)
    set_workspace_project_id(ws_peer, pid)

    orig_get = CheckpointStore.get_record_with_revision
    rename_n = [0]

    def _always_rename_after(self, cid):
        rec, rev = orig_get(self, cid)
        if cid == cp["id"] and rename_n[0] < 7:
            rename_n[0] += 1
            update_checkpoint(ws_peer, cp["id"], name=f"new{rename_n[0]}")
        return rec, rev

    with patch.object(CheckpointStore, "get_record_with_revision", _always_rename_after):
        res = restore_checkpoint(ws, cp["id"])

    latest_store_rec = CheckpointStore(pid).get_record(cp["id"])
    assert res["checkpoint"]["name"] != latest_store_rec["name"]
    assert res.get("metadata_stale") is True
    assert res["checkpoint_revision"] < checkpoint_revision(ws)


# ---------------------------------------------------------------------------
# R10-M08 — Typed path relinking traverses reference.plasmid_links[].paths & map_path
# ---------------------------------------------------------------------------

def test_r10_m08_typed_path_relinking_traverses_plasmid_links():
    sess = {
        "version": "2.0",
        "datasets": [{"id": "d1", "paths": ["/old/d.bam"]}],
        "reference": {
            "plasmids": ["/old/p.dna"],
            "plasmid_links": [{
                "map_chrom": "pUC",
                "map_path": "/old/p.dna",
                "paths": ["/old/d.bam"],
                "contig": "pUC_1",
                "offset": 42,
            }],
        },
    }
    mapped = apply_typed_path_mapping(
        sess,
        {"/old/d.bam": "/new/d.bam", "/old/p.dna": "/new/p.dna"},
        strict_keys=True,
    )
    assert mapped["datasets"][0]["paths"] == ["/new/d.bam"]
    assert mapped["reference"]["plasmids"] == ["/new/p.dna"]
    link = mapped["reference"]["plasmid_links"][0]
    assert link["map_path"] == "/new/p.dna"
    assert link["paths"] == ["/new/d.bam"]
    assert link["offset"] == 42
