"""Automated regression suite covering ALL backend findings from Review R2 audit (H1–H17, M2–M5, M8, M10–M11, L1)."""
from __future__ import annotations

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
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "browser"))
sys.path.insert(0, str(ROOT))

from browser_client import BrowserClient, CheckpointError
from models.requests import MergeDatasetsRequest, SessionImportRequest, UnmergeDatasetsRequest
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    build_checkpoint_comparison,
    canonical_json_bytes,
    check_capture_refusals,
    check_restore_preflight,
    compute_equivalence_digest,
    compute_payload_content_digest,
    sha256_hex,
)
from services.checkpoint_store import (
    CheckpointStore,
    OBJ_REF_KEY,
    list_projects,
    new_project_id,
)
from services.checkpoints import (
    branch_checkpoint,
    create_checkpoint,
    get_recovery_status,
    open_project,
    prepare_checkpoint_restore,
    restore_checkpoint,
    save_recovery_snapshot,
    update_checkpoint_settings,
)
from services.dataset_endpoint import merge_datasets_for_request, unmerge_dataset_for_request
from services.session_files import (
    UnstableFileError,
    external_hub_scan_digests,
    strong_file_fingerprint,
)
from services.sessions_endpoint import import_session_for_request
from services.workspace_generation import (
    WorkspaceReplacedError,
    bump_workspace_generation,
    checkpoint_revision,
    set_workspace_project_id,
    workspace_generation,
)
from state.browser_state import BrowserState
from realpath_helpers import DEMO_BAM, state_client

TS = "2026-12-22T02:00:00+00:00"
TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
TINY_PNG_DATA_URL = f"data:image/png;base64,{TINY_PNG_B64}"


def _make_payload(tag: str = "a", *, frontend_extra: dict | None = None, session_extra: dict | None = None) -> dict:
    frontend = {"analysisSampleSeed": f"seed-{tag}"}
    if frontend_extra:
        frontend.update(frontend_extra)
    session = {
        "version": "2.0",
        "timestamp": "2026-12-22T02:00:00Z",
        "datasets": [{"id": "demo", "paths": ["/local/demo.bam"]}] if tag else [],
        "viewport": {"chrom": "chr19", "start": 47514500, "end": 47518500},
        "frontend": frontend,
        "clustering": {"demo": {"assignments": {"r1": 0}}} if tag else {},
    }
    if session_extra:
        session.update(session_extra)
    strong_fps: dict = {}
    for ds in (session.get("datasets") or []):
        if isinstance(ds, dict):
            for p in (ds.get("paths") or []):
                if isinstance(p, str) and p:
                    strong_fps[p] = {
                        "size": 1024,
                        "head_sha256": "a" * 64,
                        "tail_sha256": "b" * 64,
                        "full_sha256": "c" * 64,
                        "index_scheme": "v2",
                        "has_index": False,
                    }
    payload = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": session,
        "read_settings": {},
        "panel_read_scopes": {},
        "strong_fingerprints": strong_fps,
        "external_scan_digests": {},
        "capture_mode": "headless",
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    return payload


class _TestClientSessionAdapter:
    def __init__(self, tc: TestClient):
        self._tc = tc
        self.headers: dict[str, str] = {}

    def request(self, method: str, url: str, **kwargs):
        path = url.replace("http://testserver", "")
        if not path.startswith("/"):
            path = path[path.index("/"):] if "/" in path else "/"
        headers = {**self.headers, **(kwargs.pop("headers", None) or {})}
        kwargs.pop("timeout", None)
        return self._tc.request(method, path, headers=headers, **kwargs)

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)

    def delete(self, url: str, **kwargs):
        return self.request("DELETE", url, **kwargs)


def _client_on(tc: TestClient) -> BrowserClient:
    bc = BrowserClient.__new__(BrowserClient)
    bc.url = "http://testserver"
    bc.token = None
    bc.workspace = None
    bc._session = _TestClientSessionAdapter(tc)
    return bc


# ---------------------------------------------------------------------------
# H1 — v3 import refuses incomplete active sessions & malformed project envelope
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r2_h1_v3_import_rejects_missing_bam_and_malformed_project(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, state):
        # Export valid v3.0 envelope
        tc.post("/api/checkpoints", json={"name": "Before"})
        exp = tc.post("/api/session/export", json={"chrom": "chr19", "start": 47514500, "end": 47518500, "include_checkpoints": True}).json()
        assert exp["version"] == "3.0"
        before_gen = workspace_generation(state)
        before_projects = {p["project_id"] for p in list_projects()}

        # 1a) Missing BAM in active session -> MUST abort, keep workspace datasets & gen intact, leave NO orphan project
        broken_active = copy.deepcopy(exp)
        missing_bam = str(tmp_path / "does_not_exist.bam")
        broken_active["active"]["datasets"][0]["path"] = missing_bam
        broken_active["active"]["datasets"][0]["paths"] = [missing_bam]
        with pytest.raises(CheckpointRefusalError) as exc:
            import_session_for_request(state, SessionImportRequest(session=broken_active, import_checkpoints=True))
        assert exc.value.code == "stage_restore_failed"
        assert list(state.datasets.keys()) == ["demo"]
        assert workspace_generation(state) == before_gen
        assert {p["project_id"] for p in list_projects()} == before_projects

        # 1b) Malformed truthy `project` string -> refused BEFORE publication, zero orphan project
        bad_proj = copy.deepcopy(exp)
        bad_proj["project"] = "not-a-dict"
        with pytest.raises(CheckpointRefusalError) as exc2:
            import_session_for_request(state, SessionImportRequest(session=bad_proj, import_checkpoints=True))
        assert exc2.value.code == "corrupt_checkpoint"
        assert {p["project_id"] for p in list_projects()} == before_projects

        # 1c) Failure AFTER publish_staged_project_bundle rolls back published project dir + index entry
        with patch("services.checkpoints._commit_candidate_into_workspace", side_effect=RuntimeError("boom after publish")):
            with pytest.raises(RuntimeError, match="boom after publish"):
                import_session_for_request(state, SessionImportRequest(session=copy.deepcopy(exp), import_checkpoints=True))
        assert {p["project_id"] for p in list_projects()} == before_projects


# ---------------------------------------------------------------------------
# H2 — Store-level target reservations survive list pruning & settings updates
# ---------------------------------------------------------------------------

def test_r2_h2_list_prune_and_settings_preserve_reserved_target(tmp_path):
    store = CheckpointStore("proj-h2reserve1", root_dir=str(tmp_path), max_auto_checkpoints=1)
    cp_a = store.save_checkpoint(
        name="Auto A", kind="automatic", payload=_make_payload("A"), summary={}, created_at="2026-12-20T01:00:00+00:00",
    )
    cp_b = store.save_checkpoint(
        name="Auto B",
        kind="automatic",
        payload=_make_payload("B"),
        summary={},
        created_at="2026-12-20T02:00:00+00:00",
        protected_ids={cp_a["id"]},
    )
    # List with prune_expired=True (called immediately by UI refresh!) MUST preserve reserved target A!
    listed = store.list_records(prune_expired=True)
    ids = {r["id"] for r in listed}
    assert cp_a["id"] in ids and cp_b["id"] in ids

    # Releasing protection allows normal retention to resume on the next prune
    store.release_checkpoint_protection(cp_a["id"])
    after_release = store.list_records(prune_expired=True)
    assert [r["id"] for r in after_release] == [cp_b["id"]]


# ---------------------------------------------------------------------------
# H3 — Atomic (generation, project_id, project_epoch) check at actual commit
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r2_h3_prepare_restore_rejects_mid_preflight_project_switch(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_tc, state):
        cp_a = create_checkpoint(state, name="In A", kind="manual", wait_for_browser=False)["checkpoint"]
        proj_a = cp_a["project_id"]
        store_b = CheckpointStore("proj-h3other02", root_dir=str(tmp_path / "ckpts"))
        store_b.save_checkpoint(name="In B", kind="manual", payload=_make_payload("B"), summary={}, created_at=TS)

        prep = prepare_checkpoint_restore(state, cp_a["id"])
        from services import checkpoints as ckpt_mod
        real_preflight = ckpt_mod.check_restore_preflight

        def switch_during_preflight(*args, **kwargs):
            # Simulate attaching project B AFTER prepare_id token was consumed and before final commit!
            open_project(state, "proj-h3other02")
            return real_preflight(*args, **kwargs)

        with patch.object(ckpt_mod, "check_restore_preflight", side_effect=switch_during_preflight):
            with pytest.raises(CheckpointRefusalError) as exc:
                restore_checkpoint(state, cp_a["id"], prepare_id=prep["prepare_id"], wait_for_browser=False)
        assert exc.value.code == "project_switched"
        assert state._workspace_gen_meta["project_id"] == "proj-h3other02"
        assert state._workspace_gen_meta["active_checkpoint_id"] is None
        assert proj_a != "proj-h3other02"


# ---------------------------------------------------------------------------
# H4 — Project-scoped idempotency & X-FiberBrowser-Project-Id mutation guard
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r2_h4_project_scoped_idempotency_and_stale_project_delete(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, state):
        r1 = tc.post("/api/checkpoints", json={
            "name": "SameName",
            "idempotency_key": "idem-cross-proj",
            "frontend_state": {"analysisSampleSeed": "proj-a-seed"},
            "panel_read_scopes": {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": []}},
        })
        assert r1.status_code == 200
        cp_a = r1.json()["checkpoint"]
        proj_a = cp_a["project_id"]

        # Create project B sharing the exact same checkpoint ID on disk
        store_b = CheckpointStore("proj-h4other02", root_dir=str(tmp_path / "ckpts"))
        store_b.save_checkpoint(
            checkpoint_id=cp_a["id"],
            name="SameIdInB",
            kind="manual",
            payload=_make_payload("B"),
            summary={},
            created_at=TS,
        )
        open_project(state, "proj-h4other02")

        # 4a) Repeating idempotency_key in project B MUST create in B (not return A's checkpoint!)
        r2 = tc.post("/api/checkpoints", json={
            "name": "SameName",
            "idempotency_key": "idem-cross-proj",
            "frontend_state": {"analysisSampleSeed": "proj-b-seed"},
            "panel_read_scopes": {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": []}},
        })
        assert r2.status_code == 200
        cp_b = r2.json()["checkpoint"]
        assert cp_b["project_id"] == "proj-h4other02"
        assert cp_b["id"] != cp_a["id"]

        # 4b) Delayed DELETE/PATCH from project A carrying X-FiberBrowser-Project-Id: proj_a MUST fail 409!
        r_del = tc.delete(
            f"/api/checkpoints/{cp_a['id']}",
            headers={"X-FiberBrowser-Project-Id": proj_a},
        )
        assert r_del.status_code == 409
        assert r_del.json()["code"] == "project_switched"
        assert store_b.get_record(cp_a["id"]) is not None

        r_patch = tc.patch(
            f"/api/checkpoints/{cp_a['id']}",
            json={"name": "Hijacked"},
            headers={"X-FiberBrowser-Project-Id": proj_a},
        )
        assert r_patch.status_code == 409
        assert r_patch.json()["code"] == "project_switched"
        assert store_b.get_record(cp_a["id"])["name"] == "SameIdInB"


# ---------------------------------------------------------------------------
# H7 — Stale lab tab X-FiberBrowser-Lab-User rejected 409
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r2_h7_stale_lab_tab_header_rejected(standalone_app, tmp_path, monkeypatch):
    from state.dependencies import get_dafc_state
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    bob = SimpleNamespace(name="bob", role="member")
    with (
        patch("services.runtime.get_lab_mode", return_value=True),
        patch("services.runtime.current_lab_user", return_value=bob),
        state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, _state),
    ):
        prev_dafc = standalone_app.dependency_overrides.get(get_dafc_state)
        standalone_app.dependency_overrides[get_dafc_state] = lambda: None
        try:
            # Stale tab claiming alice while cookie authenticated bob -> 409 lab_session_changed
            r_list = tc.get("/api/checkpoints", headers={"X-FiberBrowser-Lab-User": "alice"})
            assert r_list.status_code == 409
            assert r_list.json()["code"] == "lab_session_changed"

            r_create = tc.post("/api/checkpoints", json={"name": "Stale"}, headers={"X-FiberBrowser-Lab-User": "alice"})
            assert r_create.status_code == 409
            assert r_create.json()["code"] == "lab_session_changed"

            r_exp = tc.post(
                "/api/session/export",
                json={"chrom": "chr19", "start": 47514500, "end": 47518500},
                headers={"X-FiberBrowser-Lab-User": "alice"},
            )
            assert r_exp.status_code == 409
            assert r_exp.json()["code"] == "lab_session_changed"

            # Matching member header succeeds
            r_ok = tc.post("/api/checkpoints", json={"name": "BobCP"}, headers={"X-FiberBrowser-Lab-User": "bob"})
            assert r_ok.status_code == 200
        finally:
            if prev_dafc is None:
                standalone_app.dependency_overrides.pop(get_dafc_state, None)
            else:
                standalone_app.dependency_overrides[get_dafc_state] = prev_dafc


# ---------------------------------------------------------------------------
# H8 — Recovery clear fails closed on OSError & restore checks identity
# ---------------------------------------------------------------------------

def test_r2_h8_recovery_clear_fails_closed_and_restore_checks_identity(tmp_path):
    store = CheckpointStore("proj-h8recov1", root_dir=str(tmp_path))
    rec = store.save_recovery(payload=_make_payload("R1"), summary={}, updated_at=TS, boot_id="boot-1")
    rec_path = Path(store.recovery_path)
    assert rec_path.is_file()

    # 8a) Inject OSError reading current.json during conditional clear -> MUST raise and preserve file!
    real_open = open

    def failing_open(path, *args, **kwargs):
        if os.path.abspath(str(path)) == os.path.abspath(str(rec_path)):
            raise PermissionError("transient read error")
        return real_open(path, *args, **kwargs)

    with patch("builtins.open", side_effect=failing_open):
        with pytest.raises(CheckpointRefusalError) as exc:
            store.clear_recovery(expected_digest="stale-digest")
    assert exc.value.code == "corrupt_checkpoint"
    assert rec_path.is_file()

    # 8b) load_recovery_payload rejects mismatched digest or updated_at with 409 recovery_changed
    with pytest.raises(CheckpointRefusalError) as exc2:
        store.load_recovery_payload(expected_digest="wrong-digest")
    assert exc2.value.code == "recovery_changed"
    assert exc2.value.status_code == 409

    with pytest.raises(CheckpointRefusalError) as exc3:
        store.load_recovery_payload(expected_updated_at="1999-01-01T00:00:00+00:00")
    assert exc3.value.code == "recovery_changed"

    # Matching digest + updated_at succeeds
    loaded_rec, _payload = store.load_recovery_payload(
        expected_digest=rec["content_digest"],
        expected_updated_at=rec["updated_at"],
    )
    assert loaded_rec["content_digest"] == rec["content_digest"]


# ---------------------------------------------------------------------------
# H10 — Complete Phase 3 refusals across capture, restore preflight & import
# ---------------------------------------------------------------------------

def test_r2_h10_phase3_refusals_remote_contact_map_hub_embedding_and_meta_locus(tmp_path):
    # 10a) Remote contact map on dafc_state refused at capture
    fake_dafc = SimpleNamespace(cool_file="s3://example-bucket/contact.cool", bigbed_file=None)
    base_sess = {"datasets": [], "frontend": {}}
    with pytest.raises(CheckpointRefusalError) as exc_cm:
        check_capture_refusals(None, base_sess, {}, dafc_state=fake_dafc)
    assert exc_cm.value.code == "unsupported_remote_source"

    # 10b) Hub reference marked embedding="embedded" WITHOUT an actual valid zip archive -> refused
    hub_fake_embedded = {
        "datasets": [],
        "hub_scans": [],
        "frontend": {
            "hubScans": [
                {"scanId": "scan-1", "embedding": "embedded", "label": "Fake embedded"},
            ],
        },
    }
    with pytest.raises(CheckpointRefusalError) as exc_hub:
        check_capture_refusals(None, hub_fake_embedded, hub_fake_embedded["frontend"])
    assert exc_hub.value.code == "unsupported_unembedded_hub_scan"

    # 10c) Valid list-form embedded Hub archive with manifest.json + valid schema + sha256 -> accepted!
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"schema": "fiberhmm.scan.v1", "scan_id": "scan-1"}))
    raw_zip = buf.getvalue()
    hub_valid_embedded = {
        "datasets": [],
        "hub_scans": [
            {
                "scanId": "scan-1",
                "path": "/saved/scan-1",
                "sha256": sha256_hex(raw_zip),
                "size": len(raw_zip),
                "archive": base64.b64encode(raw_zip).decode("ascii"),
            }
        ],
        "frontend": {
            "hubScans": [{"scanId": "scan-1", "path": "/saved/scan-1", "embedding": "embedded", "label": "Real embedded"}],
        },
    }
    check_capture_refusals(None, hub_valid_embedded, hub_valid_embedded["frontend"])

    # 10d) Digest-valid payload with active meta-locus refused at restore preflight AND bundle import
    meta_payload = _make_payload("meta", frontend_extra={"metaLocus": {"active": True, "spec": {"loci": []}}})
    with pytest.raises(CheckpointRefusalError) as exc_ml_pre:
        check_restore_preflight(None, meta_payload)
    assert exc_ml_pre.value.code == "unsupported_meta_locus"

    # Also rejected on stage_import_project_bundle!
    src = CheckpointStore("proj-h10src01", root_dir=str(tmp_path))
    src.save_checkpoint(name="MetaBad", kind="manual", payload=meta_payload, summary={}, created_at=TS)
    bundle = src.export_project_bundle()
    dst = CheckpointStore("proj-h10dst01", root_dir=str(tmp_path))
    with pytest.raises(CheckpointRefusalError) as exc_ml_imp:
        dst.stage_import_project_bundle(entries=bundle["entries"], objects=bundle["objects"])
    assert exc_ml_imp.value.code == "unsupported_meta_locus"

    # 10e) external_hub_scan_digests imports open_read cleanly (no NameError)
    scan_dir = tmp_path / "scan_ext"
    scan_dir.mkdir()
    (scan_dir / "manifest.json").write_text('{"id":"ext-1"}', encoding="utf-8")
    digests = external_hub_scan_digests({
        "hub_scans": [],
        "frontend": {"featureHub": {"scans": [{"scanId": "ext-1", "path": str(scan_dir), "embedding": "reference"}]}},
    })
    assert str(scan_dir) in digests and len(digests[str(scan_dir)]) == 64


# ---------------------------------------------------------------------------
# H11 — Python client defaults safety_checkpoint=True with opt-out
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r2_h11_python_client_defaults_safety_checkpoint_true(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, _state):
        bc = _client_on(tc)
        cp1 = bc.checkpoint("Initial", chrom="chr19", start=47514500, end=47518500)
        tc.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 160}]})

        # Default restore_checkpoint() saves automatic safety backup automatically
        bc.restore_checkpoint(cp1["id"], wait=False)
        assert any(c["kind"] == "automatic" and c.get("reason") == "before_restore" for c in bc.checkpoints())

        # Default load_session() saves automatic safety backup automatically on populated workspace
        sess_path = tmp_path / "s.json"
        bc.save_session(str(sess_path), chrom="chr19", start=47514500, end=47518500, include_checkpoints=False)
        tc.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 180}]})
        bc.load_session(str(sess_path), import_checkpoints=False)
        assert any(c["kind"] == "automatic" and c.get("reason") == "before_session_replace" for c in bc.checkpoints())

        # Explicit opt-out safety_checkpoint=False does not create an extra backup
        before_ids = {c["id"] for c in bc.checkpoints()}
        tc.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 195}]})
        bc.restore_checkpoint(cp1["id"], wait=False, safety_checkpoint=False)
        assert {c["id"] for c in bc.checkpoints()} == before_ids


# ---------------------------------------------------------------------------
# H12 — Corrupt record prevents dedup & literal $ckpt_obj user dicts round-trip
# ---------------------------------------------------------------------------

def test_r2_h12_corrupt_record_prevents_dedup_and_literal_ckpt_obj_round_trip(tmp_path):
    store = CheckpointStore("proj-h12dedup1", root_dir=str(tmp_path))
    p = _make_payload("auto1")
    rec1 = store.save_checkpoint(name="Auto 1", kind="automatic", payload=p, summary={}, created_at=TS)

    # Corrupt ONLY the secondary record JSON while manifest & objects remain intact
    Path(store._checkpoint_path(rec1["id"])).write_text("{CORRUPT_JSON", encoding="utf-8")

    # Saving identical automatic payload with deduplicate=True MUST NOT return the damaged record ID!
    rec2 = store.save_checkpoint(name="Auto 2", kind="automatic", payload=p, summary={}, created_at=TS, deduplicate=True)
    assert rec2.get("deduplicated") is not True
    assert rec2["id"] != rec1["id"]
    _loaded_rec, loaded_payload = store.load_payload(rec2["id"])
    assert loaded_payload["content_digest"] == p["content_digest"]

    # Literal {"$ckpt_obj": "<64hex>"} anywhere in user state (and even directly in an offload slot) round-trips!
    fake_marker = {OBJ_REF_KEY: "a" * 64}
    p_lit = _make_payload(
        "lit",
        frontend_extra={"customPluginData": fake_marker},
        session_extra={"clustering": fake_marker},
    )
    rec_lit = store.save_checkpoint(name="LiteralMarker", kind="manual", payload=p_lit, summary={}, created_at=TS)
    _, hydrated_lit = store.load_payload(rec_lit["id"])
    assert hydrated_lit["session"]["frontend"]["customPluginData"] == fake_marker
    assert hydrated_lit["session"]["clustering"] == fake_marker


# ---------------------------------------------------------------------------
# H13 — Skeleton-derived live graph in GC protects recovery even without object_refs
# ---------------------------------------------------------------------------

def test_r2_h13_gc_protects_skeleton_reachable_subtrees_without_object_refs(tmp_path):
    store = CheckpointStore("proj-h13gc001", root_dir=str(tmp_path))
    p_rec = _make_payload("recovery_only_cluster_data")
    rec = store.save_recovery(payload=p_rec, summary={}, updated_at=TS, boot_id="boot-1")
    # Strip object_refs from recovery/current.json while leaving valid state_ref
    rec_data = json.loads(Path(store.recovery_path).read_text(encoding="utf-8"))
    assert len(rec_data["object_refs"]) >= 2
    rec_data["object_refs"] = []
    Path(store.recovery_path).write_text(json.dumps(rec_data), encoding="utf-8")

    # Save & delete an unrelated checkpoint to trigger GC
    cp_tmp = store.save_checkpoint(name="Temp", kind="manual", payload=_make_payload("other"), summary={}, created_at=TS)
    store.delete_checkpoint(cp_tmp["id"])

    # Recovery clustering subtree MUST survive GC and hydrate identically!
    loaded_rec, loaded_payload = store.load_recovery_payload()
    assert loaded_rec["state_ref"] == rec["state_ref"]
    assert loaded_payload["session"]["clustering"] == p_rec["session"]["clustering"]


# ---------------------------------------------------------------------------
# H14 — Unstable dependency files & indexes fail closed
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r2_h14_unstable_dependency_and_index_fail_closed(standalone_app, tmp_path, monkeypatch):
    # 14a) File changing across both stability retries raises UnstableFileError
    changing = tmp_path / "changing.bam"
    changing.write_bytes(b"v1" * 100)
    calls = {"n": 0}
    real_fstat = os.fstat

    def shifting_fstat(fd):
        st = real_fstat(fd)
        calls["n"] += 1
        # Return a distinct mtime_ns on every fstat so descriptor stability check always disagrees
        return SimpleNamespace(
            st_dev=st.st_dev,
            st_ino=st.st_ino,
            st_size=st.st_size,
            st_mtime_ns=st.st_mtime_ns + calls["n"] * 1000,
            st_ctime_ns=st.st_ctime_ns,
            st_ctime=st.st_ctime,
        )

    with patch("services.session_files.os.fstat", side_effect=shifting_fstat):
        with pytest.raises(UnstableFileError):
            strong_file_fingerprint(str(changing), raise_on_unstable=True)

    # 14b) Capture refuses with unstable_dependency_file; recovery skips cleanly
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_tc, state):
        with patch("services.session_files.session_strong_fingerprints", side_effect=UnstableFileError("mutating BAM")):
            with pytest.raises(CheckpointRefusalError) as exc:
                create_checkpoint(state, name="Unstable", kind="manual", wait_for_browser=False)
            assert exc.value.code == "unstable_dependency_file"

            rec_res = save_recovery_snapshot(state)
            assert rec_res["success"] is True and rec_res["skipped"] is True
            assert rec_res["reason"] == "unstable_dependency_file"


# ---------------------------------------------------------------------------
# H15 — Genuine Phase 1 (68ee2f48b) payload with sessionManifest.generatedAt verifies
# ---------------------------------------------------------------------------

def test_r2_h15_genuine_phase1_payload_compatible_and_auto_dedup_works(tmp_path):
    # Construct payload hashed with exact Phase 1 (68ee2f48b) algorithm
    p1 = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": {
            "version": "2.0",
            "timestamp": "2026-12-20T12:00:00Z",
            "datasets": [],
            "viewport": {"chrom": "chr19", "start": 47514500, "end": 47518500},
            "frontend": {
                "analysisSampleSeed": "phase1-seed",
                "sessionManifest": {"version": 1, "generatedAt": "2026-12-20T12:00:00.123Z"},
            },
        },
        "read_settings": {},
        "panel_read_scopes": {},
        "strong_fingerprints": {},
        "external_scan_digests": {},
        "capture_mode": "browser",
    }
    phase1_copy = copy.deepcopy(p1)
    phase1_copy["session"].pop("timestamp", None)
    p1["content_digest"] = sha256_hex(canonical_json_bytes(phase1_copy))

    # Preflight, store save/load, and bundle import MUST all accept it!
    check_restore_preflight(None, p1)
    store = CheckpointStore("proj-h15p1001", root_dir=str(tmp_path))
    rec1 = store.save_checkpoint(name="Phase1Record", kind="automatic", payload=p1, summary={}, created_at=TS)
    _, loaded = store.load_payload(rec1["id"])
    assert loaded["content_digest"] == p1["content_digest"]

    # Second automatic checkpoint differing ONLY in generatedAt deduplicates via equivalence_digest!
    p2 = copy.deepcopy(p1)
    p2["session"]["frontend"]["sessionManifest"]["generatedAt"] = "2026-12-20T12:05:00.999Z"
    p2["content_digest"] = compute_payload_content_digest(p2)
    assert p2["content_digest"] != p1["content_digest"]
    assert compute_equivalence_digest(p2) == compute_equivalence_digest(p1)
    rec2 = store.save_checkpoint(name="Auto2", kind="automatic", payload=p2, summary={}, created_at=TS, deduplicate=True)
    assert rec2.get("deduplicated") is True
    assert rec2["id"] == rec1["id"]

    # Bundle round-trip of Phase 1 record succeeds
    bundle = store.export_project_bundle()
    dst = CheckpointStore("proj-h15dst01", root_dir=str(tmp_path))
    imp = dst.import_project_bundle(entries=bundle["entries"], objects=bundle["objects"])
    assert imp["imported_count"] == 1


# ---------------------------------------------------------------------------
# H16 — Repeated-ref amplification blocked & shared state_ref memoized on import
# ---------------------------------------------------------------------------

def test_r2_h16_multiplicity_budget_and_shared_state_memoization(tmp_path):
    # 16a) Small max_expanded_bytes=2000; one 600-byte blob referenced in 4 offload slots = 2400B > budget
    blob = {"data": "x" * 580}
    blob_raw = canonical_json_bytes(blob)
    blob_digest = sha256_hex(blob_raw)
    blob_gz = base64.b64encode(gzip.compress(blob_raw)).decode("ascii")

    skel = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": {
            "datasets": [],
            "clustering": {OBJ_REF_KEY: blob_digest},
            "read_pools": {OBJ_REF_KEY: blob_digest},
            "consensus_runs": {OBJ_REF_KEY: blob_digest},
            "hub_scans": {OBJ_REF_KEY: blob_digest},
            "frontend": {
                "clusterAssignments": {OBJ_REF_KEY: blob_digest},
                "savedClusterRefills": {OBJ_REF_KEY: blob_digest},
                "plotsGallery": {OBJ_REF_KEY: blob_digest},
                "splitPanelReads": {OBJ_REF_KEY: blob_digest},
            },
        },
        "panel_read_scopes": {OBJ_REF_KEY: blob_digest},
        "content_digest": "0" * 64,
    }
    skel_raw = canonical_json_bytes(skel)
    skel_digest = sha256_hex(skel_raw)
    skel_gz = base64.b64encode(gzip.compress(skel_raw)).decode("ascii")

    dst = CheckpointStore("proj-h16bomb1", root_dir=str(tmp_path), max_expanded_bytes=2000)
    with pytest.raises(CheckpointRefusalError) as exc:
        dst.stage_import_project_bundle(
            entries=[{"id": "cp-bomb0001", "name": "Bomb", "kind": "manual", "state_ref": skel_digest}],
            objects={blob_digest: blob_gz, skel_digest: skel_gz},
        )
    assert exc.value.code == "checkpoint_too_large"

    # 16b) Multiple branches sharing one state_ref validate payload ONCE (memoized)
    src = CheckpointStore("proj-h16src01", root_dir=str(tmp_path))
    p = _make_payload("shared_branch")
    cp1 = src.save_checkpoint(name="Root", kind="manual", payload=p, summary={}, created_at=TS)
    for idx in range(4):
        src.create_branch_record(cp1["id"], name=f"B{idx}", created_at=TS)
    bundle = src.export_project_bundle()
    dst2 = CheckpointStore("proj-h16dst02", root_dir=str(tmp_path))
    with patch("services.checkpoint_store.compute_payload_content_digest", wraps=compute_payload_content_digest) as spy_digest:
        imp = dst2.import_project_bundle(entries=bundle["entries"], objects=bundle["objects"])
    assert imp["imported_count"] == 5
    assert spy_digest.call_count == 1


# ---------------------------------------------------------------------------
# H17 — Merge & unmerge construct datasets privately (zero pollution on replace)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r2_h17_merge_and_unmerge_do_not_pollute_replacement_workspace(tmp_path, monkeypatch):
    import shutil
    from services import dataset_registration as reg

    bam_a = tmp_path / "a.bam"
    bam_b = tmp_path / "b.bam"
    shutil.copy2(DEMO_BAM, bam_a)
    shutil.copy2(str(DEMO_BAM) + ".bai", str(bam_a) + ".bai")
    shutil.copy2(DEMO_BAM, bam_b)
    shutil.copy2(str(DEMO_BAM) + ".bai", str(bam_b) + ".bai")

    state = BrowserState(None)
    state.add_dataset("a", str(bam_a), label="A")
    state.add_dataset("b", str(bam_b), label="B")

    paused = threading.Event()
    resume = threading.Event()
    real_cfg = reg.configure_bam_dataset_layers

    def pause_once(ds, primary):
        paused.set()
        resume.wait(timeout=5.0)
        return real_cfg(ds, primary)

    err_box: list[BaseException] = []
    with patch.object(reg, "configure_bam_dataset_layers", side_effect=pause_once):
        t = threading.Thread(
            target=lambda: _capture_exc(err_box, lambda: merge_datasets_for_request(state, MergeDatasetsRequest(dataset_ids=["a", "b"])))
        )
        t.start()
        assert paused.wait(timeout=5.0)
        # While merge is inspecting privately, replace workspace AND add a new dataset with the SAME merged ID ("a_b")!
        bump_workspace_generation(state)
        state.datasets.clear()
        state.dataset_order.clear()
        replacement = state.add_dataset("a_b", str(bam_a), label="Replacement")
        resume.set()
        t.join(timeout=5.0)

    assert err_box and isinstance(err_box[0], WorkspaceReplacedError)
    # Replacement dataset identity, order, and count are 100% intact (never overwritten or deleted!).
    assert list(state.dataset_order) == ["a_b"]
    assert state.datasets["a_b"] is replacement


def _capture_exc(box: list[BaseException], fn):
    try:
        fn()
    except BaseException as exc:
        box.append(exc)


# ---------------------------------------------------------------------------
# M2 — Project settings_revision & cross-workspace checkpoint_revision advance
# ---------------------------------------------------------------------------

def test_r2_m2_project_settings_revision_propagates_across_workspaces(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    pid = new_project_id()
    ws1 = BrowserState(None)
    ws2 = BrowserState(None)
    set_workspace_project_id(ws1, pid)
    set_workspace_project_id(ws2, pid)
    rev_ws2_before = checkpoint_revision(ws2)

    res = update_checkpoint_settings(ws1, max_auto_checkpoints=5)
    assert res["settings_revision"] >= 1
    # Attached peer workspace sees an immediately higher revision without touching disk in heartbeat!
    assert checkpoint_revision(ws2) > rev_ws2_before


# ---------------------------------------------------------------------------
# M3 — Consistent retention settings, unpin eviction, and fail-closed stat
# ---------------------------------------------------------------------------

def test_r2_m3_retention_limits_unpin_and_fail_closed_stat(tmp_path):
    store = CheckpointStore("proj-m3quot1", root_dir=str(tmp_path), max_manual_checkpoints=5, max_auto_checkpoints=1)
    store.save_checkpoint(name="M1", kind="manual", payload=_make_payload("m1"), summary={}, created_at=TS)
    store.save_checkpoint(name="M2", kind="manual", payload=_make_payload("m2"), summary={}, created_at=TS)

    # Lowering max_manual_checkpoints below retained count MUST be refused!
    with pytest.raises(CheckpointRefusalError) as exc:
        store.update_limits(max_manual_checkpoints=1)
    assert exc.value.code == "manual_limit_below_current_count"

    # Pinned auto + unpinned auto at max_auto=1 -> unpinning evicts oldest so export -> reimport succeeds!
    a1 = store.save_checkpoint(name="A1", kind="automatic", payload=_make_payload("a1"), summary={}, created_at="2026-12-20T01:00:00+00:00")
    store.update_record(a1["id"], pinned=True)
    a2 = store.save_checkpoint(name="A2", kind="automatic", payload=_make_payload("a2"), summary={}, created_at="2026-12-20T02:00:00+00:00")
    store.update_record(a1["id"], pinned=False)
    remaining_auto_ids = [r["id"] for r in store.list_records() if r["kind"] == "automatic"]
    assert remaining_auto_ids == [a1["id"]] and a2["id"] not in remaining_auto_ids

    bundle = store.export_project_bundle()
    dst = CheckpointStore("proj-m3imp01", root_dir=str(tmp_path))
    imp = dst.import_project_bundle(entries=bundle["entries"], objects=bundle["objects"], limits=bundle["limits"])
    assert imp["imported_count"] == len(bundle["entries"])

    # Fail-closed stat on physical_bytes
    with patch("services.checkpoint_store.os.path.getsize", side_effect=PermissionError("no stat")):
        with pytest.raises(CheckpointRefusalError) as exc_stat:
            store.physical_bytes()
    assert exc_stat.value.code == "storage_stat_failed"


# ---------------------------------------------------------------------------
# M4 — Small physical quota compressible 5 MiB checkpoint round-trips & Python compact export
# ---------------------------------------------------------------------------

def test_r2_m4_compressible_5mib_checkpoint_under_1mib_quota_round_trips(tmp_path):
    store = CheckpointStore("proj-m4comp1", root_dir=str(tmp_path), max_project_bytes=1 << 20)
    # Highly compressible ~5 MiB payload (gzips to a few KB)
    big_payload = _make_payload("compressible", frontend_extra={"blob": "A" * (5 * 1024 * 1024)})
    rec = store.save_checkpoint(name="BigCompressible", kind="manual", payload=big_payload, summary={}, created_at=TS)
    assert rec["logical_bytes"] > 5 * 1024 * 1024
    assert store.physical_bytes() < 200_000

    bundle = store.export_project_bundle()
    dst = CheckpointStore("proj-m4dst01", root_dir=str(tmp_path), max_project_bytes=1 << 20)
    imp = dst.import_project_bundle(entries=bundle["entries"], objects=bundle["objects"], limits=bundle["limits"])
    assert imp["imported_count"] == 1


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r2_m4_python_save_session_compact_utf8_and_200mib_guard(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, _state):
        bc = _client_on(tc)
        out_file = tmp_path / "compact_session.json"
        bc.checkpoint("CP1", chrom="chr19", start=47514500, end=47518500)
        bc.save_session(
            str(out_file),
            chrom="chr19",
            start=47514500,
            end=47518500,
            include_frontend_state=False,
            include_checkpoints=True,
        )
        raw = out_file.read_text(encoding="utf-8")
        # v3.0 checkpoint-bundled export uses compact JSON (no pretty-printed newline indentation)
        assert "\n" not in raw

        # Oversized payload (>200 MiB) refused WITHOUT overwriting existing good file
        out_file.write_text("KEEP_EXISTING_BACKUP", encoding="utf-8")
        with patch.object(bc, "_post", return_value={"version": "2.0", "viewport": {}, "huge": "x" * (201 * 1024 * 1024)}):
            with pytest.raises(RuntimeError, match="200 MiB"):
                bc.save_session(str(out_file), chrom="chr19", start=47514500, end=47518500, include_frontend_state=False)
        assert out_file.read_text(encoding="utf-8") == "KEEP_EXISTING_BACKUP"


# ---------------------------------------------------------------------------
# M5 — Browser capture ack carries reference_claim validated under state_lock
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r2_m5_browser_capture_ack_reference_claim_mismatch_refused(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, state):
        state.current_genome = "hg38"
        tc.post("/api/tabs/heartbeat?tab=tab_m5&window_id=win_m5&visible=true")

        stop = threading.Event()

        def responder():
            while not stop.is_set():
                poll = tc.get("/api/jupyter/state").json()
                op = poll.get("pending_checkpoint_op")
                if op and op["type"] == "capture":
                    tc.post("/api/checkpoints/browser/capture_ack", json={
                        "op_id": op["op_id"],
                        "workspace_generation": poll["workspace_generation"],
                        "viewport": {"chrom": "chr19", "start": 47514500, "end": 47518500},
                        "frontend_state": {"analysisSampleSeed": "stale-ref-seed"},
                        "panel_read_scopes": {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": ["r1"]}},
                        "reference_claim": {"assembly": "dm6", "fasta": None, "sequence": None},
                        "window_id": "win_m5",
                    })
                    return
                time.sleep(0.03)

        t = threading.Thread(target=responder, daemon=True)
        t.start()
        try:
            with pytest.raises(CheckpointRefusalError) as exc:
                create_checkpoint(state, name="RefMismatch", wait_for_browser=True, browser_timeout=5.0)
            assert exc.value.code == "reference_mismatch"
            assert exc.value.status_code == 409
        finally:
            stop.set()
            t.join(timeout=3.0)


# ---------------------------------------------------------------------------
# M8 — Missing digest comparison reports unknown (not identical) & import regenerates summary
# ---------------------------------------------------------------------------

def test_r2_m8_missing_digest_not_identical_and_import_regenerates_summary(tmp_path):
    r1 = {"id": "cp-a1", "name": "A", "created_at": TS, "kind": "manual", "summary": {"dataset_count": 1}}
    r2 = {"id": "cp-b2", "name": "B", "created_at": TS, "kind": "manual", "summary": {"dataset_count": 1}}
    cmp_res = build_checkpoint_comparison(r1, r2)
    assert cmp_res["identical"] is False
    assert cmp_res["equality_verified"] is False
    assert any(row["key"] == "integrity_unknown" and row["changed"] for row in cmp_res["rows"])

    # Spoofed summary in v3 bundle is regenerated from the validated payload on import!
    src = CheckpointStore("proj-m8src01", root_dir=str(tmp_path))
    p = _make_payload("clean")
    src.save_checkpoint(name="Clean", kind="manual", payload=p, summary={"dataset_count": 0}, created_at=TS)
    bundle = src.export_project_bundle()
    bundle["entries"][0]["summary"] = {"dataset_count": 999, "locus": "spoofed:1-2"}
    dst = CheckpointStore("proj-m8dst01", root_dir=str(tmp_path))
    dst.import_project_bundle(entries=bundle["entries"], objects=bundle["objects"])
    imported = dst.list_records()[0]
    assert imported["summary"]["dataset_count"] == 1
    assert imported["summary"]["locus"] == "chr19:47514500-47518500"


# ---------------------------------------------------------------------------
# M10 — Thumbnail project/version mismatch -> 409 & lab mode -> no-store
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r2_m10_thumbnail_project_and_version_mismatch_409_and_lab_no_store(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, _state):
        cp = tc.post("/api/checkpoints", json={"name": "T", "thumbnail_data_url": TINY_PNG_DATA_URL}).json()["checkpoint"]
        ref = cp["thumbnail_ref"]
        pid = cp["project_id"]

        # Wrong project_id -> 409 project_switched
        r_wrong_proj = tc.get(f"/api/checkpoints/{cp['id']}/thumbnail?v={ref}&project_id=proj-other9999")
        assert r_wrong_proj.status_code == 409
        assert r_wrong_proj.json()["code"] == "project_switched"

        # Wrong version -> 409 thumbnail_version_mismatch
        r_wrong_ver = tc.get(f"/api/checkpoints/{cp['id']}/thumbnail?v=deadbeef.png&project_id={pid}")
        assert r_wrong_ver.status_code == 409
        assert r_wrong_ver.json()["code"] == "thumbnail_version_mismatch"

        # Lab mode ALWAYS sends private, no-store even when v matches!
        from state.dependencies import get_dafc_state
        alice = SimpleNamespace(name="alice", role="member")
        prev_dafc = standalone_app.dependency_overrides.get(get_dafc_state)
        standalone_app.dependency_overrides[get_dafc_state] = lambda: None
        try:
            with (
                patch("services.runtime.get_lab_mode", return_value=True),
                patch("services.runtime.current_lab_user", return_value=alice),
            ):
                cp_lab = tc.post(
                    "/api/checkpoints",
                    json={"name": "LabT", "thumbnail_data_url": TINY_PNG_DATA_URL},
                    headers={"X-FiberBrowser-Lab-User": "alice"},
                ).json()["checkpoint"]
                r_lab_thumb = tc.get(
                    f"/api/checkpoints/{cp_lab['id']}/thumbnail?v={cp_lab['thumbnail_ref']}&project_id={cp_lab['project_id']}",
                    headers={"X-FiberBrowser-Lab-User": "alice"},
                )
                assert r_lab_thumb.status_code == 200
                assert r_lab_thumb.headers.get("cache-control") == "private, no-store"
        finally:
            if prev_dafc is None:
                standalone_app.dependency_overrides.pop(get_dafc_state, None)
            else:
                standalone_app.dependency_overrides[get_dafc_state] = prev_dafc


# ---------------------------------------------------------------------------
# M11 — Manifest is sole authority on failed manifest write & failed unlink
# ---------------------------------------------------------------------------

def test_r2_m11_manifest_sole_authority_across_publication_faults(tmp_path):
    store = CheckpointStore("proj-m11auth1", root_dir=str(tmp_path))
    cp = store.save_checkpoint(name="AuthCP", kind="automatic", payload=_make_payload("m11"), summary={}, created_at=TS)

    # 11a) Manifest write failure during update_record -> get_record & list_records BOTH report pinned=False
    with patch("services.checkpoint_store._atomic_write_json", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            store.update_record(cp["id"], pinned=True)
    assert store.get_record(cp["id"])["pinned"] is False
    assert store.list_records()[0]["pinned"] is False

    # 11b) Manifest write failure during create_branch_record -> ZERO orphan record file in checkpoints/
    before_files = set(os.listdir(store.checkpoints_dir))
    with patch("services.checkpoint_store._atomic_write_json", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            store.create_branch_record(cp["id"], name="GhostBranch", created_at=TS)
    assert set(os.listdir(store.checkpoints_dir)) == before_files

    # 11c) Failed unlink during delete_checkpoint -> get_record returns None despite lingering file
    with patch("services.checkpoint_store.os.unlink", side_effect=OSError("busy")):
        res = store.delete_checkpoint(cp["id"])
    assert res["deleted"] is True
    assert os.path.isfile(store._checkpoint_path(cp["id"]))
    assert store.get_record(cp["id"]) is None


# ---------------------------------------------------------------------------
# L1 — Documentation covers safety_checkpoint=True & active vs historical relinking
# ---------------------------------------------------------------------------

def test_r2_l1_docs_cover_relinking_and_default_safety_checkpoint():
    for doc_rel in ("docs/jupyter-api.md", "JUPYTER_INTEGRATION.md"):
        text = (ROOT / doc_rel).read_text(encoding="utf-8")
        assert "safety_checkpoint=True" in text, f"{doc_rel} missing safety_checkpoint=True default"
        assert "check_checkpoint_files" in text, f"{doc_rel} missing check_checkpoint_files relinking guidance"
        assert "historical" in text.lower(), f"{doc_rel} missing active-vs-historical checkpoint relinking explanation"
