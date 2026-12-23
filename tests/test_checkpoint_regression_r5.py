"""Automated regression suite covering ALL backend findings from Round 5 audit:
R5-1, R5-2 (Repros A/B), R5-3, R5-4, R5-6 (Repros A/B), R5-8, R5-9, R5-11,
H1 (Repros A/B + malformed panel_genomes), H2 (Repros A/B/C), H5 (panel GenomeView),
H8 (synthetic recovery digest), H10 (Repros A/B/C), H11 (annotation-only), R4-2 (expired TTL).
"""
from __future__ import annotations

import asyncio
import base64
import copy
import gzip
import io
import json
import os
import sys
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "browser"))
sys.path.insert(0, str(ROOT))

from browser_client import BrowserClient
from models.domain import AnnotationFile
from models.requests import SessionExportRequest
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
from services.checkpoint_store import (
    CheckpointStore,
    list_projects,
    new_project_id,
)
from services.checkpoints import (
    _BRIDGE_LOCK,
    _idempotency_begin,
    _idempotency_finish,
    acknowledge_browser_capture,
    acknowledge_browser_restore,
    branch_checkpoint,
    create_checkpoint,
    delete_checkpoint,
    get_workspace_hydration,
    list_checkpoints,
    note_browser_tab,
    open_project,
    pending_checkpoint_op,
    prepare_checkpoint_restore,
    register_restore_op,
    restore_checkpoint,
    restore_recovery_snapshot,
    save_recovery_snapshot,
    wait_for_restore_ack,
)
from services.consensus_workflow import SESSION_RUNS_SCHEMA, _run_payload_digest
from services.panel_genomes import genome_view
from services.workspace_generation import (
    active_checkpoint_id,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState
from tests.test_checkpoint_regression_r2 import _client_on
from tests.test_checkpoints import DEMO_BAM, state_client

TS = "2026-12-22T12:00:00+00:00"


def _make_payload(
    tag: str,
    *,
    datasets: list[dict] | None = None,
    clustering: dict | None = None,
    frontend_extra: dict | None = None,
    session_extra: dict | None = None,
    capture_mode: str = "headless",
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
        "panel_read_scopes": {},
        "strong_fingerprints": {},
        "external_scan_digests": {},
        "capture_mode": capture_mode,
        "workspace_view": {"view": "browser", "plotsTab": "plot"},
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    return payload


def _make_hub_archive(outer_scan_id: str, orig_path: str, *, manifest_scan_id: str | None = None) -> dict:
    manifest = {
        "schema": "fiberhmm.scan.v1",
        "scan_id": manifest_scan_id if manifest_scan_id is not None else outer_scan_id,
        "modules": {},
        "reference": {"contigs": [["chr1", 1000]]},
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
    raw = buf.getvalue()
    return {
        "scanId": outer_scan_id,
        "path": orig_path,
        "size": len(raw),
        "sha256": sha256_hex(raw),
        "archive": base64.b64encode(raw).decode("ascii"),
    }


def _make_frozen_run(
    job_id: str,
    *,
    result_obj: dict | None = None,
    sources: dict | None = None,
) -> dict:
    payload_obj = {
        "result": result_obj if result_obj is not None else {"job_id": job_id, "classes": []},
        "message": "frozen",
    }
    raw_json = json.dumps(payload_obj).encode("utf-8")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(raw_json)
    return {
        "job_id": job_id,
        "digest": _run_payload_digest(payload_obj),
        "sources": sources if sources is not None else {},
        "payload_gz_b64": base64.b64encode(buf.getvalue()).decode("ascii"),
    }


def _pack_v3_bundle(payload: dict, *, cp_id: str = "cp-r5bundle01") -> tuple[list[dict], dict[str, str]]:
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


# ---------------------------------------------------------------------------
# R5-1: Panel-scoped v3 export obeys strict workspace -> panel context lock order
# ---------------------------------------------------------------------------

def test_r5_1_panel_scoped_v3_export_respects_lock_order(tmp_path, monkeypatch):
    from routers.sessions import export_session

    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ctx = BrowserState(None)
    ws.genome_contexts = {"custom:panel1": ctx}
    create_checkpoint(ws, name="CP1")

    panel_state = genome_view(ws, "custom:panel1")
    prev_check = lock_order.CHECK
    lock_order.CHECK = True
    try:
        req_plain = SessionExportRequest(chrom="chr1", start=0, end=1000, include_checkpoints=False)
        resp_plain = asyncio.run(export_session(req_plain, state=panel_state, dafc_state=None))
        assert resp_plain.status_code == 200
        res_plain = json.loads(resp_plain.body)
        assert res_plain["version"] == "2.0"

        req_v3 = SessionExportRequest(chrom="chr1", start=0, end=1000, include_checkpoints=True)
        resp_v3 = asyncio.run(export_session(req_v3, state=panel_state, dafc_state=None))
        assert resp_v3.status_code == 200
        res_v3 = json.loads(resp_v3.body)
        assert res_v3["version"] == "3.0"
        assert len(res_v3["checkpoints"]["entries"]) == 1
    finally:
        lock_order.CHECK = prev_check


# ---------------------------------------------------------------------------
# R5-8: _BRIDGE_LOCK is pure leaf-only (never held across Event.set())
# ---------------------------------------------------------------------------

def test_r5_8_bridge_lock_not_held_across_event_signaling():
    ws = BrowserState(None)

    # 1) Restore ACK: hold op["event"]._cond while ack thread runs -> _BRIDGE_LOCK MUST stay acquirable!
    op_id = register_restore_op(ws, checkpoint_id="cp-leaf01", new_generation=workspace_generation(ws))
    op = ws.__dict__["_checkpoint_runtime"]["ops"][op_id]
    cond = op["event"]._cond

    ack_done = threading.Event()
    ack_res = {}

    def _ack():
        ack_res["out"] = acknowledge_browser_restore(
            ws,
            op_id=op_id,
            workspace_gen=workspace_generation(ws),
            verification={"verified": True},
        )
        ack_done.set()

    with cond:
        t = threading.Thread(target=_ack)
        t.start()
        # Give worker time to finish updating op["done"] and reach ev.set() (which blocks on cond)
        deadline = time.monotonic() + 2.0
        while not op.get("done") and time.monotonic() < deadline:
            time.sleep(0.005)
        assert op.get("done") is True
        assert not ack_done.is_set()
        acquired = _BRIDGE_LOCK.acquire(timeout=0.1)
        assert acquired is True, "_BRIDGE_LOCK must NEVER be held across Event.set()"
        _BRIDGE_LOCK.release()
    t.join(timeout=2.0)
    assert ack_done.is_set()
    assert op["event"].is_set()
    assert ack_res["out"]["success"] is True

    # 2) Idempotency finish: hold ev._cond -> _BRIDGE_LOCK MUST stay acquirable!
    _, idem_ev = _idempotency_begin(
        ws, "create", "k-leaf", "fp1", None, project_id="proj-leaf01", project_epoch=0,
    )
    assert idem_ev is not None
    fin_done = threading.Event()

    def _fin():
        _idempotency_finish(
            ws, "create", "k-leaf", "fp1", 1, {"success": True}, idem_ev,
            project_id="proj-leaf01", project_epoch=0,
        )
        fin_done.set()

    with idem_ev._cond:
        t2 = threading.Thread(target=_fin)
        t2.start()
        deadline = time.monotonic() + 2.0
        while ("create", "proj-leaf01", 0, "k-leaf") in ws.__dict__["_checkpoint_runtime"]["idempotency_inflight"] and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not fin_done.is_set()
        acquired2 = _BRIDGE_LOCK.acquire(timeout=0.1)
        assert acquired2 is True, "_BRIDGE_LOCK must NEVER be held across idempotency ev.set()"
        _BRIDGE_LOCK.release()
    t2.join(timeout=2.0)
    assert fin_done.is_set()
    assert idem_ev.is_set()


# ---------------------------------------------------------------------------
# H1: v3 active & historical validation rejects missing consensus, dangling refs, malformed list panel_genomes
# ---------------------------------------------------------------------------

def test_r5_h1_v3_rejects_missing_consensus_dangling_refs_and_malformed_panel_genomes(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        gen_before = workspace_generation(state)

        # Repro A1: missing active consensus job in v3 active session
        resp1 = client.post("/api/session/import", json={
            "session": {
                "version": "3.0",
                "active": {
                    "version": "2.0",
                    "datasets": [],
                    "consensus_runs": {
                        "schema": SESSION_RUNS_SCHEMA,
                        "active_job": "lost",
                        "runs": [],
                    },
                },
            },
        })
        assert resp1.status_code == 400
        assert list(state.dataset_order) == ["demo"]
        assert workspace_generation(state) == gen_before

        # Repro A2: unsupported consensus schema in v3 active session
        resp2 = client.post("/api/session/import", json={
            "session": {
                "version": "3.0",
                "active": {
                    "version": "2.0",
                    "datasets": [],
                    "consensus_runs": {"schema": "unsupported.v99", "active_job": None, "runs": []},
                },
            },
        })
        assert resp2.status_code == 400
        assert list(state.dataset_order) == ["demo"]

        # Repro B1: dangling panel_genomes dataset assignment (active v3)
        resp3 = client.post("/api/session/import", json={
            "session": {
                "version": "3.0",
                "active": {
                    "version": "2.0",
                    "datasets": [],
                    "panel_genomes": {"contexts": {}, "datasets": {"ghost": "unavailable"}},
                },
            },
        })
        assert resp3.status_code == 400
        assert list(state.dataset_order) == ["demo"]

        # Repro B2: dangling clustering target (active v3)
        resp4 = client.post("/api/session/import", json={
            "session": {
                "version": "3.0",
                "active": {
                    "version": "2.0",
                    "datasets": [],
                    "clustering": {"missing": {"assignments": {"q": 2}}},
                },
            },
        })
        assert resp4.status_code == 400
        assert list(state.dataset_order) == ["demo"]

        # Repro B3: historical bundle with dangling panel_genomes, dangling clustering, and malformed list panel_genomes
        for label, extra in (
            ("dangling_pg", {"panel_genomes": {"contexts": {}, "datasets": {"ghost": "unavailable"}}}),
            ("dangling_cl", {"clustering": {"missing": {"assignments": {"q": 2}}}}),
            ("list_pg", {"panel_genomes": ["not-a-dict"]}),
        ):
            payload = _make_payload(label, session_extra=extra)
            entries, objects = _pack_v3_bundle(payload, cp_id=f"cp-{label[:10]}")
            resp_h = client.post("/api/session/import", json={
                "session": {
                    "version": "3.0",
                    "active": {"version": "2.0", "viewport": {"chrom": "chr19", "start": 1, "end": 100}, "datasets": []},
                    "checkpoints": {"entries": entries},
                    "objects": objects,
                    "thumbnails": {},
                },
                "import_checkpoints": True,
            })
            assert resp_h.status_code in (400, 409), f"{label} returned {resp_h.status_code}: {resp_h.text}"
            assert list(state.dataset_order) == ["demo"]
            assert workspace_generation(state) == gen_before

            # Preflight also refuses with typed corrupt_checkpoint (never HTTP 500!)
            with pytest.raises(CheckpointRefusalError) as pre_exc:
                check_restore_preflight(state, payload)
            assert pre_exc.value.code == "corrupt_checkpoint"


# ---------------------------------------------------------------------------
# H2: Per-operation protection token ownership & fail-closed prepare renewal
# ---------------------------------------------------------------------------

def test_r5_h2_protection_token_isolation_prepare_renewal_and_fail_closed(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, state):
        target = create_checkpoint(state, name="Target")["checkpoint"]

        # Repro A: Two concurrent safety backups protecting T in the same workspace
        res_a = create_checkpoint(
            state, name="Safety A", kind="automatic", reason="before_restore",
            protect_checkpoint_id=target["id"],
        )
        res_b = create_checkpoint(
            state, name="Safety B", kind="automatic", reason="before_restore",
            protect_checkpoint_id=target["id"],
        )
        tok_a = res_a.get("protection_token")
        tok_b = res_b.get("protection_token")
        assert tok_a and tok_b and tok_a != tok_b

        with pytest.raises(CheckpointRefusalError) as exc_b1:
            delete_checkpoint(state, res_b["checkpoint"]["id"])
        assert exc_b1.value.code == "checkpoint_target_reserved"

        # Unrelated failed restore MUST NOT release either A or B!
        with pytest.raises(CheckpointRefusalError) as exc_prep:
            restore_checkpoint(state, target["id"], prepare_id="prep-nonexistent")
        assert exc_prep.value.code == "invalid_prepare_id"

        for cid in (res_a["checkpoint"]["id"], res_b["checkpoint"]["id"]):
            with pytest.raises(CheckpointRefusalError) as exc_still:
                delete_checkpoint(state, cid)
            assert exc_still.value.code == "checkpoint_target_reserved"

        # Repro B: Prepare keeps backup protected past 181s; committing releases ONLY owned token!
        now_box = [time.monotonic()]
        with patch("services.checkpoint_store.time.monotonic", side_effect=lambda: now_box[0]), \
             patch("services.checkpoints.time.monotonic", side_effect=lambda: now_box[0]):
            prep = prepare_checkpoint_restore(state, target["id"], protection_token=tok_a)
            now_box[0] += 181.0
            with pytest.raises(CheckpointRefusalError) as exc_a_181:
                delete_checkpoint(state, res_a["checkpoint"]["id"])
            assert exc_a_181.value.code == "checkpoint_target_reserved"

            # Commit prepared restore -> releases ONLY tok_a (not tok_b!)
            restored = restore_checkpoint(state, target["id"], prepare_id=prep["prepare_id"])
            assert restored["success"] is True

        # A is now deletable, while B (separate operation!) would have expired at +181s only if past TTL;
        # verify a fresh peer backup C survives when tok_a's prepare fails or commits!
        res_c1 = create_checkpoint(
            state, name="Safety C1", kind="automatic", reason="before_restore",
            protect_checkpoint_id=target["id"],
        )
        res_c2 = create_checkpoint(
            state, name="Safety C2", kind="automatic", reason="before_restore",
            protect_checkpoint_id=target["id"],
        )
        r_ok = restore_checkpoint(state, target["id"], protection_token=res_c1["protection_token"])
        assert r_ok["success"] is True
        # C1 released, C2 STILL protected!
        assert delete_checkpoint(state, res_c1["checkpoint"]["id"])["success"] is True
        with pytest.raises(CheckpointRefusalError) as exc_c2:
            delete_checkpoint(state, res_c2["checkpoint"]["id"])
        assert exc_c2.value.code == "checkpoint_target_reserved"

        # Repro C: Staging exceeds 600s so reservation renewal returns False -> prepare FAILS CLOSED!
        clock = [time.monotonic()]
        orig_restore = __import__("services.checkpoints", fromlist=["restore_session_into_state"]).restore_session_into_state

        def _slow_stage(*args, **kwargs):
            clock[0] += 601.0
            return orig_restore(*args, **kwargs)

        with patch("services.checkpoint_store.time.monotonic", side_effect=lambda: clock[0]), \
             patch("services.checkpoints.time.monotonic", side_effect=lambda: clock[0]), \
             patch("services.checkpoints.restore_session_into_state", side_effect=_slow_stage):
            with pytest.raises(CheckpointRefusalError) as exc_exp:
                prepare_checkpoint_restore(state, target["id"])
            assert exc_exp.value.code == "reservation_expired"
            assert exc_exp.value.status_code == 409


# ---------------------------------------------------------------------------
# H5: Previously constructed panel GenomeView reflects live base workspace datasets after v3 import
# ---------------------------------------------------------------------------

def test_r5_h5_panel_genome_view_snapshots_base_workspace_datasets(standalone_app, tmp_path, monkeypatch):
    from routers.datasets import get_datasets

    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        state.genome_contexts = {"custom:p": BrowserState(None)}
        panel_view = genome_view(state, "custom:p")

        # Replace workspace with an empty v3 active session AFTER panel_view was constructed
        resp = client.post("/api/session/import", json={
            "session": {
                "version": "3.0",
                "active": {"version": "2.0", "viewport": {"chrom": "chr19", "start": 1, "end": 100}, "datasets": []},
            },
        })
        assert resp.status_code == 200
        assert workspace_generation(state) == 2

        panel_snap = asyncio.run(get_datasets(state=panel_view))
        base_snap = asyncio.run(get_datasets(state=state))
        assert panel_snap["workspace_generation"] == 2
        assert base_snap["workspace_generation"] == 2
        assert panel_snap["datasets"] == []
        assert base_snap["datasets"] == []


# ---------------------------------------------------------------------------
# H10: Hub archive dict-form & manifest scan_id mismatch & frozen consensus source/id/type parity
# ---------------------------------------------------------------------------

def test_r5_h10_phase3_hub_archive_and_frozen_consensus_parity(tmp_path):
    ws = BrowserState(None)
    good_archive = _make_hub_archive("x", "/nonexistent/scan")
    bad_manifest_archive = _make_hub_archive("x", "/nonexistent/scan", manifest_scan_id="different")

    # Positive control: exact list-form valid Hub archive passes all 3 eligibility layers
    good_payload = _make_payload(
        "good-hub",
        session_extra={"hub_scans": [good_archive]},
        frontend_extra={"featureHub": {"scans": [{"scanId": "x", "path": "/nonexistent/scan", "embedding": "embedded"}]}},
    )
    check_capture_refusals(ws, good_payload["session"], good_payload["session"]["frontend"])
    s_ok = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    e_ok, o_ok = _pack_v3_bundle(good_payload, cp_id="cp-hubgood01")
    staged_ok = s_ok.stage_import_project_bundle(entries=e_ok, objects=o_ok)
    s_ok.discard_staged_project_bundle(staged_ok)
    assert check_restore_preflight(ws, good_payload)["ok"] is True

    # Negative controls: ALL must refuse identically across capture, v3 bundle import, and preflight!
    missing_sources_run = _make_frozen_run("1", result_obj={"job_id": "1", "classes": []}, sources={})
    dup_run = _make_frozen_run(
        "run-dup",
        result_obj={"manifest": {}, "datasets": {"d1": {"units": []}}},
        sources={"d1": {"paths": ["/local/d1.bam"], "files": [["/local/d1.bam", 100]]}},
    )
    valid_run_1 = _make_frozen_run(
        "1",
        result_obj={"manifest": {}, "datasets": {"d1": {"units": []}}},
        sources={"d1": {"paths": ["/local/d1.bam"], "files": [["/local/d1.bam", 100]]}},
    )
    d1_ds = [{"id": "d1", "paths": ["/local/d1.bam"]}]

    cases = [
        (
            "dict_form_hub",
            "unsupported_unembedded_hub_scan",
            [],
            {"hub_scans": {"a": good_archive}},
            {"featureHub": {"scans": [{"scanId": "x", "path": "/nonexistent/scan", "embedding": "embedded", "bundleKey": "a"}]}},
        ),
        (
            "manifest_scan_id_mismatch",
            "unsupported_unembedded_hub_scan",
            [],
            {"hub_scans": [bad_manifest_archive]},
            {"featureHub": {"scans": [{"scanId": "x", "path": "/nonexistent/scan", "embedding": "embedded"}]}},
        ),
        (
            "frozen_consensus_missing_sources",
            "incomplete_consensus_export",
            [],
            {"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": "1", "runs": [missing_sources_run]}},
            {},
        ),
        (
            "frozen_consensus_duplicate_job_ids",
            "incomplete_consensus_export",
            d1_ds,
            {"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": "run-dup", "runs": [dup_run, copy.deepcopy(dup_run)]}},
            {},
        ),
        (
            "frozen_consensus_int_active_job",
            "incomplete_consensus_export",
            d1_ds,
            {"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": 1, "runs": [valid_run_1]}},
            {},
        ),
    ]

    for label, expected_code, ds_list, sess_extra, fe_extra in cases:
        payload = _make_payload(label, datasets=ds_list, session_extra=sess_extra, frontend_extra=fe_extra)
        with pytest.raises(CheckpointRefusalError) as cap_exc:
            check_capture_refusals(ws, payload["session"], payload["session"]["frontend"])
        assert cap_exc.value.code == expected_code, f"capture {label}: got {cap_exc.value.code}"

        st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        entries, objects = _pack_v3_bundle(payload, cp_id=f"cp-{label[:10]}")
        with pytest.raises(CheckpointRefusalError) as imp_exc:
            st.stage_import_project_bundle(entries=entries, objects=objects)
        assert imp_exc.value.code == expected_code, f"import {label}: got {imp_exc.value.code}"

        with pytest.raises(CheckpointRefusalError) as pre_exc:
            check_restore_preflight(ws, payload)
        assert pre_exc.value.code == expected_code, f"preflight {label}: got {pre_exc.value.code}"


# ---------------------------------------------------------------------------
# H11: BrowserClient.load_session protects annotation-only dataset-free workspaces
# ---------------------------------------------------------------------------

def test_r5_h11_python_client_protects_annotation_only_workspace(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (http_client, state):
        ann_path = tmp_path / "saved.bed"
        ann_path.write_text("chr19\t100\t200\tfeat1\n")
        state.annotation_state.files["ann1"] = AnnotationFile("ann1", str(ann_path), "Saved")

        bc = _client_on(http_client)
        assert bc._workspace_has_work() is True

        sess_file = tmp_path / "empty_v2.json"
        sess_file.write_text(json.dumps({
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [],
        }))
        res = bc.load_session(str(sess_file))
        assert res["success"] is True
        # Design §11.1 / R8-M12: legacy v2 import initializes a fresh empty project while retaining
        # the pre-replacement automatic safety checkpoint durably in the original project on disk!
        assert bc.checkpoints() == []
        from services.checkpoint_store import list_projects
        all_ckpts = [
            c
            for proj in list_projects()
            for c in CheckpointStore(proj["project_id"]).list_records()
        ]
        assert any(c["kind"] == "automatic" and c["reason"] == "before_session_replace" for c in all_ckpts)


# ---------------------------------------------------------------------------
# R4-2: Branch child reservation is operation-pinned (survives >181s during commit)
# ---------------------------------------------------------------------------

def test_r5_r4_2_branch_child_cannot_be_deleted_even_after_181s_during_commit(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, ws_a):
        cp = create_checkpoint(ws_a, name="Root")["checkpoint"]
        pid = workspace_project_id(ws_a)
        ws_b = BrowserState(None)
        open_project(ws_b, pid)

        import services.checkpoints as cp_mod
        clock = [time.monotonic()]
        orig_commit = cp_mod._commit_candidate_into_workspace
        attempted = {"immediate": None, "after_181s": None, "child_id": None}

        def _delete_from_peer(cid: str) -> str:
            out: dict[str, str] = {}

            def _worker():
                try:
                    delete_checkpoint(ws_b, cid)
                    out["status"] = "deleted"
                except KeyError:
                    out["status"] = "hidden_not_visible"
                except CheckpointRefusalError as exc:
                    out["status"] = exc.code

            t = threading.Thread(target=_worker)
            t.start()
            t.join(timeout=5.0)
            assert not t.is_alive(), "Peer deletion thread hung"
            return out["status"]

        def _intercept_commit(ws, candidate, **kwargs):
            cid = kwargs["record"]["id"]
            if attempted["child_id"] is None:
                attempted["child_id"] = cid
                # Hidden branch child cannot be seen or deleted by peer either immediately or after +1000s (R8-H04).
                attempted["immediate"] = _delete_from_peer(cid)
                clock[0] += 1000.0
                attempted["after_181s"] = _delete_from_peer(cid)
            return orig_commit(ws, candidate, **kwargs)

        with patch("services.checkpoint_store.time.monotonic", side_effect=lambda: clock[0]), \
             patch("services.checkpoints.time.monotonic", side_effect=lambda: clock[0]), \
             patch.object(cp_mod, "_commit_candidate_into_workspace", _intercept_commit):
            res = branch_checkpoint(ws_a, cp["id"], name="Branched")

        assert res["success"] is True
        # R8-H04 / R16-H01: Peer delete during branch publication is blocked both immediately and after +1000s.
        assert attempted["immediate"] in ("publication_in_progress", "hidden_not_visible")
        assert attempted["after_181s"] in ("publication_in_progress", "hidden_not_visible")
        child_id = res["checkpoint"]["id"]
        assert active_checkpoint_id(ws_a) == child_id
        assert CheckpointStore(pid).get_record(child_id) is not None


# ---------------------------------------------------------------------------
# R5-2: v3 publication stays hidden from peers until commit; recovery pins active checkpoint
# ---------------------------------------------------------------------------

def test_r5_2_v3_publication_isolated_and_recovery_pins_active_checkpoint(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, ws_a):
        cp_t = create_checkpoint(ws_a, name="Active T")["checkpoint"]
        exported = client.post(
            "/api/session/export",
            json={"chrom": "chr19", "start": 47514500, "end": 47518500, "include_checkpoints": True},
        ).json()
        assert exported["version"] == "3.0"

        # Repro A: Pause right after publish_staged_project_bundle() -> peer CANNOT see, open, or mutate!
        ws_peer = BrowserState(None)
        orig_pub = CheckpointStore.publish_staged_project_bundle
        obs = {}

        def _intercept_pub(self, staged, *, record_as_last=True):
            info = orig_pub(self, staged, record_as_last=record_as_last)
            new_pid = info["project_id"]
            obs["visible_in_list"] = any(p["project_id"] == new_pid for p in list_projects())
            try:
                open_project(ws_peer, new_pid)
                obs["open_result"] = "opened"
            except KeyError:
                obs["open_result"] = "KeyError"
            try:
                CheckpointStore(new_pid).delete_checkpoint(cp_t["id"])
                obs["delete_result"] = "deleted"
            except CheckpointRefusalError as exc:
                obs["delete_result"] = exc.code
            return info

        with patch.object(CheckpointStore, "publish_staged_project_bundle", _intercept_pub):
            imp = client.post("/api/session/import", json={"session": exported, "import_checkpoints": True})
        assert imp.status_code == 200
        assert obs["visible_in_list"] is False
        assert obs["open_result"] == "KeyError"
        assert obs["delete_result"] == "project_publishing"
        new_pid = imp.json()["project_id"]
        assert active_checkpoint_id(ws_a) == cp_t["id"]
        assert CheckpointStore(new_pid).get_record(cp_t["id"]) is not None
        assert any(p["project_id"] == new_pid for p in list_projects())

        # Repro B: Recovery snapshot with active checkpoint T pins T against peer deletion until commit!
        save_res = save_recovery_snapshot(ws_a)
        assert save_res["skipped"] is False
        assert save_res["recovery"]["active_checkpoint_id"] == cp_t["id"]
        rec_digest = save_res["recovery"]["content_digest"]

        ws_peer2 = BrowserState(None)
        open_project(ws_peer2, new_pid)
        orig_commit = __import__("services.checkpoints", fromlist=["_commit_candidate_into_workspace"])._commit_candidate_into_workspace
        peer_del = {}

        def _intercept_commit(*args, **kwargs):
            try:
                delete_checkpoint(ws_peer2, cp_t["id"])
                peer_del["outcome"] = "deleted"
            except CheckpointRefusalError as exc:
                peer_del["outcome"] = exc.code
            return orig_commit(*args, **kwargs)

        with patch("services.checkpoints._commit_candidate_into_workspace", side_effect=_intercept_commit):
            rec_res = restore_recovery_snapshot(ws_a, project_id=new_pid)
        assert rec_res["success"] is True
        assert peer_del["outcome"] == "checkpoint_target_reserved"
        assert active_checkpoint_id(ws_a) == cp_t["id"]
        assert CheckpointStore(new_pid).get_record(cp_t["id"]) is not None
        # H8 backend invariant: synthetic recovery record carries content_digest!
        assert rec_res["checkpoint"]["content_digest"] == rec_digest


# ---------------------------------------------------------------------------
# R5-3 & R5-9: Server returns 409 on superseded restore_ack; late gen-2 never clobbers gen-3
# ---------------------------------------------------------------------------

def test_r5_3_and_r5_9_superseded_ack_rejected_409_and_gen3_preserved(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        note_browser_tab(state, "tab-1", window_id="win-1", visible=True)
        cp = create_checkpoint(state, name="T")["checkpoint"]

        r1 = restore_checkpoint(state, cp["id"])
        op1 = r1["op_id"]
        gen1 = r1["workspace_generation"]
        assert gen1 == 2

        r2 = restore_checkpoint(state, cp["id"])
        op2 = r2["op_id"]
        gen2 = r2["workspace_generation"]
        assert gen2 == 3

        # Prepare against gen 3 stays valid and pending_op is gen 3
        prep3 = prepare_checkpoint_restore(state, cp["id"])
        pend = pending_checkpoint_op(state)
        assert pend is not None and pend["op_id"] == op2 and pend["workspace_generation"] == 3

        # Delayed ACK for superseded op1 (gen 2) MUST return HTTP 409 and NOT report hydrated=True!
        ack_resp = client.post(
            "/api/checkpoints/browser/restore_ack",
            headers={"X-FiberBrowser-Workspace-Generation": str(gen1)},
            json={"op_id": op1, "workspace_generation": gen1, "verification": {"verified": True}},
        )
        assert ack_resp.status_code == 409
        body = ack_resp.json()
        assert body["success"] is False
        assert body["matched"] is False
        assert body["stale"] is True
        assert body["code"] == "workspace_replaced"

        wait1 = wait_for_restore_ack(state, op1, timeout=0.5)
        assert wait1["hydrated"] is False
        assert wait1["status"] == "superseded"

        # Verify gen 3 prepare token is still valid and committable (R5-9)
        r3 = restore_checkpoint(state, cp["id"], prepare_id=prep3["prepare_id"])
        assert r3["success"] is True
        assert r3["workspace_generation"] == 4


# ---------------------------------------------------------------------------
# R5-4: Backend recovery restore enforces initiating X-FiberBrowser-Project-Id
# ---------------------------------------------------------------------------

def test_r5_4_recovery_restore_enforces_initiating_project_binding(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        create_checkpoint(state, name="A1")
        pid_a = workspace_project_id(state)
        save_recovery_snapshot(state)

        # Create a second project B and switch workspace to B
        pid_b = new_project_id()
        CheckpointStore(pid_b).save_checkpoint(
            name="B1", kind="manual", payload=_make_payload("b1"), summary={}, created_at=TS,
        )
        open_project(state, pid_b)
        assert workspace_project_id(state) == pid_b

        # Recovery request claiming originating project A MUST be refused 409 project_switched!
        resp = client.post(
            "/api/checkpoints/recovery/restore",
            headers={"X-FiberBrowser-Project-Id": pid_a},
            json={"project_id": pid_a},
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "project_switched"


# ---------------------------------------------------------------------------
# R5-6: Coherent list_checkpoints across project switch & reconciled get_workspace_hydration
# ---------------------------------------------------------------------------

def test_r5_6_coherent_listing_and_reconciled_hydration_after_project_switch(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, state):
        cp_a = create_checkpoint(state, name="In A")["checkpoint"]
        pid_a = workspace_project_id(state)
        restore_checkpoint(state, cp_a["id"])
        gen_after_restore = workspace_generation(state)

        pid_b = new_project_id()
        CheckpointStore(pid_b).save_checkpoint(
            name="In B", kind="manual", payload=_make_payload("b"), summary={}, created_at=TS,
        )

        # Repro A: Switch from A to B mid-list_checkpoints -> retries and returns coherent B listing!
        orig_list = CheckpointStore.list_records
        switched = {"done": False}

        def _switch_mid_list(self, *args, **kwargs):
            recs = orig_list(self, *args, **kwargs)
            if not switched["done"] and self.project_id == pid_a:
                switched["done"] = True
                open_project(state, pid_b)
            return recs

        with patch.object(CheckpointStore, "list_records", _switch_mid_list):
            listed = list_checkpoints(state)

        assert listed["project_id"] == pid_b
        assert [c["name"] for c in listed["checkpoints"]] == ["In B"]

        # Repro B: get_workspace_hydration at unchanged workspace generation reflects project B & active=None!
        assert workspace_generation(state) == gen_after_restore
        hyd = get_workspace_hydration(state)
        assert hyd["project_id"] == pid_b
        assert hyd["active_checkpoint_id"] is None
        assert hyd["checkpoint"] is None


# ---------------------------------------------------------------------------
# R5-11: Exact live quota accounting across settings revision 9->10 and 99->100
# ---------------------------------------------------------------------------

def test_r5_11_live_quota_accounts_for_next_settings_revision_digits(tmp_path):
    store = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    # Deterministic incompressible payload > 1 MiB (minimum max_project_bytes is 1 MiB)
    blob = base64.b64encode(os.urandom(1_060_000)).decode("ascii")
    payload = _make_payload("quota", frontend_extra={"blob": blob})
    store.save_checkpoint(name="Big", kind="manual", payload=payload, summary={}, created_at=TS)

    # Advance settings_revision to 9
    for i in range(9):
        store.update_limits(max_project_bytes=2_000_000 + i)
    _, rev = store.get_limits_and_revision()
    assert rev == 9
    q9 = store.physical_bytes()
    # Transition 9 -> 10 adds 1 byte to manifest.json, so max_project_bytes=q9 MUST refuse!
    with pytest.raises(CheckpointRefusalError) as exc_9:
        store.update_limits(max_project_bytes=q9)
    assert exc_9.value.code == "project_storage_quota_exceeded"
    # q9 + 1 MUST succeed and stay strictly within quota!
    res10 = store.update_limits(max_project_bytes=q9 + 1)
    assert res10["settings_revision"] == 10
    assert store.physical_bytes() <= q9 + 1

    # Advance settings_revision to 99
    for i in range(89):
        store.update_limits(max_project_bytes=2_100_000 + i)
    _, rev99 = store.get_limits_and_revision()
    assert rev99 == 99
    q99 = store.physical_bytes()
    # Transition 99 -> 100 adds 1 byte to manifest.json, so max_project_bytes=q99 MUST refuse!
    with pytest.raises(CheckpointRefusalError) as exc_99:
        store.update_limits(max_project_bytes=q99)
    assert exc_99.value.code == "project_storage_quota_exceeded"
    res100 = store.update_limits(max_project_bytes=q99 + 1)
    assert res100["settings_revision"] == 100
    assert store.physical_bytes() <= q99 + 1
