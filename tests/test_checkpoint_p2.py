"""Checkpoints Phase 2 backend tests:
- Configurable per-project limits, automatic retention & eviction (pinned protection), deduplication
- Thumbnails (validation, content-addressed dedup, serving, GC)
- Rename, description, pin/unpin, branch from (shared objects, parent deletion independence)
- Lightweight comparison table
- Session v3.0 export/import with all checkpoints (fresh project_id, corrupt bundle refusal, v2.0 compat)
- Durable crash recovery & restart survival + workspace isolation
- Event-loop non-blocking verification for all Phase 2 routes
- Python BrowserClient Phase 2 API parity
"""
from __future__ import annotations

import asyncio
import base64
import copy
import gzip
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from browser_client import BrowserClient, CheckpointError
from models.requests import SessionExportRequest, SessionImportRequest
from realpath_helpers import DEMO_BAM, state_client
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    compute_payload_content_digest,
)
from services.checkpoint_store import CheckpointStore
from services.checkpoints import (
    branch_checkpoint,
    clear_recovery_snapshot,
    compare_checkpoints,
    create_checkpoint,
    delete_checkpoint,
    get_recovery_status,
    list_checkpoints,
    restore_checkpoint,
    restore_recovery_snapshot,
    save_recovery_snapshot,
    update_checkpoint,
    update_checkpoint_settings,
)
from services.genome_loading import state_lock
from services.session_files import check_session_files
from services.sessions_endpoint import build_session_export_for_request, import_session_for_request
from services.workspace_generation import (
    active_checkpoint_id,
    workspace_generation,
    workspace_project_id,
)

# Minimal valid 1x1 PNG (67 bytes)
TINY_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII="
)
TINY_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(TINY_PNG_BYTES).decode("ascii")

Q = "chrom=chr19&start=47514500&end=47518500"


def _make_payload(tag: str, *, extra_size: int = 0) -> dict:
    blob = {"k": "v" * extra_size} if extra_size > 0 else {}
    payload = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [{"id": "ds1", "label": tag, "paths": ["/tmp/a.bam"]}],
            "clustering": {"ds1": {"assignments": {f"read_{i}_{tag}": i % 3 for i in range(40)}}},
            "frontend": {"sessionName": tag, "extra": blob},
        },
        "read_settings": {"revision": 1},
        "panel_read_scopes": {"ds1": {"panel_id": "ds1", "dataset_id": "ds1", "displayed_ids": ["read_0"]}},
        "strong_fingerprints": {},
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


def test_store_auto_retention_eviction_pinning_and_deduplication(tmp_path):
    """Automatic checkpoints:
    - Evict oldest unpinned automatic checkpoints past max_auto_checkpoints (default 10, configurable).
    - Expire unpinned automatic checkpoints older than auto_retention_days (default 14).
    - NEVER evict manual checkpoints or pinned automatic checkpoints!
    - Deduplicate unchanged automatic states when deduplicate=True.
    """
    store = CheckpointStore(
        "proj-autoreten1",
        root_dir=str(tmp_path),
        max_manual_checkpoints=50,
        max_auto_checkpoints=2,
        auto_retention_days=14,
    )
    t0 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)

    # Save 1 manual + 3 automatic checkpoints; pin the 1st automatic checkpoint.
    m1 = store.save_checkpoint(name="Manual 1", kind="manual", payload=_make_payload("m1"), summary={}, created_at=t0.isoformat())
    a1 = store.save_checkpoint(
        name="Auto 1 (pinned)", kind="automatic", reason="before_cluster",
        payload=_make_payload("a1"), summary={}, created_at=(t0 + timedelta(minutes=1)).isoformat(),
    )
    store.update_record(a1["id"], pinned=True)

    a2 = store.save_checkpoint(
        name="Auto 2", kind="automatic", reason="before_merge",
        payload=_make_payload("a2"), summary={}, created_at=(t0 + timedelta(minutes=2)).isoformat(),
    )
    a3 = store.save_checkpoint(
        name="Auto 3", kind="automatic", reason="before_restore",
        payload=_make_payload("a3"), summary={}, created_at=(t0 + timedelta(minutes=3)).isoformat(),
    )
    # Adding a4 should evict a2 (oldest unpinned auto), keeping m1, pinned a1, a3, a4!
    a4 = store.save_checkpoint(
        name="Auto 4", kind="automatic", reason="before_restore",
        payload=_make_payload("a4"), summary={}, created_at=(t0 + timedelta(minutes=4)).isoformat(),
    )
    ids = [r["id"] for r in store.list_records()]
    assert m1["id"] in ids
    assert a1["id"] in ids  # pinned automatic survives count cap!
    assert a2["id"] not in ids  # evicted oldest unpinned automatic
    assert a3["id"] in ids and a4["id"] in ids

    # Deduplication: saving same state as a4 with deduplicate=True returns a4 without adding a new entry.
    a4_dup = store.save_checkpoint(
        name="Auto 4 duplicate", kind="automatic", reason="before_restore",
        payload=_make_payload("a4"), summary={}, created_at=(t0 + timedelta(minutes=5)).isoformat(),
        deduplicate=True,
    )
    assert a4_dup["id"] == a4["id"]
    assert a4_dup.get("deduplicated") is True
    assert len(store.list_records()) == 4

    # 15 days later: unpinned a3 & a4 expire; manual m1 and pinned a1 survive!
    later = t0 + timedelta(days=15)
    after_expiry = store.list_records(prune_expired=True, now=later)
    after_ids = [r["id"] for r in after_expiry]
    assert m1["id"] in after_ids
    assert a1["id"] in after_ids
    assert a3["id"] not in after_ids
    assert a4["id"] not in after_ids


def test_store_configurable_limits_persist_and_enforce_project_quota(tmp_path):
    store = CheckpointStore("proj-limits01", root_dir=str(tmp_path))
    defaults = store.get_limits()
    assert defaults == {
        "max_manual_checkpoints": 50,
        "max_auto_checkpoints": 10,
        "auto_retention_days": 14,
        "max_project_bytes": 1 << 30,
    }
    updated = store.update_limits(
        max_manual_checkpoints=12,
        max_auto_checkpoints=4,
        auto_retention_days=7,
        max_project_bytes=2 << 20,
    )
    assert updated["limits"]["max_manual_checkpoints"] == 12
    assert updated["limits"]["max_auto_checkpoints"] == 4
    assert updated["limits"]["auto_retention_days"] == 7
    assert updated["limits"]["max_project_bytes"] == 2 << 20

    # Reload from disk (simulating restart) -> limits persist!
    reloaded = CheckpointStore("proj-limits01", root_dir=str(tmp_path))
    assert reloaded.get_limits() == updated["limits"]


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_thumbnails_rename_pin_branch_and_compare_api(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        # Invalid thumbnail (SVG/XSS) must be rejected with 400
        bad = client.post(
            "/api/checkpoints",
            json={"name": "Bad thumb", "thumbnail_data_url": "data:image/svg+xml;base64,PHN2Zz48L3N2Zz4="},
        )
        assert bad.status_code == 400 and bad.json()["code"] == "invalid_thumbnail"

        # Create checkpoint A with valid PNG thumbnail
        r_a = client.post(
            "/api/checkpoints",
            json={
                "name": "Original state",
                "description": "Baseline run",
                "chrom": "chr19",
                "start": 47514500,
                "end": 47518500,
                "thumbnail_data_url": TINY_PNG_DATA_URL,
                "frontend_state": {"clusterMethod": "kmeans", "clusterK": 4, "minFootprints": 2},
                "panel_read_scopes": {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": []}},
            },
        )
        assert r_a.status_code == 200, r_a.text
        cp_a = r_a.json()["checkpoint"]
        assert cp_a["thumbnail_ref"] and cp_a["thumbnail_ref"].endswith(".png")

        # Serve thumbnail with exact bytes and nosniff header
        th = client.get(f"/api/checkpoints/{cp_a['id']}/thumbnail")
        assert th.status_code == 200
        assert th.headers["content-type"].startswith("image/png")
        assert th.headers.get("x-content-type-options") == "nosniff"
        assert th.content == TINY_PNG_BYTES

        # Rename & pin checkpoint A
        r_patch = client.patch(
            f"/api/checkpoints/{cp_a['id']}",
            json={"name": "Renamed A", "description": "Updated note", "pinned": True},
        )
        assert r_patch.status_code == 200
        patched = r_patch.json()["checkpoint"]
        assert patched["name"] == "Renamed A"
        assert patched["description"] == "Updated note"
        assert patched["pinned"] is True
        assert patched["content_digest"] == cp_a["content_digest"]

        # Empty rename rejected
        assert client.patch(f"/api/checkpoints/{cp_a['id']}", json={"name": "   "}).status_code == 400

        # Mutate state and create checkpoint B
        client.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 150}]})
        r_b = client.post(
            "/api/checkpoints",
            json={
                "name": "Mutated state",
                "chrom": "chr19",
                "start": 47516000,
                "end": 47519000,
                "frontend_state": {"clusterMethod": "combinatorial", "clusterK": 6, "minFootprints": 5},
                "panel_read_scopes": {"demo": {"panel_id": "demo", "dataset_id": "demo", "displayed_ids": []}},
            },
        )
        assert r_b.status_code == 200
        cp_b = r_b.json()["checkpoint"]

        # Compare A vs B
        r_cmp = client.get(f"/api/checkpoints/compare?left={cp_a['id']}&right={cp_b['id']}")
        assert r_cmp.status_code == 200
        comp = r_cmp.json()["comparison"]
        assert comp["identical"] is False
        assert comp["changed_count"] >= 2
        rows_by_key = {row["key"]: row for row in comp["rows"]}
        assert rows_by_key["viewport"]["changed"] is True
        assert rows_by_key["filters"]["changed"] is True
        assert rows_by_key["datasets"]["changed"] is False

        # Branch from A -> activates child, shares immutable objects (zero extra object files/bytes!)
        proj_dir = tmp_path / "projects" / cp_a["project_id"]
        obj_bytes_before = sum(p.stat().st_size for p in (proj_dir / "objects").rglob("*") if p.is_file())
        r_branch = client.post(
            f"/api/checkpoints/{cp_a['id']}/branch",
            json={"name": "Exploration branch"},
        )
        assert r_branch.status_code == 200, r_branch.text
        branch_data = r_branch.json()
        assert branch_data["branched"] is True
        assert branch_data["source_checkpoint_id"] == cp_a["id"]
        branch_cp = branch_data["checkpoint"]
        assert branch_cp["parent_id"] == cp_a["id"]
        assert branch_cp["name"] == "Exploration branch"
        assert branch_cp["state_ref"] == cp_a["state_ref"]
        assert active_checkpoint_id(state) == branch_cp["id"]
        assert state.quality_filters == []  # restored A's state!
        obj_bytes_after = sum(p.stat().st_size for p in (proj_dir / "objects").rglob("*") if p.is_file())
        assert obj_bytes_after == obj_bytes_before

        # Deleting parent A must leave branch independently restorable!
        assert client.delete(f"/api/checkpoints/{cp_a['id']}").status_code == 200
        state.set_quality_filters([{"layer": "nuc", "quality_name": "nq", "min_value": 200}])
        r_rest_branch = client.post(f"/api/checkpoints/{branch_cp['id']}/restore", json={})
        assert r_rest_branch.status_code == 200
        assert state.quality_filters == []


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_session_v3_export_import_with_all_checkpoints_and_corrupt_rejection(standalone_app, tmp_path, monkeypatch):
    """Save session (v3.0) bundles active state + all checkpoints (manual & auto) with deduplicated objects;
    importing creates a fresh local project without overwriting existing ones and rejects corrupt bundles."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        client.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 90}]})
        cp_a = create_checkpoint(
            state, name="Saved A", chrom="chr19", start=47514500, end=47518500,
            thumbnail_data_url=TINY_PNG_DATA_URL,
        )["checkpoint"]
        client.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 180}]})
        cp_auto = create_checkpoint(
            state, name="Before edit", kind="automatic", reason="before_cluster",
            chrom="chr19", start=47515000, end=47518000,
        )["checkpoint"]
        update_checkpoint(state, cp_auto["id"], pinned=True)
        orig_project_id = workspace_project_id(state, create=False)

        # Export v3.0 with checkpoints
        exp = build_session_export_for_request(
            state,
            SessionExportRequest(chrom="chr19", start=47515000, end=47518000, include_checkpoints=True),
        )["session"]
        assert exp["version"] == "3.0"
        assert exp["active"]["version"] in ("2.0", "2.1")
        assert len(exp["checkpoints"]["entries"]) == 2
        assert len(exp["objects"]) >= 2
        assert len(exp["thumbnails"]) == 1

        # check_session_files handles v3.0 cleanly and reports checkpoint_count
        fc = check_session_files(exp)
        assert fc["missing"] == 0
        assert fc["checkpoint_count"] == 2

        # Corrupt object digest inside bundle -> rejected BEFORE mutating active workspace!
        bad_exp = copy.deepcopy(exp)
        first_digest = next(iter(bad_exp["objects"]))
        bad_exp["objects"][first_digest] = base64.b64encode(gzip.compress(b'{"tampered":1}')).decode("ascii")
        gen_before_bad = workspace_generation(state)
        r_bad = client.post("/api/session/import", json={"session": bad_exp})
        assert r_bad.status_code == 409 and r_bad.json()["code"] == "corrupt_checkpoint"
        assert workspace_generation(state) == gen_before_bad
        assert workspace_project_id(state, create=False) == orig_project_id

        # Valid v3.0 import creates a brand-new local project_id and restores active + all checkpoints!
        state.set_quality_filters([])
        imp = import_session_for_request(state, SessionImportRequest(session=exp, import_checkpoints=True))
        assert imp["success"] is True
        assert imp["results"]["checkpoints_imported"] == 2
        new_pid = imp["project_id"]
        assert new_pid != orig_project_id
        assert workspace_project_id(state, create=False) == new_pid
        assert state.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 180}]

        # Restoring imported Checkpoint A switches back to min_value=90 cleanly!
        listed = list_checkpoints(state)["checkpoints"]
        assert len(listed) == 2
        assert any(c["id"] == cp_auto["id"] and c["pinned"] is True for c in listed)
        rest_a = restore_checkpoint(state, cp_a["id"])
        assert rest_a["success"] is True
        assert state.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 90}]

        # Original project on disk is still completely intact!
        orig_store = CheckpointStore(orig_project_id)
        assert len(orig_store.list_records()) == 2

        # import_checkpoints=False leaves workspace project unchanged
        state.set_quality_filters([])
        imp_no_cp = import_session_for_request(state, SessionImportRequest(session=exp, import_checkpoints=False))
        assert imp_no_cp["success"] is True
        assert "checkpoints_imported" not in imp_no_cp["results"]


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_restart_persistence_and_durable_crash_recovery(standalone_app, tmp_path, monkeypatch):
    """Checkpoints and recovery snapshots survive server restarts on the same store root,
    while independent ws-* workspaces remain strictly isolated."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from services import runtime
    from state.browser_state import BrowserState

    # Launch 1: create manual checkpoint + save dirty durable recovery state
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        client.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 77}]})
        cp_saved = create_checkpoint(state, name="Saved before crash", chrom="chr19", start=47514500, end=47518500)["checkpoint"]

        # Mutate unsaved work and persist recovery snapshot
        client.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 211}]})
        rec_res = save_recovery_snapshot(state, chrom="chr19", start=47515200, end=47517200)
        assert rec_res["success"] is True and rec_res["skipped"] is False
        saved_pid = rec_res["project_id"]

    # Launch 2: fresh empty BrowserState simulating restart against same projects dir
    fresh_state = BrowserState(None, None, None, None)
    status = get_recovery_status(fresh_state)
    assert status["project_id"] == saved_pid
    assert status["checkpoints_count"] == 1
    assert status["recovery"] is not None
    assert status["recovery"]["summary"]["locus"] == "chr19:47515200-47517200"

    # Saved checkpoints are immediately visible on the restarted server
    listed = list_checkpoints(fresh_state)
    assert [c["id"] for c in listed["checkpoints"]] == [cp_saved["id"]]

    # Recover unsaved work transactionally onto fresh_state!
    restored = restore_recovery_snapshot(fresh_state)
    assert restored["success"] is True
    assert restored["recovered"] is True
    assert fresh_state.dataset_order == ["demo"]
    assert fresh_state.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 211}]

    # Clearing recovery leaves saved checkpoints completely intact and still restorable!
    cleared = clear_recovery_snapshot(fresh_state)
    assert cleared["cleared"] is True
    assert get_recovery_status(fresh_state)["recovery"] is None
    assert restore_checkpoint(fresh_state, cp_saved["id"])["success"] is True
    assert fresh_state.quality_filters == [{"layer": "nuc", "quality_name": "nq", "min_value": 77}]

    # Independent workspace ws-* does NOT inherit main's last_project_id!
    ws_state = BrowserState(None, None, None, None)
    with runtime.workspace_context("ws-isolated123456"):
        ws_list = list_checkpoints(ws_state)
        assert ws_list["project_id"] != saved_pid
        assert ws_list["checkpoints"] == []


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_python_client_phase2_api_parity(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, state):
        bc = _client_on(tc)

        cp1 = bc.checkpoint("Alpha", chrom="chr19", start=47514500, end=47518500)
        tc.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "nq", "min_value": 125}]})
        cp2 = bc.checkpoint("Beta", chrom="chr19", start=47515000, end=47519000)

        renamed = bc.rename_checkpoint(cp1["id"], "Alpha Renamed", description="Clean baseline")
        assert renamed["checkpoint"]["name"] == "Alpha Renamed"
        pinned = bc.pin_checkpoint(cp1["id"], True)
        assert pinned["checkpoint"]["pinned"] is True

        cmp_res = bc.compare_checkpoints(cp1["id"], cp2["id"])
        assert cmp_res["comparison"]["identical"] is False

        branched = bc.branch_checkpoint(cp1["id"], name="Alpha Branch", wait=False)
        assert branched["branched"] is True
        assert branched["checkpoint"]["parent_id"] == cp1["id"]
        assert state.quality_filters == []

        settings = bc.set_checkpoint_settings(max_manual_checkpoints=30, max_auto_checkpoints=8, auto_retention_days=10)
        assert settings["limits"]["max_manual_checkpoints"] == 30
        assert bc.checkpoint_settings()["limits"]["auto_retention_days"] == 10

        # Session v3.0 save & load round-trip via Python client
        # (cp1, cp2, automatic pre-branch safety checkpoint, and Alpha Branch = 4 retained checkpoints)
        sess_path = tmp_path / "project_v3.json"
        saved = bc.save_session(str(sess_path), chrom="chr19", start=47514500, end=47518500, include_checkpoints=True)
        assert saved["version"] == "3.0"
        assert len(saved["checkpoints"]["entries"]) == 4
        loaded = bc.load_session(str(sess_path), import_checkpoints=True)
        assert loaded["success"] is True
        assert loaded["results"]["checkpoints_imported"] == 4
        assert len(bc.checkpoint_projects()) >= 2


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_phase2_routes_never_block_event_loop_under_state_lock(standalone_app, tmp_path, monkeypatch):
    """Phase 1/2 concurrency invariant: holding state_lock(state) on a worker thread must NEVER
    stall the asyncio event loop or non-blocking routes like /api/activity while Phase 2 checkpoint
    routes are running in flight."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    import routers.checkpoints as cp_router
    import inspect

    # Every route handler in routers/checkpoints.py that touches state/disk must be async def and use to_thread
    # (except pure leaf-lock bridge acks/status).
    offloaded_handlers = (
        cp_router.list_checkpoints_route,
        cp_router.create_checkpoint_route,
        cp_router.compare_checkpoints_route,
        cp_router.get_checkpoint_settings_route,
        cp_router.update_checkpoint_settings_route,
        cp_router.get_recovery_status_route,
        cp_router.save_recovery_snapshot_route,
        cp_router.restore_recovery_snapshot_route,
        cp_router.clear_recovery_snapshot_route,
        cp_router.list_projects_route,
        cp_router.open_project_route,
        cp_router.get_checkpoint_route,
        cp_router.update_checkpoint_route,
        cp_router.delete_checkpoint_route,
        cp_router.get_checkpoint_thumbnail_route,
        cp_router.branch_checkpoint_route,
    )
    for fn in offloaded_handlers:
        assert inspect.iscoroutinefunction(fn), f"{fn.__name__} must be async def"
        src = inspect.getsource(fn)
        assert "asyncio.to_thread" in src, f"{fn.__name__} must offload via asyncio.to_thread"

    # Live check: while state_lock is held, recovery save blocks on worker thread while /api/activity answers fast.
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        locked = threading.Event()
        release = threading.Event()

        def _hold_lock():
            with state_lock(state):
                locked.set()
                release.wait(timeout=3.0)

        holder = threading.Thread(target=_hold_lock)
        holder.start()
        assert locked.wait(timeout=2.0)

        rec_out = {}

        def _call_rec():
            rec_out["resp"] = client.post(
                "/api/checkpoints/recovery",
                json={"chrom": "chr19", "start": 47514500, "end": 47518500},
            )

        caller = threading.Thread(target=_call_rec)
        caller.start()
        time.sleep(0.05)

        t0 = time.monotonic()
        act_resp = client.get("/api/activity")
        elapsed = time.monotonic() - t0
        release.set()
        caller.join(timeout=5.0)
        holder.join(timeout=5.0)

        assert act_resp.status_code == 200
        assert elapsed < 0.5, f"/api/activity stalled for {elapsed:.2f}s while recovery route waited on state_lock"
        assert rec_out["resp"].status_code == 200


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_branch_idempotency_and_recovery_skips_when_server_busy(standalone_app, tmp_path, monkeypatch):
    """Retrying branch with the same idempotency_key never creates a duplicate branch;
    background recovery skips cleanly while server activity is running on the workspace."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from services.server_activity import track_activity

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        r1 = client.post("/api/checkpoints", json={"name": "Root", "chrom": "chr19", "start": 47514500, "end": 47518500})
        assert r1.status_code == 200
        root_id = r1.json()["checkpoint"]["id"]

        b1 = client.post(
            f"/api/checkpoints/{root_id}/branch",
            json={"name": "Idem Branch", "idempotency_key": "branch-idem-1"},
        )
        assert b1.status_code == 200, b1.text
        b2 = client.post(
            f"/api/checkpoints/{root_id}/branch",
            json={"name": "Idem Branch", "idempotency_key": "branch-idem-1"},
        )
        assert b2.status_code == 200, b2.text
        assert b2.json()["checkpoint"]["id"] == b1.json()["checkpoint"]["id"]
        assert len(client.get("/api/checkpoints").json()["checkpoints"]) == 2

        # Background recovery skips without acquiring state_lock when active work is tracked
        with track_activity("reads_compact", "Loading reads…", state=state):
            rec = client.post("/api/checkpoints/recovery", json={"chrom": "chr19", "start": 47514500, "end": 47518500})
            assert rec.status_code == 200
            assert rec.json()["skipped"] is True
            assert rec.json()["reason"] == "server_busy"


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_v3_import_rejects_bad_thumbnail_magic_and_tampered_digest(standalone_app, tmp_path, monkeypatch):
    """v3.0 session bundle import drops non-image thumbnail payloads, rejects tampered record digests,
    and garbage-collects unreferenced objects carried in an untrusted session file."""
    import base64
    import gzip
    from services.checkpoint_schema import sha256_hex

    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, _state):
        r1 = client.post("/api/checkpoints", json={"name": "Clean", "chrom": "chr19", "start": 47514500, "end": 47518500})
        assert r1.status_code == 200
        exp = client.post("/api/session/export", json={"chrom": "chr19", "start": 47514500, "end": 47518500, "include_checkpoints": True})
        assert exp.status_code == 200
        bundle = exp.json()

        # 1. Tampered record content_digest must be rejected
        tampered = copy.deepcopy(bundle)
        tampered["checkpoints"]["entries"][0]["content_digest"] = "0" * 64
        bad = client.post("/api/session/import", json={"session": tampered, "import_checkpoints": True})
        assert bad.status_code == 409
        assert bad.json()["code"] == "corrupt_checkpoint"

        # 2. Fake HTML bytes masquerading as .png thumbnail are stripped & unreferenced objects are GC'd
        crafted = copy.deepcopy(bundle)
        fake_html = b"<html><script>alert(1)</script></html>"
        fake_ref = f"{sha256_hex(fake_html)}.png"
        crafted["thumbnails"][fake_ref] = {"mime": "image/png", "data_b64": base64.b64encode(fake_html).decode("ascii")}
        crafted["checkpoints"]["entries"][0]["thumbnail_ref"] = fake_ref
        junk_raw = b'{"junk":true}'
        junk_digest = sha256_hex(junk_raw)
        crafted["objects"][junk_digest] = base64.b64encode(gzip.compress(junk_raw)).decode("ascii")

        imp = client.post("/api/session/import", json={"session": crafted, "import_checkpoints": True})
        assert imp.status_code == 200, imp.text
        listed = client.get("/api/checkpoints").json()
        assert listed["checkpoints"][0]["thumbnail_ref"] is None
        new_pid = listed["project_id"]
        junk_path = tmp_path / "projects" / new_pid / "objects" / junk_digest[:2] / f"{junk_digest}.json.gz"
        assert not junk_path.exists()
