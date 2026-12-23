"""Automated adversarial & fault-injection regression suite covering ALL backend/client findings from Round 8 audit:
R8-H01: Legacy v2 import refuses failed dependency loads (empty paths / missing BAM) without wiping live workspace.
R8-H02: Legacy staging of a different frozen consensus run never deletes live job artifact_dir on WorkspaceReplacedError.
R8-H03: Independent-workspace legacy v2 import refuses touching/clearing shared host dafc_state.cool_file.
R8-H04: Automatic checkpoint save & branch activation serialized against workspace replacement; zero Old eviction or orphan branch.
R8-H05: Recovery publication & activation serialized against replacement and recovery identity changes (no stale overwrite/restore).
R8-H06: Same-generation quality filter / track edits between prepare and restore rejected 409 workspace_mutated.
R8-H07 & R8-M15: Canonical protectable-work predicate protects plotsGallery.entries & selectedPeaks, excludes default metaprofile,
                 and exposes dataset-free selectedFeatures / Feature Hub anchors in recovery summaries (has_work=True).
R8-H08: Protection token minted at generation 1 rejected at generation 2 even when expected_generation is omitted.
R8-H10: Hub ZIP rejects case-colliding manifest.json+MANIFEST.JSON, nonempty/bad-CRC directory entries, and orphan archives.
R8-H11 & R8-M14: Full frozen-consensus installation + summary parity (rejects count_groups:[{}], list region_datasets);
                 companion_layers serialized & fingerprinted in build_session_core and accepted by consensus eligibility.
R8-H12: Nested read_settings ({"min_value":"bad"}, [1]) and duplicate canonical panel_read_scopes rejected on all stages.
R8-H13: Typed path relinking rejects unknown keys (chr1/id1) with 400 and never mutates biological/UI identities.
R8-H14: Strict FastAPI ACK types (boolean workspace_generation->422, wrong-window error:{}->409, missing verification->400).
R8-H15: Empty / malformed / list strong_fingerprints rejected on v3 import and restore preflight.
R8-M01: Zero os.makedirs, os.stat, os.listdir, or store._lock acquisition while state_lock(ws) is held.
R8-M02: Malformed savedClusterRefills.demo.added="oops" -> 400; v3 kind:[] -> 409/400 (zero HTTP 500).
R8-M03: Legacy Phase 1 .bai fingerprint passes even when an unreadable .csi sits alongside the BAM.
R8-M05: Concurrent checkpoint creation during get_recovery_status never clears the newer valid active_checkpoint_id.
R8-M06: Rename during final preflight of prepared restore publishes the NEW name matching the returned revision.
R8-M09: open_project(B) after recovering snapshot A preserves A's restore_source receipt in hydration.
R8-M10: BrowserClient._workspace_has_work detects reference-only current_genome (has_fasta=False) and fails closed on DAFC errors.
R8-M11: 64 concurrent short captures never evict an in-progress slow browser capture op.
R8-M12: Legacy v2 and empty v3 imports allocate a fresh empty project while leaving project A intact on disk.
R8-M13: Injected manifest.json write failure during first save_recovery(expected_absent=True) leaves no committed recovery file.
R8-L01: Only one _WorkspaceReplacedError exception handler is registered on the FastAPI app.
"""
from __future__ import annotations

import base64
import copy
import gzip
import io
import json
import os
import shutil
import stat
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "browser"))
sys.path.insert(0, str(ROOT))

from models.requests import SessionExportRequest, SessionImportRequest
from services import lock_order
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    build_checkpoint_summary,
    canonical_json_bytes,
    check_capture_refusals,
    check_restore_preflight,
    compute_payload_content_digest,
    sha256_hex,
)
from services.checkpoint_store import CheckpointStore, new_project_id
from services.checkpoints import (
    acknowledge_browser_capture,
    acknowledge_browser_restore,
    branch_checkpoint,
    create_checkpoint,
    delete_checkpoint,
    get_recovery_status,
    get_workspace_hydration,
    get_workspace_revision,
    list_checkpoints,
    note_browser_tab,
    open_project,
    pending_checkpoint_op,
    prepare_checkpoint_restore,
    request_browser_capture,
    restore_checkpoint,
    restore_recovery_snapshot,
    save_recovery_snapshot,
    update_checkpoint,
    update_checkpoint_settings,
    wait_for_restore_ack,
)
from services.consensus_workflow import SESSION_RUNS_SCHEMA, _run_payload_digest
from services.dataset_registration import finalize_published_dataset, publish_prepared_dataset_locked
from services.genome_loading import state_lock
from services.runtime import workspace_context
from services.session_files import (
    apply_typed_path_mapping,
    strong_file_fingerprint,
    verify_strong_fingerprints,
)
from services.sessions_endpoint import build_session_core, import_session_for_request
from services.workspace_generation import (
    WorkspaceReplacedError,
    active_checkpoint_id,
    bump_workspace_generation,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState
from tests.test_checkpoint_regression_r2 import _client_on
from tests.test_checkpoint_regression_r7 import (
    _make_frozen_run,
    _pack_v3_bundle,
    _valid_consensus_result,
)
from tests.test_checkpoints import DEMO_BAM, state_client

TS = datetime.now(timezone.utc).isoformat()


def _make_r8_payload(
    tag: str,
    *,
    datasets: list[dict] | None = None,
    frontend_extra: dict | None = None,
    session_extra: dict | None = None,
    panel_read_scopes: dict | None = None,
    strong_fingerprints: object | None = None,
    payload_read_settings: object | None = None,
) -> dict:
    ds_list = datasets if datasets is not None else []
    frontend = {"tag": tag, **(frontend_extra or {})}
    session = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
        "datasets": ds_list,
        "clustering": {},
        "frontend": frontend,
        "read_settings": {"quality_filters": [], "revision": 1},
        **(session_extra or {}),
    }
    if strong_fingerprints is None:
        fps: dict = {}
        for ds in ds_list:
            if isinstance(ds, dict):
                for p in (ds.get("paths") or []):
                    if isinstance(p, str) and p:
                        fps[p] = (
                            strong_file_fingerprint(p)
                            if Path(p).exists()
                            else {
                                "size": 1024,
                                "head_sha256": "a" * 64,
                                "tail_sha256": "b" * 64,
                                "full_sha256": "c" * 64,
                                "index_scheme": "v2",
                                "has_index": False,
                            }
                        )
        sfp_val: object = fps
    else:
        sfp_val = strong_fingerprints
    payload = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": session,
        "read_settings": payload_read_settings if payload_read_settings is not None else {"quality_filters": [], "revision": 1},
        "panel_read_scopes": panel_read_scopes if panel_read_scopes is not None else {},
        "strong_fingerprints": sfp_val,
        "external_scan_digests": {},
        "capture_mode": "headless",
        "workspace_view": {"view": "browser", "plotsTab": "plot"},
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    return payload


def _make_hub_zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _hub_archive_entry(scan_id: str, path: str, zip_bytes: bytes) -> dict:
    """Emit the exact production Hub archive bundle keys (scanId, path, archive, sha256, bytes) (R9-L01)."""
    return {
        "scanId": scan_id,
        "path": path,
        "archive": base64.b64encode(zip_bytes).decode("ascii"),
        "sha256": sha256_hex(zip_bytes),
        "bytes": len(zip_bytes),
    }


# ---------------------------------------------------------------------------
# R8-H01 — Legacy v2 import refuses failed dependency loads without wiping live work
# ---------------------------------------------------------------------------

def test_r8_h01_legacy_import_refuses_empty_paths_and_missing_bam_preserving_live_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("live", str(DEMO_BAM))
    ws.orthogonal_tracks.append({"id": "t-live", "label": "Live Track", "path": "/tmp/live.bw"})
    gen_before = workspace_generation(ws)

    # 1) Legacy dataset with empty paths: []
    with pytest.raises(CheckpointRefusalError) as exc_empty:
        import_session_for_request(
            ws,
            SessionImportRequest(
                session={"version": "2.0", "datasets": [{"id": "d1", "paths": []}]},
            ),
        )
    assert exc_empty.value.status_code == 400
    assert workspace_generation(ws) == gen_before
    assert "live" in ws.datasets
    assert any(t.get("id") == "t-live" for t in ws.orthogonal_tracks)

    # 2) Legacy dataset referencing nonexistent BAM on a non-empty workspace
    with pytest.raises(CheckpointRefusalError) as exc_missing:
        import_session_for_request(
            ws,
            SessionImportRequest(
                session={"version": "2.0", "datasets": [{"id": "d1", "paths": [str(tmp_path / "missing.bam")]}]},
            ),
        )
    assert exc_missing.value.status_code in (400, 409)
    assert workspace_generation(ws) == gen_before
    assert "live" in ws.datasets
    assert any(t.get("id") == "t-live" for t in ws.orthogonal_tracks)


# ---------------------------------------------------------------------------
# R8-H02 — Legacy staging of different frozen consensus never deletes live artifact_dir on abort
# ---------------------------------------------------------------------------

def test_r8_h02_legacy_staging_preserves_live_consensus_artifact_dir_on_abort(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))

    live_dir = tmp_path / "live_consensus_art"
    live_dir.mkdir(parents=True)
    sentinel = live_dir / "result.json"
    sentinel.write_text('{"live": true}', encoding="utf-8")

    # Install a production-shaped live consensus job in consensus_workflow_jobs (status="complete") (R9-L01)
    live_job = {
        "job_id": "job-1",
        "status": "complete",
        "artifact_dir": str(live_dir),
        "result": _valid_consensus_result(),
        "_curation": {},
        "filters": {},
        "message": "live",
        "request": {},
        "_snapshot": {"demo": {"paths": [str(DEMO_BAM)], "files": [[str(DEMO_BAM), DEMO_BAM.stat().st_size]]}},
    }
    ws.consensus_workflow_jobs = {"job-1": live_job}
    ws.consensus_workflow_lock = threading.RLock()
    ws.consensus_workflow_active = "job-1"

    # Prepare a DIFFERENT frozen consensus run with the SAME job_id "job-1"
    diff_result = _valid_consensus_result()
    diff_result["datasets"]["demo"]["units"][0]["read_name"] = "r2_different"
    diff_sources = {"demo": {"paths": [str(DEMO_BAM)], "files": [[str(DEMO_BAM), DEMO_BAM.stat().st_size]]}}
    diff_run = _make_frozen_run("job-1", result_obj=diff_result, sources=diff_sources)

    legacy_session = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 47514500, "end": 47518500},
        "datasets": [{"id": "demo", "paths": [str(DEMO_BAM)]}],
        "consensus_runs": {
            "schema": SESSION_RUNS_SCHEMA,
            "active_job": "job-1",
            "runs": [diff_run],
        },
    }

    # Let staging install diff_run into candidate, then advance live ws generation before commit -> WorkspaceReplacedError!
    import services.sessions_endpoint as se_mod
    real_restore = se_mod.restore_session_into_state

    def _bump_after_stage(*args, **kwargs):
        out = real_restore(*args, **kwargs)
        bump_workspace_generation(ws)
        return out

    with patch.object(se_mod, "restore_session_into_state", side_effect=_bump_after_stage):
        with pytest.raises(WorkspaceReplacedError):
            import_session_for_request(
                ws,
                SessionImportRequest(session=legacy_session),
            )

    assert live_dir.exists() and sentinel.exists(), "Staged replacement deleted live consensus artifact_dir on abort!"
    assert ws.consensus_workflow_jobs["job-1"] is live_job


# ---------------------------------------------------------------------------
# R8-H03 — Independent workspace legacy import never clears host shared dafc_state
# ---------------------------------------------------------------------------

def test_r8_h03_independent_workspace_legacy_import_refuses_clearing_shared_contact_map(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws_indep = BrowserState(None)
    host_dafc = SimpleNamespace(cool_file="/tmp/host_shared.mcool", bigbed_file=None)
    unload_called = []
    host_dafc.unload = lambda: unload_called.append(True)

    with workspace_context("ws-independent-r8"):
        with pytest.raises((CheckpointRefusalError, HTTPException)) as exc_info:
            import_session_for_request(
                ws_indep,
                SessionImportRequest(session={"version": "2.0", "datasets": []}),
                dafc_state=host_dafc,
            )
    err = exc_info.value
    if isinstance(err, CheckpointRefusalError):
        assert err.code == "unsupported_shared_contact_map"
    else:
        assert err.status_code == 409
    assert host_dafc.cool_file == "/tmp/host_shared.mcool"
    assert not unload_called


# ---------------------------------------------------------------------------
# R8-H04 — Automatic checkpoint save & branch activation serialized against replacement
# ---------------------------------------------------------------------------

def test_r8_h04_concurrent_replacement_cannot_evict_old_auto_or_orphan_branch(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    target = create_checkpoint(ws, name="Base", frontend_state={"v": 0})["checkpoint"]
    pid = workspace_project_id(ws)
    update_checkpoint_settings(ws, max_auto_checkpoints=1)

    old_auto = create_checkpoint(
        ws, name="Old", kind="automatic", reason="before_restore", frontend_state={"v": "old"},
    )["checkpoint"]
    old_id = old_auto["id"]

    # 1) Fault-inject a concurrent workspace replacement right before create_checkpoint's commit critical section
    import services.checkpoints as cp_mod
    real_save = CheckpointStore.save_checkpoint
    replaced_before_save = []

    orig_tx = cp_mod.workspace_tx_lock

    def _race_replacement_before_tx(state_arg):
        # Fire a concurrent restore BEFORE create_checkpoint enters workspace_tx_lock!
        if not replaced_before_save:
            replaced_before_save.append(True)
            restore_checkpoint(ws, target["id"])
        return orig_tx(state_arg)

    with patch.object(cp_mod, "workspace_tx_lock", side_effect=_race_replacement_before_tx):
        with pytest.raises(WorkspaceReplacedError):
            create_checkpoint(
                ws, name="NewAuto", kind="automatic", reason="before_restore", frontend_state={"v": "new"},
            )

    ids_after = {r["id"] for r in list_checkpoints(ws)["checkpoints"]}
    assert old_id in ids_after, "Old automatic backup was evicted despite stale replacement!"

    # 2) Fault-inject failure during branch_checkpoint activation while peer ws_b inspects project:
    #    peer MUST NOT see or reserve the unpublished child, and abort leaves ZERO orphan branch!
    ws_b = BrowserState(None)
    open_project(ws_b, pid)
    peer_obs: dict[str, object] = {}
    real_commit = cp_mod._commit_candidate_into_workspace

    def _fail_branch_commit(state_arg, candidate, **kwargs):
        cid = kwargs["record"]["id"]

        def _peer_probe():
            peer_obs["listed"] = [r["id"] for r in list_checkpoints(ws_b)["checkpoints"]]
            peer_obs["get"] = CheckpointStore(pid).get_record(cid)
            try:
                prepare_checkpoint_restore(ws_b, cid)
                peer_obs["prepare"] = "ALLOWED"
            except KeyError:
                peer_obs["prepare"] = "hidden_keyerror"
            except CheckpointRefusalError as exc:
                peer_obs["prepare"] = exc.code

        t = threading.Thread(target=_peer_probe)
        t.start()
        t.join(timeout=5.0)
        raise WorkspaceReplacedError(1, 2, "Injected branch activation abort")

    with patch.object(cp_mod, "_commit_candidate_into_workspace", side_effect=_fail_branch_commit):
        with pytest.raises(WorkspaceReplacedError):
            branch_checkpoint(ws, target["id"], name="DoomedBranch")

    assert peer_obs["get"] is None
    assert peer_obs["prepare"] == "hidden_keyerror"
    final_names = [r["name"] for r in list_checkpoints(ws)["checkpoints"]]
    assert "DoomedBranch" not in final_names


# ---------------------------------------------------------------------------
# R8-H05 — Recovery publication & activation serialized against replacement & identity changes
# ---------------------------------------------------------------------------

def test_r8_h05_recovery_publication_and_activation_prevent_stale_races(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(ws, name="Base", frontend_state={"v": 0})["checkpoint"]
    pid = workspace_project_id(ws)

    # 1) Schedule A: concurrent restore advances workspace BEFORE save_recovery_snapshot enters workspace_tx_lock
    import services.checkpoints as cp_mod
    orig_tx = cp_mod.workspace_tx_lock
    raced = []

    def _race_restore_before_rec_save(state_arg):
        if not raced:
            raced.append(True)
            restore_checkpoint(ws, cp["id"])
        return orig_tx(state_arg)

    with patch.object(cp_mod, "workspace_tx_lock", side_effect=_race_restore_before_rec_save):
        res_save = save_recovery_snapshot(ws, frontend_state={"v": "stale-gen"})
    assert res_save.get("skipped") is True or res_save.get("success") is False
    assert CheckpointStore(pid).get_recovery_record() is None

    # 2) Schedule B: save recovery A, start restoring A, publish newer recovery B during preflight -> MUST abort A!
    rec_a = save_recovery_snapshot(ws, frontend_state={"tag": "rec-A"})["recovery"]
    assert rec_a is not None
    digest_a = rec_a["content_digest"]
    ts_a = rec_a["updated_at"]

    orig_preflight = cp_mod.check_restore_preflight
    injected_b: list[dict] = []

    def _publish_b_during_preflight(*args, **kwargs):
        out = orig_preflight(*args, **kwargs)
        if not injected_b:
            ws_peer = BrowserState(None)
            open_project(ws_peer, pid)
            ws_peer.add_dataset("demo", str(DEMO_BAM))
            rec_b = save_recovery_snapshot(ws_peer, frontend_state={"tag": "rec-B"})["recovery"]
            injected_b.append(rec_b)
        return out

    with patch.object(cp_mod, "check_restore_preflight", side_effect=_publish_b_during_preflight):
        with pytest.raises(CheckpointRefusalError) as exc_rec:
            restore_recovery_snapshot(
                ws,
                project_id=pid,
                expected_digest=digest_a,
                expected_updated_at=ts_a,
            )
    assert exc_rec.value.code == "recovery_changed"
    assert CheckpointStore(pid).get_recovery_record()["content_digest"] == injected_b[0]["content_digest"]


# ---------------------------------------------------------------------------
# R8-H06 — Same-generation edits between prepare and restore rejected 409 workspace_mutated
# ---------------------------------------------------------------------------

def test_r8_h06_same_generation_quality_filter_and_track_edits_abort_prepared_restore(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(ws, name="Base", frontend_state={"v": 1})["checkpoint"]
    gen0 = workspace_generation(ws)

    # 1) Quality filter mutation during prepared window
    prep1 = prepare_checkpoint_restore(ws, cp["id"], expected_generation=gen0)
    ws.set_quality_filters([{"layer": "nuc", "quality_name": "nq", "min_value": 88}])
    assert workspace_generation(ws) == gen0  # same generation!
    with pytest.raises(CheckpointRefusalError) as exc_qf:
        restore_checkpoint(ws, cp["id"], prepare_id=prep1["prepare_id"], expected_generation=gen0)
    assert exc_qf.value.code == "workspace_mutated"
    assert exc_qf.value.status_code == 409
    assert ws.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 88}]

    # 2) Orthogonal track addition during prepared window
    prep2 = prepare_checkpoint_restore(ws, cp["id"], expected_generation=gen0)
    ws.orthogonal_tracks.append({"id": "tr-new", "label": "Added Track", "path": "/tmp/a.bw"})
    with pytest.raises(CheckpointRefusalError) as exc_tr:
        restore_checkpoint(ws, cp["id"], prepare_id=prep2["prepare_id"], expected_generation=gen0)
    assert exc_tr.value.code == "workspace_mutated"
    assert any(t.get("id") == "tr-new" for t in ws.orthogonal_tracks)


# ---------------------------------------------------------------------------
# R8-H07 & R8-M15 — Canonical protectable-work predicate & dataset-free recovery summary
# ---------------------------------------------------------------------------

def test_r8_h07_and_m15_protectable_work_gallery_entries_peaks_default_metaprofile_and_summary(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    src = BrowserState(None)
    src.add_dataset("demo", str(DEMO_BAM))
    rec_save = save_recovery_snapshot(src, frontend_state={"tag": "recovered"})["recovery"]
    pid = workspace_project_id(src)

    # 1) plotsGallery.entries protects live workspace from require_empty_workspace=True
    ws_gal = BrowserState(None)
    ws_gal.live_figure_state = {
        "workspace_generation": workspace_generation(ws_gal),
        "frontend_state": {"plotsGallery": {"entries": [{"id": "saved-1", "status": "saved"}]}},
    }
    with pytest.raises(CheckpointRefusalError) as exc_gal:
        restore_recovery_snapshot(ws_gal, project_id=pid, require_empty_workspace=True)
    assert exc_gal.value.code == "workspace_not_empty"

    # 2) selectedPeaks protects live workspace from require_empty_workspace=True
    ws_pk = BrowserState(None)
    ws_pk.live_figure_state = {
        "workspace_generation": workspace_generation(ws_pk),
        "frontend_state": {"selectedPeaks": [42]},
    }
    with pytest.raises(CheckpointRefusalError) as exc_pk:
        restore_recovery_snapshot(ws_pk, project_id=pid, require_empty_workspace=True)
    assert exc_pk.value.code == "workspace_not_empty"

    # 3) Default __default_metaprofile__ composite alone does NOT falsely classify empty workspace as occupied
    ws_empty = BrowserState(None)
    ws_empty.live_figure_state = {
        "workspace_generation": workspace_generation(ws_empty),
        "frontend_state": {"compositeTracks": [{"id": "__default_metaprofile__", "name": "Metaprofile"}]},
    }
    restored = restore_recovery_snapshot(
        ws_empty,
        project_id=pid,
        expected_digest=rec_save["content_digest"],
        expected_updated_at=rec_save["updated_at"],
        require_empty_workspace=True,
    )
    assert restored["success"] is True

    # 4) R8-M15: dataset-free recovery with selectedFeatures or Feature Hub anchors reports has_work=True in summary
    ws_feat = BrowserState(None)
    feat_save = save_recovery_snapshot(
        ws_feat,
        frontend_state={"selectedFeatures": [{"id": "f1", "chrom": "chr1", "start": 10, "end": 50}]},
    )["recovery"]
    assert feat_save["summary"]["has_work"] is True
    assert feat_save["summary"]["selected_features_count"] == 1

    hub_summary = build_checkpoint_summary(
        {"version": "2.0", "datasets": [], "frontend": {"featureHub": {"anchors": [{"id": "a1"}]}}},
        {},
    )
    assert hub_summary["has_work"] is True
    assert hub_summary["hub_anchors_count"] == 1


# ---------------------------------------------------------------------------
# R8-H08 — Protection token bound to originating generation even without expected_generation
# ---------------------------------------------------------------------------

def test_r8_h08_protection_token_rejected_after_generation_advance_without_expected_generation(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(ws, name="Target", frontend_state={"v": 1})["checkpoint"]

    safety = create_checkpoint(
        ws, name="SafetyGen1", kind="automatic", reason="before_restore", protect_checkpoint_id=cp["id"],
    )
    tok_gen1 = safety["protection_token"]
    gen1 = workspace_generation(ws)

    # Another restore advances workspace to gen 2
    assert restore_checkpoint(ws, cp["id"])["success"] is True
    assert workspace_generation(ws) == gen1 + 1

    # Redeeming gen-1 token WITHOUT expected_generation MUST fail closed (409 reservation_expired)!
    with pytest.raises(CheckpointRefusalError) as exc_r:
        restore_checkpoint(ws, cp["id"], protection_token=tok_gen1)
    assert exc_r.value.code == "reservation_expired"

    with pytest.raises(CheckpointRefusalError) as exc_b:
        branch_checkpoint(ws, cp["id"], name="StaleBranch", protection_token=tok_gen1)
    assert exc_b.value.code == "reservation_expired"
    assert workspace_generation(ws) == gen1 + 1


# ---------------------------------------------------------------------------
# R8-H10 — Hub ZIP case-insensitive collisions, nonempty/bad-CRC dirs, orphan archives
# ---------------------------------------------------------------------------

def test_r8_h10_hub_zip_case_collision_dir_crc_and_orphan_archive_rejected(tmp_path):
    ws = BrowserState(None)
    m_a = json.dumps({"schema": "fiberhmm.scan.v1", "scan_id": "scanA", "modules": {}, "reference": {"contigs": [["chr1", 1000]]}}).encode()
    m_b = json.dumps({"schema": "fiberhmm.scan.v1", "scan_id": "scanB", "modules": {}, "reference": {"contigs": [["chr1", 1000]]}}).encode()

    # 0) Positive control: valid production-shaped Hub archive MUST PASS all 3 stages (R9-L01)
    z_ok = _make_hub_zip({"manifest.json": m_a})
    arch_ok = _hub_archive_entry("scanA", "/p/ok.zip", z_ok)
    fe_ok = {"featureHub": {"scans": [{"scanId": "scanA", "path": "/p/ok.zip", "embedding": "embedded"}]}}
    p_ok = _make_r8_payload("hub_ok", frontend_extra=fe_ok, session_extra={"hub_scans": [arch_ok]})
    check_capture_refusals(ws, p_ok["session"], p_ok["session"]["frontend"])
    check_restore_preflight(None, p_ok)
    st_ok = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    e_ok, o_ok = _pack_v3_bundle(p_ok, cp_id="cp-hubok01")
    st_ok.stage_import_project_bundle(entries=e_ok, objects=o_ok)

    # 1) Case-colliding manifest.json + MANIFEST.JSON
    z_case = _make_hub_zip({"manifest.json": m_a, "MANIFEST.JSON": m_b})
    arch_case = _hub_archive_entry("scanA", "/p/case.zip", z_case)
    fe_case = {"featureHub": {"scans": [{"scanId": "scanA", "path": "/p/case.zip", "embedding": "embedded"}]}}

    # 2) Directory member with nonempty payload & corrupted CRC
    buf_dir = io.BytesIO()
    with zipfile.ZipFile(buf_dir, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("manifest.json", m_a)
        zi = zipfile.ZipInfo("sub/")
        zf.writestr(zi, b"corrupt-dir-bytes")
    raw_dir_zip = bytearray(buf_dir.getvalue())
    idx = raw_dir_zip.find(b"corrupt-dir-bytes")
    assert idx > 0
    raw_dir_zip[idx] ^= 0xFF  # break CRC as well!
    arch_dir = _hub_archive_entry("scanA", "/p/dir.zip", bytes(raw_dir_zip))
    fe_dir = {"featureHub": {"scans": [{"scanId": "scanA", "path": "/p/dir.zip", "embedding": "embedded"}]}}

    # 3) Valid embedded archive with NO matching frontend reference (orphan archive)
    arch_orphan = _hub_archive_entry("scanA", "/p/orphan.zip", z_ok)
    fe_empty = {"featureHub": {"scans": []}}

    for tag, arch, fe in [
        ("case_coll", arch_case, fe_case),
        ("dir_crc", arch_dir, fe_dir),
        ("orphan", arch_orphan, fe_empty),
    ]:
        p = _make_r8_payload(tag, frontend_extra=fe, session_extra={"hub_scans": [arch]})
        with pytest.raises(CheckpointRefusalError):
            check_capture_refusals(ws, p["session"], p["session"]["frontend"])
        with pytest.raises(CheckpointRefusalError):
            check_restore_preflight(None, p)
        st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        entries, objs = _pack_v3_bundle(p, cp_id=f"cp-{tag}01")
        with pytest.raises(CheckpointRefusalError):
            st.stage_import_project_bundle(entries=entries, objects=objs)


# ---------------------------------------------------------------------------
# R8-H11 & R8-M14 — Frozen consensus full install+summary parity & companion_layers round-trip
# ---------------------------------------------------------------------------

def test_r8_h11_and_m14_consensus_install_summary_parity_and_companion_layers(tmp_path):
    ws = BrowserState(None)
    demo_ds = [{"id": "demo", "paths": [str(DEMO_BAM)]}]
    valid_sources = {"demo": {"paths": [str(DEMO_BAM)], "files": [[str(DEMO_BAM), DEMO_BAM.stat().st_size]]}}

    # 1) R8-H11 case A: result["cross"]["count_groups"] = [{}] -> previously failed KeyError('kind') in _summary!
    res_cg = _valid_consensus_result()
    res_cg["cross"] = {"status": "ok", "edges": [], "count_groups": [{}]}
    run_cg = _make_frozen_run("r_cg", result_obj=res_cg, sources=valid_sources)

    # 2) R8-H11 case B: list-valued manifest.region_datasets (causes TypeError during chemistry_overrides)
    res_rd = _valid_consensus_result()
    res_rd["manifest"]["region_datasets"] = ["not-a-dict"]
    run_rd = _make_frozen_run("r_rd", result_obj=res_rd, sources=valid_sources)

    for tag, bad_run in [("bad_cg", run_cg), ("bad_rd", run_rd)]:
        p = _make_r8_payload(
            tag,
            datasets=demo_ds,
            session_extra={"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": bad_run["job_id"], "runs": [bad_run]}},
        )
        with pytest.raises(CheckpointRefusalError):
            check_capture_refusals(ws, p["session"], p["session"]["frontend"])
        with pytest.raises(CheckpointRefusalError):
            check_restore_preflight(None, p)
        st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        entries, objs = _pack_v3_bundle(p, cp_id=f"cp-{tag}01")
        with pytest.raises(CheckpointRefusalError):
            st.stage_import_project_bundle(entries=entries, objects=objs)

    # 3) R8-M14: dataset with companion_layers serializes companion_layers in build_session_core,
    #    fingerprints it, AND passes consensus eligibility when sources include primary + companion!
    comp_bam = tmp_path / "companion_layer.bam"
    shutil.copy2(DEMO_BAM, comp_bam)
    ws_comp = BrowserState(None)
    ws_comp.add_dataset("demo", str(DEMO_BAM))
    ws_comp.datasets["demo"].companion_layers = {"m6a": str(comp_bam)}
    sess_core = build_session_core(ws_comp, chrom="chr19", start=47514500, end=47518500)
    ds_entry = next(d for d in sess_core["datasets"] if d["id"] == "demo")
    assert ds_entry.get("companion_layers") == {"m6a": str(comp_bam)}
    assert str(comp_bam) in (sess_core.get("file_fingerprints") or {})

    comp_sources = {
        "demo": {
            "paths": [str(DEMO_BAM)],
            "files": [
                [str(DEMO_BAM), DEMO_BAM.stat().st_size],
                [str(comp_bam), comp_bam.stat().st_size],
            ],
        }
    }
    comp_run = _make_frozen_run("r_comp", result_obj=_valid_consensus_result(), sources=comp_sources)
    sess_core["consensus_runs"] = {"schema": SESSION_RUNS_SCHEMA, "active_job": "r_comp", "runs": [comp_run]}
    # Must NOT raise incomplete_consensus_export!
    check_capture_refusals(ws_comp, sess_core, sess_core.get("frontend") or {})


# ---------------------------------------------------------------------------
# R8-H12 — Nested read_settings & duplicate canonical panel_read_scopes rejected
# ---------------------------------------------------------------------------

def test_r8_h12_malformed_nested_read_settings_and_duplicate_panel_scope_rejected(tmp_path):
    # 1) Nested quality_filters.filters with {"min_value": "bad"} and [1]
    for tag, bad_rs in [
        ("bad_min", {"quality_filters": {"filters": [{"min_value": "bad"}]}}),
        ("int_elem", {"quality_filters": {"filters": [1]}}),
    ]:
        p = _make_r8_payload(
            tag,
            session_extra={"read_settings": bad_rs},
            payload_read_settings=bad_rs,
        )
        with pytest.raises(CheckpointRefusalError) as exc_pre:
            check_restore_preflight(None, p)
        assert exc_pre.value.code == "corrupt_checkpoint"
        st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        entries, objs = _pack_v3_bundle(p, cp_id=f"cp-{tag}01")
        with pytest.raises(CheckpointRefusalError) as exc_imp:
            st.stage_import_project_bundle(entries=entries, objects=objs)
        assert exc_imp.value.code == "corrupt_checkpoint"

    # 2) Duplicate canonical state_key in panel_read_scopes
    dup_scopes = {
        "rawA": {"dataset_id": "demo", "state_key": "demo", "displayed_ids": ["r1"]},
        "rawB": {"dataset_id": "demo", "state_key": "demo", "displayed_ids": ["r2"]},
    }
    p_dup = _make_r8_payload(
        "dup_scope",
        datasets=[{"id": "demo", "paths": [str(DEMO_BAM)]}],
        panel_read_scopes=dup_scopes,
    )
    with pytest.raises(CheckpointRefusalError):
        check_restore_preflight(None, p_dup)
    st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    entries, objs = _pack_v3_bundle(p_dup, cp_id="cp-dupscope01")
    with pytest.raises(CheckpointRefusalError):
        st.stage_import_project_bundle(entries=entries, objects=objs)


# ---------------------------------------------------------------------------
# R8-H13 — Typed path relinking rejects non-path keys (chr1/id1) and preserves identities
# ---------------------------------------------------------------------------

def test_r8_h13_typed_path_relinking_rejects_identity_rewrite_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(
        ws,
        name="Identities",
        chrom="chr1",
        start=100,
        end=500,
        frontend_state={"selectedFeatures": [{"id": "id1", "chrom": "chr1"}]},
    )["checkpoint"]

    with pytest.raises(CheckpointRefusalError) as exc_pm:
        restore_checkpoint(ws, cp["id"], path_mapping={"chr1": "chr2", "id1": "id2"})
    assert exc_pm.value.code == "invalid_path_mapping"
    assert exc_pm.value.status_code == 400

    # Also verify legitimate relinking of a file path does NOT mutate identical strings in labels/features
    alt_bam = tmp_path / "relinked.bam"
    shutil.copy2(DEMO_BAM, alt_bam)
    if Path(str(DEMO_BAM) + ".bai").exists():
        shutil.copy2(str(DEMO_BAM) + ".bai", str(alt_bam) + ".bai")
    sess_in = {
        "version": "2.0",
        "viewport": {"chrom": str(DEMO_BAM), "start": 1, "end": 100},
        "datasets": [{"id": "demo", "label": str(DEMO_BAM), "paths": [str(DEMO_BAM)]}],
        "frontend": {"selectedFeatures": [{"id": str(DEMO_BAM)}]},
    }
    remapped = apply_typed_path_mapping(sess_in, {str(DEMO_BAM): str(alt_bam)}, strict_keys=True)
    assert remapped["datasets"][0]["paths"] == [str(alt_bam)]
    assert remapped["datasets"][0]["label"] == str(DEMO_BAM)
    assert remapped["viewport"]["chrom"] == str(DEMO_BAM)
    assert remapped["frontend"]["selectedFeatures"][0]["id"] == str(DEMO_BAM)


# ---------------------------------------------------------------------------
# R8-H14 & R8-M02 & R8-L01 — FastAPI strict ACK types, zero 500s, single exception handler
# ---------------------------------------------------------------------------

def test_r8_h14_m02_l01_fastapi_strict_acks_zero_500s_and_single_handler(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))

    # R8-L01: WorkspaceReplacedError handler registered cleanly (honors status_code)
    assert WorkspaceReplacedError in standalone_app.exception_handlers

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, ws):
        # R8-M02 #1: malformed savedClusterRefills.demo.added="oops" -> 400 (NOT 500!)
        r_bad_refill = client.post(
            "/api/checkpoints",
            json={"name": "BadRefill", "frontend_state": {"savedClusterRefills": {"demo": {"added": "oops"}}}},
        )
        assert 400 <= r_bad_refill.status_code < 500

        # R8-M02 #2: v3 session import with list-valued kind: [] -> 4xx (NOT 500!)
        r_bad_kind = client.post(
            "/api/session/import",
            json={
                "session": {
                    "version": "3.0",
                    "active": {"version": "2.0"},
                    "checkpoints": {"entries": [{"id": "cp-abcdefghij", "kind": []}], "objects": {}},
                }
            },
        )
        assert 400 <= r_bad_kind.status_code < 500

        # R8-H14 #1: Capture ACK with boolean workspace_generation: true -> 422!
        note_browser_tab(ws, "win-legit")
        cur_gen = workspace_generation(ws)
        cap_out: dict = {}

        def _req_cap():
            try:
                cap_out["res"] = request_browser_capture(ws, timeout=5.0)
            except Exception as exc:
                cap_out["err"] = exc

        t_cap = threading.Thread(target=_req_cap)
        t_cap.start()
        deadline = time.monotonic() + 2.0
        op = None
        while time.monotonic() < deadline:
            op = pending_checkpoint_op(ws)
            if op and op.get("type") == "capture":
                break
            time.sleep(0.01)
        assert op is not None
        op_id = op["op_id"]

        r_bool = client.post(
            "/api/checkpoints/browser/capture_ack",
            json={"op_id": op_id, "window_id": "win-legit", "workspace_generation": True, "frontend_state": {}},
        )
        assert r_bool.status_code == 422

        # R8-H14 #2: Wrong window submitting error: {} -> rejected 409 (op stays pending!)
        r_wrong_err = client.post(
            "/api/checkpoints/browser/capture_ack",
            json={"op_id": op_id, "window_id": "win-attacker", "error": {}},
        )
        assert r_wrong_err.status_code == 409

        # Legitimate window submitting empty error: {} MUST still be treated as failure (NOT headless success)!
        r_legit_err = client.post(
            "/api/checkpoints/browser/capture_ack",
            json={"op_id": op_id, "window_id": "win-legit", "error": {}},
        )
        assert r_legit_err.status_code == 200
        t_cap.join(timeout=5.0)
        assert isinstance(cap_out.get("err"), CheckpointRefusalError)

        # R8-H14 #3: Restore ACK with ONLY op_id (missing verification) -> 400!
        cp = create_checkpoint(ws, name="AckTest", frontend_state={"v": 1})["checkpoint"]
        rest = restore_checkpoint(ws, cp["id"], wait_for_browser=False)
        r_missing_ver = client.post(
            "/api/checkpoints/browser/restore_ack",
            json={"op_id": rest["op_id"]},
        )
        assert r_missing_ver.status_code == 400

        # Valid explicit verification succeeds
        r_good_ver = client.post(
            "/api/checkpoints/browser/restore_ack",
            json={"op_id": rest["op_id"], "verification": {"verified": True, "panels": []}},
        )
        assert r_good_ver.status_code == 200
        ack_res = wait_for_restore_ack(ws, rest["op_id"], timeout=2.0)
        assert ack_res["hydrated"] is True
        assert ack_res["verification"]["verified"] is True


# ---------------------------------------------------------------------------
# R8-H15 — Missing, empty, malformed, or list-valued strong_fingerprints rejected
# ---------------------------------------------------------------------------

def test_r8_h15_missing_empty_or_list_strong_fingerprints_rejected(tmp_path):
    demo_ds = [{"id": "demo", "paths": [str(DEMO_BAM)]}]
    for tag, bad_fp in [
        ("empty_dict", {}),
        ("empty_entry", {str(DEMO_BAM): {}}),
        ("list_val", ["not-a-dict"]),
    ]:
        p = _make_r8_payload(tag, datasets=demo_ds, strong_fingerprints=bad_fp)
        with pytest.raises(CheckpointRefusalError) as exc_pre:
            check_restore_preflight(None, p)
        assert exc_pre.value.code == "corrupt_checkpoint"

        st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        entries, objs = _pack_v3_bundle(p, cp_id=f"cp-{tag}01")
        with pytest.raises(CheckpointRefusalError) as exc_imp:
            st.stage_import_project_bundle(entries=entries, objects=objs)
        assert exc_imp.value.code == "corrupt_checkpoint"


# ---------------------------------------------------------------------------
# R8-M01 — Expanded lock instrumentation: ZERO os.makedirs / os.stat / os.listdir / store._lock under state_lock(ws)
# ---------------------------------------------------------------------------

def test_r8_m01_zero_filesystem_or_store_lock_under_state_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(ws, name="Seed", frontend_state={"v": 0})["checkpoint"]
    violations: list[str] = []

    def _check(op_name: str):
        held = [lk.name for lk in lock_order.held_locks()]
        if any(name.startswith("state:") for name in held):
            violations.append(f"{op_name} while holding {held}")

    real_makedirs = os.makedirs
    real_stat = os.stat
    real_listdir = os.listdir

    def _wrapped_makedirs(*a, **kw):
        _check("os.makedirs")
        return real_makedirs(*a, **kw)

    def _wrapped_stat(*a, **kw):
        _check("os.stat")
        return real_stat(*a, **kw)

    def _wrapped_listdir(*a, **kw):
        _check("os.listdir")
        return real_listdir(*a, **kw)

    import services.checkpoint_store as cs_mod
    real_init = CheckpointStore.__init__

    def _wrapped_init(self, *a, **kw):
        _check("CheckpointStore.__init__")
        return real_init(self, *a, **kw)

    with patch.object(os, "makedirs", _wrapped_makedirs), \
         patch.object(os, "stat", _wrapped_stat), \
         patch.object(os, "listdir", _wrapped_listdir), \
         patch.object(CheckpointStore, "__init__", _wrapped_init):
        list_checkpoints(ws)
        cp2 = create_checkpoint(ws, name="Second", frontend_state={"v": 2})["checkpoint"]
        save_recovery_snapshot(ws, frontend_state={"v": 3})
        get_recovery_status(ws)
        restore_checkpoint(ws, cp["id"])
        branch_checkpoint(ws, cp2["id"], name="Br")

    assert not violations, f"Filesystem/store operations executed under state_lock: {violations[:10]}"


# ---------------------------------------------------------------------------
# R8-M03 — Legacy Phase 1 .bai fingerprint succeeds even when unreadable .csi exists
# ---------------------------------------------------------------------------

def test_r8_m03_legacy_phase1_bai_fingerprint_ignores_unreadable_csi(tmp_path):
    bam_copy = tmp_path / "sample.bam"
    bai_copy = tmp_path / "sample.bam.bai"
    csi_copy = tmp_path / "sample.bam.csi"
    shutil.copy2(DEMO_BAM, bam_copy)
    shutil.copy2(str(DEMO_BAM) + ".bai", bai_copy)
    csi_copy.write_bytes(b"unused-csi-data")

    # Compute exact Phase 1 legacy fingerprint (index_scheme="v1", only reads .bai!)
    legacy_fp = strong_file_fingerprint(str(bam_copy), index_scheme="v1")
    assert legacy_fp is not None
    # Strip index_scheme to mimic true Phase 1 stored fingerprint
    legacy_fp.pop("index_scheme", None)
    assert legacy_fp.get("has_index") is True
    assert isinstance(legacy_fp.get("index_sha256"), str) and len(legacy_fp["index_sha256"]) == 64

    # Make .csi unreadable (chmod 000)
    os.chmod(csi_copy, 0)
    try:
        session = {"version": "2.0", "datasets": [{"id": "s", "paths": [str(bam_copy)]}]}
        mismatches = verify_strong_fingerprints(session, {str(bam_copy): legacy_fp})
        assert mismatches == [], f"Legacy .bai verification touched unreadable .csi: {mismatches}"
    finally:
        os.chmod(csi_copy, stat.S_IRUSR | stat.S_IWUSR)


# ---------------------------------------------------------------------------
# R8-M05 — Concurrent checkpoint creation during get_recovery_status preserves newer active_checkpoint_id
# ---------------------------------------------------------------------------

def test_r8_m05_get_recovery_status_does_not_clear_concurrently_created_active_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    create_checkpoint(ws, name="Initial", frontend_state={"v": 1})

    orig_list_rev = CheckpointStore.list_records_with_revision
    created_new: list[str] = []

    def _create_during_status(self, *args, **kwargs):
        recs, rev = orig_list_rev(self, *args, **kwargs)
        if not created_new:
            cp_new = create_checkpoint(ws, name="NewDuringStatus", frontend_state={"v": 2})["checkpoint"]
            created_new.append(cp_new["id"])
        return recs, rev

    with patch.object(CheckpointStore, "list_records_with_revision", _create_during_status):
        status = get_recovery_status(ws)

    assert created_new
    assert active_checkpoint_id(ws) == created_new[0]
    assert get_workspace_revision(ws)["active_checkpoint_id"] == created_new[0]
    assert status["success"] is True


# ---------------------------------------------------------------------------
# R8-M06 — Rename during final preflight of prepared restore publishes NEW name
# ---------------------------------------------------------------------------

def test_r8_m06_rename_during_final_preflight_publishes_new_name(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(ws, name="Old", frontend_state={"v": 1})["checkpoint"]
    prep = prepare_checkpoint_restore(ws, cp["id"])

    import services.checkpoints as cp_mod
    orig_preflight = cp_mod.check_restore_preflight
    renamed = []

    def _rename_during_final_preflight(*args, **kwargs):
        out = orig_preflight(*args, **kwargs)
        if not renamed:
            renamed.append(True)
            update_checkpoint(ws, cp["id"], name="New")
        return out

    with patch.object(cp_mod, "check_restore_preflight", side_effect=_rename_during_final_preflight):
        rest = restore_checkpoint(ws, cp["id"], prepare_id=prep["prepare_id"])

    assert rest["checkpoint"]["name"] == "New"
    hyd = get_workspace_hydration(ws)
    assert hyd["checkpoint"]["name"] == "New"


# ---------------------------------------------------------------------------
# R8-M09 — open_project(B) after recovering snapshot A preserves A's restore_source receipt
# ---------------------------------------------------------------------------

def test_r8_m09_open_project_preserves_original_recovery_restore_source(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws_a = BrowserState(None)
    ws_a.add_dataset("demo", str(DEMO_BAM))
    rec_a = save_recovery_snapshot(ws_a, frontend_state={"tag": "snap-A"})["recovery"]
    pid_a = workspace_project_id(ws_a)

    ws_b_seed = BrowserState(None)
    ws_b_seed.add_dataset("demo", str(DEMO_BAM))
    create_checkpoint(ws_b_seed, name="ProjB", frontend_state={"tag": "proj-B"})
    pid_b = workspace_project_id(ws_b_seed)

    ws_live = BrowserState(None)
    restore_recovery_snapshot(
        ws_live,
        project_id=pid_a,
        expected_digest=rec_a["content_digest"],
        expected_updated_at=rec_a["updated_at"],
    )
    open_project(ws_live, pid_b)
    hyd = get_workspace_hydration(ws_live)
    assert hyd["project_id"] == pid_b
    src = hyd.get("restore_source")
    assert isinstance(src, dict)
    assert src["kind"] == "recovery"
    assert src["project_id"] == pid_a
    assert src["content_digest"] == rec_a["content_digest"]
    assert src["updated_at"] == rec_a["updated_at"]


# ---------------------------------------------------------------------------
# R8-M10 — BrowserClient._workspace_has_work detects reference-only work & fails closed on DAFC errors
# ---------------------------------------------------------------------------

def test_r8_m10_browser_client_work_detection_reference_only_and_dafc_error():
    from browser_client import BrowserClient

    class _MockResp:
        def __init__(self, body, status_code=200):
            self._body = body
            self.status_code = status_code

        def json(self):
            return self._body

    # 1) Empty datasets/tracks/annotations + current_genome="genomeX" (has_fasta=False) -> MUST detect work!
    c1 = BrowserClient.__new__(BrowserClient)
    c1.url = "http://mock"
    c1._get_response = lambda endpoint, **kw: _MockResp(
        {"datasets": [], "orthogonal_tracks": [], "annotations": [], "current_genome": "genomeX", "has_fasta": False}
        if endpoint == "/api/status"
        else {"loaded": False}
    )
    assert c1._workspace_has_work() is True

    # 2) DAFC status returning HTTP 200 {"error": "unavailable"} -> MUST fail closed (True)!
    c2 = BrowserClient.__new__(BrowserClient)
    c2.url = "http://mock"
    c2._get_response = lambda endpoint, **kw: _MockResp(
        {"datasets": [], "orthogonal_tracks": [], "annotations": [], "current_genome": None, "has_fasta": False}
        if endpoint == "/api/status"
        else {"error": "unavailable"}
    )
    assert c2._workspace_has_work() is True


# ---------------------------------------------------------------------------
# R8-M11 — 64 concurrent short captures never evict an in-progress slow capture op
# ---------------------------------------------------------------------------

def test_r8_m11_concurrent_captures_never_evict_in_progress_slow_capture(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    note_browser_tab(ws, "win-1")
    cur_gen = workspace_generation(ws)

    slow_out: dict = {}
    slow_op_id: list[str] = []

    def _run_slow():
        try:
            slow_out["res"] = request_browser_capture(ws, timeout=10.0)
        except Exception as exc:
            slow_out["err"] = exc

    t_slow = threading.Thread(target=_run_slow)
    t_slow.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        op = pending_checkpoint_op(ws)
        if op and op.get("type") == "capture":
            slow_op_id.append(op["op_id"])
            break
        time.sleep(0.005)
    assert slow_op_id

    # Run 64 short captures (completed quickly while slow op remains pending!)
    def _run_short(i: int):
        holder: dict = {}

        def _req():
            holder["res"] = request_browser_capture(ws, timeout=8.0)

        t = threading.Thread(target=_req)
        t.start()
        # Wait until this thread registers a pending op different from slow_op_id[0]
        # Ack whichever non-slow op is currently waiting
        t_end = time.monotonic() + 5.0
        while t.is_alive() and time.monotonic() < t_end:
            with state_lock(ws):
                from services.checkpoints import _BRIDGE_LOCK, _runtime_bucket_locked
                with _BRIDGE_LOCK:
                    ops = _runtime_bucket_locked(ws)["ops"]
                    target_id = next(
                        (oid for oid, ent in ops.items() if oid != slow_op_id[0] and ent.get("type") == "capture" and not ent.get("done")),
                        None,
                    )
            if target_id:
                try:
                    acknowledge_browser_capture(
                        ws,
                        op_id=target_id,
                        payload={"frontend_state": {"i": i}, "workspace_generation": cur_gen},
                        window_id="win-1",
                    )
                except (KeyError, CheckpointRefusalError):
                    pass
            time.sleep(0.005)
        t.join(timeout=6.0)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_run_short, range(64)))

    # Slow op MUST STILL exist and accept its legitimate ACK!
    ack = acknowledge_browser_capture(
        ws,
        op_id=slow_op_id[0],
        payload={"frontend_state": {"slow": True}, "workspace_generation": cur_gen},
        window_id="win-1",
    )
    assert ack["success"] is True
    t_slow.join(timeout=5.0)
    assert "err" not in slow_out
    assert slow_out["res"]["frontend_state"] == {"slow": True}


# ---------------------------------------------------------------------------
# R8-M12 — Legacy v2 and empty v3 imports allocate a fresh empty project (Design §11.1)
# ---------------------------------------------------------------------------

def test_r8_m12_legacy_and_empty_v3_imports_switch_to_fresh_empty_project(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    cp_a = create_checkpoint(ws, name="ProjectAOnly", frontend_state={"v": "a"})["checkpoint"]
    pid_a = workspace_project_id(ws)

    # 1) Legacy v2 import with default import_checkpoints=True starts fresh empty project
    imp_v2 = import_session_for_request(
        ws,
        SessionImportRequest(session={"version": "2.0", "datasets": [{"id": "demo", "paths": [str(DEMO_BAM)]}]}),
    )
    assert imp_v2["success"] is True
    pid_after_v2 = workspace_project_id(ws)
    assert pid_after_v2 != pid_a
    assert list_checkpoints(ws)["checkpoints"] == []
    # Project A remains intact on disk!
    assert len(CheckpointStore(pid_a).list_records()) == 1
    assert CheckpointStore(pid_a).get_record(cp_a["id"]) is not None

    # Re-open project A, then import v3 session with checkpoints.entries=[]
    open_project(ws, pid_a)
    assert workspace_project_id(ws) == pid_a
    imp_v3_empty = import_session_for_request(
        ws,
        SessionImportRequest(
            session={
                "version": "3.0",
                "active": {"version": "2.0", "datasets": [{"id": "demo", "paths": [str(DEMO_BAM)]}]},
                "checkpoints": {"entries": [], "objects": {}, "thumbnails": {}},
            }
        ),
    )
    assert imp_v3_empty["success"] is True
    pid_after_v3 = workspace_project_id(ws)
    assert pid_after_v3 != pid_a
    assert list_checkpoints(ws)["checkpoints"] == []
    assert CheckpointStore(pid_a).get_record(cp_a["id"]) is not None


# ---------------------------------------------------------------------------
# R8-M13 — Manifest write failure during first save_recovery leaves no committed recovery file
# ---------------------------------------------------------------------------

def test_r8_m13_first_recovery_save_manifest_failure_leaves_no_committed_record(tmp_path):
    store = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    p = _make_r8_payload("rec-first")

    import services.checkpoint_store as cs_mod
    real_write = cs_mod._atomic_write_json

    def _fail_manifest(path, obj):
        if str(path) == store.manifest_path:
            raise OSError("Injected manifest disk failure")
        return real_write(path, obj)

    with patch.object(cs_mod, "_atomic_write_json", side_effect=_fail_manifest):
        with pytest.raises(OSError, match="Injected manifest disk failure"):
            store.save_recovery(
                payload=p,
                summary={},
                updated_at=TS,
                expected_absent=True,
            )

    # recovery/current.json MUST NOT have been published before manifest succeeded!
    assert store.get_recovery_record() is None
    # Retrying with original expected_absent=True MUST SUCCEED cleanly!
    rec = store.save_recovery(
        payload=p,
        summary={},
        updated_at=TS,
        expected_absent=True,
    )
    assert rec["content_digest"] == p["content_digest"]
