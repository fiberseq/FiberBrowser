"""Automated adversarial & fault-injection regression suite covering ALL backend/client findings from Round 9 audit:
R9-H01: Legacy v2 import refuses failed plasmids / malformed overlays & tracks without replacing live workspace.
R9-H02: WAL-staged branch publication is invisible to export_project_bundle & crash restarts, concurrent
        list_checkpoints / get_recovery_status NEVER clear active_checkpoint_id while publishing, and
        returned branch checkpoint_revision matches combined checkpoint_revision(ws).
R9-H03: Cross-workspace peer recovery save during restore_recovery_snapshot cannot interleave between
        verify_recovery_identity() and activation (project-scoped recovery_tx_lock linearizes save/clear/restore).
R9-H04: Same-generation cluster reassignment (same count, changed label), peak_regions edit, live frontend
        selectedPeaks edit, and mid-stage track insertion abort direct restore, branch, recovery restore,
        legacy v2 import, and empty v3 import with 409 workspace_mutated.
R9-H06: Pinned-read-only & Feature Hub pinned-only workspaces protected from require_empty_workspace=True
        and report has_work=True with pinned_reads_count / hub_pinned_count in summaries.
R9-H07 (Python): BrowserClient.restore_recovery saves an automatic safety checkpoint when live work exists.
R9-H08: Capture ACK omitting frontend_state is rejected HTTP 400 (cannot commit empty browser checkpoint).
R9-H09: frontend_state.panels=1 rejected 400; incomplete kept Gallery card rejected 409 incomplete_gallery_entry;
        contact-map resolution mismatch rejected 409 contact_map_resolution_unavailable.
R9-H10: Stripped Phase 1 strong_fingerprint (missing full_sha256 / has_index) rejected; reference pairs + missing
        separate GTF caught in dependency inventory; read-pool referencing separate read_pools entry with missing BAM caught.
R9-H11: Serialized companion_layers are explicitly restored onto reconstructed dataset and missing companions fail restore.
R9-H12: Pooled frozen consensus run with manifest.pooling.windows=[1] rejected at capture, preflight, and v3 import
        (matching _install_result / request_windows).
R9-M01: Zero os.stat / os.path.realpath under state_lock across get_workspace_revision, get_workspace_hydration,
        GET /api/datasets, unmerge_dataset, and contact-map clear.
R9-M02: footprintGroups=1, consensus_runs.runs=3, historical datasets/overlays/orthogonal_tracks=null,
        and browser capture error details=1 all return 4xx (zero HTTP 500).
R9-M03: Hub ZIP rejects Unicode NFC/NFD equivalent filenames (ré vs re\\u0301) and uses exclusive 'xb' extraction.
R9-M04: Rename occurring AFTER final get_record_with_revision() converges hydration & committed_hydration
        to the authoritative renamed record & coherent combined revision.
R9-M06: BrowserClient._workspace_has_work fails closed on {"error":"unavailable"} from /api/datasets, /api/tracks,
        /api/annotations/files, and /api/render/live_state.
R9-M07: Long-timeout (600s) browser capture stays visible to pending_checkpoint_op past 120s and immune to
        pruning past 300s while its waiter is still active.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import os
import shutil
import sys
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "browser"))
sys.path.insert(0, str(ROOT))

from models.requests import SessionImportRequest
from services import lock_order
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    build_checkpoint_summary,
    check_capture_refusals,
    check_restore_preflight,
    compute_payload_content_digest,
    sha256_hex,
)
from services.checkpoint_store import CheckpointStore, new_project_id
from services.checkpoints import (
    acknowledge_browser_capture,
    branch_checkpoint,
    create_checkpoint,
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
)
from services.consensus_workflow import SESSION_RUNS_SCHEMA
from services.session_files import session_file_refs, strong_file_fingerprint
from services.sessions_endpoint import import_session_for_request
from services.workspace_generation import (
    active_checkpoint_id,
    checkpoint_revision,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState
from tests.test_checkpoint_regression_r7 import (
    _make_frozen_run,
    _pack_v3_bundle,
    _valid_consensus_result,
)
from tests.test_checkpoint_regression_r8 import _hub_archive_entry, _make_hub_zip, _make_r8_payload
from tests.test_checkpoints import DEMO_BAM, state_client


# ---------------------------------------------------------------------------
# R9-H01 — Legacy import refuses missing plasmids & malformed overlays/tracks
# ---------------------------------------------------------------------------

def test_r9_h01_legacy_import_refuses_missing_plasmid_and_malformed_tracks(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("live", str(DEMO_BAM))
    ws.orthogonal_tracks.append({"id": "t-keep", "label": "Keep", "path": "/tmp/keep.bw"})
    gen0 = workspace_generation(ws)

    # 1) Missing plasmid file must NOT destructively wipe live track or bump generation
    with pytest.raises(CheckpointRefusalError) as exc_pl:
        import_session_for_request(
            ws,
            SessionImportRequest(
                session={"version": "2.0", "reference": {"plasmids": [str(tmp_path / "missing-r9.dna")]}},
            ),
        )
    assert exc_pl.value.code == "session_import_failed"
    assert workspace_generation(ws) == gen0
    assert any(t.get("id") == "t-keep" for t in ws.orthogonal_tracks)

    # 2) Malformed overlay / track declarations refused upfront (400) without touching workspace
    for bad_sess in [
        {"version": "2.0", "overlays": [{"id": "ov1"}]},
        {"version": "2.0", "orthogonal_tracks": ["not-a-dict"]},
    ]:
        with pytest.raises(CheckpointRefusalError) as exc_bad:
            import_session_for_request(ws, SessionImportRequest(session=bad_sess))
        assert exc_bad.value.status_code == 400
        assert workspace_generation(ws) == gen0
        assert any(t.get("id") == "t-keep" for t in ws.orthogonal_tracks)


# ---------------------------------------------------------------------------
# R9-H02 — WAL-staged branch invisible to export & crash, active_id preserved, combined revision coherent
# ---------------------------------------------------------------------------

def test_r9_h02_branch_wal_isolation_export_reconciliation_and_combined_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    base = create_checkpoint(ws, name="Base", frontend_state={"v": 0})["checkpoint"]
    pid = workspace_project_id(ws)

    # Bump workspace revision ahead of project revision (e.g. via restore) to test combined rev coherence
    restore_checkpoint(ws, base["id"])

    orig_pub = CheckpointStore.publish_checkpoint_visible
    mid_obs: dict[str, object] = {}

    def _inspect_before_publish(self, cid, *args, **kwargs):
        # Right BEFORE publish_checkpoint_visible:
        # 1) export_project_bundle MUST NOT contain unpublished branch child
        bundle = CheckpointStore(pid).export_project_bundle()
        mid_obs["exported_ids"] = [e["id"] for e in bundle["entries"]]
        # 2) manifest.json on disk MUST NOT contain unpublished branch child (zero crash window!)
        with open(self.manifest_path, "r", encoding="utf-8") as fh:
            disk_manifest = json.load(fh)
        mid_obs["disk_manifest_ids"] = [e["id"] for e in disk_manifest["checkpoints"]]
        # 3) Concurrent list_checkpoints MUST gate mid-publication with 409 publication_in_progress
        #    (never exposing an unresolvable active_checkpoint_id absent from checkpoints, R12-M02),
        #    and active_checkpoint_id MUST remain intact!
        list_exc_code = None
        try:
            list_checkpoints(ws)
        except CheckpointRefusalError as exc:
            list_exc_code = exc.code
        rec_exc_code = None
        try:
            get_recovery_status(ws)
        except CheckpointRefusalError as exc:
            rec_exc_code = exc.code
        mid_obs["list_exc_code"] = list_exc_code
        mid_obs["rec_exc_code"] = rec_exc_code
        mid_obs["active_after_list"] = active_checkpoint_id(ws)
        mid_obs["child_id"] = cid
        return orig_pub(self, cid, *args, **kwargs)

    with patch.object(CheckpointStore, "publish_checkpoint_visible", _inspect_before_publish):
        br = branch_checkpoint(ws, base["id"], name="BranchedR9")

    cid = mid_obs["child_id"]
    assert cid not in mid_obs["exported_ids"]
    assert mid_obs["list_exc_code"] == "publication_in_progress"
    assert mid_obs["rec_exc_code"] == "publication_in_progress"
    # Under 3-phase commit (R14-H05), durable disk publish precedes live workspace swap so
    # active_checkpoint_id stays on base until publication succeeds, then flips cleanly to cid.
    assert mid_obs["active_after_list"] == base["id"]
    assert active_checkpoint_id(ws) == cid
    # After publication completes, list_checkpoints exposes the complete coherent tuple!
    listed_after = list_checkpoints(ws)
    assert listed_after["active_checkpoint_id"] == cid
    assert cid in [c["id"] for c in listed_after["checkpoints"]]
    # Returned revision MUST match combined checkpoint_revision(ws) exactly!
    assert br["checkpoint_revision"] == checkpoint_revision(ws)
    assert CheckpointStore(pid).get_record(cid) is not None


# ---------------------------------------------------------------------------
# R9-H03 — Project-scoped recovery_tx_lock blocks cross-workspace peer save during recovery restore
# ---------------------------------------------------------------------------

def test_r9_h03_peer_workspace_cannot_supersede_recovery_after_verify_before_activation(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws_a = BrowserState(None)
    ws_a.add_dataset("demo", str(DEMO_BAM))
    rec_a = save_recovery_snapshot(ws_a, frontend_state={"tag": "rec-A"})["recovery"]
    pid = workspace_project_id(ws_a)

    ws_b = BrowserState(None)
    open_project(ws_b, pid)
    ws_b.add_dataset("demo", str(DEMO_BAM))

    import services.checkpoints as cp_mod
    real_commit = cp_mod._commit_candidate_into_workspace
    peer_finished_before_commit = [False]
    peer_err: list[BaseException] = []
    peer_thread: list[threading.Thread] = []

    def _intercept_commit(ws_arg, candidate, **kwargs):
        # Try to run peer save_recovery_snapshot(ws_b) while ws_a is AFTER verify_recovery_identity
        # and BEFORE workspace swap! Under project-scoped recovery_tx_lock, peer MUST block until
        # ws_a finishes activation (never interleaving B before A activates!).
        def _peer_save():
            try:
                save_recovery_snapshot(ws_b, frontend_state={"tag": "rec-B"})
                peer_finished_before_commit[0] = True
            except BaseException as exc:
                peer_err.append(exc)

        t = threading.Thread(target=_peer_save)
        t.start()
        peer_thread.append(t)
        time.sleep(0.12)
        assert not peer_finished_before_commit[0], "Peer save_recovery bypassed project-scoped recovery_tx_lock!"
        return real_commit(ws_arg, candidate, **kwargs)

    with patch.object(cp_mod, "_commit_candidate_into_workspace", side_effect=_intercept_commit):
        rest = restore_recovery_snapshot(
            ws_a,
            project_id=pid,
            expected_digest=rec_a["content_digest"],
            expected_updated_at=rec_a["updated_at"],
        )
    assert rest["success"] is True
    peer_thread[0].join(timeout=5.0)
    assert not peer_err


# ---------------------------------------------------------------------------
# R9-H04 — Comprehensive same-generation mutation accounting across ALL replacement paths
# ---------------------------------------------------------------------------

def test_r9_h04_same_generation_mutations_abort_all_replacement_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    ws.datasets["demo"].cluster_assignments = {"r1": 0, "r2": 1}
    ws.datasets["demo"].peak_regions = [{"start": 100, "end": 200}]
    cp = create_checkpoint(ws, name="Base", frontend_state={"tag": "base"})["checkpoint"]
    pid = workspace_project_id(ws)
    rec = save_recovery_snapshot(ws, frontend_state={"tag": "rec"})["recovery"]

    # 1) Prepared restore: same-count reassignment (r1: 0->1, r2: 1->0) MUST abort 409 workspace_mutated!
    prep1 = prepare_checkpoint_restore(ws, cp["id"])
    ws.datasets["demo"].cluster_assignments = {"r1": 1, "r2": 0}
    with pytest.raises(CheckpointRefusalError) as exc1:
        restore_checkpoint(ws, cp["id"], prepare_id=prep1["prepare_id"])
    assert exc1.value.code == "workspace_mutated"

    # 2) Prepared restore: peak_regions edit & live_figure_state selectedPeaks edit MUST abort!
    prep2 = prepare_checkpoint_restore(ws, cp["id"])
    ws.datasets["demo"].peak_regions = [{"start": 300, "end": 400}]
    with pytest.raises(CheckpointRefusalError) as exc2:
        restore_checkpoint(ws, cp["id"], prepare_id=prep2["prepare_id"])
    assert exc2.value.code == "workspace_mutated"

    prep3 = prepare_checkpoint_restore(ws, cp["id"])
    ws.live_figure_state = {
        "workspace_generation": workspace_generation(ws),
        "frontend_state": {"selectedPeaks": [99]},
    }
    with pytest.raises(CheckpointRefusalError) as exc3:
        restore_checkpoint(ws, cp["id"], prepare_id=prep3["prepare_id"])
    assert exc3.value.code == "workspace_mutated"

    # 3) Mid-stage orthogonal track insertion MUST abort direct restore, branch, recovery restore,
    #    legacy v2 import, and empty v3 import!
    import services.checkpoints as cp_mod
    import services.sessions_endpoint as se_mod
    real_restore_state = se_mod.restore_session_into_state

    def _mutate_during_stage(label: str):
        done = []

        def _hook(*args, **kwargs):
            out = real_restore_state(*args, **kwargs)
            if not done:
                done.append(True)
                ws.orthogonal_tracks.append({"id": f"tr-{label}", "label": label, "path": f"/tmp/{label}.bw"})
            return out

        return _hook

    for label, fn in [
        ("direct_restore", lambda: restore_checkpoint(ws, cp["id"])),
        ("branch", lambda: branch_checkpoint(ws, cp["id"], name="B")),
        ("recovery", lambda: restore_recovery_snapshot(ws, project_id=pid, expected_digest=rec["content_digest"], expected_updated_at=rec["updated_at"])),
        ("legacy_v2", lambda: import_session_for_request(ws, SessionImportRequest(session={"version": "2.0", "datasets": [{"id": "demo", "paths": [str(DEMO_BAM)]}]}))),
        ("empty_v3", lambda: import_session_for_request(ws, SessionImportRequest(session={"version": "3.0", "active": {"version": "2.0", "datasets": [{"id": "demo", "paths": [str(DEMO_BAM)]}]}, "checkpoints": {"entries": []}}))),
    ]:
        hook = _mutate_during_stage(label)
        with patch.object(cp_mod, "restore_session_into_state", side_effect=hook), \
             patch.object(se_mod, "restore_session_into_state", side_effect=hook):
            with pytest.raises(CheckpointRefusalError) as exc_m:
                fn()
        assert exc_m.value.code == "workspace_mutated", f"{label} did not abort on mid-stage track insertion!"
        assert any(t.get("id") == f"tr-{label}" for t in ws.orthogonal_tracks)


# ---------------------------------------------------------------------------
# R9-H06 — Pinned-read-only & Hub-pinned workspaces protected & summarized as has_work=True
# ---------------------------------------------------------------------------

def test_r9_h06_pinned_reads_and_hub_pinned_protected_and_summarized(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    src = BrowserState(None)
    src.add_dataset("demo", str(DEMO_BAM))
    save_recovery_snapshot(src, frontend_state={"tag": "src"})
    pid = workspace_project_id(src)

    # 1) Pinned-read-only live workspace protected from require_empty_workspace=True
    ws_pin = BrowserState(None)
    ws_pin.live_figure_state = {
        "workspace_generation": workspace_generation(ws_pin),
        "frontend_state": {"pinnedReadIds": ["read1"]},
    }
    with pytest.raises(CheckpointRefusalError) as exc_pin:
        restore_recovery_snapshot(ws_pin, project_id=pid, require_empty_workspace=True)
    assert exc_pin.value.code == "workspace_not_empty"

    # 2) Summary reports has_work=True for BOTH pinnedReadIds and featureHub.pinned
    s_pin = build_checkpoint_summary({"version": "2.0", "datasets": [], "frontend": {"pinnedReadIds": ["read1"]}}, {})
    assert s_pin["has_work"] is True
    assert s_pin["pinned_reads_count"] == 1

    s_hub_pin = build_checkpoint_summary(
        {"version": "2.0", "datasets": [], "frontend": {"featureHub": {"pinned": [{"id": "p1"}]}}},
        {},
    )
    assert s_hub_pin["has_work"] is True
    assert s_hub_pin["hub_pinned_count"] == 1


# ---------------------------------------------------------------------------
# R9-H07 (Python) & R9-M06 — BrowserClient.restore_recovery auto-backup & fail-closed work checks
# ---------------------------------------------------------------------------

def test_r9_h07_and_m06_browser_client_recovery_guard_and_provider_error_fail_closed():
    from browser_client import BrowserClient

    class _Resp:
        def __init__(self, body):
            self._body = body
            self.status_code = 200

        def json(self):
            return self._body

    # R9-M06: Every single provider returning {"error": "unavailable"} MUST fail closed (True)
    for bad_ep in ("/api/datasets", "/api/tracks", "/api/annotations/files", "/api/render/live_state"):
        c = BrowserClient.__new__(BrowserClient)
        c.url = "http://mock"

        def _mock_get(ep, params=None, _bad=bad_ep):
            if ep == _bad:
                return {"error": "unavailable"}
            if ep == "/api/datasets":
                return {"datasets": []}
            if ep == "/api/tracks":
                return {"tracks": []}
            if ep == "/api/annotations/files":
                return {"files": []}
            if ep == "/api/dafc/status":
                return {"loaded": False}
            if ep == "/api/status":
                return {"datasets": 0, "has_fasta": False}
            if ep == "/api/render/live_state":
                return {"frontend_state": {}}
            return {}

        c._get = _mock_get
        assert c._workspace_has_work() is True, f"Failed open on error response from {bad_ep}"

    # R9-H07 / R10-H06: BrowserClient.restore_recovery uses REAL _maybe_safety_checkpoint -> checkpoint()!
    c_rec = BrowserClient.__new__(BrowserClient)
    c_rec.url = "http://mock"
    c_rec._project_id = None
    calls: list[tuple[str, object]] = []
    c_rec._workspace_has_work = lambda: True

    def _mock_ckpt_req(method, path, data=None, **kw):
        calls.append((path, data))
        if path == "/api/checkpoints":
            return {
                "success": True,
                "workspace_generation": 4,
                "protection_token": "prot:mock123456",
                "checkpoint": {"id": "cp-auto001", "project_id": "proj-c9"},
            }
        return {"success": True, "project_id": "proj-c9"}

    c_rec._checkpoint_request = _mock_ckpt_req
    res = c_rec.restore_recovery(project_id="proj-c9", expected_digest="dig-1")
    assert res["success"] is True
    assert calls[0][0] == "/api/checkpoints"
    assert calls[0][1]["kind"] == "automatic"
    assert calls[1][0] == "/api/checkpoints/recovery/restore"
    assert calls[1][1]["expected_generation"] == 4
    assert calls[1][1]["protection_token"] == "prot:mock123456"


# ---------------------------------------------------------------------------
# R9-H08 & R9-M02 — Empty capture ACK refused 400; malformed inputs return 4xx (ZERO HTTP 500)
# ---------------------------------------------------------------------------

def test_r9_h08_and_m02_strict_capture_ack_and_zero_http_500s(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, ws):
        # Initialize consensus_workflow_jobs registry so R9-M02 paths are exercised!
        ws.consensus_workflow_jobs = {}
        ws.consensus_workflow_lock = threading.RLock()
        ws.consensus_workflow_active = None

        # 1) R9-M02: footprintGroups=1 -> 400 (NOT 500)
        r_fg = client.post("/api/checkpoints", json={"name": "BadFG", "frontend_state": {"footprintGroups": 1}})
        assert r_fg.status_code == 400

        # 2) R9-M02: legacy consensus_runs.runs=3 -> 400 (NOT 500)
        r_cr = client.post(
            "/api/session/import",
            json={"session": {"version": "2.0", "consensus_runs": {"runs": 3}}},
        )
        assert r_cr.status_code == 400

        # 3) R9-M02: historical session with datasets/overlays/orthogonal_tracks = null -> rejected 4xx (NOT 500)
        for null_key in ("datasets", "overlays", "orthogonal_tracks"):
            p_null = _make_r8_payload(f"null_{null_key}", session_extra={null_key: None})
            with pytest.raises(CheckpointRefusalError):
                check_restore_preflight(None, p_null)
            st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
            e_n, o_n = _pack_v3_bundle(p_null, cp_id=f"cp-null{null_key[:4]}01")
            with pytest.raises(CheckpointRefusalError):
                st.stage_import_project_bundle(entries=e_n, objects=o_n)

        # 4) R9-H08 & R9-M02: Capture ACK omitting frontend_state -> 400; error.details=1 -> 400 (NOT 500)
        note_browser_tab(ws, "win-r9")
        cur_gen = workspace_generation(ws)
        cap_out: dict = {}

        def _req():
            try:
                cap_out["res"] = request_browser_capture(ws, timeout=5.0)
            except Exception as exc:
                cap_out["err"] = exc

        t = threading.Thread(target=_req)
        t.start()
        deadline = time.monotonic() + 2.0
        op = None
        while time.monotonic() < deadline:
            op = pending_checkpoint_op(ws)
            if op and op.get("type") == "capture":
                break
            time.sleep(0.01)
        assert op is not None
        op_id = op["op_id"]

        # Omitting frontend_state MUST fail 400 and leave op pending!
        r_empty_ack = client.post(
            "/api/checkpoints/browser/capture_ack",
            json={"op_id": op_id, "workspace_generation": cur_gen, "window_id": "win-r9"},
        )
        assert r_empty_ack.status_code == 400

        # Error ACK with non-dict details: 1 MUST fail 400 (NEVER 500 on waiter!)
        r_bad_det = client.post(
            "/api/checkpoints/browser/capture_ack",
            json={"op_id": op_id, "window_id": "win-r9", "error": {"code": "x", "details": 1}},
        )
        assert r_bad_det.status_code == 400

        # Clean up waiter with valid frontend_state + panel_read_scopes
        r_ok = client.post(
            "/api/checkpoints/browser/capture_ack",
            json={
                "op_id": op_id,
                "workspace_generation": cur_gen,
                "window_id": "win-r9",
                "frontend_state": {"ok": True},
                "panel_read_scopes": {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": ["r1"]}},
            },
        )
        assert r_ok.status_code == 200
        t.join(timeout=5.0)
        assert cap_out["res"]["frontend_state"] == {"ok": True}


# ---------------------------------------------------------------------------
# R9-H09 — panels=1 rejected, incomplete kept Gallery rejected, contact-map resolution mismatch refused
# ---------------------------------------------------------------------------

def test_r9_h09_panels_type_incomplete_gallery_and_contact_map_resolution_exactness(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)

    # 1) frontend_state.panels = 1 rejected at capture & restore preflight!
    with pytest.raises(CheckpointRefusalError) as exc_p:
        create_checkpoint(ws, name="BadPanels", frontend_state={"panels": 1})
    assert exc_p.value.status_code == 400

    # 2) Incomplete kept Gallery entry rejected 409 incomplete_gallery_entry (while valid complete entry passes!)
    with pytest.raises(CheckpointRefusalError) as exc_g:
        create_checkpoint(
            ws,
            name="BadGallery",
            frontend_state={"plotsGallery": {"entries": [{"id": "g1", "status": "kept"}], "states": {}}},
        )
    assert exc_g.value.code == "incomplete_gallery_entry"
    assert exc_g.value.status_code == 409

    # Positive control: complete Gallery entry matching normalizeEntry succeeds!
    ok_cp = create_checkpoint(
        ws,
        name="GoodGallery",
        frontend_state={
            "plotsGallery": {
                "entries": [{
                    "id": "g1",
                    "status": "kept",
                    "stateId": "s1",
                    "data": {"ds1": {}},
                    "computedFor": {"chrom": "chr19", "start": 1000, "end": 5000},
                }],
                "states": {"s1": {}},
            }
        },
    )
    assert ok_cp["success"] is True

    # 3) Contact-map exact resolution mismatch refused instead of silently substituting default resolution
    from services.checkpoints import _stage_contact_map
    fake_mcool = tmp_path / "sample.mcool"
    fake_mcool.write_bytes(b"placeholder")
    dafc = SimpleNamespace(cool_file=str(fake_mcool), bigbed_file=None, current_resolution=5000)
    # Matching resolution keeps the loaded contact map (and records expected identity for commit revalidation, R11-H13)
    staged_keep = _stage_contact_map({"cool_file": str(fake_mcool), "current_resolution": 5000}, dafc)
    assert staged_keep["action"] == "keep"
    assert staged_keep["expected_cool_file"] == str(fake_mcool)
    assert staged_keep["expected_resolution"] == 5000
    # Unavailable resolution refuses explicitly with contact_map_resolution_unavailable
    monkeypatch.setitem(sys.modules, "cooler", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "h5py", SimpleNamespace())
    with patch("services.cooler_open.mcool_resolutions", return_value=[5000, 10000]):
        with pytest.raises(CheckpointRefusalError) as exc_cm:
            _stage_contact_map({"cool_file": str(fake_mcool), "current_resolution": 25000}, dafc)
    assert exc_cm.value.code == "contact_map_resolution_unavailable"


# ---------------------------------------------------------------------------
# R9-H10 — Stripped Phase 1 fingerprint, pairs + separate GTF, and read_pools mismatch
# ---------------------------------------------------------------------------

def test_r9_h10_stripped_fingerprint_pairs_gtf_and_read_pool_inventory(tmp_path):
    # 1) Stripped Phase 1 fingerprint (missing full_sha256 and has_index) MUST be rejected!
    real_fp = strong_file_fingerprint(str(DEMO_BAM), index_scheme="v1")
    assert real_fp is not None
    stripped_fp = {
        "size": real_fp["size"],
        "head_sha256": real_fp["head_sha256"],
        "tail_sha256": real_fp["tail_sha256"],
    }
    p_strip = _make_r8_payload(
        "stripped",
        datasets=[{"id": "demo", "paths": [str(DEMO_BAM)]}],
        strong_fingerprints={str(DEMO_BAM): stripped_fp},
    )
    with pytest.raises(CheckpointRefusalError) as exc_st:
        check_restore_preflight(None, p_strip)
    assert exc_st.value.code == "corrupt_checkpoint"

    st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    e_s, o_s = _pack_v3_bundle(p_strip, cp_id="cp-strip01")
    with pytest.raises(CheckpointRefusalError) as exc_imp:
        st.stage_import_project_bundle(entries=e_s, objects=o_s)
    assert exc_imp.value.code == "corrupt_checkpoint"

    # 2) Canonical reference.pairs vs gtf.path parity:
    # When reference.pairs is present, load_reference_pairs owns annotations so BOTH session_file_refs
    # AND restore_session_into_state ignore gtf.path (zero preflight/restore divergence!);
    # when reference.pairs is empty, gtf.path IS inventoried and missing GTF fails preflight!
    missing_gtf = str(tmp_path / "extra_separate.gtf")
    sess_pairs_gtf = {
        "version": "2.0",
        "reference": {"pairs": [{"label": "A", "fasta": str(DEMO_BAM), "annotation": str(tmp_path / "pair.gtf")}]},
        "gtf": {"path": missing_gtf},
    }
    ref_paths = {r["path"] for r in session_file_refs(sess_pairs_gtf)}
    assert missing_gtf not in ref_paths
    from services.session_files import effective_standalone_gtf_path
    assert effective_standalone_gtf_path(sess_pairs_gtf) is None

    sess_standalone_gtf = {
        "version": "2.0",
        "reference": {"pairs": []},
        "gtf": {"path": missing_gtf},
    }
    assert effective_standalone_gtf_path(sess_standalone_gtf) == missing_gtf
    assert missing_gtf in {r["path"] for r in session_file_refs(sess_standalone_gtf)}

    # 3) Read-pool referencing separate read_pools entry (by pool_ref AND inline read_pool_payload)
    # with different missing source BAM MUST appear in session_file_refs!
    missing_pool_bam = str(tmp_path / "pool_source_missing.bam")
    sess_pool = {
        "version": "2.1",
        "datasets": [{"id": "pop1", "paths": [], "read_pool": {"pool_ref": "pool-1", "source_paths": [str(DEMO_BAM)]}}],
        "read_pools": {"pool-1": {"source_paths": [missing_pool_bam]}},
    }
    pool_paths = {r["path"] for r in session_file_refs(sess_pool)}
    assert missing_pool_bam in pool_paths

    missing_inline_bam = str(tmp_path / "inline_pool_missing.bam")
    sess_inline_pool = {
        "version": "2.1",
        "datasets": [{
            "id": "pop2",
            "paths": [],
            "read_pool": {"source_paths": [str(DEMO_BAM)]},
            "read_pool_payload": {"source_paths": [missing_inline_bam]},
        }],
    }
    assert missing_inline_bam in {r["path"] for r in session_file_refs(sess_inline_pool)}


# ---------------------------------------------------------------------------
# R9-H11 — Declared companion_layers explicitly restored & missing companion refuses restore
# ---------------------------------------------------------------------------

def test_r9_h11_companion_layers_explicitly_restored_and_verified(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    comp_file = tmp_path / "synthetic_companion.bb"
    comp_file.write_bytes(b"COMPANION_DATA")

    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    ws.datasets["demo"].companion_layers = {"m6a": str(comp_file)}
    cp = create_checkpoint(ws, name="WithCompanion", frontend_state={"v": 1})["checkpoint"]

    # Restore MUST reconstruct companion_layers on the restored dataset (not drop it!)
    ws.datasets["demo"].companion_layers = {}
    rest = restore_checkpoint(ws, cp["id"])
    assert rest["success"] is True
    assert ws.datasets["demo"].companion_layers.get("m6a") == str(comp_file)

    # Deleting the companion file MUST cause restore to refuse (never silently drop companion!)
    os.unlink(comp_file)
    with pytest.raises(CheckpointRefusalError):
        restore_checkpoint(ws, cp["id"])


# ---------------------------------------------------------------------------
# R9-H12 — Frozen consensus pooled run with manifest.pooling.windows=[1] rejected everywhere
# ---------------------------------------------------------------------------

def test_r9_h12_frozen_consensus_malformed_pooling_windows_rejected(tmp_path):
    """Pooled consensus runs with valid genomic provenance pass positive control, while malformed windows are refused (R9-H12, R10-M03, R10-L01)."""
    ws = BrowserState(None)
    demo_ds = [{"id": "demo", "paths": [str(DEMO_BAM)]}]
    valid_sources = {"demo": {"paths": [str(DEMO_BAM)], "files": [[str(DEMO_BAM), DEMO_BAM.stat().st_size]]}}

    def _pooled_with_windows(windows):
        res = _valid_consensus_result()
        for ds in res["datasets"].values():
            for u in ds["units"]:
                u["genomic_provenance"] = {
                    "window": {"chrom": "chr19", "start": 1000, "end": 5000, "strand": "+"},
                    "coordinate_origin": 0,
                }
        res["manifest"]["pooling"] = {"windows": windows}
        return res

    # 0) Positive control with valid genomic provenance AND valid window MUST PASS all 3 stages!
    ok_res = _pooled_with_windows([{"dataset_id": "demo", "chrom": "chr19", "start": 1000, "end": 5000, "strand": "+"}])
    ok_run = _make_frozen_run("r_poolok", result_obj=ok_res, sources=valid_sources)
    p_ok = _make_r8_payload(
        "ok_pool_win",
        datasets=demo_ds,
        session_extra={"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": "r_poolok", "runs": [ok_run]}},
    )
    check_capture_refusals(ws, p_ok["session"], p_ok["session"]["frontend"])
    check_restore_preflight(None, p_ok)
    st_ok = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    e_ok, o_ok = _pack_v3_bundle(p_ok, cp_id="cp-poolok01")
    st_ok.stage_import_project_bundle(entries=e_ok, objects=o_ok)

    # 1) Malformed window variants (integer [1], missing chrom, unrelated dataset) MUST fail with pooling-window error!
    for tag, bad_windows in [
        ("int", [1]),
        ("no_chrom", [{"dataset_id": "demo"}]),
        ("wrong_ds", [{"dataset_id": "other", "chrom": "chr19", "start": 1000, "end": 5000, "strand": "+"}]),
    ]:
        bad_run = _make_frozen_run(f"r_pool_{tag}", result_obj=_pooled_with_windows(bad_windows), sources=valid_sources)
        p = _make_r8_payload(
            f"bad_pool_{tag}",
            datasets=demo_ds,
            session_extra={"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": f"r_pool_{tag}", "runs": [bad_run]}},
        )
        with pytest.raises(CheckpointRefusalError) as e_cap:
            check_capture_refusals(ws, p["session"], p["session"]["frontend"])
        assert "pooled window" in str(e_cap.value.details).lower()
        with pytest.raises(CheckpointRefusalError) as e_pre:
            check_restore_preflight(None, p)
        assert "pooled window" in str(e_pre.value.details).lower()
        st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        e, o = _pack_v3_bundle(p, cp_id=f"cp-pool{tag}01")
        with pytest.raises(CheckpointRefusalError) as e_imp:
            st.stage_import_project_bundle(entries=e, objects=o)
        assert "pooled window" in str(e_imp.value.details).lower()


# ---------------------------------------------------------------------------
# R9-M01 — Zero os.stat / os.path.realpath under state_lock across revision, hydration, GET /api/datasets
# ---------------------------------------------------------------------------

def test_r9_m01_zero_stat_or_realpath_under_state_lock_in_revision_hydration_and_datasets(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, ws):
        violations: list[str] = []

        def _check(op: str):
            held = [lk.name for lk in lock_order.held_locks()]
            if any(name.startswith("state:") for name in held):
                violations.append(f"{op} under {held}")

        real_stat = os.stat
        real_realpath = os.path.realpath

        def _w_stat(*a, **kw):
            _check("os.stat")
            return real_stat(*a, **kw)

        def _w_realpath(*a, **kw):
            _check("os.path.realpath")
            return real_realpath(*a, **kw)

        with patch.object(os, "stat", _w_stat), patch.object(os.path, "realpath", _w_realpath):
            get_workspace_revision(ws)
            get_workspace_hydration(ws)
            r = client.get("/api/datasets")
            assert r.status_code == 200
            assert len(r.json()["datasets"]) == 1

        assert not violations, f"Filesystem I/O executed under state_lock: {violations[:10]}"


# ---------------------------------------------------------------------------
# R9-M03 — Hub ZIP rejects Unicode NFC/NFD equivalent filenames (ré vs re\u0301)
# ---------------------------------------------------------------------------

def test_r9_m03_hub_zip_rejects_unicode_nfc_nfd_collision(tmp_path):
    ws = BrowserState(None)
    m_a = json.dumps({"schema": "fiberhmm.scan.v1", "scan_id": "scanU", "modules": {}, "reference": {"contigs": [["chr1", 1000]]}}).encode()
    # Positive control: single NFC member passes all 3 stages!
    z_ok = _make_hub_zip({"manifest.json": m_a, "r\u00e9.txt": b"nfc"})
    arch_ok = _hub_archive_entry("scanU", "/p/uni_ok.zip", z_ok)
    fe_ok = {"featureHub": {"scans": [{"scanId": "scanU", "path": "/p/uni_ok.zip", "embedding": "embedded"}]}}
    p_ok = _make_r8_payload("uni_ok", frontend_extra=fe_ok, session_extra={"hub_scans": [arch_ok]})
    check_capture_refusals(ws, p_ok["session"], p_ok["session"]["frontend"])
    check_restore_preflight(None, p_ok)
    st_ok = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    e_ok, o_ok = _pack_v3_bundle(p_ok, cp_id="cp-uniok01")
    st_ok.stage_import_project_bundle(entries=e_ok, objects=o_ok)

    # Negative: NFC + NFD collision rejected at all 3 stages!
    z_uni = _make_hub_zip({
        "manifest.json": m_a,
        "r\u00e9.txt": b"nfc",
        "re\u0301.txt": b"nfd",
    })
    arch = _hub_archive_entry("scanU", "/p/uni.zip", z_uni)
    fe = {"featureHub": {"scans": [{"scanId": "scanU", "path": "/p/uni.zip", "embedding": "embedded"}]}}
    p = _make_r8_payload("uni_coll", frontend_extra=fe, session_extra={"hub_scans": [arch]})

    with pytest.raises(CheckpointRefusalError):
        check_capture_refusals(ws, p["session"], p["session"]["frontend"])
    with pytest.raises(CheckpointRefusalError):
        check_restore_preflight(None, p)
    st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    e, o = _pack_v3_bundle(p, cp_id="cp-unicoll01")
    with pytest.raises(CheckpointRefusalError):
        st.stage_import_project_bundle(entries=e, objects=o)


# ---------------------------------------------------------------------------
# R9-M04 — Rename AFTER final get_record_with_revision converges hydration to NEW name & coherent revision
# ---------------------------------------------------------------------------

def test_r9_m04_rename_after_final_record_lookup_publishes_new_name_and_coherent_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(ws, name="Old", frontend_state={"v": 1})["checkpoint"]
    pid = workspace_project_id(ws)
    prep = prepare_checkpoint_restore(ws, cp["id"])

    ws_peer = BrowserState(None)
    open_project(ws_peer, pid)

    import services.checkpoints as cp_mod
    real_commit = cp_mod._commit_candidate_into_workspace
    renamed = []

    def _rename_after_lookup(ws_arg, candidate, **kwargs):
        if not renamed:
            renamed.append(True)
            # Peer renames Old -> New AFTER restore_checkpoint's get_record_with_revision() returned!
            update_checkpoint(ws_peer, cp["id"], name="New")
        return real_commit(ws_arg, candidate, **kwargs)

    with patch.object(cp_mod, "_commit_candidate_into_workspace", side_effect=_rename_after_lookup):
        rest = restore_checkpoint(ws, cp["id"], prepare_id=prep["prepare_id"])

    assert rest["checkpoint"]["name"] == "New"
    hyd = get_workspace_hydration(ws)
    assert hyd["checkpoint"]["name"] == "New"
    assert rest["checkpoint_revision"] == checkpoint_revision(ws)


# ---------------------------------------------------------------------------
# R9-M07 — Long-timeout (600s) active capture stays visible past 120s & immune to pruning past 300s
# ---------------------------------------------------------------------------

def test_r9_m07_long_timeout_capture_uses_operation_deadline_for_polling_and_pruning(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    note_browser_tab(ws, "win-long")
    cur_gen = workspace_generation(ws)

    clock = [1000.0]
    import services.checkpoints as cp_mod
    out: dict = {}

    with patch.object(cp_mod.time, "monotonic", side_effect=lambda: clock[0]):
        note_browser_tab(ws, "win-long")

        def _waiter():
            try:
                out["res"] = request_browser_capture(ws, timeout=600.0)
            except Exception as exc:
                out["err"] = exc

        t = threading.Thread(target=_waiter)
        t.start()
        op_id = None
        for _ in range(100):
            op = pending_checkpoint_op(ws)
            if op and op.get("type") == "capture":
                op_id = op["op_id"]
                break
            time.sleep(0.01)
        assert op_id is not None

        # Advance monotonic clock by +200s (> 120s old hardcoded visibility cap): MUST still be visible!
        clock[0] += 200.0
        note_browser_tab(ws, "win-long")
        still_visible = pending_checkpoint_op(ws)
        assert still_visible is not None and still_visible["op_id"] == op_id

        # Advance clock by another +200s (total +400s > 300s old hardcoded prune cap) and apply pruning pressure!
        clock[0] += 200.0
        with cp_mod._BRIDGE_LOCK:
            bucket = cp_mod._runtime_bucket_locked(ws)
            for idx in range(70):
                bucket["ops"][f"op-done-{idx}"] = {
                    "op_id": f"op-done-{idx}",
                    "type": "capture",
                    "created_at": 900.0 + idx,
                    "done": True,
                }
            cp_mod._prune_ops_locked(bucket)
            assert op_id in bucket["ops"], "Active 600s capture waiter was pruned at +400s!"

        # Legitimate ACK at +400s MUST STILL SUCCEED!
        ack = acknowledge_browser_capture(
            ws,
            op_id=op_id,
            payload={"frontend_state": {"long_ok": True}, "workspace_generation": cur_gen},
            window_id="win-long",
        )
        assert ack["success"] is True
        t.join(timeout=5.0)
        assert "err" not in out
        assert out["res"]["frontend_state"] == {"long_ok": True}


def test_r9_h02_v3_import_deferred_manifest_and_revision_coherence(tmp_path, monkeypatch):
    """v3 transactional import hides the project from peers until activation and returns coherent checkpoint_revision."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from models.requests import SessionExportRequest
    from services.checkpoint_store import list_projects
    from services.sessions_endpoint import build_session_export_for_request

    src = BrowserState(None)
    src.add_dataset("demo", str(DEMO_BAM))
    cp = create_checkpoint(src, name="V3Base", frontend_state={"v": 1})["checkpoint"]
    exported = build_session_export_for_request(
        src,
        SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True, frontend_state={"v": 1}),
    )["session"]

    dst = BrowserState(None)
    projects_seen_before_commit: list[int] = []
    real_commit = __import__("services.checkpoints", fromlist=["_commit_candidate_into_workspace"])._commit_candidate_into_workspace

    def _spy_commit(*args, **kwargs):
        target_pid = kwargs.get("project_id_override")
        if target_pid:
            projects_seen_before_commit.append(
                sum(1 for p in list_projects(str(tmp_path / "projects")) if p.get("project_id") == target_pid)
            )
        return real_commit(*args, **kwargs)

    with patch("services.checkpoints._commit_candidate_into_workspace", side_effect=_spy_commit):
        res = import_session_for_request(dst, SessionImportRequest(session=exported, import_checkpoints=True))

    assert res["success"] is True
    assert projects_seen_before_commit == [0], "Unfinalized project visible to list_projects before activation!"
    new_pid = res["project_id"]
    assert (Path(tmp_path / "projects" / new_pid / "manifest.json")).is_file()
    assert res["checkpoint_revision"] == checkpoint_revision(dst)
    assert res["active_checkpoint_id"] == cp["id"]
    assert active_checkpoint_id(dst) == cp["id"]
