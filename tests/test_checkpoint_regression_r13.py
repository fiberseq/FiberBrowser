"""Round 13 adversarial, fault-injection & concurrency regression tests covering ALL backend findings:
R13-H01..R13-H10, R13-H15..R13-H17, R13-M03..R13-M09, and R13-L01.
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

import pysam
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "browser"))

from browser_client import BrowserClient
from models.requests import SessionExportRequest, SessionImportRequest
from realpath_helpers import DEMO_BAM, state_client
from services import checkpoint_store as cs_mod
from services import checkpoints as cp_mod
from services import file_handles as fh_mod
from services import genome_loading as gl_mod
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    build_checkpoint_summary,
    compute_payload_content_digest,
    validate_frontend_state_types,
)
from services.checkpoint_store import (
    CheckpointStore,
    _activating_project_marker,
    new_project_id,
)
from services.checkpoints import (
    _publish_deferred_hydration,
    branch_checkpoint,
    create_checkpoint,
    get_workspace_hydration,
    restore_checkpoint,
    restore_recovery_snapshot,
    save_recovery_snapshot,
    update_checkpoint,
    update_checkpoint_settings,
)
from services.genome_loading import state_lock
from services.sessions_endpoint import build_session_export_for_request, import_session_for_request
from services.workspace_generation import (
    active_checkpoint_id,
    checkpoint_revision,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState


def _make_payload(tag: str = "a", datasets=None, frontend=None, capture_mode: str = "headless", scopes=None):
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
        "panel_read_scopes": dict(scopes or {}),
        "strong_fingerprints": {},
        "external_scan_digests": {},
        "capture_mode": capture_mode,
    }
    p["content_digest"] = compute_payload_content_digest(p)
    return p


def _mini_bam(path: Path) -> Path:
    with pysam.AlignmentFile(str(path), "wb", header={"HD": {"VN": "1.6"}, "SQ": [{"SN": "chr19", "LN": 50000000}]}):
        pass
    pysam.index(str(path))
    return path


# ---------------------------------------------------------------------------
# R13-H01: Uncertain recovery replacement & clear_recovery preserve previous durable objects
# ---------------------------------------------------------------------------

def test_r13_h01_uncertain_recovery_replace_and_clear_preserve_previous_objects(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    orig_fsync_dir = cs_mod._fsync_dir

    # 1. Save recovery A cleanly
    rec_a = store.save_recovery(
        payload=_make_payload("rec-A"),
        summary={},
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    saved_a_json = Path(store.recovery_path).read_bytes()
    obj_a_path = Path(store._object_path(rec_a["state_ref"]))
    assert obj_a_path.is_file()

    # 2. Replace with B, injecting EIO on _fsync_dir(recovery_dir) specifically AFTER current.json is replaced!
    replace_seen = {"count": 0}
    real_replace = os.replace

    def _spy_replace(src, dst):
        real_replace(src, dst)
        if os.path.abspath(dst) == os.path.abspath(store.recovery_path):
            replace_seen["count"] += 1

    def _fail_after_current_replace(dir_path):
        if os.path.abspath(dir_path) == os.path.abspath(store.recovery_dir) and replace_seen["count"] >= 1:
            raise OSError(errno.EIO, "injected recovery_dir fsync EIO after current.json replace")
        return orig_fsync_dir(dir_path)

    with patch.object(cs_mod.os, "replace", side_effect=_spy_replace), \
            patch.object(cs_mod, "_fsync_dir", side_effect=_fail_after_current_replace):
        with pytest.raises(OSError) as exc_b:
            store.save_recovery(
                payload=_make_payload("rec-B"),
                summary={},
                updated_at=datetime.now(timezone.utc).isoformat(),
            )
        assert exc_b.value.errno == errno.EIO

    # 3. Create & delete an unrelated checkpoint (triggering GC) — A's state object MUST survive!
    cp_u = store.save_checkpoint(
        name="Unrelated",
        kind="manual",
        payload=_make_payload("unrelated"),
        summary={},
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    store.delete_checkpoint(cp_u["id"])
    assert obj_a_path.is_file(), "GC deleted recovery A's object before replacement B was durably synced!"

    # 4. Simulate crash reverting recovery/current.json back to A -> loading A MUST succeed!
    Path(store.recovery_path).write_bytes(saved_a_json)
    loaded_meta, loaded_payload = store.load_recovery_payload()
    assert loaded_meta["state_ref"] == rec_a["state_ref"]
    assert loaded_payload["session"]["frontend"]["tag"] == "rec-A"

    # 5. clear_recovery() with failing _fsync_dir(recovery_dir) MUST NOT reclaim A's objects!
    unlinked_recovery = {"done": False}
    real_unlink = os.unlink

    def _spy_unlink(p):
        real_unlink(p)
        if os.path.abspath(p) == os.path.abspath(store.recovery_path):
            unlinked_recovery["done"] = True

    def _fail_after_unlink(dir_path):
        if os.path.abspath(dir_path) == os.path.abspath(store.recovery_dir) and unlinked_recovery["done"]:
            raise OSError(errno.EIO, "injected recovery_dir fsync EIO after unlink")
        return orig_fsync_dir(dir_path)

    with patch.object(cs_mod.os, "unlink", side_effect=_spy_unlink), \
            patch.object(cs_mod, "_fsync_dir", side_effect=_fail_after_unlink):
        with pytest.raises(CheckpointRefusalError) as exc_clr:
            store.clear_recovery()
        assert exc_clr.value.code == "recovery_clear_failed"
    assert obj_a_path.is_file(), "clear_recovery reclaimed recovery A's object before fsync_dir succeeded!"


# ---------------------------------------------------------------------------
# R13-H02: Newly created objects/ and objects/<shard>/ directories are durably synced
# ---------------------------------------------------------------------------

def test_r13_h02_object_shard_and_objects_dir_durably_synced(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    synced: list[str] = []
    orig_fsync_dir = cs_mod._fsync_dir

    def _trace_fsync(dir_path):
        synced.append(os.path.abspath(dir_path))
        return orig_fsync_dir(dir_path)

    with patch.object(cs_mod, "_fsync_dir", side_effect=_trace_fsync):
        rec = store.save_checkpoint(
            name="First",
            kind="manual",
            payload=_make_payload("h02-first"),
            summary={},
            created_at=datetime.now(timezone.utc).isoformat(),
        )
    shard_dir = os.path.dirname(os.path.abspath(store._object_path(rec["state_ref"])))
    objects_dir = os.path.abspath(store.objects_dir)
    project_dir = os.path.abspath(store.project_dir)
    assert objects_dir in synced, f"Intermediate objects/ directory was never fsynced! synced={synced}"
    assert shard_dir in synced
    assert project_dir in synced
    # objects/ MUST be synced BEFORE manifest.json's final project_dir sync!
    assert synced.index(objects_dir) < len(synced) - 1


# ---------------------------------------------------------------------------
# R13-H03: Failed final manifest write preserves committed branch & v3 project
# ---------------------------------------------------------------------------

def test_r13_h03_failed_final_manifest_write_preserves_live_branch_and_v3_project(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    ws = BrowserState(None)
    base = create_checkpoint(ws, name="Base")["checkpoint"]
    pid = workspace_project_id(ws)
    store = CheckpointStore(pid, root_dir=root)

    # 1) Branch: fail final manifest promotion (clearing activation_pending) with ENOSPC
    orig_write_json = cs_mod._atomic_write_json
    orig_replace = os.replace
    fail_clear = {"active": True}

    def _enospc_on_clear(path, obj):
        if (
            fail_clear["active"]
            and os.path.abspath(path) == os.path.abspath(store.manifest_path)
            and isinstance(obj, dict)
            and isinstance(obj.get("checkpoints"), list)
            and len(obj["checkpoints"]) >= 2
            and not any(e.get("activation_pending") is True for e in obj["checkpoints"])
        ):
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_write_json(path, obj)

    def _enospc_on_promote_replace(src, dst):
        if (
            fail_clear["active"]
            and os.path.abspath(dst) == os.path.abspath(store.manifest_path)
            and os.path.basename(src).startswith(".staged_manifest_final.")
        ):
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_replace(src, dst)

    with patch.object(cs_mod, "_atomic_write_json", side_effect=_enospc_on_clear), \
            patch.object(os, "replace", side_effect=_enospc_on_promote_replace):
        br = branch_checkpoint(ws, base["id"], name="EnospcChild")
    child_id = br["checkpoint"]["id"]
    # Marker MUST STILL EXIST with state=="committed" because manifest still has activation_pending!
    marker_path = Path(store._activating_branch_path(child_id))
    assert marker_path.is_file()
    assert json.loads(marker_path.read_text(encoding="utf-8")).get("state") == "committed"

    # Simulate restart (clear in-memory _COMMITTED_BRANCHES) and re-read after disk space frees up!
    fail_clear["active"] = False
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._COMMITTED_BRANCHES.discard((store.project_dir, child_id))
    reloaded = CheckpointStore(pid, root_dir=root)
    recs = reloaded.list_records()
    assert any(r["id"] == child_id and r["name"] == "EnospcChild" for r in recs)
    assert not marker_path.exists()

    # 2) v3 finalize_staged_project_bundle: ENOSPC on final manifest write keeps state=="committed" marker!
    v3_pid = new_project_id()
    v3_store = CheckpointStore(v3_pid, root_dir=root)
    bundle = reloaded.export_project_bundle()
    staged = v3_store.stage_import_project_bundle(
        entries=bundle["entries"],
        objects=bundle["objects"],
        thumbnails=bundle["thumbnails"],
        limits=bundle["limits"],
        defer_manifest=True,
        write_activating_marker=True,
    )
    v3_store.begin_project_publication()
    v3_store.publish_staged_project_bundle(staged)

    def _enospc_v3_manifest(path, obj):
        if os.path.abspath(path) == os.path.abspath(v3_store.manifest_path):
            raise OSError(errno.ENOSPC, "No space left on device")
        return orig_write_json(path, obj)

    with patch.object(cs_mod, "_atomic_write_json", side_effect=_enospc_v3_manifest):
        v3_store.finalize_staged_project_bundle(staged)
    v3_marker = Path(_activating_project_marker(v3_store.project_dir))
    assert v3_marker.is_file()
    assert json.loads(v3_marker.read_text(encoding="utf-8")).get("state") == "committed"

    # Simulate restart -> project MUST survive and list all checkpoints!
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._COMMITTED_PROJECTS.discard(v3_pid)
    v3_reloaded = CheckpointStore(v3_pid, root_dir=root)
    assert len(v3_reloaded.list_records()) == len(bundle["entries"])
    assert not v3_marker.exists()


# ---------------------------------------------------------------------------
# R13-H04: Transient EIO reading activation decision NEVER deletes committed project/branch
# ---------------------------------------------------------------------------

def test_r13_h04_transient_activation_read_eio_preserves_committed_v3_project(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    src = CheckpointStore(new_project_id(), root_dir=root)
    src.save_checkpoint(
        name="KeepMe",
        kind="manual",
        payload=_make_payload("keep"),
        summary={},
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    bundle = src.export_project_bundle()
    dest_pid = new_project_id()
    dest = CheckpointStore(dest_pid, root_dir=root)
    staged = dest.stage_import_project_bundle(
        entries=bundle["entries"],
        objects=bundle["objects"],
        thumbnails=bundle["thumbnails"],
        limits=bundle["limits"],
        defer_manifest=True,
        write_activating_marker=True,
    )
    dest.begin_project_publication()
    dest.publish_staged_project_bundle(staged)
    real_unlink = os.unlink

    def _fail_marker_unlink(p):
        if os.path.abspath(p) == os.path.abspath(_activating_project_marker(dest.project_dir)):
            raise OSError(errno.EIO, "marker unlink EIO")
        return real_unlink(p)

    with patch.object(cs_mod.os, "unlink", side_effect=_fail_marker_unlink):
        dest.finalize_staged_project_bundle(staged)

    # Simulate restart & transient EIO reading BOTH marker and manifest!
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._COMMITTED_PROJECTS.discard(dest_pid)
    real_open = open

    def _eio_open(path, *args, **kwargs):
        ap = os.path.abspath(str(path))
        if ap in (
            os.path.abspath(_activating_project_marker(dest.project_dir)),
            os.path.abspath(dest.manifest_path),
        ):
            raise OSError(errno.EIO, "transient read EIO")
        return real_open(path, *args, **kwargs)

    with patch("builtins.open", side_effect=_eio_open):
        with pytest.raises(CheckpointRefusalError) as exc_io:
            CheckpointStore(dest_pid, root_dir=root).list_records()
        assert exc_io.value.code == "storage_io_error"

    # Project directory MUST STILL EXIST and recover cleanly once storage recovers!
    assert os.path.isdir(dest.project_dir)
    recs = CheckpointStore(dest_pid, root_dir=root).list_records()
    assert len(recs) == 1 and recs[0]["name"] == "KeepMe"


# ---------------------------------------------------------------------------
# R13-H05: Calibration publication serialized with workspace replacement
# ---------------------------------------------------------------------------

def test_r13_h05_calibration_publication_serialized_with_workspace_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from services.nuc import jobs as nuc_jobs

    ws = BrowserState(None)
    cp1 = create_checkpoint(ws, name="Clean")["checkpoint"]
    src = SimpleNamespace(browser_id="ds1", paths=["/tmp/fake.bam"])

    entered_compute = threading.Event()
    resume_compute = threading.Event()
    nuc_outcome: dict = {}

    def _slow_compute(*_args, **_kwargs):
        entered_compute.set()
        resume_compute.wait(timeout=5.0)
        return SimpleNamespace(tag="cal")

    def _run_nuc():
        try:
            with patch("services.nuc.calibration.find_calibration", return_value=None), \
                    patch("services.nuc.calibration.compute_calibration", side_effect=_slow_compute), \
                    patch("services.nuc.engine.module_version", return_value="3.3.2"), \
                    patch("services.nuc.reference.watch", lambda _s: None):
                nuc_jobs.ensure_config(ws, src, {"k": 1}, "hash1", {"filters": {}})
            nuc_outcome["installed"] = True
        except InterruptedError as exc:
            nuc_outcome["cancelled"] = str(exc)

    t = threading.Thread(target=_run_nuc)
    t.start()
    assert entered_compute.wait(timeout=3.0)
    # Restore workspace while calibration is mid-computation!
    restore_checkpoint(ws, cp1["id"])
    resume_compute.set()
    t.join(timeout=5.0)

    assert "cancelled" in nuc_outcome, f"Stale calibration was not cancelled: {nuc_outcome}"
    assert "ds1" not in ws.nuc_active


# ---------------------------------------------------------------------------
# R13-H06: Recovery restore protects its advertised safety backup & enforces 2-slot quota
# ---------------------------------------------------------------------------

def test_r13_h06_recovery_restore_protects_safety_backup_and_enforces_2_slot_quota(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    cp_init = create_checkpoint(ws, name="Initial", kind="manual")["checkpoint"]
    pid = workspace_project_id(ws)
    # Tight limit: max_auto_checkpoints=1
    update_checkpoint_settings(ws, max_auto_checkpoints=1)

    cp_auto_a = create_checkpoint(ws, name="AutoA", kind="automatic", reason="before_restore")["checkpoint"]
    restore_checkpoint(ws, cp_auto_a["id"])
    # Save recovery while active_checkpoint_id == cp_auto_a["id"]
    rec_saved = save_recovery_snapshot(ws)["recovery"]
    # Mutate workspace and create distinct automatic safety backup R before restoring recovery
    ws.quality_filters = [{"layer": "nuc", "quality_name": "nq", "min_value": 99}]
    cp_safety_r = create_checkpoint(
        ws,
        name="SafetyR",
        kind="automatic",
        reason="before_recovery_restore",
        protect_checkpoint_id=cp_auto_a["id"],
    )
    tok_r = cp_safety_r["protection_token"]

    # With max_auto_checkpoints=1, restoring recovery would immediately evict R -> MUST refuse 409 upfront!
    with pytest.raises(CheckpointRefusalError) as exc_q:
        restore_recovery_snapshot(
            ws,
            project_id=pid,
            expected_digest=rec_saved["content_digest"],
            expected_updated_at=rec_saved["updated_at"],
            protection_token=tok_r,
        )
    assert exc_q.value.code == "checkpoint_quota_exceeded"

    # Raise limit to 2 -> capture fresh safety token (prior failed restore released tok_r cleanly!),
    # recovery restore succeeds and BOTH AutoA AND SafetyR survive!
    update_checkpoint_settings(ws, max_auto_checkpoints=2)
    cp_safety_r2 = create_checkpoint(
        ws,
        name="SafetyR2",
        kind="automatic",
        reason="before_recovery_restore",
        protect_checkpoint_id=cp_auto_a["id"],
        deduplicate=False,
    )
    tok_r2 = cp_safety_r2["protection_token"]
    res_ok = restore_recovery_snapshot(
        ws,
        project_id=pid,
        expected_digest=rec_saved["content_digest"],
        expected_updated_at=rec_saved["updated_at"],
        protection_token=tok_r2,
    )
    assert res_ok["success"] is True
    store = CheckpointStore(pid)
    ids_after = {r["id"] for r in store.list_records()}
    assert cp_auto_a["id"] in ids_after
    assert cp_safety_r2["checkpoint"]["id"] in ids_after
    assert cp_init["id"] in ids_after


# ---------------------------------------------------------------------------
# R13-H07: Merge & unmerge reject post-claim same-generation dataset ID reuse
# ---------------------------------------------------------------------------

def test_r13_h07_protected_merge_rejects_post_claim_dataset_id_reuse(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    bam1 = _mini_bam(tmp_path / "a.bam")
    bam2 = _mini_bam(tmp_path / "b.bam")
    bam_rep = _mini_bam(tmp_path / "rep.bam")

    with state_client(standalone_app, {"ds1": str(bam1), "ds2": str(bam2)}) as (client, state):
        safety = create_checkpoint(state, name="BeforeMerge", kind="automatic", reason="before_merge")
        tok = safety["protection_token"]
        pid = safety["checkpoint"]["project_id"]
        gen = workspace_generation(state)

        from services import dataset_endpoint as de_mod
        orig_merge = de_mod.merge_datasets_for_request
        replacement_ds = None

        def _race_after_claim(st, req, **kw):
            nonlocal replacement_ds
            # Replace ds1 at the SAME workspace generation AFTER router claimed protection token!
            st.remove_dataset("ds1")
            replacement_ds = st.add_dataset("ds1", str(bam_rep), label="REPLACEMENT")
            return orig_merge(st, req, **kw)

        with patch("routers.datasets.merge_datasets_for_request", side_effect=_race_after_claim):
            resp = client.post(
                "/api/datasets/merge",
                json={"dataset_ids": ["ds1", "ds2"], "label": "Merged"},
                headers={
                    "X-FiberBrowser-Workspace-Generation": str(gen),
                    "X-FiberBrowser-Project-Id": pid,
                    "X-FiberBrowser-Protection-Token": tok,
                },
            )
        assert resp.status_code == 409, resp.text
        assert resp.json()["code"] == "workspace_mutated"
        # Replacement dataset MUST remain completely untouched!
        assert state.datasets.get("ds1") is replacement_ds
        assert state.datasets["ds1"].label == "REPLACEMENT"


# ---------------------------------------------------------------------------
# R13-H08: Delayed dataset registration NEVER overwrites restored dataset
# ---------------------------------------------------------------------------

def test_r13_h08_delayed_dataset_add_never_overwrites_restored_dataset(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    bam1 = _mini_bam(tmp_path / "napa_ddda.bam")
    bam2 = _mini_bam(tmp_path / "napa_ddda_new.bam")

    with state_client(standalone_app, {}) as (client, state):
        from services import dataset_registration as dr_mod
        orig_cfg = dr_mod.configure_bam_dataset_layers
        paused = threading.Event()
        resume = threading.Event()
        result_box: dict = {}

        def _pause_once(ds, primary_path):
            if os.path.abspath(primary_path) == os.path.abspath(str(bam1)):
                paused.set()
                resume.wait(timeout=5.0)
            return orig_cfg(ds, primary_path)

        def _do_add():
            result_box["resp"] = client.post("/api/datasets/add", json={"path": str(bam1)})

        with patch.object(dr_mod, "configure_bam_dataset_layers", side_effect=_pause_once):
            t = threading.Thread(target=_do_add)
            t.start()
            assert paused.wait(timeout=3.0)
            # Replace workspace to gen 2 containing a dataset with the SAME id 'napa_ddda'!
            imp = import_session_for_request(
                state,
                SessionImportRequest(
                    session={
                        "version": "2.0",
                        "viewport": {"chrom": "chr19", "start": 0, "end": 1000},
                        "datasets": [{"id": "napa_ddda", "label": "RestoredNew", "paths": [str(bam2)], "data_type": "bam"}],
                        "overlays": [],
                        "orthogonal_tracks": [],
                    },
                    import_checkpoints=False,
                ),
            )
            assert imp["success"] is True
            assert workspace_generation(state) == 2
            restored_ds = state.datasets["napa_ddda"]
            resume.set()
            t.join(timeout=5.0)

        assert result_box["resp"].status_code == 409
        assert result_box["resp"].json()["code"] == "workspace_replaced"
        assert state.datasets["napa_ddda"] is restored_ds
        assert state.dataset_order == ["napa_ddda"]


# ---------------------------------------------------------------------------
# R13-H09: Python BrowserClient.cluster() & cluster_reads() invoke REAL safety helper
# ---------------------------------------------------------------------------

def test_r13_h09_python_cluster_real_safety_helper_no_typeerror():
    client = BrowserClient.__new__(BrowserClient)
    client.url = "http://127.0.0.1:18931"
    client._project_id = "proj-h09test001"
    client._spanning_param = lambda v: "true" if v else "false"
    client._workspace_has_work = lambda: True

    posts: list[tuple[str, dict]] = []
    ckpt_calls: list[dict] = []
    released: list = []

    def _fake_checkpoint(name, **kwargs):
        ckpt_calls.append({"name": name, **kwargs})
        return {
            "checkpoint": {"id": "cp-s1", "project_id": "proj-h09test001"},
            "protection_token": "prot:cluster1",
            "workspace_generation": 3,
        }

    def _fake_post(endpoint, **kwargs):
        posts.append((endpoint, kwargs))
        return {"success": True, "assignments": {}}

    client.checkpoint = _fake_checkpoint
    client._post = _fake_post
    client._release_protection_best_effort = lambda rec: released.append(rec)

    # 1) safety_checkpoint=True uses REAL _maybe_safety_checkpoint (NOT stubbed!)
    res1 = client.cluster([0, 1], 2, chrom="chr19", start=100, end=500, dataset_id="ds1", safety_checkpoint=True)
    assert res1["success"] is True
    assert len(ckpt_calls) == 1
    assert ckpt_calls[0]["kind"] == "automatic" and ckpt_calls[0]["reason"] == "before_cluster"
    assert posts[0][0] == "/api/cluster"
    assert posts[0][1]["headers"]["X-FiberBrowser-Protection-Token"] == "prot:cluster1"
    assert len(released) == 1 and released[0] is not None

    # 2) safety_checkpoint=False skips safety checkpoint cleanly without TypeError
    res2 = client.cluster_reads("chr19", 100, 500, [0, 1], 2, dataset_id="ds1", safety_checkpoint=False)
    assert res2["success"] is True
    assert len(ckpt_calls) == 1


# ---------------------------------------------------------------------------
# R13-H10: Delayed /api/load_fasta NEVER mutates a replacement workspace
# ---------------------------------------------------------------------------

def test_r13_h10_delayed_load_fasta_never_mutates_replaced_workspace(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    fa1 = tmp_path / "ref1.fa"
    fa1.write_text(">chr1\nACGTACGT\n", encoding="utf-8")
    (tmp_path / "ref1.fa.fai").write_text("chr1\t8\t6\t8\t9\n", encoding="utf-8")

    with state_client(standalone_app, {}) as (client, state):
        safety = create_checkpoint(state, name="BeforeFasta", kind="automatic", reason="before_reference_change")
        tok = safety["protection_token"]
        pid = safety["checkpoint"]["project_id"]
        gen = workspace_generation(state)

        paused = threading.Event()
        resume = threading.Event()
        closed_handles: list = []
        resp_box: dict = {}

        class _FakeFasta:
            references = ["chr1"]
            nreferences = 1
            def get_reference_length(self, _r): return 8
            def close(self): closed_handles.append(self)

        def _slow_open(path):
            paused.set()
            resume.wait(timeout=5.0)
            return _FakeFasta()

        def _do_load():
            resp_box["resp"] = client.post(
                f"/api/load_fasta?path={fa1}",
                headers={
                    "X-FiberBrowser-Workspace-Generation": str(gen),
                    "X-FiberBrowser-Project-Id": pid,
                    "X-FiberBrowser-Protection-Token": tok,
                },
            )

        with patch("services.fasta_handles.ThreadLocalFasta", side_effect=_slow_open):
            t = threading.Thread(target=_do_load)
            t.start()
            assert paused.wait(timeout=3.0)
            # Peer session import replaces workspace to gen 2 while FASTA is opening!
            imp = import_session_for_request(
                state,
                SessionImportRequest(
                    session={"version": "2.0", "viewport": {"chrom": "chr2", "start": 0, "end": 500}, "datasets": [], "overlays": [], "orthogonal_tracks": []},
                    import_checkpoints=False,
                ),
            )
            assert imp["success"] is True
            assert workspace_generation(state) == 2
            resume.set()
            t.join(timeout=5.0)

        assert resp_box["resp"].status_code == 409, resp_box["resp"].text
        assert resp_box["resp"].json()["code"] == "workspace_replaced"
        assert state.fasta_path != str(fa1)
        assert len(closed_handles) == 1


# ---------------------------------------------------------------------------
# R13-H15: Consistent capture_mode & restore/import refusal on missing browser scopes
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r13_h15_browser_capture_consistency_and_restore_preflight_refusal(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        # 1) HTTP metadata-only browser request omitting panel_read_scopes on populated workspace -> 409!
        r_bad = client.post("/api/checkpoints", json={"name": "NoScopes", "frontend_state": {"darkMode": True}})
        assert r_bad.status_code == 409
        assert r_bad.json()["code"] == "no_displayed_read_scope"

        # 2) Headless direct call -> payload & summary BOTH have capture_mode == "headless"
        res_h = create_checkpoint(state, name="HeadlessSync", frontend_state={"darkMode": True})
        cp_h = res_h["checkpoint"]
        store = CheckpointStore(cp_h["project_id"])
        _, payload_h = store.load_payload(cp_h["id"])
        assert cp_h["summary"]["capture_mode"] == payload_h["capture_mode"] == "headless"

        # 3) Integrity-consistent browser payload with visible dataset & empty scopes -> refused BEFORE restore!
        crafted_payload = copy.deepcopy(payload_h)
        crafted_payload["capture_mode"] = "browser"
        crafted_payload["panel_read_scopes"] = {}
        crafted_payload["content_digest"] = compute_payload_content_digest(crafted_payload)
        crafted_rec = store.save_checkpoint(
            name="CraftedBrowserNoScope",
            kind="manual",
            payload=crafted_payload,
            summary=build_checkpoint_summary(crafted_payload["session"], {}, capture_mode="browser"),
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        gen_before = workspace_generation(state)
        with pytest.raises(CheckpointRefusalError) as exc_r:
            restore_checkpoint(state, crafted_rec["id"])
        assert exc_r.value.code == "no_displayed_read_scope"
        assert workspace_generation(state) == gen_before


# ---------------------------------------------------------------------------
# R13-H16 & R13-H17 & R13-M06: Refill aliases, notebook filters, packed Gallery matrices
# ---------------------------------------------------------------------------

def test_r13_h16_h17_m06_refill_aliases_notebook_filters_and_packed_gallery():
    # R13-H16: Panel uses stateKey="dup" for ds1 -> savedClusterRefills["ds1"] MUST be rejected!
    err_alias = validate_frontend_state_types(
        {
            "panels": [{"id": "p1", "contentType": "dataset", "datasetId": "ds1", "stateKey": "dup"}],
            "savedClusterRefills": {"ds1": {"datasetId": "ds1", "workingReadIds": ["r1"]}},
        },
        session_dataset_ids={"ds1"},
    )
    assert err_alias is not None and "ds1" in err_alias
    # Using the actual declared stateKey="dup" with complete refill prerequisites passes!
    assert validate_frontend_state_types(
        {
            "panels": [{"id": "p1", "contentType": "dataset", "datasetId": "ds1", "stateKey": "dup"}],
            "clusterRefill": True,
            "clusterAssignments": {"dup": {"r1": 0}},
            "clusterFocus": {"dup": [0]},
            "clusterPatterns": {"0": [1, 0]},
            "clusterModelSignature": "sig-r13",
            "clusterPeakRegions": [{"start": 100, "end": 200}],
            "savedClusterRefills": {
                "dup": {
                    "datasetId": "ds1",
                    "chrom": "chr1",
                    "start": 100,
                    "end": 500,
                    "workingReadIds": ["r1"],
                    "addedAssignments": {},
                    "counts": {"0": 1},
                    "total": 1,
                    "added": 0,
                }
            },
        },
        session_dataset_ids={"ds1"},
    ) is None

    # R13-H17: Malformed jupyterReadFilter & jupyterReadOrder rejected!
    assert validate_frontend_state_types({"jupyterReadFilter": {"ds1": 42}}) is not None
    assert validate_frontend_state_types({"jupyterReadOrder": "scalar"}) is not None
    assert validate_frontend_state_types({"jupyterReadOrder": {"ds1": [123]}}) is not None
    assert validate_frontend_state_types({"jupyterReadFilter": {"ds1": ["r1"]}, "jupyterReadOrder": {"ds1": ["r1"]}}) is None

    # R13-M06: Empty/malformed packed profile groups & bad base64 lengths rejected!
    base_entry = {
        "id": "g1",
        "status": "kept",
        "stateId": "s1",
        "data": {"ds1": {}},
        "computedFor": {"chrom": "chr1", "start": 100, "end": 500},
    }
    assert validate_frontend_state_types({
        "plotsGallery": {"states": {"s1": {}}, "entries": [{**base_entry, "profile": {"binBp": 10, "groups": [{}]}}]}
    }) is not None
    bad_len_mat = {"r": 1, "c": 3, "lo": 0.0, "hi": 1.0, "q": base64.b64encode(b"\x00\x00").decode("ascii")}
    assert validate_frontend_state_types({
        "plotsGallery": {
            "states": {"s1": {}},
            "entries": [{
                **base_entry,
                "profile": {"binBp": 10, "groups": [{"id": "g1", "title": "G1", "nReads": 3, "coverage": bad_len_mat, "signal": bad_len_mat}]},
            }],
        }
    }) is not None
    good_mat = {"r": 1, "c": 2, "lo": 0.0, "hi": 1.0, "q": base64.b64encode(b"\x00\x00\xfe\xff").decode("ascii")}
    assert validate_frontend_state_types({
        "plotsGallery": {
            "states": {"s1": {}},
            "entries": [{
                **base_entry,
                "profile": {"binBp": 10, "groups": [{"id": "g1", "title": "G1", "nReads": 3, "coverage": good_mat, "signal": good_mat}]},
            }],
        }
    }) is None


# ---------------------------------------------------------------------------
# R13-M03: Branch rename & post-replace fsync EIO never certify stale metadata
# ---------------------------------------------------------------------------

def test_r13_m03_branch_rename_and_post_replace_fsync_eio_invalidate_cached_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    base = create_checkpoint(ws, name="Base")["checkpoint"]
    pid = workspace_project_id(ws)

    # 1) Peer renames branch AFTER publish_checkpoint_visible & get_record_with_manifest_rev BEFORE _publish_deferred_hydration!
    orig_pub_hyd = cp_mod._publish_deferred_hydration
    renamed = {"done": False}

    def _rename_before_pub(state, hydration, **kw):
        if not renamed["done"] and hydration.get("branched"):
            renamed["done"] = True
            update_checkpoint(state, hydration["checkpoint"]["id"], name="PeerRenamedChild")
        return orig_pub_hyd(state, hydration, **kw)

    with patch.object(cp_mod, "_publish_deferred_hydration", side_effect=_rename_before_pub):
        res = branch_checkpoint(ws, base["id"], name="Child")
    assert res.get("metadata_stale") is True
    assert res["checkpoint_revision"] < checkpoint_revision(ws)
    hyd = get_workspace_hydration(ws)
    assert hyd["checkpoint"]["name"] == "PeerRenamedChild"
    assert not hyd.get("metadata_stale")

    # 2) Post-replace fsync EIO during rename STILL advances manifest revision so cached hydration refreshes!
    store = CheckpointStore(pid)
    orig_fsync_dir = cs_mod._fsync_dir
    child_id = res["checkpoint"]["id"]

    def _fail_project_dir_fsync(d):
        if os.path.abspath(d) == os.path.abspath(store.project_dir):
            raise OSError(errno.EIO, "post-replace rename fsync EIO")
        return orig_fsync_dir(d)

    with patch.object(cs_mod, "_fsync_dir", side_effect=_fail_project_dir_fsync):
        with pytest.raises(OSError):
            store.update_record(child_id, name="PostReplaceRenamed")
    hyd2 = get_workspace_hydration(ws)
    assert hyd2["checkpoint"]["name"] == "PostReplaceRenamed"


# ---------------------------------------------------------------------------
# R13-M05: V3 /api/session/check_files rejects missing objects & bad digest, accepts exported read pools
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r13_m05_v3_check_files_missing_objects_bad_digest_and_exported_read_pool(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools"))
    Q = "chrom=chr19&start=47514500&end=47518500"

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:2]
        fit = client.post(
            f"/api/cluster_all?{Q}&min_footprints=0&spanning=false",
            json={"dataset_ids": ["demo"], "peak_regions": regions, "k": 2, "method": "kmeans", "max_reads": 40, "sample_seed": "m05"},
        ).json()
        cid = next(iter(fit["results"]["demo"]["assignments"].values()))
        client.post(
            "/api/datasets/pop_out_clusters",
            json={"sources": [{"source_dataset_id": "demo", "cluster_ids": [cid], "mode": "freeze", "membership": "fit",
                               "origin": {"chrom": "chr19", "start": 47514500, "end": 47518500}}]},
        )
        create_checkpoint(state, name="WithPool")
        exported = build_session_export_for_request(
            state,
            SessionExportRequest(chrom="chr19", start=47514500, end=47518500, include_checkpoints=True),
        )["session"]
        assert exported["version"] == "3.0"

        # 1) Valid exported bundle with deduplicated frozen read_pools MUST PASS /api/session/check_files!
        r_ok = client.post("/api/session/check_files", json={"session": exported})
        assert r_ok.status_code == 200, r_ok.text
        assert "historical_files" in r_ok.json()

        # 2) Removing objects table MUST FAIL 400 corrupt_session!
        no_objs = copy.deepcopy(exported)
        no_objs.pop("objects", None)
        r_no_obj = client.post("/api/session/check_files", json={"session": no_objs})
        assert r_no_obj.status_code == 400 and r_no_obj.json()["code"] == "corrupt_session"

        # 3) Valid gzip JSON under wrong digest key MUST FAIL 400 corrupt_session!
        bad_digest = copy.deepcopy(exported)
        first_key = next(iter(bad_digest["objects"].keys()))
        bad_digest["objects"][first_key] = base64.b64encode(gzip.compress(b'{"tampered":true}')).decode("ascii")
        r_bad_dig = client.post("/api/session/check_files", json={"session": bad_digest})
        assert r_bad_dig.status_code == 400 and r_bad_dig.json()["code"] == "corrupt_session"


# ---------------------------------------------------------------------------
# R13-M07: Native reader close callback runs strictly OUTSIDE state_lock(ws)
# ---------------------------------------------------------------------------

def test_r13_m07_native_reader_close_runs_outside_state_lock(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    bam1 = _mini_bam(tmp_path / "close_test.bam")

    with state_client(standalone_app, {"ds1": str(bam1)}) as (client, state):
        lock_held_during_close: list[bool] = []
        ws_lock = state_lock(state)

        class _InstrumentedHandle:
            def close(self):
                # Probe ws_lock from a separate thread to detect whether main thread holds state_lock!
                probe = {"held": False}
                def _check():
                    got = ws_lock.acquire(blocking=False)
                    if got:
                        ws_lock.release()
                    else:
                        probe["held"] = True
                th = threading.Thread(target=_check)
                th.start()
                th.join(timeout=2.0)
                lock_held_during_close.append(probe["held"])

        key = fh_mod._key("bam", str(bam1))
        entry = fh_mod._Entry(opener=lambda: None, version=None, handle=_InstrumentedHandle(), pins=0)
        with fh_mod.handles._condition:
            fh_mod.handles._entries[key] = entry

        r_del = client.delete("/api/datasets/ds1")
        assert r_del.status_code == 200 and r_del.json()["success"] is True
        assert lock_held_during_close == [False], "Native reader closed while state_lock was held!"


# ---------------------------------------------------------------------------
# R13-M08: Heartbeat & /api/status gate unpublished branch generation & child ID
# ---------------------------------------------------------------------------

def test_r13_m08_heartbeat_and_status_hide_unpublished_branch(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, state):
        base = create_checkpoint(state, name="Base")["checkpoint"]
        gen_before = workspace_generation(state)
        active_before = active_checkpoint_id(state)

        paused = threading.Event()
        resume = threading.Event()
        orig_pub = CheckpointStore.publish_checkpoint_visible

        def _pause_pub(self, cp_id, **kw):
            paused.set()
            resume.wait(timeout=5.0)
            return orig_pub(self, cp_id, **kw)

        br_box: dict = {}

        def _run_branch():
            br_box["res"] = branch_checkpoint(state, base["id"], name="HiddenChild")

        with patch.object(CheckpointStore, "publish_checkpoint_visible", _pause_pub):
            t = threading.Thread(target=_run_branch)
            t.start()
            assert paused.wait(timeout=3.0)

            r_rev = client.get("/api/workspace/revision")
            r_list = client.get("/api/checkpoints")
            r_status = client.get("/api/status")
            r_hb = client.post("/api/tabs/heartbeat?tab=t1&visible=true")
            assert r_rev.status_code == 409
            assert r_list.status_code == 409
            assert r_status.status_code == 200
            assert r_status.json()["workspace_generation"] == gen_before
            assert r_hb.status_code == 200
            assert r_hb.json()["workspace_generation"] == gen_before
            assert r_hb.json()["active_checkpoint_id"] == active_before

            resume.set()
            t.join(timeout=5.0)

        assert br_box["res"]["branched"] is True
        r_hb_after = client.post("/api/tabs/heartbeat?tab=t1&visible=true").json()
        assert r_hb_after["workspace_generation"] == gen_before + 1
        assert r_hb_after["active_checkpoint_id"] == br_box["res"]["checkpoint"]["id"]


# ---------------------------------------------------------------------------
# R13-M09: Long-running clustering claims protection token past 180s expiry
# ---------------------------------------------------------------------------

def test_r13_m09_clustering_claims_protection_past_180s_and_releases(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, state):
        update_checkpoint_settings(state, max_auto_checkpoints=1)
        safety = create_checkpoint(state, name="ClusterSafety", kind="automatic", reason="before_clustering_replace")
        tok = safety["protection_token"]
        safety_id = safety["checkpoint"]["id"]
        pid = safety["checkpoint"]["project_id"]
        gen = workspace_generation(state)

        paused = threading.Event()
        resume = threading.Event()
        resp_box: dict = {}

        def _slow_cluster(**_kw):
            paused.set()
            resume.wait(timeout=5.0)
            return {"success": True, "results": {}}

        def _do_cluster():
            resp_box["resp"] = client.post(
                "/api/cluster_all?chrom=chr19&start=0&end=1000",
                json={"dataset_ids": [], "peak_regions": [], "k": 2, "method": "kmeans"},
                headers={
                    "X-FiberBrowser-Workspace-Generation": str(gen),
                    "X-FiberBrowser-Project-Id": pid,
                    "X-FiberBrowser-Protection-Token": tok,
                },
            )

        with patch("services.clustering_endpoint.run_cluster_all_endpoint", side_effect=_slow_cluster):
            t = threading.Thread(target=_do_cluster)
            t.start()
            assert paused.wait(timeout=3.0)

            # Advance monotonic clock by +240s (>180s default TTL): claimed token MUST STILL PROTECT safety_id!
            base_mono = time.monotonic()
            with patch.object(cs_mod.time, "monotonic", return_value=base_mono + 240.0):
                store = CheckpointStore(pid)
                assert safety_id in store._active_reserved_ids_locked()
            resume.set()
            t.join(timeout=5.0)

        assert resp_box["resp"].status_code == 200
        # After request finishes, claimed token MUST be released!
        store = CheckpointStore(pid)
        assert tok not in (cs_mod._PROJECT_PROTECTIONS.get(store.project_dir) or {})


# ---------------------------------------------------------------------------
# R13-L01: Main-workspace session export does NOT recursively acquire state_lock
# ---------------------------------------------------------------------------

def test_r13_l01_main_workspace_session_export_no_recursive_state_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    real_lock = gl_mod.state_lock(ws)
    depth = {"cur": 0, "max": 0}

    class _CountingLock:
        def __enter__(self):
            real_lock.acquire()
            depth["cur"] += 1
            depth["max"] = max(depth["max"], depth["cur"])
            return self

        def __exit__(self, *exc):
            depth["cur"] -= 1
            real_lock.release()
            return False

    counting = _CountingLock()
    with patch("services.genome_loading.state_lock", return_value=counting), \
            patch("services.genome_loading.reference_lock", return_value=counting):
        out = build_session_export_for_request(
            ws,
            SessionExportRequest(chrom="chr19", start=0, end=1000, include_checkpoints=False),
        )
    assert out["session"]["version"] in ("2.0", "2.1")
    assert depth["max"] == 1, f"Main-workspace session export recursively acquired state_lock (depth={depth['max']})!"


# ---------------------------------------------------------------------------
# R13-M04: Incomplete legacy consensus import propagates flag in cached hydration
# ---------------------------------------------------------------------------

def test_r13_m04_incomplete_legacy_consensus_propagated_in_cached_hydration(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from services import consensus_workflow as cw
    from test_consensus_lattice_recaller import planted_payload

    workflow, _ = cw._runtime()
    out_dir = tmp_path / "run"
    result = workflow.run_workflow(
        planted_payload(),
        {"cr": {"engine": "lattice_recaller"}, "recaller": {"learned_spots": False}},
        out_dir,
    )
    bam = tmp_path / "source.bam"
    with pysam.AlignmentFile(str(bam), "wb", header={"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrT", "LN": 2000}]}):
        pass
    pysam.index(str(bam))

    before = BrowserState(None)
    before.add_dataset("d", str(bam))
    result_copy = copy.deepcopy(result)
    result_copy["manifest"]["browser_sources"] = cw._snapshot(before, ["d"])
    cw._install_result(before, result_copy, cw._snapshot(before, ["d"]), job_id="orig-m04-run")
    saved_group = {
        "id": "g1", "name": "S1", "consensusJobId": "orig-m04-run",
        "consensusStateId": "class_001", "sourceDatasetId": "d", "consensusTier": "core",
    }
    exported = build_session_export_for_request(
        before,
        SessionExportRequest(chrom="chrT", start=1000, end=1500, frontend_state={"footprintGroups": [saved_group]}),
    )["session"]

    # Modify BAM so source file size changes and consensus run reconstruction fails
    with pysam.AlignmentFile(
        str(bam), "wb", header={"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrT", "LN": 2000}, {"SN": "extra", "LN": 10}]}
    ):
        pass
    pysam.index(str(bam))

    after = BrowserState(None)
    # R14-M03: Default import without allow_incomplete_consensus returns unactivated diagnostic (gen stays 1)!
    diag = import_session_for_request(after, SessionImportRequest(session=exported))
    assert diag.get("activated") is False
    assert diag.get("incomplete_consensus_runs") is True
    assert diag["results"]["consensus_runs_failed"]
    assert workspace_generation(after) == 1
    assert not after.datasets

    # With explicit allow_incomplete_consensus=True: activates AND propagates incomplete_consensus_runs + verified=False!
    restored = import_session_for_request(
        after,
        SessionImportRequest(session=exported, allow_incomplete_consensus=True),
    )
    assert restored.get("incomplete_consensus_runs") is True
    assert restored["results"]["consensus_runs_failed"]
    assert restored["verification_backend"]["verified"] is False
    # Cached hydration fetched via get_workspace_hydration MUST ALSO preserve incomplete_consensus_runs & failures!
    cached_hyd = get_workspace_hydration(after)
    assert cached_hyd is not None
    assert cached_hyd.get("incomplete_consensus_runs") is True
    assert cached_hyd["results"]["consensus_runs_failed"]
    assert cached_hyd["verification_backend"]["verified"] is False
