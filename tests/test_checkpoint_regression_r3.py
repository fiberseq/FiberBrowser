"""Automated regression suite covering ALL backend findings from Review R3 audit:
N1, N3, N4, H1–H4, H7, H8, H10, H11, H12, H14, H16, M3, M4, M5, M8.
"""
from __future__ import annotations

import base64
import copy
import gzip
import io
import json
import os
import sys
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
    MAX_CHECKPOINT_SUMMARY_BYTES,
    CheckpointRefusalError,
    build_checkpoint_comparison,
    build_checkpoint_summary,
    canonical_json_bytes,
    check_capture_refusals,
    check_restore_preflight,
    check_serialized_session_eligibility,
    compute_equivalence_digest,
    compute_payload_content_digest,
    sha256_hex,
)
from services.checkpoint_store import (
    CheckpointStore,
    OBJ_REF_KEY,
    _exclusive_write_new_bytes,
    list_projects,
)
from services.checkpoints import (
    branch_checkpoint,
    create_checkpoint,
    delete_checkpoint,
    get_recovery_status,
    open_project,
    prepare_checkpoint_restore,
    restore_checkpoint,
    restore_recovery_snapshot,
    save_recovery_snapshot,
)
from services.dataset_endpoint import merge_datasets_for_request, unmerge_dataset_for_request
from services.session_files import strong_file_fingerprint, verify_strong_fingerprints
from services.sessions_endpoint import import_session_for_request
from services.workspace_generation import (
    WorkspaceReplacedError,
    bump_workspace_generation,
    set_workspace_project_id,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState
from tests.test_checkpoints import DEMO_BAM, state_client
from tests.test_checkpoint_regression_r2 import _client_on


TS = "2026-12-22T09:00:00+00:00"
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _make_payload(
    tag: str,
    *,
    datasets: list[dict] | None = None,
    clustering: dict | None = None,
    frontend_extra: dict | None = None,
    session_extra: dict | None = None,
    strong_fingerprints: dict | None = None,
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
    auto_fps = (
        strong_fingerprints
        if strong_fingerprints is not None
        else {
            p: {
                "size": 1024,
                "head_sha256": "a" * 64,
                "tail_sha256": "b" * 64,
                "full_sha256": "c" * 64,
                "index_scheme": "v2",
                "has_index": False,
            }
            for d in (session.get("datasets") or [])
            if isinstance(d, dict)
            for p in (d.get("paths") or [])
            if isinstance(p, str) and p
        }
    )
    payload = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": session,
        "read_settings": {"quality_filters": [], "revision": 1},
        "panel_read_scopes": {},
        "strong_fingerprints": auto_fps,
        "external_scan_digests": {},
        "capture_mode": "headless",
        "workspace_view": {"view": "browser", "plotsTab": "plot"},
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    return payload


# ---------------------------------------------------------------------------
# N1: Exclusive object/thumbnail creation & rollback safety
# ---------------------------------------------------------------------------

def test_r3_n1_rollback_never_unlinks_preexisting_committed_objects(tmp_path, monkeypatch):
    store = CheckpointStore("proj-r3n1test", root_dir=str(tmp_path))
    shared_cluster = {"ds1": {"assignments": {f"r{i}": i % 3 for i in range(60)}}}
    p_a = _make_payload("A", clustering=shared_cluster)
    rec_a = store.save_checkpoint(
        name="Committed A",
        kind="manual",
        payload=p_a,
        summary={"tag": "A"},
        created_at=TS,
        thumbnail=(TINY_PNG, "image/png", "png"),
    )
    shared_refs = set(rec_a["object_refs"])
    thumb_ref = rec_a["thumbnail_ref"]
    assert thumb_ref is not None
    thumb_path = os.path.join(store.thumbnails_dir, thumb_ref)

    # 1a) Direct exclusive helper refuses to claim/overwrite an existing file
    assert _exclusive_write_new_bytes(thumb_path, b"overwrite-attempt") is False
    assert Path(thumb_path).read_bytes() == TINY_PNG

    # 1b) Manifest write fails while saving B (which shares A's cluster object & thumbnail):
    #     rollback must unlink ONLY newly created B-only objects and NEVER touch A's committed objects!
    p_b = _make_payload("B", clustering=shared_cluster)
    import services.checkpoint_store as cs_mod
    real_atomic_write_json = cs_mod._atomic_write_json

    def fail_manifest(path, data):
        if path == store.manifest_path:
            raise OSError("disk full on manifest")
        return real_atomic_write_json(path, data)

    with patch.object(cs_mod, "_atomic_write_json", side_effect=fail_manifest):
        with pytest.raises(OSError, match="disk full"):
            store.save_checkpoint(
                name="Failing B",
                kind="manual",
                payload=p_b,
                summary={"tag": "B"},
                created_at=TS,
                thumbnail=(TINY_PNG, "image/png", "png"),
            )

    # A's committed objects and thumbnail MUST still exist and hydrate cleanly!
    for d in shared_refs:
        assert os.path.isfile(store._object_path(d))
    assert os.path.isfile(thumb_path)
    loaded_rec, loaded_payload = store.load_payload(rec_a["id"])
    assert loaded_rec["id"] == rec_a["id"]
    assert loaded_payload["content_digest"] == p_a["content_digest"]

    # 1c) Unreadable existing object (PermissionError on open, NOT FileNotFoundError)
    #     MUST raise storage_io_error instead of classifying as absent or unlinking on rollback!
    cluster_obj_path = next(
        store._object_path(d) for d in shared_refs if d != rec_a["state_ref"]
    )
    real_open = open

    def eacces_open(path, mode="r", *args, **kwargs):
        if str(path) == cluster_obj_path and "rb" in str(mode):
            raise PermissionError("simulated EACCES on existing object")
        return real_open(path, mode, *args, **kwargs)

    with patch("builtins.open", side_effect=eacces_open):
        with pytest.raises(CheckpointRefusalError) as exc:
            store.save_checkpoint(
                name="EACCES B",
                kind="manual",
                payload=p_b,
                summary={"tag": "B"},
                created_at=TS,
            )
    assert exc.value.code == "storage_io_error"
    assert os.path.isfile(cluster_obj_path)
    assert store.load_payload(rec_a["id"])[1]["content_digest"] == p_a["content_digest"]


# ---------------------------------------------------------------------------
# N3: First capture after restart reattaches last persisted main-workspace project
# ---------------------------------------------------------------------------

def test_r3_n3_first_capture_after_restart_reattaches_last_project(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    st1 = BrowserState(None)
    r1 = create_checkpoint(st1, name="Before restart", chrom="chr19", start=100, end=500)
    proj1 = r1["checkpoint"]["project_id"]

    # Fresh BrowserState simulating server restart — NO list_checkpoints() or get_recovery_status() first!
    st2 = BrowserState(None)
    r2 = create_checkpoint(
        st2,
        name="First after restart",
        chrom="chr19",
        start=200,
        end=600,
        idempotency_key="restart-first-capture",
    )
    assert r2["checkpoint"]["project_id"] == proj1
    assert workspace_project_id(st2, create=False) == proj1
    assert len(CheckpointStore(proj1).list_records()) == 2


# ---------------------------------------------------------------------------
# N4: Failed unmerge rolls back partially published datasets and preserves source
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r3_n4_failed_unmerge_rolls_back_partially_published_datasets(tmp_path):
    bam1 = tmp_path / "sample_one.bam"
    bam2 = tmp_path / "sample_two.bam"
    bam1.write_bytes(DEMO_BAM.read_bytes())
    bam2.write_bytes(DEMO_BAM.read_bytes())
    bai = Path(str(DEMO_BAM) + ".bai")
    if bai.exists():
        Path(str(bam1) + ".bai").write_bytes(bai.read_bytes())
        Path(str(bam2) + ".bai").write_bytes(bai.read_bytes())

    state = BrowserState(None)
    d1 = state.add_dataset("sample_one", str(bam1))
    d2 = state.add_dataset("sample_two", str(bam2))
    merged = merge_datasets_for_request(
        state,
        MergeDatasetsRequest(dataset_ids=[d1.id, d2.id], merged_label="Combined"),
    )
    assert merged["success"] is True
    merged_id = merged["dataset"]["id"]
    assert list(state.dataset_order) == [merged_id]

    import services.dataset_registration as dr_mod
    real_pub = dr_mod.publish_prepared_dataset_locked
    calls = {"n": 0}

    def fail_second_child(st, item):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("injected failure on second unmerge child")
        return real_pub(st, item)

    with patch.object(dr_mod, "publish_prepared_dataset_locked", side_effect=fail_second_child):
        res = unmerge_dataset_for_request(state, UnmergeDatasetsRequest(dataset_id=merged_id))

    assert res["success"] is False
    # Exact rollback: original combined dataset preserved, first child NOT leaked into live workspace!
    assert list(state.dataset_order) == [merged_id]
    assert list(state.datasets.keys()) == [merged_id]


# ---------------------------------------------------------------------------
# H1: v3 import rejects datasets:[{}] and malformed declared resources
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_r3_h1_v3_import_rejects_empty_and_malformed_declared_resources(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, state):
        tc.post("/api/checkpoints", json={"name": "Before"})
        exp = tc.post(
            "/api/session/export",
            json={"chrom": "chr19", "start": 47514500, "end": 47518500, "include_checkpoints": True},
        ).json()
        assert exp["version"] == "3.0"
        gen_before = workspace_generation(state)
        projs_before = {p["project_id"] for p in list_projects()}

        for mutated_name, mutator in [
            ("empty_dataset_obj", lambda s: s["active"].__setitem__("datasets", [{}])),
            ("missing_dataset_paths", lambda s: s["active"].__setitem__("datasets", [{"id": "orphan_ds"}])),
            ("malformed_overlay", lambda s: s["active"].__setitem__("overlays", [{}])),
            ("malformed_track", lambda s: s["active"].__setitem__("orthogonal_tracks", [{}])),
        ]:
            bad = copy.deepcopy(exp)
            mutator(bad)
            r = tc.post("/api/session/import", json={"session": bad, "import_checkpoints": True})
            assert r.status_code == 400, f"{mutated_name} returned {r.status_code}: {r.text}"
            assert r.json()["code"] == "corrupt_session"
            # Live populated workspace & projects MUST remain untouched!
            assert list(state.dataset_order) == ["demo"]
            assert workspace_generation(state) == gen_before
            assert {p["project_id"] for p in list_projects()} == projs_before


# ---------------------------------------------------------------------------
# H2: Prepare reserves target against delete; safety backup protected too; commit rechecks existence
# ---------------------------------------------------------------------------

def test_r3_h2_prepare_delete_conflict_and_safety_backup_protection(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    st = BrowserState(None)
    cp1 = create_checkpoint(st, name="Target", chrom="chr19", start=100, end=500)["checkpoint"]
    store = CheckpointStore(cp1["project_id"])

    # 2a) Prepare reserves target -> conflicting delete is refused with 409!
    prep = prepare_checkpoint_restore(st, cp1["id"])
    with pytest.raises(CheckpointRefusalError) as exc_del:
        delete_checkpoint(st, cp1["id"])
    assert exc_del.value.code == "checkpoint_target_reserved"
    assert exc_del.value.status_code == 409

    # 2b) Even if target is removed out-of-band on disk after prepare, restore(prepare_id) refuses at commit!
    manifest = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
    manifest["checkpoints"] = []
    Path(store.manifest_path).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(KeyError):
        restore_checkpoint(st, cp1["id"], prepare_id=prep["prepare_id"])

    # 2c) Safety backup AND target BOTH survive concurrent automatic captures until release!
    store2 = CheckpointStore("proj-r3h2bkp", root_dir=str(tmp_path / "ckpts2"))
    store2.update_limits(max_auto_checkpoints=2)
    target = store2.save_checkpoint(
        name="AutoTarget", kind="automatic", payload=_make_payload("T"), summary={}, created_at="2026-12-22T01:00:00+00:00",
    )
    backup = store2.save_checkpoint(
        name="SafetyBackup",
        kind="automatic",
        payload=_make_payload("B"),
        summary={},
        created_at="2026-12-22T02:00:00+00:00",
        protected_ids={target["id"]},
    )
    # Concurrent captures arrive while restore is pending -> neither target nor backup may be evicted!
    for i in range(3):
        store2.save_checkpoint(
            name=f"Concurrent{i}",
            kind="automatic",
            payload=_make_payload(f"C{i}"),
            summary={},
            created_at=f"2026-12-22T03:0{i}:00+00:00",
        )
    retained_ids = {r["id"] for r in store2.list_records(prune_expired=True)}
    assert target["id"] in retained_ids
    assert backup["id"] in retained_ids
    # Release protection once restore completes -> normal pruning resumes.
    store2.release_checkpoint_protection(target["id"])
    assert len(store2.list_records(prune_expired=True)) == 2


# ---------------------------------------------------------------------------
# H3: Explicit-project recovery & get_recovery_status respect concurrent project switches
# ---------------------------------------------------------------------------

def test_r3_h3_explicit_project_recovery_and_status_respect_project_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    st = BrowserState(None)
    set_workspace_project_id(st, "proj-r3h3aaa")
    create_checkpoint(st, name="InA", chrom="chr19", start=100, end=500)
    save_recovery_snapshot(st, chrom="chr19", start=100, end=500)

    store_b = CheckpointStore("proj-r3h3bbb")
    store_b.save_checkpoint(name="InB", kind="manual", payload=_make_payload("B"), summary={}, created_at=TS)

    # Fresh workspace (unattached) starts explicit recovery of proj-r3h3aaa, while open_project(proj-r3h3bbb)
    # switches workspace during staging -> commit MUST abort with 409 project_switched!
    st_fresh = BrowserState(None)
    import services.checkpoints as ck_mod
    real_stage = ck_mod.restore_session_into_state

    def switch_during_stage(*args, **kwargs):
        res = real_stage(*args, **kwargs)
        open_project(st_fresh, "proj-r3h3bbb")
        return res

    with patch.object(ck_mod, "restore_session_into_state", side_effect=switch_during_stage):
        with pytest.raises(CheckpointRefusalError) as exc:
            restore_recovery_snapshot(st_fresh, project_id="proj-r3h3aaa")
    assert exc.value.code == "project_switched"
    assert workspace_project_id(st_fresh, create=False) == "proj-r3h3bbb"

    # Delayed get_recovery_status must NEVER overwrite an already-attached project!
    st_status = BrowserState(None)
    open_project(st_status, "proj-r3h3bbb")
    status = get_recovery_status(st_status)
    assert status["project_id"] == "proj-r3h3bbb"
    assert workspace_project_id(st_status, create=False) == "proj-r3h3bbb"


# ---------------------------------------------------------------------------
# H4: Capture-affecting fingerprint fields, post-begin project switch, Python client project binding
# ---------------------------------------------------------------------------

def test_r3_h4_fingerprint_post_begin_switch_and_python_client_binding(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    st = BrowserState(None)
    # 4a) Changing wait_for_browser on same idempotency_key raises 409 idempotency_key_conflict!
    create_checkpoint(st, name="Headless", chrom="chr19", start=100, end=500, idempotency_key="idem-wfb", wait_for_browser=False)
    with pytest.raises(CheckpointRefusalError) as exc_fp:
        create_checkpoint(st, name="Headless", chrom="chr19", start=100, end=500, idempotency_key="idem-wfb", wait_for_browser=True)
    assert exc_fp.value.code == "idempotency_key_conflict"

    # 4b) Project switched right after _idempotency_begin inside restore_checkpoint & branch_checkpoint -> 409!
    cp_a = create_checkpoint(st, name="CP_A", chrom="chr19", start=100, end=500)["checkpoint"]
    store_b = CheckpointStore("proj-r3h4bbb")
    store_b.save_checkpoint(
        checkpoint_id=cp_a["id"],
        name="SameIdInB",
        kind="manual",
        payload=_make_payload("B"),
        summary={},
        created_at=TS,
    )

    import services.checkpoints as ck_mod
    real_begin = ck_mod._idempotency_begin

    def switch_after_begin(*args, **kwargs):
        out = real_begin(*args, **kwargs)
        open_project(st, "proj-r3h4bbb")
        return out

    with patch.object(ck_mod, "_idempotency_begin", side_effect=switch_after_begin):
        with pytest.raises(CheckpointRefusalError) as exc_r:
            restore_checkpoint(st, cp_a["id"])
    assert exc_r.value.code == "project_switched"

    # Reattach A and test branch_checkpoint too
    open_project(st, cp_a["project_id"])
    with patch.object(ck_mod, "_idempotency_begin", side_effect=switch_after_begin):
        with pytest.raises(CheckpointRefusalError) as exc_b:
            branch_checkpoint(st, cp_a["id"], name="BranchA")
    assert exc_b.value.code == "project_switched"

    # 4c) Python BrowserClient binds its project_id so delayed delete NEVER deletes B's same-ID checkpoint!
    with state_client(standalone_app, {}) as (tc, app_state):
        client = _client_on(tc)
        client._project_id = None

        rec_a = client.checkpoint("FromClientA", wait_for_browser=False)
        proj_a = rec_a["project_id"]
        assert client._project_id == proj_a

        # Another project B has a checkpoint with the EXACT same checkpoint ID!
        store_b2 = CheckpointStore("proj-r3h4pyb")
        store_b2.save_checkpoint(
            checkpoint_id=rec_a["id"],
            name="SameIdInB",
            kind="manual",
            payload=_make_payload("B2"),
            summary={},
            created_at=TS,
        )
        # Peer switches workspace to B behind client's back
        open_project(app_state, "proj-r3h4pyb")

        # Delayed delete from client (still bound to proj_a) MUST fail 409 project_switched and leave B intact!
        with pytest.raises(CheckpointError) as exc_py:
            client.delete_checkpoint(rec_a["id"])
        assert exc_py.value.status_code == 409
        assert exc_py.value.code == "project_switched"
        assert store_b2.get_record(rec_a["id"]) is not None


# ---------------------------------------------------------------------------
# H7: Authenticated lab member binding enforced across hydration, revision, ops, heartbeat, jupyter, datasets, status
# ---------------------------------------------------------------------------

def test_r3_h7_lab_identity_enforced_across_all_polling_and_hydration_routes(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "lab_ckpts"))
    import services.runtime as rt

    bob_user = SimpleNamespace(name="bob", role="member")
    from state.dependencies import get_dafc_state
    with state_client(standalone_app, {}) as (tc, _state):
        prev_dafc_override = standalone_app.dependency_overrides.get(get_dafc_state)
        standalone_app.dependency_overrides[get_dafc_state] = lambda: None
        try:
            with patch.object(rt, "get_lab_mode", return_value=True), \
                 patch.object(rt, "current_lab_user", return_value=bob_user):
                stale_alice = {"X-FiberBrowser-Lab-User": "alice"}
                fresh_bob = {"X-FiberBrowser-Lab-User": "bob"}

                for method, url in [
                    ("GET", "/api/workspace/hydration"),
                    ("GET", "/api/workspace/revision"),
                    ("GET", "/api/checkpoints/ops/op-nonexistent"),
                    ("POST", "/api/tabs/heartbeat?tab=stale-tab"),
                    ("GET", "/api/jupyter/state"),
                    ("GET", "/api/datasets"),
                    ("GET", "/api/status"),
                ]:
                    r_stale = tc.request(method, url, headers=stale_alice)
                    assert r_stale.status_code == 409, f"{method} {url} leaked {r_stale.status_code} to stale Alice tab"
                    assert r_stale.json()["code"] == "lab_session_changed"

                    r_fresh = tc.request(method, url, headers=fresh_bob)
                    assert r_fresh.status_code == 200, f"{method} {url} failed for valid Bob tab: {r_fresh.status_code}"
        finally:
            if prev_dafc_override is None:
                standalone_app.dependency_overrides.pop(get_dafc_state, None)
            else:
                standalone_app.dependency_overrides[get_dafc_state] = prev_dafc_override


# ---------------------------------------------------------------------------
# H8: save_recovery strict read & atomic expected-identity checks
# ---------------------------------------------------------------------------

def test_r3_h8_save_recovery_strict_read_and_expected_identity(tmp_path):
    store = CheckpointStore("proj-r3h8test", root_dir=str(tmp_path))
    p1 = _make_payload("R1")
    p2 = _make_payload("R2")

    rec1 = store.save_recovery(
        payload=p1, summary={}, updated_at="2026-12-22T01:00:00+00:00", expected_absent=True,
    )

    # expected_absent=True when recovery exists -> 409 recovery_changed
    with pytest.raises(CheckpointRefusalError) as exc_abs:
        store.save_recovery(
            payload=p2, summary={}, updated_at="2026-12-22T02:00:00+00:00", expected_absent=True,
        )
    assert exc_abs.value.code == "recovery_changed"

    # Wrong expected_digest -> 409 recovery_changed
    with pytest.raises(CheckpointRefusalError) as exc_dig:
        store.save_recovery(
            payload=p2, summary={}, updated_at="2026-12-22T02:00:00+00:00", expected_digest="0" * 64,
        )
    assert exc_dig.value.code == "recovery_changed"

    # Correct expected_digest & expected_updated_at -> succeeds
    rec2 = store.save_recovery(
        payload=p2,
        summary={},
        updated_at="2026-12-22T02:00:00+00:00",
        expected_digest=rec1["content_digest"],
        expected_updated_at=rec1["updated_at"],
    )
    assert rec2["content_digest"] == p2["content_digest"]

    # Injected read error on recovery/current.json -> refuses to overwrite!
    real_open = open

    def eio_open(path, mode="r", *args, **kwargs):
        if str(path) == store.recovery_path and "r" in str(mode):
            raise OSError("injected EIO on recovery/current.json")
        return real_open(path, mode, *args, **kwargs)

    with patch("builtins.open", side_effect=eio_open):
        with pytest.raises(CheckpointRefusalError) as exc_eio:
            store.save_recovery(payload=p1, summary={}, updated_at="2026-12-22T03:00:00+00:00")
    assert exc_eio.value.code == "corrupt_checkpoint"
    # Existing rec2 on disk remains untouched!
    assert store.get_recovery_record(strict=True)["content_digest"] == p2["content_digest"]


# ---------------------------------------------------------------------------
# H10: Complete Phase 3 refusal parity across capture, v3 import, and preflight
# ---------------------------------------------------------------------------

def test_r3_h10_phase3_refusal_parity_hub_manifest_consensus_and_temp_tracks(tmp_path):
    def _zip_bundle(files: dict[str, bytes], scan_id: str = "scan-1") -> dict:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for k, v in files.items():
                zf.writestr(k, v)
        raw = buf.getvalue()
        return {
            "scanId": scan_id,
            "path": f"/cache/{scan_id}",
            "size": len(raw),
            "sha256": sha256_hex(raw),
            "archive": base64.b64encode(raw).decode("ascii"),
        }

    bad_hub_cases = [
        ("invalid_json_manifest", _zip_bundle({"manifest.json": b"{not valid json"})),
        ("wrong_schema_manifest", _zip_bundle({"manifest.json": json.dumps({"schema": "wrong.v0"}).encode()})),
        (
            "missing_declared_table",
            _zip_bundle({
                "manifest.json": json.dumps({
                    "schema": "fiberhmm.scan.v1",
                    "outputs": {"tables": {"fp/hits.tsv.bgz": {"rows": 1}}},
                }).encode(),
            }),
        ),
    ]

    for idx, (label, bad_bundle) in enumerate(bad_hub_cases):
        payload = _make_payload(
            f"hub_{idx}",
            frontend_extra={"featureHub": {"scans": [{"scanId": "scan-1", "path": "/cache/scan-1", "embedding": "embedded"}]}},
            session_extra={"hub_scans": [bad_bundle]},
        )
        # 1) Capture refusal
        with pytest.raises(CheckpointRefusalError) as e_cap:
            check_capture_refusals(None, payload["session"], payload["session"]["frontend"])
        assert e_cap.value.code == "unsupported_unembedded_hub_scan", label
        # 2) Restore preflight refusal
        with pytest.raises(CheckpointRefusalError) as e_pre:
            check_restore_preflight(None, payload)
        assert e_pre.value.code == "unsupported_unembedded_hub_scan", label
        # 3) v3 bundle import refusal
        src = CheckpointStore(f"proj-r3h10s{idx}", root_dir=str(tmp_path))
        src.save_checkpoint(name="BadHub", kind="manual", payload=payload, summary={}, created_at=TS)
        bundle = src.export_project_bundle()
        dst = CheckpointStore(f"proj-r3h10d{idx}", root_dir=str(tmp_path))
        with pytest.raises(CheckpointRefusalError) as e_imp:
            dst.stage_import_project_bundle(entries=bundle["entries"], objects=bundle["objects"])
        assert e_imp.value.code == "unsupported_unembedded_hub_scan", label

    # Missing referenced consensus run refused on ALL 3 paths
    missing_cw_payload = _make_payload(
        "missing_cw",
        frontend_extra={"footprintGroups": [{"id": "g1", "consensusJobId": "cw-missing-99"}]},
        session_extra={"consensus_runs": {"runs": []}},
    )
    for fn in [
        lambda: check_capture_refusals(None, missing_cw_payload["session"], missing_cw_payload["session"]["frontend"]),
        lambda: check_restore_preflight(None, missing_cw_payload),
    ]:
        with pytest.raises(CheckpointRefusalError) as e_cw:
            fn()
        assert e_cw.value.code == "incomplete_consensus_export"
    src_cw = CheckpointStore("proj-r3h10cws", root_dir=str(tmp_path))
    src_cw.save_checkpoint(name="BadCW", kind="manual", payload=missing_cw_payload, summary={}, created_at=TS)
    b_cw = src_cw.export_project_bundle()
    dst_cw = CheckpointStore("proj-r3h10cwd", root_dir=str(tmp_path))
    with pytest.raises(CheckpointRefusalError) as e_cw_imp:
        dst_cw.stage_import_project_bundle(entries=b_cw["entries"], objects=b_cw["objects"])
    assert e_cw_imp.value.code == "incomplete_consensus_export"

    # Serialized temporary track refused on ALL 3 paths
    temp_tr_payload = _make_payload(
        "temp_tr",
        session_extra={"orthogonal_tracks": [{"path": "/tmp/hits.bed", "label": "Hits", "temporary": True}]},
    )
    for fn in [
        lambda: check_capture_refusals(None, temp_tr_payload["session"], temp_tr_payload["session"]["frontend"]),
        lambda: check_restore_preflight(None, temp_tr_payload),
    ]:
        with pytest.raises(CheckpointRefusalError) as e_tr:
            fn()
        assert e_tr.value.code == "unsupported_temporary_tracks"
    src_tr = CheckpointStore("proj-r3h10trs", root_dir=str(tmp_path))
    src_tr.save_checkpoint(name="BadTR", kind="manual", payload=temp_tr_payload, summary={}, created_at=TS)
    b_tr = src_tr.export_project_bundle()
    dst_tr = CheckpointStore("proj-r3h10trd", root_dir=str(tmp_path))
    with pytest.raises(CheckpointRefusalError) as e_tr_imp:
        dst_tr.stage_import_project_bundle(entries=b_tr["entries"], objects=b_tr["objects"])
    assert e_tr_imp.value.code == "unsupported_temporary_tracks"


# ---------------------------------------------------------------------------
# H11: Python client protects dataset-free gallery work and carries generation+project
# ---------------------------------------------------------------------------

def test_r3_h11_python_client_protects_gallery_only_work_and_binds_generation(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    with state_client(standalone_app, {}) as (tc, app_state):
        # Dataset-free gallery work in live_figure_state (0 datasets!)
        app_state.live_figure_state = {
            "viewport": {"chrom": "chr19", "start": 100, "end": 500},
            "frontend_state": {"gallery": [{"id": "plot-1", "title": "V-plot"}]},
            "layout": None,
            "workspace_generation": workspace_generation(app_state),
        }
        client = _client_on(tc)
        client._project_id = None

        assert client._workspace_has_work() is True

        sess_file = tmp_path / "replacement.json"
        sess_file.write_text(json.dumps({
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 2000},
            "datasets": [],
            "frontend": {},
        }), encoding="utf-8")

        client.load_session(str(sess_file), safety_checkpoint=True)
        # Design §11.1 / R8-M12: legacy v2 import opens a fresh empty project while preserving the
        # automatic safety checkpoint in the prior project on disk!
        from services.checkpoint_store import list_projects
        projects = [p["project_id"] for p in list_projects(str(tmp_path / "ckpts"))]
        all_cps = [
            c
            for pid in projects
            for c in CheckpointStore(pid, root_dir=str(tmp_path / "ckpts")).list_records()
        ]
        assert any(c.get("reason") == "before_session_replace" for c in all_cps)

        # restore_checkpoint carries safety capture's generation -> concurrent bump triggers 409 workspace_replaced!
        cp_target = client.checkpoint("Target", wait_for_browser=False)
        real_maybe = client._maybe_safety_checkpoint

        def bump_after_safety(*args, **kwargs):
            backup = real_maybe(*args, **kwargs)
            bump_workspace_generation(app_state)
            return backup

        with patch.object(client, "_maybe_safety_checkpoint", side_effect=bump_after_safety):
            with pytest.raises(CheckpointError) as exc_stale:
                client.restore_checkpoint(cp_target["id"], safety_checkpoint=True, wait=False)
        assert exc_stale.value.status_code == 409
        assert exc_stale.value.code == "workspace_replaced"


# ---------------------------------------------------------------------------
# H12: Deduplication recomputes equivalence_digest from hydrated payload
# ---------------------------------------------------------------------------

def test_r3_h12_dedup_recomputes_equivalence_digest_from_hydrated_payload(tmp_path):
    store = CheckpointStore("proj-r3h12test", root_dir=str(tmp_path))
    p_a = _make_payload("StateA")
    p_b = _make_payload("StateB")
    rec_a = store.save_checkpoint(name="A", kind="automatic", payload=p_a, summary={}, created_at=TS)

    # Tamper ONLY A's manifest equivalence_digest to equal B's equivalence_digest
    b_eq = compute_equivalence_digest(p_b)
    manifest = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
    manifest["checkpoints"][0]["equivalence_digest"] = b_eq
    Path(store.manifest_path).write_text(json.dumps(manifest), encoding="utf-8")

    # Saving B with deduplicate=True MUST NOT reuse tampered A!
    rec_b = store.save_checkpoint(
        name="B", kind="automatic", payload=p_b, summary={}, created_at=TS, deduplicate=True,
    )
    assert rec_b["id"] != rec_a["id"]
    assert rec_b.get("deduplicated") is not True
    assert store.load_payload(rec_b["id"])[1]["content_digest"] == p_b["content_digest"]


# ---------------------------------------------------------------------------
# H14: Strong fingerprint covers stem .csi and stem .bai companion indexes
# ---------------------------------------------------------------------------

def test_r3_h14_strong_fingerprint_covers_stem_csi_and_stem_bai(tmp_path):
    bam = tmp_path / "reads.bam"
    bam.write_bytes(b"BAM-DATA-PAYLOAD-1234567890")
    stem_csi = tmp_path / "reads.csi"
    stem_csi.write_bytes(b"CSI-INDEX-V1")

    fp1 = strong_file_fingerprint(str(bam), raise_on_unstable=True)
    assert fp1 is not None
    assert fp1["has_index"] is True
    assert fp1["index_sha256"] == sha256_hex(b"CSI-INDEX-V1")

    # Mutating reads.csi MUST invalidate fingerprint!
    stem_csi.write_bytes(b"CSI-INDEX-V2-MODIFIED")
    session = {"datasets": [{"id": "d1", "paths": [str(bam)]}]}
    mismatches = verify_strong_fingerprints(session, {str(bam): fp1})
    assert len(mismatches) == 1
    assert mismatches[0]["reason"] == "index_sha256_mismatch"

    # Also verify stem .bai (reads.bai)
    bam2 = tmp_path / "other.bam"
    bam2.write_bytes(b"BAM-OTHER-DATA")
    stem_bai = tmp_path / "other.bai"
    stem_bai.write_bytes(b"BAI-V1")
    fp2 = strong_file_fingerprint(str(bam2), raise_on_unstable=True)
    assert fp2 is not None and fp2["has_index"] is True
    assert fp2["index_sha256"] == sha256_hex(b"BAI-V1")


# ---------------------------------------------------------------------------
# H16: Bounded summary size & cumulative metadata budget before staging
# ---------------------------------------------------------------------------

def test_r3_h16_bounded_summary_and_cumulative_metadata_budget(tmp_path):
    # Huge dataset list with oversized labels -> build_checkpoint_summary stays strictly bounded!
    huge_session = {
        "datasets": [
            {"id": f"ds_{i}_" + "x" * 300, "label": "L" * 500, "paths": [f"/data/{i}.bam"]}
            for i in range(150)
        ],
        "frontend": {"panels": [{"id": f"p{i}", "datasetId": f"ds_{i}"} for i in range(150)]},
    }
    summary = build_checkpoint_summary(huge_session, {})
    assert len(canonical_json_bytes(summary)) <= MAX_CHECKPOINT_SUMMARY_BYTES

    # 35 entries sharing 1 state_ref + attacker bloat keys under 1 MiB quota -> refused BEFORE staging!
    src = CheckpointStore("proj-r3h16src", root_dir=str(tmp_path))
    p = _make_payload("shared", datasets=[{"id": f"d{i}", "label": "A" * 150, "paths": [f"/d/{i}.bam"]} for i in range(60)])
    base_rec = src.save_checkpoint(
        name="Base",
        kind="manual",
        payload=p,
        summary=build_checkpoint_summary(p["session"], {}, capture_mode=p["capture_mode"]),
        created_at=TS,
    )
    bundle = src.export_project_bundle()

    many_entries = []
    for i in range(40):
        e = copy.deepcopy(base_rec)
        e["id"] = f"cp-clone-{i:04d}"
        e["name"] = f"Clone {i}"
        e["attacker_extra"] = "Z" * 100_000
        many_entries.append(e)

    dst = CheckpointStore("proj-r3h16dst", root_dir=str(tmp_path), max_project_bytes=1 << 20)
    # Under a tight 256 KiB cap via limits patch: must refuse due to cumulative metadata BEFORE staging!
    dst.max_project_bytes = 256 * 1024
    with patch("services.checkpoint_store.DEFAULT_MAX_PROJECT_BYTES", 256 * 1024):
        with pytest.raises(CheckpointRefusalError) as exc:
            dst.stage_import_project_bundle(
                entries=many_entries,
                objects=bundle["objects"],
                limits={"max_manual_checkpoints": 50, "max_auto_checkpoints": 10, "auto_retention_days": 14, "max_project_bytes": 1 << 20},
            )
    assert exc.value.code == "project_storage_quota_exceeded"
    # Verify NO leaked staging directory remained
    assert not any(p.name.startswith(".import-stage-") for p in tmp_path.iterdir())


# ---------------------------------------------------------------------------
# M3: Export enforces retention count invariants under active protection
# ---------------------------------------------------------------------------

def test_r3_m3_export_enforces_retention_counts_under_active_protection(tmp_path):
    store = CheckpointStore("proj-r3m3test", root_dir=str(tmp_path))
    store.update_limits(max_auto_checkpoints=1)
    a1 = store.save_checkpoint(name="Auto1", kind="automatic", payload=_make_payload("A1"), summary={}, created_at="2026-12-22T01:00:00+00:00")
    # Save safety backup protecting a1 -> 2 unpinned autos temporarily retained while limit=1
    store.save_checkpoint(
        name="Auto2",
        kind="automatic",
        payload=_make_payload("A2"),
        summary={},
        created_at="2026-12-22T02:00:00+00:00",
        protected_ids={a1["id"]},
    )

    # While protection is active, export MUST refuse with 409 checkpoint_target_reserved
    with pytest.raises(CheckpointRefusalError) as exc:
        store.export_project_bundle()
    assert exc.value.code == "checkpoint_target_reserved"

    # Once protection is released, export prunes exported view to limit=1 and re-imports cleanly!
    store.release_checkpoint_protection(a1["id"])
    bundle = store.export_project_bundle()
    assert len(bundle["entries"]) == 1
    dst = CheckpointStore("proj-r3m3reimp", root_dir=str(tmp_path))
    imp = dst.import_project_bundle(entries=bundle["entries"], objects=bundle["objects"], limits=bundle["limits"])
    assert imp["imported_count"] == 1


# ---------------------------------------------------------------------------
# M4: Export and import enforce identical multiplicity-weighted hydrated budgets
# ---------------------------------------------------------------------------

def test_r3_m4_export_enforces_same_multiplicity_hydrated_budget_as_import(tmp_path):
    store = CheckpointStore("proj-r3m4test", root_dir=str(tmp_path), max_expanded_bytes=200_000)
    manifest = store._load_manifest()
    # Craft a valid skeleton referencing one 80 KB shared object across all 9 offload slots:
    # unique raw bytes ~81 KB (< 200 KB), but multiplicity-weighted hydrated size is ~720 KB (> 200 KB)!
    blob_val = {"data": "X" * 80_000}
    blob_digest, _, _ = store._put_object(blob_val)
    skel = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": {
            "version": "2.0",
            "viewport": {"chrom": "chr1", "start": 0, "end": 100},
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
        "read_settings": {},
        "panel_read_scopes": {OBJ_REF_KEY: blob_digest},
        "strong_fingerprints": {},
        "external_scan_digests": {},
        "capture_mode": "headless",
    }
    skel_digest, _, _ = store._put_object(skel)
    manifest["checkpoints"] = [{
        "id": "cp-r3m4multi01",
        "project_id": store.project_id,
        "name": "MultiSlot",
        "kind": "manual",
        "created_at": TS,
        "updated_at": TS,
        "state_ref": skel_digest,
        "object_refs": [skel_digest, blob_digest],
        "content_digest": "a" * 64,
        "summary": {},
        "pinned": False,
    }]
    Path(store.manifest_path).write_text(json.dumps(manifest), encoding="utf-8")

    # Export MUST refuse with session_export_too_large, matching stage_import_project_bundle's budget!
    with patch("services.checkpoint_store._DEDUP_WRAPPER_ALLOWANCE_BYTES", 0):
        with pytest.raises(CheckpointRefusalError) as exc:
            store.export_project_bundle()
    assert exc.value.code == "session_export_too_large"


# ---------------------------------------------------------------------------
# M5 & M8: Null-to-custom-FASTA transition refusal + malformed digest comparison
# ---------------------------------------------------------------------------

def test_r3_m5_reference_claim_rejects_null_to_unnamed_custom_fasta(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "ckpts"))
    fa = tmp_path / "custom.fa"
    fa.write_text(">chr1\nACGTACGTACGTACGT\n", encoding="utf-8")
    st = BrowserState(None)
    st.fasta_path = str(fa)
    st.fasta = SimpleNamespace(filename=str(fa))
    st.current_genome = None  # unnamed custom FASTA!

    with pytest.raises(CheckpointRefusalError) as exc:
        create_checkpoint(
            st,
            name="StaleNullRef",
            chrom="chr1",
            start=0,
            end=16,
            reference_claim={"assembly": None, "fasta": None, "sequence": None},
        )
    assert exc.value.code == "reference_mismatch"
    assert exc.value.status_code == 409


def test_r3_m8_compare_rejects_malformed_non_sha256_digests():
    left = {"id": "cp-a", "name": "A", "created_at": TS, "kind": "manual", "content_digest": "!", "equivalence_digest": "!", "summary": {}}
    right = {"id": "cp-b", "name": "B", "created_at": TS, "kind": "manual", "content_digest": "!", "equivalence_digest": "!", "summary": {}}
    cmp_res = build_checkpoint_comparison(left, right)
    assert cmp_res["identical"] is False
    assert cmp_res["equality_verified"] is False
    assert any(r["key"] == "integrity_unknown" for r in cmp_res["rows"])
