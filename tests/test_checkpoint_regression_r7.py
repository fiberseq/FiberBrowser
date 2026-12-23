"""Automated regression suite covering ALL backend findings from Round 7 audit:
H01 (complete protectable-work check for require_empty_workspace: reference + selectedFeatures),
H02 (operation-exclusive protection ownership, epoch-scoped cleanup, validate all explicit tokens),
H04 (panel key reuse with different _genome_context rejected 409),
H06 (recovery hydration preserves restore_source & synthetic recovery record with active_checkpoint_id=T),
H07 (ZIP canonical collision & non-manifest CRC, duplicate frontend refs, active v3 missing archive),
H08 (frozen consensus source files/sizes, unhashable scored_units, reserved manifest.region keys),
H09 (refill.working_count, read_settings=[1], dangling panel_read_scopes, malformed included_ids),
H10 (malformed legacy v2 import refuses 400 without clearing tracks or leaving ops unretired),
H11 (capture ACK requires explicit workspace_generation & window_id),
M01 (ZERO state_lock held across disk I/O / CheckpointStore mutations & exports),
M02 (malformed capture & v3 historical inputs return 4xx, zero HTTP 500),
M03 (Phase 1 legacy companion index fingerprint compatible with both .bai and .csi),
M04 (replacement clears obsolete viewport & resets layout; v2 live_state_summary safe),
M05 (expiry pruning advances shared project revision & reconciles active_checkpoint_id),
M06 (prepared commit publishes renamed record metadata),
M10 (BrowserClient contact-map probe fails closed on transient errors),
M11 (concurrent browser captures queue in FIFO order without overwriting),
L01 (superseded op status consistent between waiter & op_status endpoint).
"""
from __future__ import annotations

import asyncio
import base64
import copy
import gzip
import hashlib
import io
import json
import os
import shutil
import sys
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "browser"))
sys.path.insert(0, str(ROOT))

from models.requests import SessionExportRequest, SessionImportRequest
from services import lock_order
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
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
    get_checkpoint_op_status,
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
    wait_for_restore_ack,
)
from services.consensus_workflow import SESSION_RUNS_SCHEMA, _run_payload_digest
from services.figure_render import live_state_summary
from services.genome_loading import state_lock
from services.panel_genomes import genome_view
from services.session_files import verify_strong_fingerprints
from services.sessions_endpoint import import_session_for_request
from services.workspace_generation import (
    active_checkpoint_id,
    set_active_checkpoint_id,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState
from tests.test_checkpoint_regression_r2 import _client_on
from tests.test_checkpoints import DEMO_BAM, state_client

TS = datetime.now(timezone.utc).isoformat()


def _make_payload(
    tag: str,
    *,
    datasets: list[dict] | None = None,
    clustering: dict | None = None,
    frontend_extra: dict | None = None,
    session_extra: dict | None = None,
    panel_read_scopes: dict | None = None,
) -> dict:
    frontend = {"tag": tag, **(frontend_extra or {})}
    session = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
        "datasets": datasets if datasets is not None else [],
        "clustering": clustering if clustering is not None else {},
        "frontend": frontend,
        "read_settings": {"quality_filters": [], "revision": 1},
        **(session_extra or {}),
    }
    payload = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": session,
        "read_settings": {"quality_filters": [], "revision": 1},
        "panel_read_scopes": panel_read_scopes if panel_read_scopes is not None else {},
        "strong_fingerprints": {},
        "external_scan_digests": {},
        "capture_mode": "headless",
        "workspace_view": {"view": "browser", "plotsTab": "plot"},
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    return payload


def _pack_v3_bundle(payload: dict, *, cp_id: str = "cp-r7bundle01") -> tuple[list[dict], dict[str, str]]:
    raw = canonical_json_bytes(payload)
    digest = sha256_hex(raw)
    gz = gzip.compress(raw)
    entry = {
        "id": cp_id,
        "name": "Embedded",
        "kind": "manual",
        "pinned": False,
        "created_at": TS,
        "updated_at": TS,
        "state_ref": digest,
        "object_refs": [digest],
        "content_digest": payload["content_digest"],
        "summary": {},
    }
    return [entry], {digest: base64.b64encode(gz).decode("ascii")}


def _valid_consensus_result() -> dict:
    return {
        "manifest": {
            "mode": "consensus",
            "parameters": {},
            "region": {"chrom": "chr19", "start": 47514500, "end": 47518500},
            "datasets": [{"dataset_id": "demo", "chemistry": "DddA"}],
        },
        "cross": {"status": "skipped", "edges": []},
        "datasets": {
            "demo": {
                "units": [{"unit_id": "u1", "read_name": "r1", "strand": "CT", "native_intervals": [[47515000, 47515050]]}],
                "sr": {"status": "skipped", "records": []},
                "cr": {"status": "empty", "catalog": [], "records": []},
                "rescue": {"status": "skipped", "records": []},
                "split": {"status": "skipped", "records": []},
            }
        },
    }


def _make_frozen_run(job_id: str, *, result_obj: dict, sources: dict, scored_units: object | None = None) -> dict:
    payload_obj: dict = {"result": result_obj, "message": "frozen"}
    if scored_units is not None:
        payload_obj["scored_units"] = scored_units
    raw_json = json.dumps(payload_obj).encode("utf-8")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(raw_json)
    return {
        "job_id": job_id,
        "digest": _run_payload_digest(payload_obj),
        "sources": sources,
        "payload_gz_b64": base64.b64encode(buf.getvalue()).decode("ascii"),
    }


# ---------------------------------------------------------------------------
# H01: require_empty_workspace protects reference-only & selectedFeatures-only work
# ---------------------------------------------------------------------------

def test_r7_h01_require_empty_workspace_protects_reference_and_frontend_work(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, state):
        create_checkpoint(state, name="Seed")
        pid = workspace_project_id(state)
        saved = save_recovery_snapshot(state)["recovery"]
        gen = workspace_generation(state)

        # 1) Reference-only work (fasta_path / current_genome) at gen 1 -> MUST refuse 409!
        state.fasta_path = "/tmp/fake_ref.fa"
        state.current_genome = "hg38"
        r_ref = client.post(
            "/api/checkpoints/recovery/restore",
            headers={"X-FiberBrowser-Project-Id": pid},
            json={
                "project_id": pid,
                "expected_generation": gen,
                "expected_digest": saved["content_digest"],
                "expected_updated_at": saved["updated_at"],
                "require_empty_workspace": True,
            },
        )
        assert r_ref.status_code == 409
        assert r_ref.json()["code"] == "workspace_not_empty"

        # 2) Clear reference, add selectedFeatures-only live_figure_state at gen 1 -> MUST refuse 409!
        state.fasta_path = None
        state.current_genome = None
        state.live_figure_state = {
            "workspace_generation": gen,
            "viewport": {"chrom": "chr19", "start": 1, "end": 100},
            "frontend_state": {"selectedFeatures": [{"id": "f1", "chrom": "chr19", "start": 10, "end": 20}]},
        }
        r_fe = client.post(
            "/api/checkpoints/recovery/restore",
            headers={"X-FiberBrowser-Project-Id": pid},
            json={
                "project_id": pid,
                "expected_generation": gen,
                "expected_digest": saved["content_digest"],
                "expected_updated_at": saved["updated_at"],
                "require_empty_workspace": True,
            },
        )
        assert r_fe.status_code == 409
        assert r_fe.json()["code"] == "workspace_not_empty"


# ---------------------------------------------------------------------------
# H02: Exclusive op protection ownership, epoch-scoped cleanup, validate all explicit tokens
# ---------------------------------------------------------------------------

def test_r7_h02_exclusive_protection_ownership_epoch_cleanup_and_explicit_token_validation(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, ws):
        target = create_checkpoint(ws, name="T")["checkpoint"]
        pid_a = workspace_project_id(ws)

        # Schedule 1: Concurrent branch with same protection token + invalid name MUST NOT release restore's protection!
        s1 = create_checkpoint(
            ws, name="Safety1", kind="automatic", reason="before_restore",
            protect_checkpoint_id=target["id"],
        )
        tok1 = s1["protection_token"]
        b1_id = s1["checkpoint"]["id"]

        orig_stage = __import__("services.checkpoints", fromlist=["restore_session_into_state"]).restore_session_into_state
        mid_restore_obs = {}

        def _pause_and_branch(*args, **kwargs):
            if "ran" not in mid_restore_obs:
                mid_restore_obs["ran"] = True
                # Competing branch with invalid name (>500 chars) & same token MUST fail without releasing tok1!
                with pytest.raises(CheckpointRefusalError):
                    branch_checkpoint(ws, target["id"], name="x" * 600, protection_token=tok1)
                # Competing branch with valid name & same token MUST fail with reservation_in_use!
                with pytest.raises(CheckpointRefusalError) as exc_in_use:
                    branch_checkpoint(ws, target["id"], name="Compete", protection_token=tok1)
                mid_restore_obs["in_use_code"] = exc_in_use.value.code
                # Backup b1 MUST STILL BE PROTECTED while first restore is paused!
                with pytest.raises(CheckpointRefusalError) as exc_del:
                    delete_checkpoint(ws, b1_id)
                mid_restore_obs["del_code"] = exc_del.value.code
            return orig_stage(*args, **kwargs)

        with patch("services.checkpoints.restore_session_into_state", side_effect=_pause_and_branch):
            res1 = restore_checkpoint(ws, target["id"], protection_token=tok1)
        assert res1["success"] is True
        assert mid_restore_obs["in_use_code"] == "reservation_in_use"
        assert mid_restore_obs["del_code"] == "checkpoint_target_reserved"

        # Schedule 2: Delayed A->B cleanup from epoch 1 CANNOT release a fresh epoch-3 token created on A!
        pid_b = new_project_id()
        CheckpointStore(pid_b).save_checkpoint(name="B", kind="manual", payload=_make_payload("b"), summary={}, created_at=TS)

        s_old = create_checkpoint(ws, name="OldA", kind="automatic", reason="before_restore", protect_checkpoint_id=target["id"])
        assert s_old["protection_token"]
        orig_rel_ws = __import__("services.checkpoints", fromlist=["_release_workspace_protection_tokens"])._release_workspace_protection_tokens
        delayed_cleanup = {}

        def _capture_delayed_release(w, **kw):
            delayed_cleanup["fn"] = lambda: orig_rel_ws(w, **kw)

        with patch("services.checkpoints._release_workspace_protection_tokens", side_effect=_capture_delayed_release):
            open_project(ws, pid_b)
        open_project(ws, pid_a)
        s_new = create_checkpoint(ws, name="NewA", kind="automatic", reason="before_restore", protect_checkpoint_id=target["id"])
        b_new_id = s_new["checkpoint"]["id"]

        # Fire delayed A->B cleanup from old epoch -> MUST NOT release s_new from new epoch!
        delayed_cleanup["fn"]()
        with pytest.raises(CheckpointRefusalError) as exc_still_prot:
            delete_checkpoint(ws, b_new_id)
        assert exc_still_prot.value.code == "checkpoint_target_reserved"

        # Schedule 3: Prepared restore with bound token + DIFFERENT expired explicit token MUST FAIL CLOSED!
        prep = prepare_checkpoint_restore(ws, target["id"], protection_token=s_new["protection_token"])
        with pytest.raises(CheckpointRefusalError) as exc_bad_tok:
            restore_checkpoint(ws, target["id"], prepare_id=prep["prepare_id"], protection_token="prot:expiredInvalidTok")
        assert exc_bad_tok.value.code == "reservation_expired"


# ---------------------------------------------------------------------------
# H04: Reusing the SAME panel key with a replaced _genome_context refuses v2 & v3 export 409
# ---------------------------------------------------------------------------

def test_r7_h04_reused_panel_key_with_replaced_context_refused_409(standalone_app, tmp_path, monkeypatch):
    from routers.sessions import export_session

    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, state):
        ctx_old = BrowserState(None)
        state.genome_contexts = {"custom:p": ctx_old}
        stale_view = genome_view(state, "custom:p")

        # Replace panel context under the EXACT SAME key "custom:p"!
        ctx_new = BrowserState(None)
        state.genome_contexts = {"custom:p": ctx_new}

        prev_check = lock_order.CHECK
        lock_order.CHECK = True
        try:
            for include_ckpts in (False, True):
                resp = asyncio.run(export_session(
                    SessionExportRequest(chrom="chr1", start=0, end=100, include_checkpoints=include_ckpts),
                    state=stale_view,
                    dafc_state=None,
                ))
                assert resp.status_code == 409
                assert json.loads(resp.body)["code"] == "workspace_replaced"
        finally:
            lock_order.CHECK = prev_check


# ---------------------------------------------------------------------------
# H06: Recovery hydration preserves restore_source & synthetic recovery record alongside active_checkpoint_id=T
# ---------------------------------------------------------------------------

def test_r7_h06_recovery_hydration_preserves_recovery_identity_with_active_checkpoint(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, state):
        cp_t = create_checkpoint(state, name="Checkpoint T")["checkpoint"]
        assert active_checkpoint_id(state) == cp_t["id"]
        rec = save_recovery_snapshot(state, frontend_extra=None, frontend_state={"unsaved": True})["recovery"] if False else save_recovery_snapshot(state, frontend_state={"unsaved": True})["recovery"]
        assert rec["active_checkpoint_id"] == cp_t["id"]

        rest = restore_recovery_snapshot(state)
        assert rest["active_checkpoint_id"] == cp_t["id"]
        assert rest["restore_source"]["kind"] == "recovery"
        assert rest["restore_source"]["content_digest"] == rec["content_digest"]

        # Second tab fetching /api/workspace/hydration MUST still see recovery identity (not replaced by T)!
        hyd = get_workspace_hydration(state)
        assert hyd["active_checkpoint_id"] == cp_t["id"]
        assert hyd["restore_source"]["kind"] == "recovery"
        assert hyd["restore_source"]["content_digest"] == rec["content_digest"]
        assert hyd["checkpoint"]["kind"] == "recovery"


# ---------------------------------------------------------------------------
# H07: Hub ZIP canonical collision, non-manifest CRC, duplicate frontend refs, active v3 missing archive
# ---------------------------------------------------------------------------

def test_r7_h07_hub_archive_canonical_collision_crc_duplicates_and_active_v3(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    manifest = {"schema": "fiberhmm.scan.v1", "scan_id": "s1", "modules": {}, "reference": {"contigs": [["chr1", 1000]]}}

    # 1) Canonical collision: manifest.json AND ./manifest.json
    buf_col = io.BytesIO()
    with zipfile.ZipFile(buf_col, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("./manifest.json", json.dumps({**manifest, "scan_id": "evil"}))
    raw_col = buf_col.getvalue()
    arch_col = {"scanId": "s1", "path": "/p/s1", "size": len(raw_col), "sha256": sha256_hex(raw_col), "archive": base64.b64encode(raw_col).decode("ascii")}

    # 2) Corrupt non-manifest member CRC with recomputed outer SHA-256
    buf_crc = io.BytesIO()
    with zipfile.ZipFile(buf_crc, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("extra.txt", b"HELLOWORLD")
    raw_crc = bytearray(buf_crc.getvalue())
    idx = raw_crc.find(b"HELLOWORLD")
    assert idx > 0
    raw_crc[idx] ^= 0xFF
    raw_crc_bytes = bytes(raw_crc)
    arch_crc = {"scanId": "s1", "path": "/p/s1", "size": len(raw_crc_bytes), "sha256": sha256_hex(raw_crc_bytes), "archive": base64.b64encode(raw_crc_bytes).decode("ascii")}

    # 3) Valid archive referenced twice by duplicate frontend refs
    buf_ok = io.BytesIO()
    with zipfile.ZipFile(buf_ok, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
    raw_ok = buf_ok.getvalue()
    arch_ok = {"scanId": "s1", "path": "/p/s1", "size": len(raw_ok), "sha256": sha256_hex(raw_ok), "archive": base64.b64encode(raw_ok).decode("ascii")}

    for label, sess_extra, fe_extra in (
        ("canonical_collision", {"hub_scans": [arch_col]}, {"featureHub": {"scans": [{"scanId": "s1", "path": "/p/s1", "embedding": "embedded"}]}}),
        ("corrupt_member_crc", {"hub_scans": [arch_crc]}, {"featureHub": {"scans": [{"scanId": "s1", "path": "/p/s1", "embedding": "embedded"}]}}),
        ("dup_frontend_refs", {"hub_scans": [arch_ok]}, {"featureHub": {"scans": [
            {"scanId": "s1", "path": "/p/s1", "embedding": "embedded"},
            {"scanId": "s1", "path": "/p/s1", "embedding": "embedded"},
        ]}}),
    ):
        payload = _make_payload(label, session_extra=sess_extra, frontend_extra=fe_extra)
        with pytest.raises(CheckpointRefusalError) as c_exc:
            check_capture_refusals(ws, payload["session"], payload["session"]["frontend"])
        assert c_exc.value.code == "unsupported_unembedded_hub_scan", label

        st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        entries, objects = _pack_v3_bundle(payload, cp_id=f"cp-{label[:10]}")
        with pytest.raises(CheckpointRefusalError) as i_exc:
            st.stage_import_project_bundle(entries=entries, objects=objects)
        assert i_exc.value.code == "unsupported_unembedded_hub_scan", label

        with pytest.raises(CheckpointRefusalError) as p_exc:
            check_restore_preflight(ws, payload)
        assert p_exc.value.code == "unsupported_unembedded_hub_scan", label

    # 4) Active v3 session declaring embedded scan WITHOUT archive -> MUST refuse 400!
    with state_client(standalone_app, {}) as (client, _state):
        resp = client.post("/api/session/import", json={
            "session": {
                "version": "3.0",
                "active": {
                    "version": "2.0",
                    "datasets": [],
                    "frontend": {"featureHub": {"scans": [{"scanId": "s1", "path": "/p/s1", "embedding": "embedded"}]}},
                },
            },
        })
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# H08: Frozen consensus validation parity (mismatched size/file, unhashable scored_units, reserved region kwargs)
# ---------------------------------------------------------------------------

def test_r7_h08_frozen_consensus_installation_parity(tmp_path):
    ws = BrowserState(None)
    demo_ds = [{"id": "demo", "paths": [str(DEMO_BAM)]}]
    real_size = DEMO_BAM.stat().st_size

    bad_size = _make_frozen_run(
        "r_size",
        result_obj=_valid_consensus_result(),
        sources={"demo": {"paths": [str(DEMO_BAM)], "files": [[str(DEMO_BAM), real_size + 1]]}},
    )
    bad_extra_file = _make_frozen_run(
        "r_extra",
        result_obj=_valid_consensus_result(),
        sources={"demo": {"paths": [str(DEMO_BAM)], "files": [[str(DEMO_BAM), real_size], ["/unrelated/f.bam", 10]]}},
    )
    bad_scored = _make_frozen_run(
        "r_scored",
        result_obj=_valid_consensus_result(),
        sources={"demo": {"paths": [str(DEMO_BAM)], "files": [[str(DEMO_BAM), real_size]]}},
        scored_units={"demo": {"C1": [{}]}},
    )
    bad_region_res = _valid_consensus_result()
    bad_region_res["manifest"]["region"]["parameters"] = {}
    bad_region = _make_frozen_run(
        "r_region",
        result_obj=bad_region_res,
        sources={"demo": {"paths": [str(DEMO_BAM)], "files": [[str(DEMO_BAM), real_size]]}},
    )

    for label, run in (
        ("bad_size", bad_size),
        ("bad_extra_file", bad_extra_file),
        ("bad_scored", bad_scored),
        ("bad_region", bad_region),
    ):
        payload = _make_payload(
            label,
            datasets=demo_ds,
            session_extra={"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": run["job_id"], "runs": [run]}},
        )
        with pytest.raises(CheckpointRefusalError) as c_exc:
            check_capture_refusals(ws, payload["session"], payload["session"]["frontend"])
        assert c_exc.value.code == "incomplete_consensus_export", label

        st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        entries, objects = _pack_v3_bundle(payload, cp_id=f"cp-{label[:10]}")
        with pytest.raises(CheckpointRefusalError) as i_exc:
            st.stage_import_project_bundle(entries=entries, objects=objects)
        assert i_exc.value.code == "incomplete_consensus_export", label

        with pytest.raises(CheckpointRefusalError) as p_exc:
            check_restore_preflight(ws, payload)
        assert p_exc.value.code == "incomplete_consensus_export", label


# ---------------------------------------------------------------------------
# H09 & M02: Strict validation for refill.working_count, read_settings, panel_read_scopes, malformed HTTP inputs
# ---------------------------------------------------------------------------

def test_r7_h09_and_m02_strict_validation_and_zero_http_500(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        # M02: Malformed checkpoint capture HTTP requests return 4xx, NEVER 500!
        for body in (
            {"name": "bad1", "frontend_state": {"featureHub": {"scans": [42]}}},
            {"name": "bad2", "frontend_state": {"featureHub": {"scans": [{"scanId": "s", "path": []}]}}},
            {"name": "bad3", "panel_read_scopes": {"demo": {"dataset_id": "demo", "start": "oops"}}},
            {"name": "bad4", "panel_read_scopes": {"gone": {"dataset_id": "gone", "start": 1, "end": 10}}},
            {"name": "bad5", "panel_read_scopes": {"demo": {"dataset_id": "demo", "included_ids": "not-a-list"}}},
        ):
            r = client.post("/api/checkpoints", json=body)
            assert r.status_code in (400, 409), f"body={body} returned {r.status_code}: {r.text}"

        # H09 & M02: Malformed v3 historical checkpoints return 4xx (NEVER 500) AND fail preflight!
        demo_ds = [{"id": "demo", "paths": [str(DEMO_BAM)]}]
        bad_payloads = [
            ("refill_wc", _make_payload("wc", datasets=demo_ds, clustering={"demo": {"assignments": {"r1": 0}, "refill": {"working_count": "xyz"}}})),
            ("read_set_list", _make_payload("rs", datasets=demo_ds, session_extra={"read_settings": [1]})),
            ("scope_gone", _make_payload("sg", datasets=demo_ds, panel_read_scopes={"gone": {"dataset_id": "gone", "start": 1, "end": 10}})),
            ("scope_bad_inc", _make_payload("si", datasets=demo_ds, panel_read_scopes={"demo": {"dataset_id": "demo", "included_ids": "bad"}})),
            ("paths_int", _make_payload("pi", datasets=[{"id": "demo", "paths": 7}])),
            ("ref_pairs_int", _make_payload("rp", datasets=[], session_extra={"reference": {"pairs": 8}})),
            ("tracks_int", _make_payload("ti", datasets=[], session_extra={"tracks": 7})),
        ]
        for label, payload in bad_payloads:
            entries, objects = _pack_v3_bundle(payload, cp_id=f"cp-{label[:10]}")
            resp = client.post("/api/session/import", json={
                "session": {
                    "version": "3.0",
                    "active": {"version": "2.0", "viewport": {"chrom": "chr19", "start": 1, "end": 100}, "datasets": []},
                    "checkpoints": {"entries": entries},
                    "objects": objects,
                    "thumbnails": {},
                },
                "import_checkpoints": True,
            })
            assert resp.status_code in (400, 409), f"{label}: {resp.status_code} {resp.text}"
            with pytest.raises(CheckpointRefusalError):
                check_restore_preflight(state, payload)


# ---------------------------------------------------------------------------
# H10 & M04: Malformed legacy v2 import leaves live tracks intact; replacement clears viewport & layout
# ---------------------------------------------------------------------------

def test_r7_h10_and_m04_atomic_legacy_v2_and_viewport_live_state_reset(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        state.orthogonal_tracks.append({"id": "t1", "path": "/tmp/t1.bed", "label": "Track1", "format": "bed"})
        state._current_chrom, state._current_start, state._current_end = "chr19", 30, 45
        state.live_figure_state = {
            "viewport": {"chrom": "chr19", "start": 30, "end": 45},
            "frontend_state": {"old": True},
            "layout": {"width": 999, "height": 888},
            "workspace_generation": 1,
            "updated_at": time.time(),
        }
        gen_before = workspace_generation(state)

        # H10: Malformed legacy v2 imports return 400 and NEVER destroy existing orthogonal track!
        for bad_sess in (
            {"version": "2.0", "datasets": [], "clustering": [1]},
            {"version": "2.0", "datasets": [], "viewport": [1]},
            {"version": "2.0", "datasets": [], "read_settings": [1]},
        ):
            r_bad = client.post("/api/session/import", json={"session": bad_sess})
            assert r_bad.status_code == 400
            assert len(state.orthogonal_tracks) == 1
            assert workspace_generation(state) == gen_before

        # M04: Valid legacy v2 import populates complete live_figure_state -> live_state_summary succeeds!
        r_v2 = client.post("/api/session/import", json={
            "session": {"version": "2.0", "datasets": [], "viewport": {"chrom": "chr2", "start": 10, "end": 50}},
        })
        assert r_v2.status_code == 200
        summary = live_state_summary(state)
        assert summary["available"] is True
        assert summary["layout"] is None
        assert summary["viewport"]["chrom"] == "chr2"

        # M04: Replacing with v3 active session lacking viewport clears obsolete _current_chrom/_start/_end!
        r_v3 = client.post("/api/session/import", json={
            "session": {"version": "3.0", "active": {"version": "2.0", "datasets": []}},
        })
        assert r_v3.status_code == 200
        assert state._current_chrom is None
        assert state._current_start is None
        assert state._current_end is None
        assert state.live_figure_state["layout"] is None


# ---------------------------------------------------------------------------
# H11 & M11: Capture ACK requires generation & window_id; concurrent captures queue in FIFO order
# ---------------------------------------------------------------------------

def test_r7_h11_and_m11_capture_ack_identity_and_fifo_queue(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        note_browser_tab(state, "tab-1", window_id="win-1", visible=True)

        # Start TWO concurrent browser captures before tab polls (M11)!
        res_a, res_b = {}, {}

        def _cap(out_dict):
            out_dict["val"] = request_browser_capture(state, timeout=5.0)

        t1 = threading.Thread(target=_cap, args=(res_a,))
        t2 = threading.Thread(target=_cap, args=(res_b,))
        t1.start()
        deadline = time.monotonic() + 2.0
        while pending_checkpoint_op(state) is None and time.monotonic() < deadline:
            time.sleep(0.01)
        op1 = pending_checkpoint_op(state)
        assert op1 is not None and op1["type"] == "capture"

        t2.start()
        time.sleep(0.05)

        # H11: Capture ACK missing workspace_generation or window_id MUST be refused 409!
        demo_scopes = {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": ["r1"]}}
        r_nogen = client.post("/api/checkpoints/browser/capture_ack", json={"op_id": op1["op_id"], "window_id": "win-1", "frontend_state": {"k": 1}, "panel_read_scopes": demo_scopes})
        assert r_nogen.status_code == 409
        r_nowin = client.post("/api/checkpoints/browser/capture_ack", json={"op_id": op1["op_id"], "workspace_generation": op1["workspace_generation"], "frontend_state": {"k": 1}, "panel_read_scopes": demo_scopes})
        assert r_nowin.status_code == 409

        # Valid ACK for op1 -> op2 immediately becomes pending!
        r_ok1 = client.post("/api/checkpoints/browser/capture_ack", json={
            "op_id": op1["op_id"],
            "workspace_generation": op1["workspace_generation"],
            "window_id": "win-1",
            "frontend_state": {"tag": "first"},
            "panel_read_scopes": demo_scopes,
        })
        assert r_ok1.status_code == 200
        op2 = pending_checkpoint_op(state)
        assert op2 is not None and op2["op_id"] != op1["op_id"] and op2["type"] == "capture"

        r_ok2 = client.post("/api/checkpoints/browser/capture_ack", json={
            "op_id": op2["op_id"],
            "workspace_generation": op2["workspace_generation"],
            "window_id": "win-1",
            "frontend_state": {"tag": "second"},
            "panel_read_scopes": demo_scopes,
        })
        assert r_ok2.status_code == 200
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert res_a["val"]["frontend_state"]["tag"] == "first"
        assert res_b["val"]["frontend_state"]["tag"] == "second"


# ---------------------------------------------------------------------------
# M01: ZERO state_lock(ws) held across CheckpointStore disk writes/reads or v3 export
# ---------------------------------------------------------------------------

def test_r7_m01_state_lock_never_held_during_store_disk_io(standalone_app, tmp_path, monkeypatch):
    from routers.sessions import export_session

    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, ws):
        lock_blocked_on = []

        def _assert_state_lock_free(label: str):
            acquired = [False]

            def _probe():
                lk = state_lock(ws)
                if lk.acquire(blocking=False):
                    acquired[0] = True
                    lk.release()

            t = threading.Thread(target=_probe)
            t.start()
            t.join(timeout=2.0)
            if not acquired[0]:
                lock_blocked_on.append(label)

        orig_save = CheckpointStore.save_checkpoint
        orig_upd = CheckpointStore.update_record
        orig_br = CheckpointStore.create_branch_record
        orig_rec = CheckpointStore.save_recovery
        orig_exp = CheckpointStore.export_project_bundle
        orig_get = CheckpointStore.get_record

        def _wrap(orig, label):
            def _fn(self, *a, **kw):
                _assert_state_lock_free(label)
                return orig(self, *a, **kw)
            return _fn

        with patch.object(CheckpointStore, "save_checkpoint", _wrap(orig_save, "save_checkpoint")), \
             patch.object(CheckpointStore, "update_record", _wrap(orig_upd, "update_record")), \
             patch.object(CheckpointStore, "create_branch_record", _wrap(orig_br, "create_branch_record")), \
             patch.object(CheckpointStore, "save_recovery", _wrap(orig_rec, "save_recovery")), \
             patch.object(CheckpointStore, "export_project_bundle", _wrap(orig_exp, "export_project_bundle")), \
             patch.object(CheckpointStore, "get_record", _wrap(orig_get, "get_record")):
            cp = create_checkpoint(ws, name="CP1")["checkpoint"]
            update_checkpoint(ws, cp["id"], name="CP1_renamed")
            branch_checkpoint(ws, cp["id"], name="Br1")
            save_recovery_snapshot(ws)
            get_workspace_hydration(ws)
            resp = asyncio.run(export_session(
                SessionExportRequest(chrom="chr19", start=47514500, end=47518500, include_checkpoints=True),
                state=ws,
                dafc_state=None,
            ))
            assert resp.status_code == 200

        assert lock_blocked_on == [], f"state_lock(ws) was held across disk I/O in: {lock_blocked_on}"


# ---------------------------------------------------------------------------
# M03: Phase 1 legacy index fingerprint compatible when both .bai and .csi exist
# ---------------------------------------------------------------------------

def test_r7_m03_legacy_phase1_index_fingerprint_compatible_with_bai_and_csi(tmp_path):
    bam = tmp_path / "sample.bam"
    bai = tmp_path / "sample.bam.bai"
    csi = tmp_path / "sample.bam.csi"
    shutil.copy2(DEMO_BAM, bam)
    bai_bytes = b"BAI_LEGACY_INDEX_BYTES"
    csi_bytes = b"CSI_DIFFERENT_INDEX_BYTES"
    bai.write_bytes(bai_bytes)
    csi.write_bytes(csi_bytes)

    raw_bam = bam.read_bytes()
    # Construct an exact Phase 1 fingerprint (NO index_scheme, prefers .bai over .csi!)
    legacy_fp = {
        str(bam): {
            "size": len(raw_bam),
            "head_sha256": hashlib.sha256(raw_bam[: (1 << 20)]).hexdigest(),
            "tail_sha256": hashlib.sha256(raw_bam[-(1 << 20):]).hexdigest(),
            "full_sha256": hashlib.sha256(raw_bam).hexdigest(),
            "has_index": True,
            "index_sha256": hashlib.sha256(bai_bytes).hexdigest(),
        }
    }
    session = {"datasets": [{"id": "d1", "paths": [str(bam)]}]}
    mismatches = verify_strong_fingerprints(session, legacy_fp)
    assert mismatches == []

    # Mutating the .bai MUST still be detected!
    bai.write_bytes(b"BAI_MODIFIED")
    mismatches2 = verify_strong_fingerprints(session, legacy_fp)
    assert len(mismatches2) == 1 and mismatches2[0]["reason"] == "index_sha256_mismatch"


# ---------------------------------------------------------------------------
# M05, M06, M10, L01: Expiry pruning rev, prepared rename metadata, fail-closed contact map, superseded op_status
# ---------------------------------------------------------------------------

def test_r7_m05_m06_m10_l01_pruning_rev_prepared_rename_contact_map_and_op_status(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        # M06: Prepare checkpoint T, rename it, then commit -> restored & hydration reflect NEW name!
        cp_t = create_checkpoint(state, name="OldName")["checkpoint"]
        prep = prepare_checkpoint_restore(state, cp_t["id"])
        update_checkpoint(state, cp_t["id"], name="RenamedAfterPrepare")
        rest = restore_checkpoint(state, cp_t["id"], prepare_id=prep["prepare_id"])
        assert rest["checkpoint"]["name"] == "RenamedAfterPrepare"
        hyd = get_workspace_hydration(state)
        assert hyd["checkpoint"]["name"] == "RenamedAfterPrepare"

        # L01: Superseded op status matches waiter (superseded=True, hydrated=False, stale=True)
        note_browser_tab(state, "tab-1", window_id="win-1", visible=True)
        r2 = restore_checkpoint(state, cp_t["id"])
        op2, gen2 = r2["op_id"], r2["workspace_generation"]
        acknowledge_browser_restore(state, op_id=op2, workspace_gen=gen2, verification={"verified": True})
        restore_checkpoint(state, cp_t["id"])  # supersedes op2
        w2 = wait_for_restore_ack(state, op2, timeout=0.5)
        st2 = get_checkpoint_op_status(state, op2)
        assert w2["hydrated"] is False and w2["status"] == "superseded"
        assert st2["superseded"] is True
        assert st2["result"]["hydrated"] is False
        assert st2["result"]["stale"] is True

        # M05 / R11-H10: Active auto is protected from age expiry; once non-active, expiry pruning
        # advances shared revision, and a dangling active_id reconciles to None!
        old_ts = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
        pid = workspace_project_id(state)
        rec_old = CheckpointStore(pid).save_checkpoint(
            name="ExpiredAuto", kind="automatic", payload=_make_payload("exp"), summary={}, created_at=old_ts,
        )
        set_active_checkpoint_id(state, rec_old["id"])
        get_recovery_status(state)
        assert get_workspace_revision(state)["active_checkpoint_id"] == rec_old["id"]
        # Once no longer active, expiry pruning evicts it and advances revision; dangling active_id clears!
        set_active_checkpoint_id(state, None)
        rev_before = get_workspace_revision(state)["checkpoint_revision"]
        get_recovery_status(state)
        assert get_workspace_revision(state)["checkpoint_revision"] > rev_before
        set_active_checkpoint_id(state, rec_old["id"])
        from services.workspace_generation import checkpoint_revision
        rev_before2 = checkpoint_revision(state)
        get_recovery_status(state)
        rev_after = get_workspace_revision(state)
        assert rev_after["checkpoint_revision"] > rev_before2
        assert rev_after["active_checkpoint_id"] is None
        assert get_workspace_hydration(state)["active_checkpoint_id"] is None

    # M10: BrowserClient._workspace_has_work fails closed on transient /api/dafc/status errors
    with state_client(standalone_app, {}) as (http_client, _empty_state):
        bc = _client_on(http_client)
        orig_get = bc._get

        def _transient_err(endpoint, params=None, **kw):
            if endpoint == "/api/dafc/status":
                raise RuntimeError("transient 503")
            return orig_get(endpoint, params, **kw)

        with patch.object(bc, "_get", side_effect=_transient_err):
            assert bc._workspace_has_work() is True

        def _not_found(endpoint, params=None, **kw):
            if endpoint == "/api/dafc/status":
                err = RuntimeError("not found")
                err.code = 404
                raise err
            return orig_get(endpoint, params, **kw)

        with patch.object(bc, "_get", side_effect=_not_found):
            assert bc._workspace_has_work() is False
