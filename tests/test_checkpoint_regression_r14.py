"""Round 14 adversarial, fault-injection & concurrency regression tests covering ALL backend findings:
R14-H01..R14-H07, R14-H09..R14-H12, R14-M02..R14-M08, R14-M10..R14-M12, R14-L01..R14-L02.
"""
from __future__ import annotations

import asyncio
import copy
import errno
import json
import os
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
from tests.test_checkpoint_regression_r2 import _client_on
from services import checkpoint_store as cs_mod
from services import checkpoints as cp_mod
from services import cluster_popout as cpop_mod
from services import file_handles as fh_mod
from services import genome_loading as gl_mod
from services import panel_genomes as pg_mod
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    build_checkpoint_summary,
    check_restore_preflight,
    compute_payload_content_digest,
    validate_frontend_state_types,
)
from services.checkpoint_store import (
    CheckpointStore,
    _activating_project_marker,
    new_project_id,
)
from services.checkpoints import (
    _BRIDGE_LOCK,
    branch_checkpoint,
    create_checkpoint,
    delete_checkpoint,
    get_workspace_hydration,
    list_checkpoints,
    note_browser_tab,
    restore_checkpoint,
    restore_recovery_snapshot,
    save_recovery_snapshot,
    update_checkpoint_settings,
)
from services.genome_loading import state_lock
from services.sessions_endpoint import build_session_export_for_request, import_session_for_request
from services.workspace_generation import (
    active_checkpoint_id,
    checkpoint_revision,
    published_workspace_metadata,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState


def _make_payload(
    tag: str = "a",
    datasets=None,
    frontend=None,
    capture_mode: str = "headless",
    scopes=None,
):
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


def _mini_fasta(path: Path, chrom: str = "chr19", seq: str = "ACGT" * 200) -> Path:
    path.write_text(f">{chrom}\n{seq}\n", encoding="utf-8")
    pysam.faidx(str(path))
    return path


def _mini_bam(path: Path, chrom: str = "chr19", length: int = 50000000) -> Path:
    with pysam.AlignmentFile(str(path), "wb", header={"HD": {"VN": "1.6"}, "SQ": [{"SN": chrom, "LN": length}]}):
        pass
    pysam.index(str(path))
    return path


# ---------------------------------------------------------------------------
# R14-H01: Pre-eviction manifest_prev_refs.json survives restart & protects evicted objects from GC
# ---------------------------------------------------------------------------

def test_r14_h01_evicted_manifest_objects_pinned_on_disk_across_restart_after_fsync_eio(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    store.update_limits(max_auto_checkpoints=1)

    p_a = _make_payload("auto-A")
    rec_a = store.save_checkpoint(
        name="AutoA",
        kind="automatic",
        reason="before_restore",
        payload=p_a,
        summary=build_checkpoint_summary(p_a["session"], {}, capture_mode="headless"),
        created_at="2026-12-22T01:00:00+00:00",
    )
    old_manifest_bytes = Path(store.manifest_path).read_bytes()
    store.save_recovery(
        payload=_make_payload("rec-1"),
        summary={},
        updated_at="2026-12-22T01:01:00+00:00",
    )

    # Save AutoB (which evicts AutoA) and fail _fsync_dir(project_dir) AFTER manifest.json replace.
    orig_fsync_dir = cs_mod._fsync_dir

    def _fail_proj_fsync(dir_path):
        if os.path.abspath(dir_path) == os.path.abspath(store.project_dir):
            raise OSError(errno.EIO, "injected project_dir fsync EIO")
        return orig_fsync_dir(dir_path)

    p_b = _make_payload("auto-B")
    with patch.object(cs_mod, "_fsync_dir", side_effect=_fail_proj_fsync):
        with pytest.raises(OSError) as exc:
            store.save_checkpoint(
                name="AutoB",
                kind="automatic",
                reason="before_restore",
                payload=p_b,
                summary=build_checkpoint_summary(p_b["session"], {}, capture_mode="headless"),
                created_at="2026-12-22T02:00:00+00:00",
            )
        assert exc.value.errno == errno.EIO

    assert os.path.isfile(store.manifest_prev_refs_path)

    # Simulate process restart: wipe ALL in-memory uncertain manifest tracking sets!
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._UNCERTAIN_MANIFEST_SYNC.clear()
        cs_mod._UNCERTAIN_MANIFEST_REFS.clear()
        cs_mod._UNCERTAIN_MANIFEST_THUMBS.clear()

    # After restart, another recovery autosave triggers GC — AutoA's objects MUST remain pinned on disk!
    restarted = CheckpointStore(pid, root_dir=root)
    restarted.save_recovery(
        payload=_make_payload("rec-2"),
        summary={},
        updated_at="2026-12-22T02:05:00+00:00",
    )
    # Simulate filesystem rolling manifest.json back to pre-unsynced version -> AutoA MUST still hydrate!
    Path(restarted.manifest_path).write_bytes(old_manifest_bytes)
    loaded_rec, loaded_payload = restarted.load_payload(rec_a["id"])
    assert loaded_rec["id"] == rec_a["id"]
    assert loaded_payload["session"]["frontend"]["tag"] == "auto-A"


# ---------------------------------------------------------------------------
# R14-H02: Missing manifest.json on existing project with persisted data fails closed
# ---------------------------------------------------------------------------

def test_r14_h02_missing_manifest_on_existing_project_refuses_reads_writes_and_gc(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    p = _make_payload("precious-manual")
    rec = store.save_checkpoint(
        name="PreciousManual",
        kind="manual",
        payload=p,
        summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    obj_path = store._object_path(rec["state_ref"])
    assert os.path.isfile(obj_path)

    # Delete ONLY manifest.json (objects + checkpoints remain on disk).
    os.unlink(store.manifest_path)

    reopened = CheckpointStore(pid, root_dir=root)
    with pytest.raises(CheckpointRefusalError) as exc_list:
        reopened.list_records()
    assert exc_list.value.code == "corrupt_checkpoint"

    with pytest.raises(CheckpointRefusalError) as exc_rec:
        reopened.save_recovery(
            payload=_make_payload("rec-after-missing-manifest"),
            summary={},
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
    assert exc_rec.value.code == "corrupt_checkpoint"

    # Precious manual checkpoint's object MUST NOT have been garbage-collected!
    assert os.path.isfile(obj_path)


# ---------------------------------------------------------------------------
# R14-H03: Retry after post-replace _fsync_dir EIO never deduplicates as durable until dir syncs
# ---------------------------------------------------------------------------

def test_r14_h03_dedup_retry_after_fsync_dir_eio_resyncs_before_succeeding(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    orig_fsync_dir = cs_mod._fsync_dir

    # Seed project so .journal exists
    p0 = _make_payload("seed")
    store.save_checkpoint(
        name="Seed", kind="manual", payload=p0,
        summary=build_checkpoint_summary(p0["session"], {}, capture_mode="headless"),
        created_at="2026-12-22T00:00:00+00:00",
    )

    fail_proj = [True]

    def _gate_proj_fsync(dir_path):
        if fail_proj[0] and os.path.abspath(dir_path) == os.path.abspath(store.project_dir):
            raise OSError(errno.EIO, "persistent project_dir fsync EIO")
        return orig_fsync_dir(dir_path)

    p_auto = _make_payload("same-auto")
    with patch.object(cs_mod, "_fsync_dir", side_effect=_gate_proj_fsync):
        with pytest.raises(OSError):
            store.save_checkpoint(
                name="AutoDup", kind="automatic", reason="before_restore", payload=p_auto,
                summary=build_checkpoint_summary(p_auto["session"], {}, capture_mode="headless"),
                created_at="2026-12-22T01:00:00+00:00",
                deduplicate=True,
                mint_protection_token=True,
            )
        # Immediate retry of identical automatic checkpoint MUST STILL FAIL (never deduplicated=True!)
        with pytest.raises(OSError):
            store.save_checkpoint(
                name="AutoDup", kind="automatic", reason="before_restore", payload=p_auto,
                summary=build_checkpoint_summary(p_auto["session"], {}, capture_mode="headless"),
                created_at="2026-12-22T01:00:05+00:00",
                deduplicate=True,
                mint_protection_token=True,
            )

    # Once project_dir fsync recovers, retry succeeds, clears journal, and mints protection token cleanly!
    fail_proj[0] = False
    with patch.object(cs_mod, "_fsync_dir", side_effect=_gate_proj_fsync):
        res = store.save_checkpoint(
            name="AutoDup", kind="automatic", reason="before_restore", payload=p_auto,
            summary=build_checkpoint_summary(p_auto["session"], {}, capture_mode="headless"),
            created_at="2026-12-22T01:00:10+00:00",
            deduplicate=True,
            mint_protection_token=True,
        )
    assert res.get("deduplicated") is True
    assert res.get("protection_token")
    assert not os.path.isfile(store.manifest_prev_refs_path)

    # Same durability guarantee for save_recovery!
    fail_rec = [True]

    def _gate_rec_fsync(dir_path):
        if fail_rec[0] and os.path.abspath(dir_path) == os.path.abspath(store.recovery_dir):
            raise OSError(errno.EIO, "persistent recovery_dir fsync EIO")
        return orig_fsync_dir(dir_path)

    p_rec = _make_payload("same-rec")
    with patch.object(cs_mod, "_fsync_dir", side_effect=_gate_rec_fsync):
        with pytest.raises(OSError):
            store.save_recovery(payload=p_rec, summary={}, updated_at="2026-12-22T02:00:00+00:00")
        with pytest.raises(OSError):
            store.save_recovery(payload=p_rec, summary={}, updated_at="2026-12-22T02:00:05+00:00")

    fail_rec[0] = False
    with patch.object(cs_mod, "_fsync_dir", side_effect=_gate_rec_fsync):
        rec_ok = store.save_recovery(payload=p_rec, summary={}, updated_at="2026-12-22T02:00:10+00:00")
    assert rec_ok["content_digest"] == p_rec["content_digest"]
    assert not os.path.isfile(store.recovery_prev_refs_path)


# ---------------------------------------------------------------------------
# R14-H04: _SYNCED_OBJECTS invalidated on GC/delete & keyed by (st_dev, st_ino)
# ---------------------------------------------------------------------------

def test_r14_h04_synced_objects_cache_invalidated_across_gc_and_recreation(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    p = _make_payload("recreate-me")
    rec1 = store.save_checkpoint(
        name="First", kind="manual", payload=p,
        summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
        created_at="2026-12-22T01:00:00+00:00",
    )
    obj_path = store._object_path(rec1["state_ref"])
    shard_dir = os.path.dirname(obj_path)
    assert cs_mod._is_object_synced(obj_path)

    # Delete + GC removes the object AND MUST invalidate _SYNCED_OBJECTS for that path!
    store.delete_checkpoint(rec1["id"])
    assert not os.path.isfile(obj_path)
    assert not cs_mod._is_object_synced(obj_path)

    # Recreate identical content while shard_dir fsync fails AFTER os.link -> MUST NOT skip fsync!
    orig_fsync_dir = cs_mod._fsync_dir
    shard_sync_attempts = [0]

    def _fail_shard_once(dir_path):
        if os.path.abspath(dir_path) == os.path.abspath(shard_dir):
            shard_sync_attempts[0] += 1
            if shard_sync_attempts[0] == 1:
                raise OSError(errno.EIO, "shard fsync EIO on recreate")
        return orig_fsync_dir(dir_path)

    with patch.object(cs_mod, "_fsync_dir", side_effect=_fail_shard_once):
        with pytest.raises(OSError) as exc:
            store.save_checkpoint(
                name="RecreateFail", kind="manual", payload=p,
                summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
                created_at="2026-12-22T01:05:00+00:00",
            )
        assert exc.value.errno == errno.EIO
        assert shard_sync_attempts[0] == 1
        assert not cs_mod._is_object_synced(obj_path)

        # Retry: shard_dir MUST be fsynced again before marking object synced!
        rec2 = store.save_checkpoint(
            name="RecreateOK", kind="manual", payload=p,
            summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
            created_at="2026-12-22T01:06:00+00:00",
        )
    assert shard_sync_attempts[0] >= 2
    assert cs_mod._is_object_synced(store._object_path(rec2["state_ref"]))


# ---------------------------------------------------------------------------
# R14-H05: 3-phase commit fails BEFORE live swap on persistent ENOSPC (branch & v3 import)
# ---------------------------------------------------------------------------

def test_r14_h05_persistent_enospc_on_branch_and_v3_finalize_leaves_live_workspace_untouched(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, ws):
        ws.add_dataset("demo", str(DEMO_BAM))
        base = create_checkpoint(ws, name="Base", frontend_state={"v": 1})["checkpoint"]
        gen_before = workspace_generation(ws)
        pid_before = workspace_project_id(ws)
        active_before = active_checkpoint_id(ws)

        # 1) Inject persistent ENOSPC inside publish_checkpoint_visible (BOTH manifest clear AND marker write fail!)
        real_write_json = cs_mod._atomic_write_json
        real_write_bytes = cs_mod._atomic_write_bytes
        enospc_on = [False]

        def _enospc_json(path, obj, *args, **kwargs):
            if enospc_on[0]:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write_json(path, obj, *args, **kwargs)

        def _enospc_bytes(path, data, *args, **kwargs):
            if enospc_on[0]:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write_bytes(path, data, *args, **kwargs)

        orig_pub = CheckpointStore.publish_checkpoint_visible

        def _enospc_during_branch_pub(self, *args, **kwargs):
            enospc_on[0] = True
            try:
                return orig_pub(self, *args, **kwargs)
            finally:
                enospc_on[0] = False

        with patch.object(cs_mod, "_atomic_write_json", side_effect=_enospc_json), \
                patch.object(cs_mod, "_atomic_write_bytes", side_effect=_enospc_bytes), \
                patch.object(CheckpointStore, "publish_checkpoint_visible", _enospc_during_branch_pub):
            with pytest.raises(CheckpointRefusalError) as exc_br:
                branch_checkpoint(ws, base["id"], name="EnospcBranch")
        assert exc_br.value.code == "storage_io_error"
        assert exc_br.value.status_code == 503

        # Live workspace MUST remain completely untouched AND all endpoints healthy (NOT 409 publication_in_progress)!
        assert workspace_generation(ws) == gen_before
        assert workspace_project_id(ws) == pid_before
        assert active_checkpoint_id(ws) == active_before
        listed = list_checkpoints(ws)
        assert [c["id"] for c in listed["checkpoints"]] == [base["id"]]
        assert client.get("/api/workspace/revision").status_code == 200
        assert client.get("/api/workspace/hydration").status_code == 200

        # 2) Same persistent ENOSPC during v3 import finalize_staged_project_bundle!
        exported = build_session_export_for_request(
            ws, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True)
        )["session"]
        orig_fin = CheckpointStore.finalize_staged_project_bundle

        def _enospc_during_v3_fin(self, *args, **kwargs):
            enospc_on[0] = True
            try:
                return orig_fin(self, *args, **kwargs)
            finally:
                enospc_on[0] = False

        with patch.object(cs_mod, "_atomic_write_json", side_effect=_enospc_json), \
                patch.object(cs_mod, "_atomic_write_bytes", side_effect=_enospc_bytes), \
                patch.object(CheckpointStore, "finalize_staged_project_bundle", _enospc_during_v3_fin):
            with pytest.raises(CheckpointRefusalError) as exc_v3:
                import_session_for_request(ws, SessionImportRequest(session=exported, import_checkpoints=True))
        assert exc_v3.value.code == "storage_io_error"
        assert workspace_generation(ws) == gen_before
        assert workspace_project_id(ws) == pid_before
        assert active_checkpoint_id(ws) == active_before
        assert client.get("/api/workspace/revision").status_code == 200
        assert client.get("/api/workspace/hydration").status_code == 200


# ---------------------------------------------------------------------------
# R14-H06: Corrupt activation markers fail closed (503) and NEVER delete project/branch
# ---------------------------------------------------------------------------

def test_r14_h06_corrupt_activation_markers_refuse_without_deleting_project_or_branch(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    p = _make_payload("keep")
    rec = store.save_checkpoint(
        name="Keep", kind="manual", payload=p,
        summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
        created_at=datetime.now(timezone.utc).isoformat(),
    )

    # 1) Corrupt .activating_branches/<id>.json on an activating branch -> 503 corrupt_activation_marker, NOT deleted!
    br = store.create_branch_record(
        rec["id"],
        name="CorruptMarkerBranch",
        created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    store.commit_hidden_branch_manifest(br["id"])
    bmarker = store._activating_branch_path(br["id"])
    orig_bmarker_bytes = Path(bmarker).read_bytes()
    Path(bmarker).write_text("{corrupt-json", encoding="utf-8")
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._PUBLISHING_CHECKPOINTS.discard((store.project_dir, br["id"]))
        cs_mod._COMMITTED_BRANCHES.clear()

    with pytest.raises(CheckpointRefusalError) as exc_b:
        CheckpointStore(pid, root_dir=root).list_records()
    assert exc_b.value.code == "corrupt_activation_marker"
    assert exc_b.value.status_code == 503
    assert os.path.isfile(bmarker)
    assert any(c["id"] == br["id"] for c in json.loads(Path(store.manifest_path).read_text())["checkpoints"])

    # Clean up activating branch marker/state so we can test project marker next
    Path(bmarker).write_bytes(orig_bmarker_bytes)
    assert [c["id"] for c in CheckpointStore(pid, root_dir=root).list_records()] == [rec["id"]]

    # 2) Corrupt .activating_project.json on an activating project (activation_pending=True in manifest)
    #    -> 503 corrupt_activation_marker, NOT rmtree'd!
    mf = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
    mf["activation_pending"] = True
    Path(store.manifest_path).write_text(json.dumps(mf), encoding="utf-8")
    pmarker = _activating_project_marker(store.project_dir)
    Path(pmarker).write_text("{corrupt-project-marker", encoding="utf-8")
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._COMMITTED_PROJECTS.clear()

    with pytest.raises(CheckpointRefusalError) as exc_p:
        CheckpointStore(pid, root_dir=root).list_records()
    assert exc_p.value.code == "corrupt_activation_marker"
    assert exc_p.value.status_code == 503
    assert os.path.isdir(store.project_dir)
    assert os.path.isfile(store.manifest_path)


# ---------------------------------------------------------------------------
# R14-H07: Stale POST /api/load_fasta error returns 409 and never writes fasta_error to replacement workspace
# ---------------------------------------------------------------------------

def test_r14_h07_stale_load_fasta_error_returns_409_and_does_not_taint_replacement_workspace(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, ws):
        cp = create_checkpoint(ws, name="CleanBase")["checkpoint"]
        gen1 = workspace_generation(ws)

        entered_err = threading.Event()
        resume_err = threading.Event()

        def _slow_access_error(path, *args, **kwargs):
            entered_err.set()
            resume_err.wait(timeout=5.0)
            return "Simulated missing FASTA"

        resp_holder: dict = {}

        def _post_fasta():
            with patch("routers.genome.path_access_error", side_effect=_slow_access_error):
                resp_holder["resp"] = client.post(
                    "/api/load_fasta",
                    params={"path": str(tmp_path / "missing.fa")},
                    headers={"X-FiberBrowser-Generation": str(gen1)},
                )

        t = threading.Thread(target=_post_fasta)
        t.start()
        assert entered_err.wait(timeout=3.0)
        # Replace workspace to gen 2 while load_fasta is paused before error handling!
        restore_checkpoint(ws, cp["id"])
        assert workspace_generation(ws) > gen1
        resume_err.set()
        t.join(timeout=5.0)

        assert resp_holder["resp"].status_code == 409
        assert getattr(ws, "fasta_error", None) is None


# ---------------------------------------------------------------------------
# R14-H09: require_empty_workspace=True refuses auto-reopen if peer added data on gen 1
# ---------------------------------------------------------------------------

def test_r14_h09_require_empty_workspace_refuses_when_peer_added_dataset_on_gen_1(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    assert workspace_generation(ws) == 1
    ws.add_dataset("peer_ds", str(DEMO_BAM))
    assert workspace_generation(ws) == 1

    # Legacy session import with require_empty_workspace=True MUST return 409 workspace_not_empty!
    legacy_sess = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
        "datasets": [],
        "frontend": {},
    }
    with pytest.raises(CheckpointRefusalError) as exc_leg:
        import_session_for_request(
            ws,
            SessionImportRequest(session=legacy_sess, require_empty_workspace=True),
        )
    assert exc_leg.value.code == "workspace_not_empty"
    assert exc_leg.value.status_code == 409
    assert "peer_ds" in ws.datasets

    # v3 session import with require_empty_workspace=True MUST ALSO refuse 409 workspace_not_empty!
    ws_src = BrowserState(None)
    create_checkpoint(ws_src, name="SrcV3")
    exported = build_session_export_for_request(
        ws_src, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True)
    )["session"]
    with pytest.raises(CheckpointRefusalError) as exc_v3:
        import_session_for_request(
            ws,
            SessionImportRequest(session=exported, import_checkpoints=True, require_empty_workspace=True),
        )
    assert exc_v3.value.code == "workspace_not_empty"
    assert exc_v3.value.status_code == 409
    assert "peer_ds" in ws.datasets


# ---------------------------------------------------------------------------
# R14-H10: Registry-only genome reference requires verified local FASTA cache to activate
# ---------------------------------------------------------------------------

def test_r14_h10_registry_only_reference_refuses_without_cache_and_loads_verified_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("keep", str(DEMO_BAM))
    gen_before = workspace_generation(ws)

    reg_sess = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 100, "end": 500},
        "reference": {"genome": "dm6", "fasta_path": None},
        "datasets": [],
        "frontend": {},
    }

    # 1) No verified cached FASTA for dm6 -> refuses destructive replacement!
    with patch("state.browser_state.verified_cached_fasta", return_value=None):
        with pytest.raises(CheckpointRefusalError) as exc_miss:
            import_session_for_request(ws, SessionImportRequest(session=reg_sess))
    assert exc_miss.value.code == "session_import_failed"
    assert "fasta_error" in (exc_miss.value.details or {}).get("failures", {})
    assert workspace_generation(ws) == gen_before
    assert "keep" in ws.datasets

    # 2) Verified cached FASTA exists -> loads FASTA AND activates cleanly!
    fa = _mini_fasta(tmp_path / "dm6_cached.fa", chrom="chr19")
    with patch("state.browser_state.cached_fasta_path", return_value=str(fa)), \
            patch("state.browser_state.verified_cached_fasta", return_value=str(fa)):
        res = import_session_for_request(ws, SessionImportRequest(session=reg_sess))
    assert res["success"] is True
    assert ws.fasta is not None
    assert ws.current_genome == "dm6"


# ---------------------------------------------------------------------------
# R14-H11: Dangling visible dataset panel & summary/payload capture_mode mismatch rejected
# ---------------------------------------------------------------------------

def test_r14_h11_dangling_dataset_panel_and_capture_mode_mismatch_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))

    # 1) Dangling dataset panel in frontend_state rejected by validate_frontend_state_types & create_checkpoint!
    dangling_fe = {
        "panels": [{"id": "p1", "type": "dataset", "datasetId": "mistyped_ds", "visible": True}],
    }
    err = validate_frontend_state_types(dangling_fe, session_dataset_ids={"demo"})
    assert err is not None and "mistyped_ds" in err

    with pytest.raises(CheckpointRefusalError) as exc_cap:
        create_checkpoint(
            ws,
            name="DanglingPanel",
            frontend_state=dangling_fe,
            panel_read_scopes={"demo": {"dataset_id": "demo", "displayed_ids": []}},
        )
    assert exc_cap.value.code == "corrupt_checkpoint"

    # 2) Summary vs payload capture_mode mismatch refused by check_restore_preflight AND v3 import!
    p_headless = _make_payload("hl", capture_mode="headless")
    mismatched_rec = {
        "id": "cp-mismatch01",
        "summary": {"capture_mode": "browser"},
    }
    with pytest.raises(CheckpointRefusalError) as exc_pre:
        check_restore_preflight(ws, p_headless, record=mismatched_rec)
    assert exc_pre.value.code == "corrupt_checkpoint"

    # Also test v3 import bundle with tampered entry summary.capture_mode
    cp_ok = create_checkpoint(ws, name="ValidHL")["checkpoint"]
    exported = build_session_export_for_request(
        ws, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True)
    )["session"]
    exported["checkpoints"]["entries"][0]["summary"]["capture_mode"] = "browser"
    with pytest.raises(CheckpointRefusalError) as exc_imp:
        import_session_for_request(ws, SessionImportRequest(session=exported, import_checkpoints=True))
    assert exc_imp.value.code == "corrupt_checkpoint"


# ---------------------------------------------------------------------------
# R14-H12: Incomplete savedClusterRefills refused before commit
# ---------------------------------------------------------------------------

def test_r14_h12_incomplete_saved_cluster_refill_refused():
    base_fe = {
        "clusterRefill": True,
        "clusterAssignments": {"ds1": {"r1": 0}},
        "clusterFocus": {"ds1": [0]},
        "clusterPatterns": {"0": [1, 0]},
        "clusterModelSignature": "sig-r14",
        "clusterPeakRegions": [{"start": 100, "end": 200}],
        "savedClusterRefills": {
            "ds1": {
                "datasetId": "ds1",
                "chrom": "chr19",
                "start": 100,
                "end": 500,
                "workingReadIds": ["r1", "r2"],
                "addedAssignments": {"r2": 1},
                "total": 2,
                "added": 1,
                "counts": {"0": 1, "1": 1},
            },
        },
    }
    assert validate_frontend_state_types(base_fe, session_dataset_ids={"ds1"}) is None

    # Missing addedAssignments
    bad1 = copy.deepcopy(base_fe)
    del bad1["savedClusterRefills"]["ds1"]["addedAssignments"]
    assert validate_frontend_state_types(bad1) is not None

    # Unassigned read in workingReadIds
    bad2 = copy.deepcopy(base_fe)
    bad2["savedClusterRefills"]["ds1"]["workingReadIds"].append("r_orphan")
    bad2["savedClusterRefills"]["ds1"]["total"] = 3
    assert validate_frontend_state_types(bad2) is not None

    # Missing base clusterAssignments for refill key
    bad3 = copy.deepcopy(base_fe)
    bad3["clusterAssignments"] = {}
    assert validate_frontend_state_types(bad3) is not None

    # Wrong total / counts
    bad4 = copy.deepcopy(base_fe)
    bad4["savedClusterRefills"]["ds1"]["total"] = 99
    assert validate_frontend_state_types(bad4) is not None

    # clusterRefill disabled
    bad5 = copy.deepcopy(base_fe)
    bad5["clusterRefill"] = False
    assert validate_frontend_state_types(bad5) is not None


# ---------------------------------------------------------------------------
# R14-M02: v3 import preserves authoritative active checkpoint record (never synthetic "Imported session")
# ---------------------------------------------------------------------------

def test_r14_m02_v3_import_preserves_authoritative_active_checkpoint_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws_src = BrowserState(None)
    ws_src.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(
        ws_src,
        name="ActualCheckpoint",
        description="Real description",
        frontend_state={"tag": "real"},
    )["checkpoint"]
    exported = build_session_export_for_request(
        ws_src, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True)
    )["session"]

    ws_dst = BrowserState(None)
    imp = import_session_for_request(ws_dst, SessionImportRequest(session=exported, import_checkpoints=True))
    assert imp["success"] is True
    assert imp["checkpoint"]["id"] == cp["id"]
    assert imp["checkpoint"]["name"] == "ActualCheckpoint"
    assert imp["checkpoint"]["kind"] == "manual"
    hyd = get_workspace_hydration(ws_dst)
    assert hyd["checkpoint"]["id"] == cp["id"]
    assert hyd["checkpoint"]["name"] == "ActualCheckpoint"
    assert hyd["checkpoint"]["kind"] == "manual"


# ---------------------------------------------------------------------------
# R14-M03: Legacy import with stale consensus runs refuses activation by default, marks unverified on opt-in
# ---------------------------------------------------------------------------

def test_r14_m03_legacy_stale_consensus_runs_refuses_by_default_and_marks_unverified_on_opt_in(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from services import consensus_workflow as cw
    from test_consensus_lattice_recaller import planted_payload

    workflow, _ = cw._runtime()
    out_dir = tmp_path / "cw_out"
    result = workflow.run_workflow(
        planted_payload(),
        {"cr": {"engine": "lattice_recaller"}, "recaller": {"learned_spots": False}},
        out_dir,
    )
    bam = _mini_bam(tmp_path / "stale_src.bam", chrom="chrT", length=2000)
    before = BrowserState(None)
    before.add_dataset("d", str(bam))
    result_copy = copy.deepcopy(result)
    result_copy["manifest"]["browser_sources"] = cw._snapshot(before, ["d"])
    cw._install_result(before, result_copy, cw._snapshot(before, ["d"]), job_id="orig-r14-m03")
    exported = build_session_export_for_request(
        before,
        SessionExportRequest(
            chrom="chrT",
            start=1000,
            end=1500,
            frontend_state={
                "footprintGroups": [{
                    "id": "g1", "name": "S1", "consensusJobId": "orig-r14-m03",
                    "consensusStateId": "class_001", "sourceDatasetId": "d", "consensusTier": "core",
                }]
            },
        ),
    )["session"]

    # Mutate BAM so source file fingerprint/size changes and frozen consensus reconstruction fails
    with pysam.AlignmentFile(
        str(bam), "wb", header={"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrT", "LN": 2000}, {"SN": "extra", "LN": 10}]}
    ):
        pass
    pysam.index(str(bam))

    ws = BrowserState(None)
    gen_before = workspace_generation(ws)

    # 1) Default (allow_incomplete_consensus=False): returns diagnostic WITHOUT activating or bumping generation!
    res_default = import_session_for_request(ws, SessionImportRequest(session=exported))
    assert res_default["success"] is True
    assert res_default["activated"] is False
    assert res_default["incomplete_consensus_runs"] is True
    assert res_default["verification_backend"]["verified"] is False
    assert workspace_generation(ws) == gen_before
    assert not ws.datasets

    # 2) Explicit opt-in (allow_incomplete_consensus=True): activates AND keeps verification_backend.verified=False!
    res_opt = import_session_for_request(
        ws, SessionImportRequest(session=exported, allow_incomplete_consensus=True)
    )
    assert res_opt["success"] is True
    assert res_opt.get("activated", True) is True
    assert res_opt["incomplete_consensus_runs"] is True
    assert res_opt["verification_backend"]["verified"] is False
    assert workspace_generation(ws) > gen_before


# ---------------------------------------------------------------------------
# R14-M04: POST /api/session/check_files rejects tampered content_digest on EVERY entry (incl. deduped)
# ---------------------------------------------------------------------------

def test_r14_m04_check_files_rejects_tampered_content_digest_on_every_v3_entry(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, ws):
        ws.add_dataset("demo", str(DEMO_BAM))
        c1 = create_checkpoint(ws, name="First")["checkpoint"]
        # Branch shares exact same state_ref (deduplicated entry!)
        branch_checkpoint(ws, c1["id"], name="SecondDedup")
        exported = build_session_export_for_request(
            ws, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True)
        )["session"]
        assert len(exported["checkpoints"]["entries"]) == 2
        assert exported["checkpoints"]["entries"][0]["state_ref"] == exported["checkpoints"]["entries"][1]["state_ref"]

        # Tamper ONLY the deduplicated 2nd entry's content_digest -> check_files MUST reject 400!
        tampered = copy.deepcopy(exported)
        tampered["checkpoints"]["entries"][1]["content_digest"] = "0" * 64
        r = client.post("/api/session/check_files", json={"session": tampered})
        assert r.status_code == 400
        assert r.json().get("code") in ("corrupt_session", "corrupt_checkpoint")


# ---------------------------------------------------------------------------
# R14-M05: Gallery card missing matrix in data[panel][group] rejected everywhere (incl. legacy import)
# ---------------------------------------------------------------------------

def test_r14_m05_gallery_card_missing_matrix_rejected_on_capture_v3_and_legacy_import(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    bad_fe = {
        "plotsGallery": {
            "entries": [
                {
                    "id": "card-1",
                    "type": "heatmap",
                    "label": "Broken",
                    "data": {"panel1": {"groupA": {}}},
                }
            ]
        }
    }
    assert validate_frontend_state_types(bad_fe, check_gallery_completeness=True) is not None

    ws = BrowserState(None)
    # 1) Checkpoint capture refuses
    with pytest.raises(CheckpointRefusalError) as exc_cp:
        create_checkpoint(ws, name="BadGallery", frontend_state=bad_fe)
    assert exc_cp.value.code == "incomplete_gallery_entry"

    # 2) Legacy session import refuses
    legacy = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
        "datasets": [],
        "frontend": bad_fe,
    }
    with pytest.raises(CheckpointRefusalError) as exc_leg:
        import_session_for_request(ws, SessionImportRequest(session=legacy))
    assert exc_leg.value.code == "corrupt_session"


# ---------------------------------------------------------------------------
# R14-M06: Panel FASTA close, HandleCache.discard realpath, and cluster_popout rollback happen OFF state_lock
# ---------------------------------------------------------------------------

def test_r14_m06_delete_dataset_and_popout_rollback_avoid_io_and_realpath_under_state_lock(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    fa_main = _mini_fasta(tmp_path / "main_ref.fa", chrom="chr19")
    fa_panel = _mini_fasta(tmp_path / "panel_alt.fa", chrom="chrAlt")
    bam_alt = _mini_bam(tmp_path / "alt.bam", chrom="chrAlt", length=800)

    with state_client(standalone_app, {}) as (client, ws):
        ws._load_fasta(str(fa_main))
        ws.add_dataset("ds_alt", str(bam_alt))
        # Attach a distinct panel genome for ds_alt
        att = pg_mod.attach(ws, ["ds_alt"], fasta_path=str(fa_panel))
        assert att.get("success") is True and not att.get("main")
        assert len(pg_mod.contexts(ws)) == 1
        # Warm shared HandleCache so discard() sees an entry with precomputed canonical alias
        fh = fh_mod.handles.get("bam", str(bam_alt), lambda: pysam.AlignmentFile(str(bam_alt), "rb"), lambda: (0, 0))
        assert fh is not None

        # Track whether state_lock(ws) is held during panel FASTA close AND during os.path.realpath on DELETE!
        sl = state_lock(ws)
        close_under_lock = []
        realpath_under_lock = []

        ctx = next(iter(pg_mod.contexts(ws).values()))
        real_fasta = ctx.fasta

        class _SpyFasta:
            def close(self):
                held = [False]

                def _probe():
                    acq = sl.acquire(blocking=False)
                    if acq:
                        sl.release()
                    else:
                        held[0] = True

                pt = threading.Thread(target=_probe)
                pt.start()
                pt.join(timeout=2.0)
                close_under_lock.append(held[0])
                return real_fasta.close()

            def __getattr__(self, name):
                return getattr(real_fasta, name)

        ctx.fasta = _SpyFasta()

        real_realpath = os.path.realpath

        def _spy_realpath(p):
            held = [False]

            def _probe():
                acq = sl.acquire(blocking=False)
                if acq:
                    sl.release()
                else:
                    held[0] = True

            pt = threading.Thread(target=_probe)
            pt.start()
            pt.join(timeout=2.0)
            if held[0]:
                realpath_under_lock.append(str(p))
            return real_realpath(p)

        with patch("services.file_handles.os.path.realpath", side_effect=_spy_realpath):
            r = client.delete("/api/datasets/ds_alt")
        assert r.status_code == 200
        assert close_under_lock == [False], f"Panel FASTA closed while holding state_lock: {close_under_lock}"
        assert realpath_under_lock == [], f"HandleCache.discard called realpath under state_lock: {realpath_under_lock}"

        # Verify cluster_popout rollback releases dataset handles strictly OUTSIDE state_lock
        released_under_lock = []
        orig_rel = fh_mod.release_dataset_handles

        def _spy_release(ds_obj):
            held = [False]

            def _probe():
                acq = sl.acquire(blocking=False)
                if acq:
                    sl.release()
                else:
                    held[0] = True

            pt = threading.Thread(target=_probe)
            pt.start()
            pt.join(timeout=2.0)
            released_under_lock.append(held[0])
            return orig_rel(ds_obj)

        ws.add_dataset("src_pop", str(DEMO_BAM))
        # Read one real read name from DEMO_BAM so pop_out_clusters_for_request reaches register_pool_record!
        with pysam.AlignmentFile(str(DEMO_BAM), "rb") as bf:
            first_read = next(bf.fetch())
            rname = first_read.query_name
            rchrom = first_read.reference_name
            rstart = max(0, first_read.reference_start - 10)
            rend = first_read.reference_end + 10
        with patch.object(fh_mod, "release_dataset_handles", side_effect=_spy_release), \
                patch.object(cpop_mod, "register_pool_record", side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError, match="boom"):
                cpop_mod.pop_out_clusters_for_request(
                    ws,
                    {
                        "sources": [{
                            "dataset_id": "src_pop",
                            "cluster_ids": [0],
                            "assignments": {rname: 0},
                            "origin": {"chrom": rchrom, "start": rstart, "end": rend},
                        }],
                        "mode": "frozen",
                    },
                )
        assert released_under_lock == [False], (
            f"cluster_popout rollback must release handles outside state_lock: {released_under_lock}"
        )


# ---------------------------------------------------------------------------
# R14-M07: load_genome_blocking keeps state_lock FREE during FASTA/GTF staging
# ---------------------------------------------------------------------------

def test_r14_m07_load_genome_blocking_stages_off_state_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    fa = _mini_fasta(tmp_path / "staged_dm6.fa", chrom="chr19")

    entered_stage = threading.Event()
    resume_stage = threading.Event()
    orig_stage = BrowserState.stage_fasta_off_lock

    def _slow_stage(self, *args, **kwargs):
        entered_stage.set()
        resume_stage.wait(timeout=5.0)
        return orig_stage(self, *args, **kwargs)

    out: dict = {}

    def _run_load():
        info = {"name": "dm6", "fasta_urls": ["https://example.invalid/dm6.fa.gz"]}
        with patch.object(BrowserState, "stage_fasta_off_lock", _slow_stage), \
                patch("state.browser_state.cached_fasta_path", return_value=str(fa)), \
                patch("state.browser_state.verified_cached_fasta", return_value=str(fa)):
            out["res"] = gl_mod.load_genome_blocking(ws, "dm6", info)

    t = threading.Thread(target=_run_load)
    t.start()
    assert entered_stage.wait(timeout=3.0)

    # Another thread MUST be able to acquire state_lock(ws) immediately while FASTA is staging!
    acq_ok = [False]

    def _probe():
        if state_lock(ws).acquire(timeout=1.0):
            acq_ok[0] = True
            state_lock(ws).release()

    pt = threading.Thread(target=_probe)
    pt.start()
    pt.join(timeout=2.0)
    resume_stage.set()
    t.join(timeout=5.0)

    assert acq_ok[0] is True, "state_lock was held during load_genome_blocking FASTA staging!"
    assert out["res"]["success"] is True
    assert ws.fasta is not None


# ---------------------------------------------------------------------------
# R14-M08: Atomic workspace metadata publication (no torn gen/active/rev on /api/tabs/heartbeat or /api/status)
# ---------------------------------------------------------------------------

def test_r14_m08_atomic_metadata_commit_never_exposes_torn_gen_active_rev(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, ws):
        ws.add_dataset("demo", str(DEMO_BAM))
        cp1 = create_checkpoint(ws, name="CP1", frontend_state={"v": 1})["checkpoint"]
        cp2 = create_checkpoint(ws, name="CP2", frontend_state={"v": 2})["checkpoint"]
        restore_checkpoint(ws, cp1["id"])
        gen1 = workspace_generation(ws)

        # Continuously poll published_workspace_metadata + /api/tabs/heartbeat while restoring cp2 -> legacy import!
        stop_flag = threading.Event()
        observed_states: list[dict] = []

        def _poller():
            while not stop_flag.is_set():
                meta = published_workspace_metadata(ws)
                observed_states.append(dict(meta))
                r_hb = client.post("/api/tabs/heartbeat", json={"tab_id": "t-m08", "window_id": "w-m08", "visible": True})
                if r_hb.status_code == 200:
                    j = r_hb.json()
                    observed_states.append({
                        "workspace_generation": j["workspace_generation"],
                        "active_checkpoint_id": j["active_checkpoint_id"],
                        "checkpoint_revision": j["checkpoint_revision"],
                    })
                time.sleep(0.001)

        pt = threading.Thread(target=_poller)
        pt.start()
        try:
            r2 = restore_checkpoint(ws, cp2["id"])
            gen2 = r2["workspace_generation"]
            r_leg = import_session_for_request(
                ws,
                SessionImportRequest(
                    session={
                        "version": "2.0",
                        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
                        "datasets": [],
                        "frontend": {},
                    }
                ),
            )
            gen3 = r_leg["workspace_generation"]
        finally:
            stop_flag.set()
            pt.join(timeout=5.0)

        # On gen2, active MUST be cp2 (never cp1!); on gen3 (legacy import), active MUST be None (never cp2!)
        for obs in observed_states:
            g = obs["workspace_generation"]
            a = obs["active_checkpoint_id"]
            if g == gen1:
                assert a == cp1["id"]
            elif g == gen2:
                assert a == cp2["id"], f"Torn metadata on gen2: {obs}"
            elif g == gen3:
                assert a is None, f"Torn metadata on legacy gen3: {obs}"


# ---------------------------------------------------------------------------
# R14-M10: Protected POST /api/load_genome returning needs_confirmation preserves token for confirm_large=true
# ---------------------------------------------------------------------------

def test_r14_m10_protected_load_genome_needs_confirmation_preserves_token_for_confirm_large(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    fa = _mini_fasta(tmp_path / "confirm_dm6.fa", chrom="chr19")

    with state_client(standalone_app, {}) as (client, ws):
        ws.add_dataset("demo", str(DEMO_BAM))
        r_safe = client.post(
            "/api/checkpoints",
            json={
                "name": "SafetyBeforeGenome",
                "kind": "automatic",
                "reason": "before_genome_change",
                "mint_protection_token": True,
            },
        )
        assert r_safe.status_code == 200
        tok = r_safe.json()["protection_token"]
        gen = workspace_generation(ws)
        pid = workspace_project_id(ws)
        headers = {
            "X-FiberBrowser-Generation": str(gen),
            "X-FiberBrowser-Project-Id": pid,
            "X-FiberBrowser-Protection-Token": tok,
        }

        # 1) First call without confirm_large -> returns needs_confirmation=True (must NOT destroy token!)
        with patch("routers.genome.load_genome_blocking", return_value={
            "success": False,
            "needs_confirmation": True,
            "download": {"url": "https://example.invalid/dm6.fa.gz", "bytes": 500_000_000, "threshold": 100_000_000},
        }):
            r1 = client.post("/api/load_genome", params={"genome_id": "dm6", "confirm_large": "false"}, headers=headers)
        assert r1.status_code == 200
        assert r1.json().get("needs_confirmation") is True

        # 2) Confirmation retry with SAME protection token MUST succeed (NOT 409 reservation_expired)!
        def _fake_load_ok(state, genome, info, **kwargs):
            return {"success": True, "genome": genome, "chroms": ["chr19"], "fasta_path": str(fa)}

        with patch("routers.genome.load_genome_blocking", side_effect=_fake_load_ok):
            r2 = client.post("/api/load_genome", params={"genome_id": "dm6", "confirm_large": "true"}, headers=headers)
        assert r2.status_code == 200
        assert r2.json().get("success") is True


# ---------------------------------------------------------------------------
# R14-M11: BrowserClient releases safety protection token on exception/timeout in restore/branch/recovery
# ---------------------------------------------------------------------------

def test_r14_m11_browser_client_releases_safety_protection_on_mid_flow_error(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (_http, ws):
        ws.add_dataset("demo", str(DEMO_BAM))
        target = create_checkpoint(ws, name="TargetM11")["checkpoint"]
        save_recovery_snapshot(ws, frontend_state={"tag": "rec-m11"})
        bc = _client_on(_http)
        released: list[dict] = []
        orig_rel = bc._release_protection_best_effort

        def _spy_rel(receipt):
            released.append(dict(receipt))
            return orig_rel(receipt)

        orig_ckpt_req = bc._checkpoint_request

        def _fail_branch_or_recovery_post(method, path, *args, **kwargs):
            if method == "POST" and (path.endswith("/branch") or path.endswith("/recovery/restore")):
                raise RuntimeError("simulated mid-flow timeout")
            return orig_ckpt_req(method, path, *args, **kwargs)

        with patch.object(bc, "_release_protection_best_effort", side_effect=_spy_rel), \
                patch.object(bc, "check_checkpoint_files", side_effect=RuntimeError("simulated timeout")):
            with pytest.raises(RuntimeError, match="simulated timeout"):
                bc.restore_checkpoint(target["id"], search_root=str(tmp_path), wait=False)

        with patch.object(bc, "_release_protection_best_effort", side_effect=_spy_rel), \
                patch.object(bc, "_checkpoint_request", side_effect=_fail_branch_or_recovery_post):
            with pytest.raises(RuntimeError, match="simulated mid-flow timeout"):
                bc.branch_checkpoint(target["id"], name="BrFail", wait=False)
            with pytest.raises(RuntimeError, match="simulated mid-flow timeout"):
                bc.restore_recovery(wait=False)

        assert len(released) == 3
        # Because safety protection was released cleanly, deleting target MUST succeed (NOT 409 checkpoint_target_reserved)!
        del_res = delete_checkpoint(ws, target["id"])
        assert del_res["success"] is True


# ---------------------------------------------------------------------------
# R14-M12: nuc/jobs.py ensure_config runs ZERO os.path.realpath() while holding state_lock or nuc_jobs_lock
# ---------------------------------------------------------------------------

def test_r14_m12_nuc_ensure_config_zero_realpath_under_locks(tmp_path):
    from services.nuc import jobs as nuc_jobs
    from services.nuc import inputs as nuc_inputs

    ws = BrowserState(None)
    bam1 = _mini_bam(tmp_path / "nuc1.bam")
    bam2 = _mini_bam(tmp_path / "nuc2.bam")
    src1 = SimpleNamespace(browser_id="ds1", paths=[str(bam1)])
    src2 = SimpleNamespace(browser_id="ds2", paths=[str(bam2)])

    cal1 = SimpleNamespace(settings_hash="h1", digest="d1")
    cal2 = SimpleNamespace(settings_hash="h2", digest="d2")

    sl = state_lock(ws)
    realpath_under_lock = []
    real_realpath = os.path.realpath

    def _spy_realpath(p):
        held = [False]

        def _probe():
            acq = sl.acquire(blocking=False)
            if acq:
                sl.release()
            else:
                held[0] = True

        pt = threading.Thread(target=_probe)
        pt.start()
        pt.join(timeout=2.0)
        if held[0]:
            realpath_under_lock.append(str(p))
        return real_realpath(p)

    with patch("services.nuc.calibration.find_calibration", return_value=None), \
            patch("services.nuc.calibration.compute_calibration", side_effect=[cal1, cal2]), \
            patch("services.nuc.engine.module_version", return_value="3.3.2"), \
            patch("services.nuc.reference.watch", lambda _s: None), \
            patch.object(nuc_inputs.os.path, "realpath", side_effect=_spy_realpath):
        nuc_jobs.ensure_config(ws, src1, {"k": 1}, "h1", {"filters": {}})
        nuc_jobs.ensure_config(ws, src2, {"k": 2}, "h2", {"filters": {}})

    assert realpath_under_lock == [], f"nuc ensure_config called os.path.realpath under state_lock: {realpath_under_lock}"


# ---------------------------------------------------------------------------
# R14-L01: /api/status?initial_position=false never acquires state_lock on asyncio event-loop thread
# ---------------------------------------------------------------------------

def test_r14_l01_status_with_blast_autoselect_never_acquires_state_lock_on_event_loop(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    fa = _mini_fasta(tmp_path / "blast_ref.fa", chrom="chr19")
    ws.fasta_path = str(fa)

    from routers import genome as genome_router
    from services import genome_loading as gl_service

    loop_thread_id = [None]
    acquired_on_loop = []
    real_state_lock = gl_service.state_lock

    def _tracked_state_lock(state):
        if loop_thread_id[0] is not None and threading.get_ident() == loop_thread_id[0]:
            acquired_on_loop.append(True)
        return real_state_lock(state)

    async def _run():
        loop_thread_id[0] = threading.get_ident()
        with patch.object(gl_service, "state_lock", side_effect=_tracked_state_lock), \
                patch("services.primer_config.state_lock", side_effect=_tracked_state_lock, create=True):
            res = await genome_router.get_status(initial_position=False, state=ws)
            assert "workspace_generation" in res
            assert "primer_config" in res

    asyncio.run(_run())
    assert acquired_on_loop == [], "GET /api/status acquired state_lock on the asyncio event loop thread!"


# ---------------------------------------------------------------------------
# R14-L02: _BRIDGE_LOCK is non-reentrant threading.Lock() (depth <= 1 enforced)
# ---------------------------------------------------------------------------

def test_r14_l02_bridge_lock_is_non_reentrant_leaf_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    # Non-reentrant Lock: attempting nested acquire(blocking=False) on same thread MUST return False!
    with _BRIDGE_LOCK:
        assert _BRIDGE_LOCK.acquire(blocking=False) is False

    # Exercise high-traffic bridge paths (tab heartbeat, create, restore, hydration) with zero deadlock!
    ws = BrowserState(None)
    note_browser_tab(ws, "tab-l02", window_id="win-l02", visible=True)
    cp = create_checkpoint(ws, name="LeafLockCheck")["checkpoint"]
    res = restore_checkpoint(ws, cp["id"], wait_for_browser=False)
    assert res["success"] is True
    hyd = get_workspace_hydration(ws)
    assert hyd["active_checkpoint_id"] == cp["id"]
