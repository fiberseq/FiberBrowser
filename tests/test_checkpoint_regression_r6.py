"""Automated regression suite covering ALL backend findings from Round 6 audit:
N2 (require_empty_workspace), H1 (nested panel_genomes/clustering/footprintGroups),
H2 (expired direct restore/branch tokens, tokenless restore isolation, ownership validation),
H10 (Hub missing/malformed/duplicate identities & frozen consensus source/index parity),
H11 (contact-map-only & selectedFeatures-only BrowserClient protection),
R4-2 (prefix-attack protection cleanup isolation from op: reservations),
R5-2 (publishing pruning guard, expired active auto reconciliation on import & list),
R5-3 (superseded waiter hydrated=False authority & wrong-gen ACK not killing live op),
R5-6 (coherent revision-checked listing & live hydration active/rename reconciliation),
R5-9 (late prepare cannot evict current-gen prepares & v2 import retires obsolete ops),
R6-1 (stale panel-scoped v3 export refused 409),
R6-2 (headless capture atomic live_figure_state + dataset generation).
"""
from __future__ import annotations

import asyncio
import base64
import copy
import gzip
import io
import json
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
from services.checkpoint_store import (
    CheckpointStore,
    new_project_id,
)
from services.checkpoints import (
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
    restore_checkpoint,
    restore_recovery_snapshot,
    save_recovery_snapshot,
    update_checkpoint,
    wait_for_restore_ack,
)
from services.consensus_workflow import SESSION_RUNS_SCHEMA, _run_payload_digest
from services.panel_genomes import genome_view
from services.sessions_endpoint import import_session_for_request
from services.workspace_generation import (
    WorkspaceReplacedError,
    active_checkpoint_id,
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
    strong_fps: dict = {}
    for ds in (datasets or []):
        if isinstance(ds, dict):
            for p in (ds.get("paths") or []):
                if isinstance(p, str) and p:
                    from services.session_files import strong_file_fingerprint
                    fp = strong_file_fingerprint(p) if Path(p).exists() else {
                        "size": 1024,
                        "head_sha256": "a" * 64,
                        "tail_sha256": "b" * 64,
                        "full_sha256": "c" * 64,
                        "index_scheme": "v2",
                        "has_index": False,
                    }
                    if fp:
                        strong_fps[p] = fp
    payload = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": session,
        "read_settings": {"quality_filters": [], "revision": 1},
        "panel_read_scopes": {},
        "strong_fingerprints": strong_fps,
        "external_scan_digests": {},
        "capture_mode": "headless",
        "workspace_view": {"view": "browser", "plotsTab": "plot"},
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    return payload


def _make_hub_archive(
    outer_scan_id: object,
    orig_path: object,
    *,
    manifest_scan_id: str = "x",
    include_scan_id: bool = True,
    include_path: bool = True,
) -> dict:
    manifest = {
        "schema": "fiberhmm.scan.v1",
        "scan_id": manifest_scan_id,
        "modules": {},
        "reference": {"contigs": [["chr1", 1000]]},
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
    raw = buf.getvalue()
    out = {
        "size": len(raw),
        "sha256": sha256_hex(raw),
        "archive": base64.b64encode(raw).decode("ascii"),
    }
    if include_scan_id:
        out["scanId"] = outer_scan_id
    if include_path:
        out["path"] = orig_path
    return out


def _make_frozen_run(
    job_id: str,
    *,
    result_obj: dict,
    sources: dict,
    manual_curation: object | None = None,
) -> dict:
    payload_obj: dict = {"result": result_obj, "message": "frozen"}
    if manual_curation is not None:
        payload_obj["manual_curation"] = manual_curation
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


def _pack_v3_bundle(
    payload: dict,
    *,
    cp_id: str = "cp-r6bundle01",
    kind: str = "manual",
    created_at: str = TS,
) -> tuple[list[dict], dict[str, str]]:
    raw = canonical_json_bytes(payload)
    digest = sha256_hex(raw)
    gz = gzip.compress(raw)
    entry = {
        "id": cp_id,
        "name": "Embedded",
        "kind": kind,
        "pinned": False,
        "created_at": created_at,
        "updated_at": created_at,
        "state_ref": digest,
        "object_refs": [digest],
        "content_digest": payload["content_digest"],
        "summary": {},
    }
    return [entry], {digest: base64.b64encode(gz).decode("ascii")}


# ---------------------------------------------------------------------------
# N2: Backend require_empty_workspace refuses automatic launch recovery after dataset added at gen 1
# ---------------------------------------------------------------------------

def test_r6_n2_require_empty_workspace_refuses_recovery_after_gen1_dataset_add(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, state):
        # Save an empty recovery snapshot first
        create_checkpoint(state, name="Seed")
        pid = workspace_project_id(state)
        saved = save_recovery_snapshot(state)["recovery"]

        # Add the demo BAM at the SAME workspace generation 1
        gen_before = workspace_generation(state)
        state.add_dataset("demo", str(DEMO_BAM), "Demo")
        assert workspace_generation(state) == gen_before

        # Automatic launch recovery (require_empty_workspace=True) MUST be refused 409!
        resp = client.post(
            "/api/checkpoints/recovery/restore",
            headers={"X-FiberBrowser-Project-Id": pid},
            json={
                "project_id": pid,
                "expected_generation": gen_before,
                "expected_digest": saved["content_digest"],
                "expected_updated_at": saved["updated_at"],
                "require_empty_workspace": True,
            },
        )
        assert resp.status_code == 409
        assert resp.json()["code"] == "workspace_not_empty"
        assert list(state.dataset_order) == ["demo"]

        # Explicit user-authorized manual recovery (require_empty_workspace=False) still works!
        resp_manual = client.post(
            "/api/checkpoints/recovery/restore",
            headers={"X-FiberBrowser-Project-Id": pid},
            json={
                "project_id": pid,
                "expected_generation": gen_before,
                "expected_digest": saved["content_digest"],
                "expected_updated_at": saved["updated_at"],
                "require_empty_workspace": False,
            },
        )
        assert resp_manual.status_code == 200
        assert list(state.dataset_order) == []


# ---------------------------------------------------------------------------
# H1: Malformed nested panel_genomes, clustering, and frontend.footprintGroups return typed 400/409 (zero 500)
# ---------------------------------------------------------------------------

def test_r6_h1_nested_malformed_state_refused_without_http_500(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        demo_ds = [{"id": "demo", "paths": [str(DEMO_BAM)]}]
        variants = [
            ("pg_contexts_list", demo_ds, {"panel_genomes": {"contexts": ["bad"]}}, {}),
            ("cl_assign_list", demo_ds, {"clustering": {"demo": {"assignments": [1, 2, 3]}}}, {}),
            ("cl_refill_list", demo_ds, {"clustering": {"demo": {"assignments": {"r1": 0}, "refill": ["bad"]}}}, {}),
            ("fe_fp_groups_num", demo_ds, {}, {"footprintGroups": 123}),
        ]
        for label, ds_list, sess_extra, fe_extra in variants:
            payload = _make_payload(label, datasets=ds_list, session_extra=sess_extra, frontend_extra=fe_extra)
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
            assert resp.status_code in (400, 409), f"{label} gave {resp.status_code}: {resp.text}"
            with pytest.raises(CheckpointRefusalError):
                check_restore_preflight(state, payload)


# ---------------------------------------------------------------------------
# H2 & R4-2: Expired direct tokens refused; tokenless restore & prefix attacks cannot steal reservations
# ---------------------------------------------------------------------------

def test_r6_h2_and_r4_2_expired_direct_tokens_tokenless_isolation_and_prefix_attack(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, ws_a):
        target = create_checkpoint(ws_a, name="Target T")["checkpoint"]
        pid = workspace_project_id(ws_a)
        ws_b = BrowserState(None)
        open_project(ws_b, pid)

        # 1) Direct restore & branch MUST fail closed on expired protection token after backup deletion
        clock = [time.monotonic()]
        with patch("services.checkpoint_store.time.monotonic", side_effect=lambda: clock[0]), \
             patch("services.checkpoints.time.monotonic", side_effect=lambda: clock[0]):
            s_res = create_checkpoint(
                ws_a, name="Safety1", kind="automatic", reason="before_restore",
                protect_checkpoint_id=target["id"],
            )
            expired_tok = s_res["protection_token"]
            clock[0] += 300.0
            assert delete_checkpoint(ws_a, s_res["checkpoint"]["id"])["success"] is True

            with pytest.raises(CheckpointRefusalError) as exc_r:
                restore_checkpoint(ws_a, target["id"], protection_token=expired_tok)
            assert exc_r.value.code == "reservation_expired"

            with pytest.raises(CheckpointRefusalError) as exc_b:
                branch_checkpoint(ws_a, target["id"], name="B", protection_token=expired_tok)
            assert exc_b.value.code == "reservation_expired"

        # 2) Unrelated peer tokenless restore MUST NOT consume ws_a's protection token,
        #    while ws_a advancing its OWN generation MUST invalidate gen-1 protection tokens (R8-H08).
        s2 = create_checkpoint(
            ws_a, name="Safety2", kind="automatic", reason="before_restore",
            protect_checkpoint_id=target["id"],
        )
        tok2 = s2["protection_token"]
        b2_id = s2["checkpoint"]["id"]

        # Unrelated peer tokenless restore succeeds without consuming ws_a's token
        assert restore_checkpoint(ws_b, target["id"])["success"] is True

        # Original safety backup MUST STILL be protected and tok2 STILL valid for prepare on ws_a (same gen)!
        with pytest.raises(CheckpointRefusalError) as exc_del2:
            delete_checkpoint(ws_a, b2_id)
        assert exc_del2.value.code == "checkpoint_target_reserved"

        prep2 = prepare_checkpoint_restore(ws_a, target["id"], protection_token=tok2)
        assert prep2["success"] is True
        # Clean up via commit
        assert restore_checkpoint(ws_a, target["id"], prepare_id=prep2["prepare_id"])["success"] is True
        assert delete_checkpoint(ws_a, b2_id)["success"] is True

        # Now prove R8-H08: a token minted at ws_a's old generation is REJECTED once ws_a advances generation!
        s2_gen = create_checkpoint(
            ws_a, name="SafetyGenBound", kind="automatic", reason="before_restore",
            protect_checkpoint_id=target["id"],
        )
        tok_old_gen = s2_gen["protection_token"]
        assert restore_checkpoint(ws_a, target["id"])["success"] is True
        with pytest.raises(CheckpointRefusalError) as exc_stale_gen:
            prepare_checkpoint_restore(ws_a, target["id"], protection_token=tok_old_gen)
        assert exc_stale_gen.value.code == "reservation_expired"

        # 3) R4-2 prefix attack: peer passing protection_token="op" on failed restore CANNOT release branch child op: reservation!
        orig_unhide = CheckpointStore.unhide_checkpoint
        attack_obs = {"child_id": None, "after_attack": None}

        def _attack_from_peer(cid: str):
            out = {}

            def _worker():
                # Peer attempts malicious prefix token "op" on failing restore
                try:
                    restore_checkpoint(ws_b, target["id"], prepare_id="prep-missing", protection_token="op")
                except CheckpointRefusalError:
                    pass
                # Now attempt peer deletion of the active branch child!
                try:
                    delete_checkpoint(ws_b, cid)
                    out["status"] = "deleted"
                except CheckpointRefusalError as exc:
                    out["status"] = exc.code

            t = threading.Thread(target=_worker)
            t.start()
            t.join(timeout=5.0)
            return out["status"]

        def _intercept_unhide(self, cid, *args, **kwargs):
            res = orig_unhide(self, cid, *args, **kwargs)
            if attack_obs["child_id"] is None:
                attack_obs["child_id"] = cid
                attack_obs["after_attack"] = _attack_from_peer(cid)
            return res

        with patch.object(CheckpointStore, "unhide_checkpoint", _intercept_unhide):
            br = branch_checkpoint(ws_a, target["id"], name="ProtectedBranch")
        assert br["success"] is True
        assert attack_obs["after_attack"] == "checkpoint_target_reserved"
        assert CheckpointStore(pid).get_record(br["checkpoint"]["id"]) is not None


# ---------------------------------------------------------------------------
# H10: Hub missing/malformed/duplicate identities & frozen consensus source/index parity
# ---------------------------------------------------------------------------

def test_r6_h10_hub_identity_and_frozen_consensus_restoration_parity(tmp_path):
    ws = BrowserState(None)
    demo_ds = [{"id": "demo", "paths": [str(DEMO_BAM)]}]

    hub_missing_id = _make_hub_archive(None, "/p/scan", include_scan_id=False)
    hub_missing_path = _make_hub_archive("x", None, include_path=False)
    hub_list_id = _make_hub_archive(["x"], "/p/scan")
    hub_dup_a = _make_hub_archive("dup", "/p/a", manifest_scan_id="dup")
    hub_dup_b = _make_hub_archive("dup", "/p/b", manifest_scan_id="dup")

    valid_result_obj = {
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
    valid_sources = {"demo": {"paths": [str(DEMO_BAM)], "files": [[str(DEMO_BAM), DEMO_BAM.stat().st_size]]}}
    valid_run = _make_frozen_run("r_valid", result_obj=valid_result_obj, sources=valid_sources)
    bad_curation_run = _make_frozen_run(
        "r_badcur",
        result_obj=valid_result_obj,
        sources=valid_sources,
        manual_curation={"schema": "fiberbrowser.family_curation.v1", "catalog_digest": "wrong", "revision": 0, "cursor": 0, "history": []},
    )
    bad_sources_empty = _make_frozen_run(
        "r1",
        result_obj=valid_result_obj,
        sources={"demo": {"paths": [], "files": []}},
    )
    bad_sources_types = _make_frozen_run(
        "r2",
        result_obj=valid_result_obj,
        sources={"demo": {"paths": [123], "files": [["/x", "not-an-int"]]}},
    )
    bad_sources_unrelated = _make_frozen_run(
        "r3",
        result_obj=valid_result_obj,
        sources={"demo": {"paths": ["/other/unrelated.bam"], "files": [["/other/unrelated.bam", 123]]}},
    )
    bad_missing_params = _make_frozen_run(
        "r4",
        result_obj={"manifest": {"region": {}, "datasets": [{"dataset_id": "demo", "chemistry": "DddA"}]}, "datasets": {"demo": {"units": []}}},
        sources=valid_sources,
    )

    # Positive control: schema-valid frozen consensus run passes ALL 3 eligibility stages!
    valid_payload = _make_payload(
        "cr_valid",
        datasets=demo_ds,
        session_extra={"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": "r_valid", "runs": [valid_run]}},
    )
    check_capture_refusals(ws, valid_payload["session"], valid_payload["session"]["frontend"])
    st_ok = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    e_ok, o_ok = _pack_v3_bundle(valid_payload, cp_id="cp-crvalid01")
    st_ok.stage_import_project_bundle(entries=e_ok, objects=o_ok)
    check_restore_preflight(ws, valid_payload)

    cases = [
        ("hub_missing_id", "unsupported_unembedded_hub_scan", [], {"hub_scans": [hub_missing_id]}, {"featureHub": {"scans": [{"path": "/p/scan", "embedding": "embedded"}]}}),
        ("hub_missing_path", "unsupported_unembedded_hub_scan", [], {"hub_scans": [hub_missing_path]}, {"featureHub": {"scans": [{"scanId": "x", "embedding": "embedded"}]}}),
        ("hub_list_id", "unsupported_unembedded_hub_scan", [], {"hub_scans": [hub_list_id]}, {"featureHub": {"scans": [{"scanId": ["x"], "path": "/p/scan", "embedding": "embedded"}]}}),
        ("hub_dup_id", "unsupported_unembedded_hub_scan", [], {"hub_scans": [hub_dup_a, hub_dup_b]}, {"featureHub": {"scans": [{"scanId": "dup", "path": "/p/a", "embedding": "embedded"}]}}),
        ("cr_empty_src", "incomplete_consensus_export", demo_ds, {"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": "r1", "runs": [bad_sources_empty]}}, {}),
        ("cr_bad_types", "incomplete_consensus_export", demo_ds, {"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": "r2", "runs": [bad_sources_types]}}, {}),
        ("cr_unrelated", "incomplete_consensus_export", demo_ds, {"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": "r3", "runs": [bad_sources_unrelated]}}, {}),
        ("cr_no_params", "incomplete_consensus_export", demo_ds, {"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": "r4", "runs": [bad_missing_params]}}, {}),
        ("cr_bad_cur", "incomplete_consensus_export", demo_ds, {"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": "r_badcur", "runs": [bad_curation_run]}}, {}),
    ]

    for label, expected_code, ds_list, sess_extra, fe_extra in cases:
        payload = _make_payload(label, datasets=ds_list, session_extra=sess_extra, frontend_extra=fe_extra)
        with pytest.raises(CheckpointRefusalError) as c_exc:
            check_capture_refusals(ws, payload["session"], payload["session"]["frontend"])
        assert c_exc.value.code == expected_code, f"capture {label}: {c_exc.value.code}"

        st = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        entries, objects = _pack_v3_bundle(payload, cp_id=f"cp-{label[:10]}")
        with pytest.raises(CheckpointRefusalError) as i_exc:
            st.stage_import_project_bundle(entries=entries, objects=objects)
        assert i_exc.value.code == expected_code, f"import {label}: {i_exc.value.code}"

        with pytest.raises(CheckpointRefusalError) as p_exc:
            check_restore_preflight(ws, payload)
        assert p_exc.value.code == expected_code, f"preflight {label}: {p_exc.value.code}"


# ---------------------------------------------------------------------------
# H11: BrowserClient._workspace_has_work covers contact-map-only & selectedFeatures-only
# ---------------------------------------------------------------------------

def test_r6_h11_python_client_detects_contact_map_and_selected_features(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (http_client, state):
        bc = _client_on(http_client)
        assert bc._workspace_has_work() is False

        # 1) Selected features only via live_figure_state
        state.live_figure_state = {
            "workspace_generation": workspace_generation(state),
            "viewport": {"chrom": "chr19", "start": 1, "end": 100},
            "frontend_state": {"selectedFeatures": [{"id": "feat-1", "chrom": "chr19", "start": 10, "end": 50}]},
        }
        assert bc._workspace_has_work() is True

        # Clear live_figure_state -> empty again
        state.live_figure_state = None
        assert bc._workspace_has_work() is False

        # 2) Contact map only via /api/dafc/status
        orig_get = bc._get

        def _get_with_cm(endpoint, params=None, **kwargs):
            if endpoint == "/api/dafc/status":
                return {"loaded": True, "cool_file": "/data/map.mcool"}
            return orig_get(endpoint, params, **kwargs)

        with patch.object(bc, "_get", side_effect=_get_with_cm):
            assert bc._workspace_has_work() is True


# ---------------------------------------------------------------------------
# R5-2: Publishing blocks pruning; expired active auto reconciled on import & list
# ---------------------------------------------------------------------------

def test_r6_r5_2_publishing_blocks_pruning_and_expired_active_auto_reconciled(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    old_ts = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()

    # 1) Direct publishing guard blocks list_records(prune_expired=True)
    pid = new_project_id()
    st = CheckpointStore(pid, root_dir=str(tmp_path / "projects"))
    rec = st.save_checkpoint(
        name="OldAuto", kind="automatic", payload=_make_payload("old"), summary={}, created_at=old_ts,
    )
    st.begin_project_publication()
    try:
        assert len(st.list_records(prune_expired=True)) == 1
    finally:
        st.end_project_publication()

    # 2) Importing a v3 bundle declaring an expired unpinned auto as active does NOT leave a dangling active_id!
    with state_client(standalone_app, {}) as (client, state):
        entries, objects = _pack_v3_bundle(_make_payload("exp"), cp_id="cp-expauto01", kind="automatic", created_at=old_ts)
        resp = client.post("/api/session/import", json={
            "session": {
                "version": "3.0",
                "project": {"active_checkpoint_id": "cp-expauto01"},
                "active": {"version": "2.0", "viewport": {"chrom": "chr19", "start": 1, "end": 100}, "datasets": []},
                "checkpoints": {"entries": entries},
                "objects": objects,
                "thumbnails": {},
            },
            "import_checkpoints": True,
        })
        assert resp.status_code == 200
        assert active_checkpoint_id(state) is None
        listed = list_checkpoints(state)
        assert listed["active_checkpoint_id"] is None
        assert listed["checkpoints"] == []

        # 3) Active auto is protected from age eviction (R11-H10); once inactive & expired,
        #    a dangling active_id pointing to the missing record reconciles to None & bumps revision!
        open_project(state, pid)
        rec_active = CheckpointStore(pid, root_dir=str(tmp_path / "projects")).save_checkpoint(
            name="OldActiveAuto", kind="automatic", payload=_make_payload("old-active"), summary={}, created_at=old_ts,
        )
        from services.workspace_generation import checkpoint_revision, set_active_checkpoint_id
        set_active_checkpoint_id(state, rec_active["id"])
        listed_protected = list_checkpoints(state)
        assert [c["id"] for c in listed_protected["checkpoints"]] == [rec_active["id"]]
        assert listed_protected["active_checkpoint_id"] == rec_active["id"]

        # Unset active -> age expiry prunes it; setting dangling active_id afterwards reconciles to None!
        set_active_checkpoint_id(state, None)
        assert list_checkpoints(state)["checkpoints"] == []
        set_active_checkpoint_id(state, rec_active["id"])
        rev_before = checkpoint_revision(state)
        listed2 = list_checkpoints(state)
        assert listed2["checkpoints"] == []
        assert listed2["active_checkpoint_id"] is None
        assert listed2["checkpoint_revision"] > rev_before


# ---------------------------------------------------------------------------
# R5-3: Already-acked superseded op still returns hydrated=False; wrong gen does not kill live op
# ---------------------------------------------------------------------------

def test_r6_r5_3_superseded_waiter_hydrated_false_and_wrong_gen_preserves_live_op(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        note_browser_tab(state, "tab-1", window_id="win-1", visible=True)
        cp = create_checkpoint(state, name="T")["checkpoint"]

        r2 = restore_checkpoint(state, cp["id"])
        op2, gen2 = r2["op_id"], r2["workspace_generation"]
        # ACK gen 2 while it IS current
        ok2 = acknowledge_browser_restore(state, op_id=op2, workspace_gen=gen2, verification={"verified": True})
        assert ok2["success"] is True

        # Now commit gen 3 -> supersedes op2!
        r3 = restore_checkpoint(state, cp["id"])
        op3, gen3 = r3["op_id"], r3["workspace_generation"]
        assert gen3 == gen2 + 1

        # Waiter resuming for op2 MUST see hydrated=False & status="superseded"!
        w2 = wait_for_restore_ack(state, op2, timeout=0.5)
        assert w2["status"] == "superseded"
        assert w2["stale"] is True
        assert w2["hydrated"] is False

        # Wrong older generation paired with CURRENT op3 MUST return 409 WITHOUT killing op3!
        bad_ack = client.post(
            "/api/checkpoints/browser/restore_ack",
            json={"op_id": op3, "workspace_generation": gen2, "verification": {"verified": True}},
        )
        assert bad_ack.status_code == 409
        assert bad_ack.json()["error"] == "workspace_generation_mismatch"

        # Subsequent correct ACK for op3 at gen3 MUST STILL SUCCEED!
        good_ack = client.post(
            "/api/checkpoints/browser/restore_ack",
            json={"op_id": op3, "workspace_generation": gen3, "verification": {"verified": True}},
        )
        assert good_ack.status_code == 200
        assert good_ack.json()["success"] is True
        assert good_ack.json()["matched"] is True


# ---------------------------------------------------------------------------
# R5-6: Coherent listing across same-project mutations & hydration active/rename reconciliation
# ---------------------------------------------------------------------------

def test_r6_r5_6_same_project_listing_and_hydration_reconciliation(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, state):
        cp_t = create_checkpoint(state, name="T")["checkpoint"]
        restore_checkpoint(state, cp_t["id"])

        # 1) Creating checkpoint B mid-list_checkpoints forces retry -> returned list contains B!
        orig_list = CheckpointStore.list_records
        injected = {"done": False}

        def _create_mid_list(self, *args, **kwargs):
            recs = orig_list(self, *args, **kwargs)
            if not injected["done"]:
                injected["done"] = True
                create_checkpoint(state, name="B_mid")
            return recs

        with patch.object(CheckpointStore, "list_records", _create_mid_list):
            listed = list_checkpoints(state)
        names = [c["name"] for c in listed["checkpoints"]]
        assert "B_mid" in names
        b_rec = next(c for c in listed["checkpoints"] if c["name"] == "B_mid")
        assert listed["active_checkpoint_id"] == b_rec["id"]

        # 2) get_workspace_hydration reflects active B (not stale T!)
        hyd1 = get_workspace_hydration(state)
        assert hyd1["active_checkpoint_id"] == b_rec["id"]
        assert hyd1["checkpoint"]["id"] == b_rec["id"]
        assert hyd1["checkpoint"]["name"] == "B_mid"

        # 3) Renaming B without generation change -> get_workspace_hydration reflects new name & revision!
        upd = update_checkpoint(state, b_rec["id"], name="B_renamed")
        hyd2 = get_workspace_hydration(state)
        assert hyd2["checkpoint_revision"] == upd["checkpoint_revision"]
        assert hyd2["checkpoint"]["name"] == "B_renamed"


# ---------------------------------------------------------------------------
# R5-9: Late prepare cannot evict current-gen prepares; legacy v2 import retires obsolete ops
# ---------------------------------------------------------------------------

def test_r6_r5_9_late_prepare_cannot_evict_current_and_v2_import_retires_ops(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, state):
        note_browser_tab(state, "tab-1", window_id="win-1", visible=True)
        cp = create_checkpoint(state, name="CP")["checkpoint"]

        # 1) Late gen-1 prepare finishing after gen-2 commit + 4 valid gen-2 prepares
        orig_stage = __import__("services.checkpoints", fromlist=["restore_session_into_state"]).restore_session_into_state
        gen2_preps: list[str] = []
        triggered = {"done": False}

        def _delay_gen1_prepare(*args, **kwargs):
            out = orig_stage(*args, **kwargs)
            if not triggered["done"]:
                triggered["done"] = True
                # Commit gen 2 and fill all 4 prepare slots for gen 2!
                restore_checkpoint(state, cp["id"])
                for _ in range(4):
                    gen2_preps.append(prepare_checkpoint_restore(state, cp["id"])["prepare_id"])
            return out

        with patch("services.checkpoints.restore_session_into_state", side_effect=_delay_gen1_prepare):
            with pytest.raises(WorkspaceReplacedError):
                prepare_checkpoint_restore(state, cp["id"])

        # ALL 4 valid gen-2 prepares (including the oldest!) MUST remain intact!
        prepared_map = state.__dict__["_checkpoint_runtime"]["prepared"]
        for p_id in gen2_preps:
            assert p_id in prepared_map

        # 2) Legacy v2 session import retires pending hydrate op from previous generation!
        r_prev = restore_checkpoint(state, cp["id"])
        op_prev = r_prev["op_id"]
        assert pending_checkpoint_op(state)["op_id"] == op_prev

        v2_req = SessionImportRequest(session={
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 100, "end": 500},
            "datasets": [],
        })
        import_session_for_request(state, v2_req)
        assert pending_checkpoint_op(state) is None
        w_prev = wait_for_restore_ack(state, op_prev, timeout=0.5)
        assert w_prev["status"] == "superseded"
        assert w_prev["hydrated"] is False


# ---------------------------------------------------------------------------
# R6-1: Stale panel-scoped v3 export refused 409 (never mixes project A datasets with project B history)
# ---------------------------------------------------------------------------

def test_r6_1_stale_panel_v3_export_refused_409(standalone_app, tmp_path, monkeypatch):
    from routers.sessions import export_session

    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        state.genome_contexts = {"custom:p": BrowserState(None)}
        stale_panel_view = genome_view(state, "custom:p")

        # Switch to project B and replace workspace with empty v3 active session
        pid_b = new_project_id()
        CheckpointStore(pid_b).save_checkpoint(
            name="new", kind="manual", payload=_make_payload("new"), summary={}, created_at=TS,
        )
        open_project(state, pid_b)
        imp = client.post("/api/session/import", json={
            "session": {
                "version": "3.0",
                "active": {"version": "2.0", "viewport": {"chrom": "chr1", "start": 1, "end": 100}, "datasets": []},
            },
        })
        assert imp.status_code == 200

        prev_check = lock_order.CHECK
        lock_order.CHECK = True
        try:
            resp = asyncio.run(export_session(
                SessionExportRequest(chrom="chr1", start=0, end=100, include_checkpoints=True),
                state=stale_panel_view,
                dafc_state=None,
            ))
            assert resp.status_code == 409
            body = json.loads(resp.body)
            assert body["code"] == "workspace_replaced"
        finally:
            lock_order.CHECK = prev_check


# ---------------------------------------------------------------------------
# R6-2: Headless checkpoint capture never mixes gen-1 live_figure_state with gen-2 datasets
# ---------------------------------------------------------------------------

def test_r6_2_headless_capture_atomic_with_live_figure_state(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        state.live_figure_state = {
            "workspace_generation": 1,
            "viewport": {"chrom": "chr19", "start": 100, "end": 500},
            "frontend_state": {"catalog": [{"id": "cat-A"}], "panels": [{"id": "p1", "datasetId": "demo"}]},
        }
        state._current_chrom, state._current_start, state._current_end = "chr19", 100, 500

        # Capture headless checkpoint while a concurrent writer holds state_lock(ws) and replaces gen 1 -> gen 2!
        from services.genome_loading import state_lock
        lock_acquired = threading.Event()
        release_writer = threading.Event()
        capture_out: dict = {}

        def _capture_worker():
            capture_out["res"] = create_checkpoint(state, name="Gen2Coherent")

        with state_lock(state):
            t = threading.Thread(target=_capture_worker)
            t.start()
            # Give create_checkpoint time to enter and block waiting on state_lock(state)
            time.sleep(0.05)
            # While holding state_lock(state), atomically replace gen 1 -> gen 2 (datasets=[], chrom=chr1, catalog-B)
            state.datasets.clear()
            state.dataset_order.clear()
            state._current_chrom, state._current_start, state._current_end = "chr1", 10, 200
            state.live_figure_state = {
                "workspace_generation": 2,
                "viewport": {"chrom": "chr1", "start": 10, "end": 200},
                "frontend_state": {"catalog": [{"id": "cat-B"}], "panels": []},
            }
            from services.workspace_generation import bump_workspace_generation
            bump_workspace_generation(state)
            lock_acquired.set()
            release_writer.set()
        t.join(timeout=5.0)
        assert not t.is_alive()

        res = capture_out["res"]
        pid = workspace_project_id(state)
        _, payload = CheckpointStore(pid).load_payload(res["checkpoint"]["id"])
        sess = payload["session"]
        assert sess["datasets"] == []
        assert sess["viewport"]["chrom"] == "chr1"
        assert (sess.get("frontend") or {}).get("catalog") == [{"id": "cat-B"}]
