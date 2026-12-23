"""Comprehensive backend regression tests for Checkpoints Phase 2 Review R1 findings (#1-#34)."""
from __future__ import annotations

import copy
import inspect
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient

from browser_client import BrowserClient, CheckpointError
from models.requests import MergeDatasetsRequest, SessionExportRequest, UnmergeDatasetsRequest
from realpath_helpers import DEMO_BAM, state_client
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    build_checkpoint_comparison,
    build_checkpoint_summary,
    check_capture_refusals,
    compute_payload_content_digest,
    find_active_jobs,
)
from services.checkpoint_store import (
    CheckpointStore,
    canonical_json_bytes,
    list_projects,
)
from services.checkpoints import (
    branch_checkpoint,
    create_checkpoint,
    open_project,
    prepare_checkpoint_restore,
    restore_checkpoint,
    save_recovery_snapshot,
)
from services.dataset_endpoint import merge_datasets_for_request, unmerge_dataset_for_request
from services.session_files import _BASIC_FP_CACHE, _INDEX_SHA_CACHE, _STRONG_FP_CACHE, strong_file_fingerprint
from services.sessions_endpoint import build_session_export_for_request
from services.workspace_generation import (
    WorkspaceReplacedError,
    bind_request_generation,
    bump_workspace_generation,
    reset_request_generation,
    workspace_generation,
    workspace_project_id,
)

TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII="
)
TINY_PNG_DATA_URL = f"data:image/png;base64,{TINY_PNG_B64}"
ROOT = Path(__file__).resolve().parents[1]
TS = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc).isoformat()


def _make_payload(tag: str, *, extra_size: int = 0, frontend_extra: dict | None = None) -> dict:
    fe: dict = {"sessionName": tag}
    if extra_size > 0:
        fe["blob"] = "x" * extra_size
    if frontend_extra:
        fe.update(frontend_extra)
    payload = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [{"id": "ds1", "label": tag, "paths": [str(DEMO_BAM)]}],
            "clustering": {"ds1": {"assignments": {f"r_{i}_{tag}": i % 3 for i in range(20)}}},
            "frontend": fe,
        },
        "read_settings": {"revision": 1},
        "panel_read_scopes": {"ds1": {"panel_id": "ds1", "dataset_id": "ds1", "displayed_ids": ["r_0"]}},
        "strong_fingerprints": {
            str(DEMO_BAM): {
                "size": 1024,
                "head_sha256": "a" * 64,
                "tail_sha256": "b" * 64,
                "full_sha256": "c" * 64,
                "index_scheme": "v2",
                "has_index": False,
            },
        },
        "capture_mode": "headless",
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    return payload


class _TestClientSessionAdapter:
    def __init__(self, test_client):
        self._tc = test_client
        self.headers = {}

    def request(self, method, url, **kwargs):
        path = url.split("://", 1)[-1]
        path = path[path.index("/"):] if "/" in path else "/"
        headers = {**self.headers, **(kwargs.pop("headers", None) or {})}
        kwargs.pop("timeout", None)
        return self._tc.request(method, path, headers=headers, **kwargs)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def patch(self, url, **kwargs):
        return self.request("PATCH", url, **kwargs)

    def delete(self, url, **kwargs):
        return self.request("DELETE", url, **kwargs)


def _client_on(test_client) -> BrowserClient:
    bc = BrowserClient.__new__(BrowserClient)
    bc.url = "http://testserver"
    bc.token = None
    bc.workspace = None
    bc._session = _TestClientSessionAdapter(test_client)
    return bc


def _capture_into(box: list[BaseException], fn):
    try:
        fn()
    except BaseException as exc:
        box.append(exc)


# ---------------------------------------------------------------------------
# Finding #1 — v3 import transactional atomicity
# ---------------------------------------------------------------------------

def test_r1_01_v3_import_transactional_on_bad_version_null_datasets_and_publish_failure(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, state):
        cp_res = create_checkpoint(state, name="Orig CP", kind="manual", wait_for_browser=False)
        orig_pid = cp_res["checkpoint"]["project_id"]
        orig_gen = workspace_generation(state)
        orig_ds_ids = list(state.datasets.keys())
        orig_projects = {p["project_id"] for p in list_projects(root_dir=str(tmp_path / "ckpts"))}
        orig_manifest_bytes = (tmp_path / "ckpts" / orig_pid / "manifest.json").read_bytes()

        exported_pkg = build_session_export_for_request(
            state, SessionExportRequest(include_checkpoints=True)
        )
        exported = exported_pkg["session"]
        assert exported["version"] == "3.0"

        # 1a) Unsupported active version -> rejected without orphan project or workspace change
        bad_ver = copy.deepcopy(exported)
        bad_ver["active"]["version"] = "99.0"
        r1 = tc.post("/api/session/import", json={"session": bad_ver})
        assert r1.status_code >= 400 or r1.json().get("success") is False
        assert list(state.datasets.keys()) == orig_ds_ids
        assert workspace_generation(state) == orig_gen
        assert workspace_project_id(state) == orig_pid
        assert {p["project_id"] for p in list_projects(root_dir=str(tmp_path / "ckpts"))} == orig_projects
        assert (tmp_path / "ckpts" / orig_pid / "manifest.json").read_bytes() == orig_manifest_bytes

        # 1b) Malformed active (datasets: null) -> rejected cleanly; existing datasets preserved
        null_ds = copy.deepcopy(exported)
        null_ds["active"]["datasets"] = None
        r2 = tc.post("/api/session/import", json={"session": null_ds})
        assert r2.status_code >= 400 or r2.json().get("success") is False
        assert list(state.datasets.keys()) == orig_ds_ids
        assert workspace_generation(state) == orig_gen
        assert {p["project_id"] for p in list_projects(root_dir=str(tmp_path / "ckpts"))} == orig_projects

        # 1c) Failure during bundle publication -> active workspace & generation & original project preserved
        with patch.object(CheckpointStore, "publish_staged_project_bundle", side_effect=OSError("disk full")):
            r3 = tc.post("/api/session/import", json={"session": copy.deepcopy(exported)})
        assert r3.status_code >= 400
        assert list(state.datasets.keys()) == orig_ds_ids
        assert workspace_generation(state) == orig_gen
        assert workspace_project_id(state) == orig_pid
        assert {p["project_id"] for p in list_projects(root_dir=str(tmp_path / "ckpts"))} == orig_projects
        assert (tmp_path / "ckpts" / orig_pid / "manifest.json").read_bytes() == orig_manifest_bytes


# ---------------------------------------------------------------------------
# Finding #2 — Personal-server remote / viewer cannot export checkpoints
# ---------------------------------------------------------------------------

def test_r1_02_personal_server_remote_and_viewer_cannot_export_checkpoints(standalone_app, tmp_path, monkeypatch):
    from services import local_auth, remote_access, runtime

    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    monkeypatch.setattr(runtime, "_public_mode", False)
    monkeypatch.setattr(runtime, "_lab_mode", False)
    auth_hdrs = local_auth.auth_headers()

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_tc, state):
        create_checkpoint(state, name="Owner Secret CP", kind="manual", wait_for_browser=False)

        # Owner loopback -> allowed to export with checkpoints
        owner = TestClient(standalone_app, client=("127.0.0.1", 51001), base_url="http://localhost:8757", headers=auth_hdrs)
        r_owner = owner.post("/api/session/export", json={"include_checkpoints": True})
        assert r_owner.status_code == 200
        assert r_owner.json()["version"] == "3.0"

        # Personal-server remote phone -> 403 for include_checkpoints=True, 200 for ordinary export
        phone = TestClient(standalone_app, client=("192.168.1.23", 51234), base_url="http://192.168.1.10:8757", headers=auth_hdrs)
        r_phone_ckpt = phone.post("/api/session/export", json={"include_checkpoints": True})
        assert r_phone_ckpt.status_code == 403
        assert r_phone_ckpt.json()["code"] == "checkpoints_unavailable_in_mode"

        r_phone_plain = phone.post("/api/session/export", json={"include_checkpoints": False})
        assert r_phone_plain.status_code == 200
        assert r_phone_plain.json()["version"] == "2.0"

        # Proxy-header viewer downgrade -> also 403 for include_checkpoints=True
        proxied = TestClient(
            standalone_app,
            client=("127.0.0.1", 51002),
            base_url="http://localhost:8757",
            headers={**auth_hdrs, "X-Forwarded-For": "203.0.113.5"},
        )
        r_proxied = proxied.post("/api/session/export", json={"include_checkpoints": True})
        assert r_proxied.status_code == 403

        # Public mode -> 403 for include_checkpoints=True
        monkeypatch.setattr(runtime, "_public_mode", True)
        r_pub = owner.post("/api/session/export", json={"include_checkpoints": True})
        assert r_pub.status_code == 403
        monkeypatch.setattr(runtime, "_public_mode", False)

        # Authorized lab member -> allowed even when remote_access sees remote client IP!
        from types import SimpleNamespace
        monkeypatch.setattr(runtime, "_lab_mode", True)
        with patch.object(runtime, "current_lab_user", return_value=SimpleNamespace(name="alice")), patch.object(
            remote_access, "current_request_is_remote", return_value=True
        ):
            res_lab = build_session_export_for_request(
                state, SessionExportRequest(include_checkpoints=True)
            )
            assert res_lab["session"]["version"] == "3.0"


# ---------------------------------------------------------------------------
# Finding #3 — Index sync failure never corrupts committed checkpoints or recovery
# ---------------------------------------------------------------------------

def test_r1_03_index_sync_failure_preserves_committed_checkpoints_and_recovery(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_tc, state):
        with patch.object(CheckpointStore, "_sync_index_locked", side_effect=OSError("index write denied")):
            cp1 = create_checkpoint(state, name="CP1", kind="manual", wait_for_browser=False)["checkpoint"]
            cp2 = branch_checkpoint(state, cp1["id"], name="Branch1", wait_for_browser=False)["checkpoint"]
            pid = cp1["project_id"]
            store = CheckpointStore(pid, root_dir=str(tmp_path / "ckpts"))
            rec1 = store.save_recovery(payload=_make_payload("rec1"), summary={}, updated_at=TS, boot_id="b1")
            rec2 = store.save_recovery(payload=_make_payload("rec2"), summary={}, updated_at=TS, boot_id="b2")

        reopened = CheckpointStore(pid, root_dir=str(tmp_path / "ckpts"))
        ids = {r["id"] for r in reopened.list_records()}
        assert cp1["id"] in ids and cp2["id"] in ids
        _, p1 = reopened.load_payload(cp1["id"])
        _, p2 = reopened.load_payload(cp2["id"])
        assert p1["schema"] == CHECKPOINT_PAYLOAD_SCHEMA
        assert p2["schema"] == CHECKPOINT_PAYLOAD_SCHEMA
        rec_meta, rec_payload = reopened.load_recovery_payload()
        assert rec_meta["content_digest"] == rec2["content_digest"]
        assert rec_payload["session"]["frontend"]["sessionName"] == "rec2"
        assert rec1["content_digest"] != rec2["content_digest"]


# ---------------------------------------------------------------------------
# Finding #4 — Auto backup protects restore/branch target & failed save never evicts
# ---------------------------------------------------------------------------

def test_r1_04_protected_ids_and_failed_save_never_evict(tmp_path):
    store = CheckpointStore(
        "proj-prot0001",
        root_dir=str(tmp_path),
        max_manual_checkpoints=10,
        max_auto_checkpoints=1,
        max_project_bytes=200_000,
    )
    a1 = store.save_checkpoint(
        name="Auto A", kind="automatic", reason="before_merge",
        payload=_make_payload("A"), summary={}, created_at=TS,
    )

    # Saving backup B while protecting A keeps A alive so restore/branch of A succeeds!
    b1 = store.save_checkpoint(
        name="Before restoring A",
        kind="automatic",
        reason="before_restore",
        payload=_make_payload("B"),
        summary={},
        created_at=TS,
        protected_ids={a1["id"]},
    )
    ids = {r["id"] for r in store.list_records()}
    assert a1["id"] in ids and b1["id"] in ids
    _, loaded_a = store.load_payload(a1["id"])
    assert loaded_a["session"]["frontend"]["sessionName"] == "A"

    # Over-quota save MUST fail WITHOUT evicting existing automatic checkpoints!
    tiny_store = CheckpointStore(
        "proj-tiny0001",
        root_dir=str(tmp_path),
        max_manual_checkpoints=10,
        max_auto_checkpoints=2,
        max_project_bytes=10_000,
    )
    kept = tiny_store.save_checkpoint(
        name="KeepMe", kind="automatic", payload=_make_payload("keep"), summary={}, created_at=TS,
    )
    big_payload = _make_payload("huge")
    big_payload["session"]["frontend"]["random_blob"] = os.urandom(30_000).hex()
    big_payload["content_digest"] = compute_payload_content_digest(big_payload)
    with pytest.raises(CheckpointRefusalError) as exc:
        tiny_store.save_checkpoint(
            name="TooBig", kind="automatic", payload=big_payload, summary={}, created_at=TS,
        )
    assert exc.value.code == "project_storage_quota_exceeded"
    assert [r["id"] for r in tiny_store.list_records()] == [kept["id"]]
    _, loaded_kept = tiny_store.load_payload(kept["id"])
    assert loaded_kept["session"]["frontend"]["sessionName"] == "keep"


# ---------------------------------------------------------------------------
# Finding #5 — Project switch invalidates suspended capture, prepared restore, and recovery ordering
# ---------------------------------------------------------------------------

def test_r1_05_project_switch_aborts_suspended_capture_prepared_restore_and_stale_recovery(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_tc, state):
        cp_a = create_checkpoint(state, name="In A", kind="manual", wait_for_browser=False)
        proj_a = cp_a["checkpoint"]["project_id"]

        # Create second project B directly on disk
        store_b = CheckpointStore("proj-target02", root_dir=str(tmp_path / "ckpts"))
        store_b.save_checkpoint(name="In B", kind="manual", payload=_make_payload("B"), summary={}, created_at=TS)

        # 5a) Prepared restore against A must be invalidated by open_project(B)
        prep = prepare_checkpoint_restore(state, cp_a["checkpoint"]["id"])
        open_project(state, "proj-target02")
        with pytest.raises((CheckpointRefusalError, KeyError, WorkspaceReplacedError)):
            restore_checkpoint(state, cp_a["checkpoint"]["id"], prepare_id=prep["prepare_id"], wait_for_browser=False)

        # Switch back to A and suspend a capture mid-fingerprinting while another thread opens B
        open_project(state, proj_a)
        entered = threading.Event()
        release = threading.Event()
        from services import session_files as sf_mod
        real_fp = sf_mod.session_strong_fingerprints

        def paused_fp(sess, **kwargs):
            entered.set()
            release.wait(timeout=5.0)
            return real_fp(sess, **kwargs)

        err_box: list[BaseException] = []
        with patch.object(sf_mod, "session_strong_fingerprints", side_effect=paused_fp):
            t = threading.Thread(
                target=lambda: _capture_into(err_box, lambda: create_checkpoint(state, name="RaceCP", kind="manual", wait_for_browser=False))
            )
            t.start()
            assert entered.wait(timeout=5.0)
            open_project(state, "proj-target02")
            release.set()
            t.join(timeout=5.0)

        assert err_box and isinstance(err_box[0], CheckpointRefusalError)
        assert err_box[0].code == "project_switched"
        assert all(r["name"] != "RaceCP" for r in CheckpointStore(proj_a, root_dir=str(tmp_path / "ckpts")).list_records())
        assert all(r["name"] != "RaceCP" for r in store_b.list_records())

        # 5b) Out-of-order concurrent recovery writes: older capture finishing late never overwrites newer
        entered_r1 = threading.Event()
        release_r1 = threading.Event()
        call_n = {"n": 0}

        def staggered_fp(sess, **kwargs):
            call_n["n"] += 1
            if call_n["n"] == 1:
                entered_r1.set()
                release_r1.wait(timeout=5.0)
            return real_fp(sess, **kwargs)

        res1: list[dict] = []
        with patch.object(sf_mod, "session_strong_fingerprints", side_effect=staggered_fp):
            t1 = threading.Thread(
                target=lambda: res1.append(save_recovery_snapshot(state, frontend_state={"sessionName": "OLDER"}))
            )
            t1.start()
            assert entered_r1.wait(timeout=5.0)
            res2 = save_recovery_snapshot(state, frontend_state={"sessionName": "NEWER"})
            release_r1.set()
            t1.join(timeout=5.0)

        assert res2["success"] and not res2.get("skipped")
        assert res1 and res1[0].get("skipped") is True and res1[0].get("reason") == "superseded_recovery"
        _, final_rec = store_b.load_recovery_payload()
        assert final_rec["session"]["frontend"]["sessionName"] == "NEWER"


# ---------------------------------------------------------------------------
# Finding #11 — Complete Phase 3 manual refusals
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("case,expected_code", [
    ("live_lift_type", "unsupported_live_lift"),
    ("lift_source_of", "unsupported_live_lift"),
    ("remote_dataset", "unsupported_remote_source"),
    ("ready_meta_locus", "unsupported_meta_locus"),
    ("provisional_meta_locus", "provisional_meta_locus_pool"),
    ("external_hub_scan", "unsupported_unembedded_hub_scan"),
    ("active_assoc_job", "active_jobs_running"),
    ("oversized_consensus", "incomplete_consensus_export"),
])
def test_r1_11_phase3_manual_refusals_comprehensive(case, expected_code):
    class _DummyState:
        def __init__(self):
            self.datasets = {}
            self.consensus_workflow_jobs = {}
            self.nuc_jobs = {}
            self.scan_jobs = {}
            self.assoc_jobs = {}

    st = _DummyState()
    session: dict = {"version": "2.0", "datasets": [], "frontend": {}}
    fe: dict = {}

    if case == "live_lift_type":
        session["datasets"] = [{"id": "ds1", "data_type": "bam_livelift", "paths": ["/a.bam"]}]
    elif case == "lift_source_of":
        session["datasets"] = [{"id": "ds1", "data_type": "bam", "lift_source_of": "ds_lift", "paths": ["/a.bam"]}]
    elif case == "remote_dataset":
        session["datasets"] = [{"id": "ds1", "data_type": "bam", "is_remote": True, "paths": ["https://example.org/a.bam"]}]
    elif case == "ready_meta_locus":
        fe["metaLocus"] = {"pool_id": "pool1", "status": "ready", "bed_path": "/tmp/regions.bed"}
    elif case == "provisional_meta_locus":
        fe["metaLocus"] = {"pool_id": "pool1", "status": "building", "provisional": True}
    elif case == "external_hub_scan":
        # External durable scan WITHOUT rescanPrompt MUST still be refused!
        session["frontend"]["featureHub"] = {
            "scans": [{"scanId": "scan1", "embedding": "reference", "path": "/tmp/scan.parquet"}],
        }
    elif case == "active_assoc_job":
        st.assoc_jobs = {"aj1": {"status": "running"}}
        assert any(j["kind"] == "hub_assoc" for j in find_active_jobs(st))
    elif case == "oversized_consensus":
        session["consensus_runs"] = {
            "runs": [{"job_id": "run1", "format": "zlib-json", "data": "not-valid-base64-payload!!!"}],
        }

    with pytest.raises(CheckpointRefusalError) as exc:
        check_capture_refusals(st, session, fe)
    assert exc.value.code == expected_code
    assert exc.value.category in {"unsupported", "active_job"}


# ---------------------------------------------------------------------------
# Finding #12 (Python) — Explicit opt-in safety_checkpoint policy in BrowserClient
# ---------------------------------------------------------------------------

def test_r1_12_python_client_safety_checkpoint_and_failure_policy(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, _state):
        bc = _client_on(tc)
        cp1 = bc.checkpoint("Base")
        bc.set_checkpoint_settings(max_auto_checkpoints=1)
        # Mutate state so the automatic pre-restore backup captures new unsaved work
        tc.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 150}]})

        # Restoring cp1 with safety_checkpoint=True creates an automatic backup and succeeds
        bc.restore_checkpoint(cp1["id"], safety_checkpoint=True)
        cps = bc.checkpoints()
        assert any(c["kind"] == "automatic" and c.get("reason") == "before_restore" for c in cps)

        # If safety checkpoint fails, restore MUST raise CheckpointError without mutating workspace!
        with patch.object(bc, "checkpoint", side_effect=CheckpointError("quota full", code="project_storage_quota_exceeded")):
            with pytest.raises(CheckpointError):
                bc.restore_checkpoint(cp1["id"], safety_checkpoint=True)


# ---------------------------------------------------------------------------
# Finding #13 — Corrupted deduplicated object self-heals & export refuses corrupt bytes
# ---------------------------------------------------------------------------

def test_r1_13_corrupted_shared_object_self_heals_and_refuses_export(tmp_path):
    store = CheckpointStore("proj-heal0001", root_dir=str(tmp_path))
    p = _make_payload("shared")
    cp1 = store.save_checkpoint(name="Manual 1", kind="manual", payload=p, summary={}, created_at=TS)

    obj_files = sorted((tmp_path / "proj-heal0001" / "objects").rglob("*.json.gz"))
    assert obj_files
    obj_files[0].write_bytes(b"CORRUPTED_BYTES")

    # 13a) Export MUST refuse corrupt objects instead of shipping broken bundle
    with pytest.raises(CheckpointRefusalError) as exc:
        store.export_project_bundle()
    assert exc.value.code == "corrupt_checkpoint"

    # 13b) Manual save with identical canonical bytes self-heals the damaged object!
    cp2 = store.save_checkpoint(name="Manual Heal", kind="manual", payload=_make_payload("shared"), summary={}, created_at=TS)
    _, p2 = store.load_payload(cp2["id"])
    _, p1 = store.load_payload(cp1["id"])
    assert p2["session"]["frontend"]["sessionName"] == "shared"
    assert p1["session"]["frontend"]["sessionName"] == "shared"

    # 13c) Automatic deduplication detects corruption and self-heals instead of returning corrupt dedup
    store.save_checkpoint(name="Auto 1", kind="automatic", payload=_make_payload("auto_s"), summary={}, created_at=TS)
    for f in (tmp_path / "proj-heal0001" / "objects").rglob("*.json.gz"):
        f.write_bytes(b"BROKEN")
    a2 = store.save_checkpoint(
        name="Auto 2", kind="automatic", payload=_make_payload("auto_s"), summary={}, created_at=TS, deduplicate=True,
    )
    _, pa2 = store.load_payload(a2["id"])
    assert pa2["session"]["frontend"]["sessionName"] == "auto_s"

    # 13d) Recovery deduplication detects corruption and self-heals
    store.save_recovery(payload=_make_payload("rec_s"), summary={}, updated_at=TS, boot_id="b1")
    for f in (tmp_path / "proj-heal0001" / "objects").rglob("*.json.gz"):
        f.write_bytes(b"BROKEN_REC")
    store.save_recovery(payload=_make_payload("rec_s"), summary={}, updated_at=TS, boot_id="b1")
    _, loaded_rec = store.load_recovery_payload()
    assert loaded_rec["session"]["frontend"]["sessionName"] == "rec_s"


# ---------------------------------------------------------------------------
# Finding #14 — GC aborts on transient recovery read failure; clear_recovery propagates unlink errors
# ---------------------------------------------------------------------------

def test_r1_14_gc_preserves_recovery_on_read_error_and_clear_propagates_unlink_error(tmp_path):
    store = CheckpointStore("proj-gcsafe01", root_dir=str(tmp_path))
    cp = store.save_checkpoint(name="CP", kind="manual", payload=_make_payload("cp_only"), summary={}, created_at=TS)
    store.save_recovery(payload=_make_payload("rec_unique"), summary={}, updated_at=TS, boot_id="b1")

    rec_path = tmp_path / "proj-gcsafe01" / "recovery" / "current.json"
    real_open = open

    def flaky_open(path, *args, **kwargs):
        if str(path) == str(rec_path):
            raise OSError("transient read error")
        return real_open(path, *args, **kwargs)

    # Deleting unrelated checkpoint while recovery/current.json has a transient read error
    # MUST NOT delete recovery's objects!
    with patch("builtins.open", side_effect=flaky_open):
        store.delete_checkpoint(cp["id"])

    # Once access returns, recovery MUST still load 100% intact!
    _, rec_payload = store.load_recovery_payload()
    assert rec_payload["session"]["frontend"]["sessionName"] == "rec_unique"

    # Unlink failure in clear_recovery MUST raise explicit refusal error (never silent cleared=True)
    with patch("os.unlink", side_effect=PermissionError("unlink blocked")):
        with pytest.raises(CheckpointRefusalError) as exc:
            store.clear_recovery()
        assert exc.value.code == "recovery_clear_failed"


# ---------------------------------------------------------------------------
# Finding #15 — Fingerprint cache ctime, index replacement, concurrent mutation, PathDenied
# ---------------------------------------------------------------------------

def test_r1_15_fingerprint_cache_ctime_index_stability_and_path_denied(tmp_path):
    _BASIC_FP_CACHE.clear()
    _STRONG_FP_CACHE.clear()
    _INDEX_SHA_CACHE.clear()

    data_file = tmp_path / "sample.bam"
    idx_file = tmp_path / "sample.bam.bai"
    size = 80 * 1024  # >= 64 KiB
    data_file.write_bytes(b"A" * size)
    idx_file.write_bytes(b"IDX1" * 100)

    fp1 = strong_file_fingerprint(str(data_file))
    st1 = os.stat(data_file)

    # Same-size rewrite with different content + restored mtime_ns (ctime_ns changes!)
    time.sleep(0.02)
    data_file.write_bytes(b"B" * size)
    os.utime(data_file, ns=(st1.st_atime_ns, st1.st_mtime_ns))
    fp2 = strong_file_fingerprint(str(data_file))
    assert fp2["head_sha256"] != fp1["head_sha256"]
    assert fp2.get("full_sha256") != fp1.get("full_sha256")

    # Index-only replacement detected
    time.sleep(0.02)
    idx_file.write_bytes(b"IDX2" * 100)
    fp3 = strong_file_fingerprint(str(data_file))
    assert fp3["index_sha256"] != fp2["index_sha256"]

    # Lab PathDenied on open_read MUST NEVER hit the cache (returns None, never cached fingerprint!)
    from services.lab.paths import PathDenied
    with patch("services.lab.paths.open_read", side_effect=PathDenied("denied")):
        assert strong_file_fingerprint(str(data_file)) is None


# ---------------------------------------------------------------------------
# Finding #16 — Automatic dedup strips volatile sessionManifest.generatedAt
# ---------------------------------------------------------------------------

def test_r1_16_auto_dedup_ignores_session_manifest_generated_at(tmp_path):
    from services.checkpoint_schema import compute_equivalence_digest
    store = CheckpointStore("proj-dedup001", root_dir=str(tmp_path))
    p1 = _make_payload("same_exp", frontend_extra={
        "sessionManifest": {"version": 1, "generatedAt": "2026-12-21T10:00:00.000Z", "warnings": []},
    })
    p2 = _make_payload("same_exp", frontend_extra={
        "sessionManifest": {"version": 1, "generatedAt": "2026-12-21T10:05:00.000Z", "warnings": []},
    })
    # Phase 1 integrity digest remains exact (preserves existing Phase 1 payloads);
    # equivalence_digest ignores volatile sessionManifest timestamps for automatic dedup.
    assert p1["content_digest"] != p2["content_digest"]
    assert compute_equivalence_digest(p1) == compute_equivalence_digest(p2)

    a1 = store.save_checkpoint(name="Auto 1", kind="automatic", payload=p1, summary={}, created_at=TS, deduplicate=True)
    a2 = store.save_checkpoint(name="Auto 2", kind="automatic", payload=p2, summary={}, created_at=TS, deduplicate=True)
    assert a2["id"] == a1["id"] and a2.get("deduplicated") is True
    assert len(store.list_records()) == 1

    # Real experiment change produces a new checkpoint
    p3 = _make_payload("changed_exp", frontend_extra={
        "sessionManifest": {"version": 1, "generatedAt": "2026-12-21T10:06:00.000Z", "warnings": []},
    })
    a3 = store.save_checkpoint(name="Auto 3", kind="automatic", payload=p3, summary={}, created_at=TS, deduplicate=True)
    assert a3["id"] != a1["id"]
    assert len(store.list_records()) == 2


# ---------------------------------------------------------------------------
# Finding #18 — PATCH /api/checkpoints/settings always bumps checkpoint_revision
# ---------------------------------------------------------------------------

def test_r1_18_settings_update_always_bumps_checkpoint_revision(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, _state):
        r0 = tc.get("/api/checkpoints").json()
        rev0 = r0["checkpoint_revision"]

        r1 = tc.patch("/api/checkpoints/settings", json={"max_auto_checkpoints": 0})
        assert r1.status_code == 200
        rev1 = r1.json()["checkpoint_revision"]
        assert rev1 > rev0
        assert r1.json()["evicted_ids"] == []

        r2 = tc.patch("/api/checkpoints/settings", json={"max_auto_checkpoints": 10})
        assert r2.status_code == 200
        rev2 = r2.json()["checkpoint_revision"]
        assert rev2 > rev1


# ---------------------------------------------------------------------------
# Finding #19 — Quota enforcement: reject kind="recovery", dup IDs, oversized desc, count metadata bytes
# ---------------------------------------------------------------------------

def test_r1_19_quota_blocks_recovery_kind_oversized_desc_dup_ids_and_counts_metadata(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, _state):
        r_bad_kind = tc.post("/api/checkpoints", json={"name": "Sneaky", "kind": "recovery"})
        assert r_bad_kind.status_code == 400
        assert r_bad_kind.json()["code"] == "invalid_checkpoint_kind"

        r_huge = tc.post("/api/checkpoints", json={"name": "BigDesc", "description": "D" * 30_000})
        assert r_huge.status_code == 400
        assert r_huge.json()["code"] in {"metadata_too_large", "invalid_checkpoint_name", "invalid_checkpoint_description"}

    store = CheckpointStore("proj-bytes001", root_dir=str(tmp_path))
    cp = store.save_checkpoint(
        name="M1", description="note" * 200, kind="manual", payload=_make_payload("b1"), summary={}, created_at=TS,
    )
    rec_file_size = (tmp_path / "proj-bytes001" / "checkpoints" / f"{cp['id']}.json").stat().st_size
    manifest_size = (tmp_path / "proj-bytes001" / "manifest.json").stat().st_size
    assert store.physical_bytes() >= rec_file_size + manifest_size

    bundle = store.export_project_bundle()
    dup_entries = copy.deepcopy(bundle["entries"]) + [copy.deepcopy(bundle["entries"][0])]
    with pytest.raises(CheckpointRefusalError) as exc_dup:
        CheckpointStore("proj-dupimp01", root_dir=str(tmp_path)).stage_import_project_bundle(
            entries=dup_entries, objects=bundle["objects"], thumbnails=bundle.get("thumbnails"), limits=bundle.get("limits"),
        )
    assert exc_dup.value.code == "corrupt_checkpoint"
    assert "Duplicate checkpoint id" in str(exc_dup.value)

    cp_extra = copy.deepcopy(bundle["entries"][0])
    cp_extra["id"] = "cp-extra00001"
    over_entries = copy.deepcopy(bundle["entries"]) + [cp_extra]
    over_limits = {
        "max_manual_checkpoints": 1,
        "max_auto_checkpoints": 10,
        "auto_retention_days": 14,
        "max_project_bytes": 1024**3,
    }
    with pytest.raises(CheckpointRefusalError) as exc_over:
        CheckpointStore("proj-ovrimp01", root_dir=str(tmp_path)).stage_import_project_bundle(
            entries=over_entries, objects=bundle["objects"], thumbnails=bundle.get("thumbnails"), limits=over_limits,
        )
    assert exc_over.value.code == "checkpoint_quota_exceeded"


# ---------------------------------------------------------------------------
# Finding #20 — Recovery replacement post-commit quota & lowering max_project_bytes
# ---------------------------------------------------------------------------

def test_r1_20_recovery_replacement_charges_post_commit_and_lower_quota_evicts_autos(tmp_path):
    p1 = _make_payload("recA")
    p1["session"]["frontend"]["rand"] = os.urandom(5_000).hex()
    p1["content_digest"] = compute_payload_content_digest(p1)
    p2 = _make_payload("recB")
    p2["session"]["frontend"]["rand"] = os.urandom(5_000).hex()
    p2["content_digest"] = compute_payload_content_digest(p2)

    probe = CheckpointStore("proj-probe001", root_dir=str(tmp_path))
    probe.save_recovery(payload=p1, summary={}, updated_at=TS, boot_id="b1")
    one_size = probe.physical_bytes()
    quota = int(one_size * 1.5)  # 1 fits (~67%), 2 together (~133%) would exceed quota!

    store = CheckpointStore("proj-recq0001", root_dir=str(tmp_path), max_project_bytes=quota)
    store.save_recovery(payload=p1, summary={}, updated_at=TS, boot_id="b1")
    store.save_recovery(payload=p2, summary={}, updated_at=TS, boot_id="b2")
    _, loaded = store.load_recovery_payload()
    assert loaded["session"]["frontend"]["sessionName"] == "recB"

    # Lowering max_project_bytes via update_limits (real >= 1 MiB bound) evicts oldest unpinned autos
    # while keeping manual and pinned entries!
    store2 = CheckpointStore("proj-lowq0001", root_dir=str(tmp_path), max_project_bytes=10 * 1024 * 1024)
    m1 = store2.save_checkpoint(name="Manual", kind="manual", payload=_make_payload("m"), summary={}, created_at=TS)
    a_pin = store2.save_checkpoint(name="PinnedAuto", kind="automatic", payload=_make_payload("ap"), summary={}, created_at=TS)
    store2.update_record(a_pin["id"], pinned=True)
    # Uncompressible ~1.2 MiB compressed payload so lowering quota to 1 MiB must evict a_old!
    pa_big = _make_payload("abig")
    pa_big["session"]["frontend"]["rand"] = os.urandom(1_150_000).hex()
    pa_big["content_digest"] = compute_payload_content_digest(pa_big)
    a_old = store2.save_checkpoint(name="OldUnpinnedAuto", kind="automatic", payload=pa_big, summary={}, created_at=TS)
    assert store2.physical_bytes() > 1024 * 1024

    res = store2.update_limits(max_project_bytes=1024 * 1024)
    assert a_old["id"] in res["evicted_ids"]
    remaining = {r["id"] for r in store2.list_records()}
    assert m1["id"] in remaining and a_pin["id"] in remaining


# ---------------------------------------------------------------------------
# Finding #21 — Consistent save/load expanded-size accounting & cumulative bundle budget
# ---------------------------------------------------------------------------

def test_r1_21_consistent_expanded_size_accounting_and_bundle_budget(tmp_path):
    payload = _make_payload("exact_lim", extra_size=6000)
    exact_size = len(canonical_json_bytes(payload))

    store = CheckpointStore("proj-exact001", root_dir=str(tmp_path), max_expanded_bytes=exact_size)
    cp = store.save_checkpoint(name="Exact", kind="manual", payload=payload, summary={}, created_at=TS)
    _, loaded = store.load_payload(cp["id"])
    assert loaded["session"]["frontend"]["sessionName"] == "exact_lim"

    over_store = CheckpointStore("proj-over0001", root_dir=str(tmp_path), max_expanded_bytes=exact_size - 1)
    with pytest.raises(CheckpointRefusalError) as exc:
        over_store.save_checkpoint(name="Overflow", kind="manual", payload=payload, summary={}, created_at=TS)
    assert exc.value.code == "checkpoint_too_large"

    bundle = store.export_project_bundle()
    bundle["objects"]["deadbeef" * 8] = "NOT_EVEN_VALID_BASE64!!!"
    target_store = CheckpointStore("proj-unref001", root_dir=str(tmp_path), max_expanded_bytes=exact_size)
    staged = target_store.stage_import_project_bundle(
        entries=bundle["entries"], objects=bundle["objects"], thumbnails=bundle.get("thumbnails"), limits=bundle.get("limits"),
    )
    target_store.publish_staged_project_bundle(staged)
    imported = CheckpointStore("proj-unref001", root_dir=str(tmp_path), max_expanded_bytes=exact_size)
    assert len(imported.list_records()) == 1


# ---------------------------------------------------------------------------
# Finding #22 — Direct import_project_bundle refuses populated destination
# ---------------------------------------------------------------------------

def test_r1_22_direct_import_project_bundle_refuses_populated_destination(tmp_path):
    src = CheckpointStore("proj-src00022", root_dir=str(tmp_path))
    src.save_checkpoint(name="SrcCP", kind="manual", payload=_make_payload("src"), summary={}, created_at=TS)
    bundle = src.export_project_bundle()

    dst = CheckpointStore("proj-dst00022", root_dir=str(tmp_path))
    orig = dst.save_checkpoint(name="OrigCP", kind="manual", payload=_make_payload("orig"), summary={}, created_at=TS)
    orig_manifest = (tmp_path / "proj-dst00022" / "manifest.json").read_bytes()

    with pytest.raises(CheckpointRefusalError) as exc:
        dst.import_project_bundle(
            entries=bundle["entries"],
            objects=bundle["objects"],
            thumbnails=bundle.get("thumbnails"),
            limits=bundle.get("limits"),
        )
    assert exc.value.code == "project_already_exists"
    assert (tmp_path / "proj-dst00022" / "manifest.json").read_bytes() == orig_manifest
    _, loaded_orig = dst.load_payload(orig["id"])
    assert loaded_orig["session"]["frontend"]["sessionName"] == "orig"


# ---------------------------------------------------------------------------
# Findings #23 & #31 — Export error status 500, atomic Python save_session, envelope cap
# ---------------------------------------------------------------------------

def test_r1_23_and_31_export_error_non_200_atomic_save_and_envelope_cap(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, _state):
        bc = _client_on(tc)
        backup_file = tmp_path / "existing_backup.fiberbrowser.json"
        original_content = json.dumps({"version": "2.0", "sentinel": "KEEP_ME"})
        backup_file.write_text(original_content, encoding="utf-8")

        with patch("routers.sessions.build_session_export_for_request", side_effect=RuntimeError("boom")):
            r_err = tc.post("/api/session/export", json={"include_checkpoints": True})
            assert r_err.status_code == 500
            with pytest.raises(Exception):
                bc.save_session(str(backup_file), include_checkpoints=True)
        assert backup_file.read_text(encoding="utf-8") == original_content

        with patch("services.sessions_endpoint.MAX_SESSION_EXPORT_JSON_BYTES", 50):
            r_cap = tc.post("/api/session/export", json={"include_checkpoints": True})
            assert r_cap.status_code == 413
            assert r_cap.json()["code"] == "session_export_too_large"


# ---------------------------------------------------------------------------
# Finding #24 — Atomic reference validation on manual and recovery capture
# ---------------------------------------------------------------------------

def test_r1_24_atomic_reference_validation_on_manual_and_recovery(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, state):
        state.current_genome = "hg38"
        stale_headers = {"X-FiberBrowser-Reference": json.dumps({"assembly": "dm6"})}

        r_manual = tc.post("/api/checkpoints", json={"name": "StaleRef"}, headers=stale_headers)
        assert r_manual.status_code == 409

        r_rec = tc.post("/api/checkpoints/recovery", json={}, headers=stale_headers)
        assert r_rec.status_code == 409


# ---------------------------------------------------------------------------
# Finding #25 — Stale workspace generation rejected on merge, unmerge, session import
# ---------------------------------------------------------------------------

def test_r1_25_stale_generation_rejected_on_merge_unmerge_and_import(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"d1": str(DEMO_BAM), "d2": str(DEMO_BAM)}) as (tc, state):
        ds_ids = list(state.datasets.keys())
        gen1 = workspace_generation(state)
        bump_workspace_generation(state)  # now gen1 + 1

        stale = {"X-FiberBrowser-Workspace-Generation": str(gen1)}
        assert tc.post("/api/datasets/merge", json={"dataset_ids": ds_ids}, headers=stale).status_code == 409
        assert tc.post("/api/datasets/unmerge", json={"dataset_id": ds_ids[0]}, headers=stale).status_code == 409
        assert tc.post("/api/session/import", json={"session": {"version": "2.0", "datasets": []}}, headers=stale).status_code == 409
        assert list(state.datasets.keys()) == ds_ids

        tok = bind_request_generation(gen1)
        try:
            with pytest.raises(WorkspaceReplacedError):
                merge_datasets_for_request(state, MergeDatasetsRequest(dataset_ids=ds_ids))
            with pytest.raises(WorkspaceReplacedError):
                unmerge_dataset_for_request(state, UnmergeDatasetsRequest(dataset_id=ds_ids[0]))
        finally:
            reset_request_generation(tok)


# ---------------------------------------------------------------------------
# Finding #28 — Exact comparison detects equal-size membership, cluster, qf dict, plot diffs
# ---------------------------------------------------------------------------

def test_r1_28_comparison_detects_membership_cluster_qf_dict_plot_and_unrepresented_diffs():
    def _mk_rec(cid: str, payload: dict) -> dict:
        payload["content_digest"] = compute_payload_content_digest(payload)
        return {
            "id": cid,
            "name": cid,
            "created_at": TS,
            "kind": "manual",
            "content_digest": payload["content_digest"],
            "summary": build_checkpoint_summary(payload["session"], payload["panel_read_scopes"]),
        }

    p1 = _make_payload("same", frontend_extra={"filteredReadIds": {"ds1": ["r1", "r2"]}})
    p1["session"]["read_settings"] = {"quality_filters": {"filters": [{"metric": "mapq", "op": ">=", "value": 20}]}}
    p2 = _make_payload("same", frontend_extra={"filteredReadIds": {"ds1": ["r3", "r4"]}})
    p2["session"]["read_settings"] = {"quality_filters": {"filters": [{"metric": "mapq", "op": ">=", "value": 20}]}}
    r1, r2 = _mk_rec("cp1", p1), _mk_rec("cp2", p2)
    assert r1["summary"]["quality_filter_count"] == 1
    cmp1 = build_checkpoint_comparison(r1, r2)
    assert cmp1["identical"] is False
    assert any(row["key"] == "filters" and row["changed"] for row in cmp1["rows"])

    pc1 = _make_payload("same")
    pc1["session"]["clustering"] = {"ds1": {"assignments": {"r1": 0, "r2": 1}}}
    pc2 = _make_payload("same")
    pc2["session"]["clustering"] = {"ds1": {"assignments": {"r1": 1, "r2": 0}}}
    cmp2 = build_checkpoint_comparison(_mk_rec("c1", pc1), _mk_rec("c2", pc2))
    assert cmp2["identical"] is False
    assert any(row["key"] == "clustering" and row["changed"] for row in cmp2["rows"])

    pp1 = _make_payload("same", frontend_extra={"plotsGallery": {"entries": [{"id": "g1", "name": "Profile", "status": "kept", "spec": {"binSize": 10}}]}})
    pp2 = _make_payload("same", frontend_extra={"plotsGallery": {"entries": [{"id": "g1", "name": "Profile", "status": "kept", "spec": {"binSize": 50}}]}})
    cmp3 = build_checkpoint_comparison(_mk_rec("p1", pp1), _mk_rec("p2", pp2))
    assert cmp3["identical"] is False
    assert any(row["key"] == "plots" and row["changed"] for row in cmp3["rows"])

    pu1 = _make_payload("same", frontend_extra={"customUnrepresentedFlag": "alpha"})
    pu2 = _make_payload("same", frontend_extra={"customUnrepresentedFlag": "beta"})
    cmp4 = build_checkpoint_comparison(_mk_rec("u1", pu1), _mk_rec("u2", pu2))
    assert cmp4["identical"] is False
    assert any(row["key"] == "other_state" and row["changed"] for row in cmp4["rows"])


# ---------------------------------------------------------------------------
# Finding #30 — Thumbnail versioned cache-control headers
# ---------------------------------------------------------------------------

def test_r1_30_thumbnail_versioned_cache_control(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, _state):
        res = tc.post("/api/checkpoints", json={"name": "ThumbCP", "thumbnail_data_url": TINY_PNG_DATA_URL})
        assert res.status_code == 200
        cp = res.json()["checkpoint"]
        ref = cp["thumbnail_ref"]
        assert ref

        r_match = tc.get(f"/api/checkpoints/{cp['id']}/thumbnail?v={ref}")
        assert r_match.status_code == 200
        assert "immutable" in r_match.headers.get("cache-control", "")

        r_unver = tc.get(f"/api/checkpoints/{cp['id']}/thumbnail")
        assert r_unver.status_code == 200
        assert "no-store" in r_unver.headers.get("cache-control", "")

        r_wrong = tc.get(f"/api/checkpoints/{cp['id']}/thumbnail?v=wrong-ref")
        assert r_wrong.status_code == 409
        assert r_wrong.json()["code"] == "thumbnail_version_mismatch"


# ---------------------------------------------------------------------------
# Finding #34 — docs/jupyter-api.md matches BrowserClient session & checkpoint signatures
# ---------------------------------------------------------------------------

def test_r1_34_jupyter_api_docs_match_session_and_checkpoint_signatures():
    doc_text = (ROOT / "docs" / "jupyter-api.md").read_text(encoding="utf-8")
    methods = [
        "save_session",
        "load_session",
        "checkpoint",
        "restore_checkpoint",
        "branch_checkpoint",
        "clear_recovery",
        "compare_checkpoints",
        "checkpoint_settings",
        "set_checkpoint_settings",
        "checkpoint_projects",
        "open_checkpoint_project",
        "checkpoint_recovery",
        "restore_recovery",
    ]
    for name in methods:
        fn = getattr(BrowserClient, name)
        params = [p for p in inspect.signature(fn).parameters if p != "self"]
        m = re.search(r"`" + re.escape(name) + r"\(([^`]*)\)`", doc_text)
        assert m is not None, f"{name}(...) signature missing from docs/jupyter-api.md"
        sig_text = m.group(1)
        for p in params:
            assert p in sig_text, f"Parameter {p!r} of BrowserClient.{name}() missing from docs/jupyter-api.md: {sig_text}"
