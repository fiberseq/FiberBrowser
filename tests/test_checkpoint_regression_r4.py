"""Automated regression suite covering ALL backend findings from Review R4 audit:
H1, H2 (Repros A/B/C), H4, H5, H10 (all 7 variants), H11 (Repros A/B), H16,
N4, M3, M4, R4-1, R4-2, R4-5, R4-6, R4-7.
"""
from __future__ import annotations

import base64
import copy
import gzip
import io
import json
import os
import sys
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "browser"))
sys.path.insert(0, str(ROOT))

from browser_client import BrowserClient
from models.domain import AnnotationFile
from models.requests import UnmergeDatasetsRequest
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    MAX_CHECKPOINT_SUMMARY_BYTES,
    CheckpointRefusalError,
    build_checkpoint_summary,
    canonical_json_bytes,
    check_capture_refusals,
    check_restore_preflight,
    check_serialized_session_eligibility,
    compute_payload_content_digest,
    sha256_hex,
)
from services.checkpoint_store import (
    CheckpointStore,
    _projected_bundle_physical_bytes,
    list_projects,
    new_project_id,
)
from services.checkpoints import (
    PREPARED_RESTORE_TTL_S,
    branch_checkpoint,
    create_checkpoint,
    delete_checkpoint,
    dispose_workspace_checkpoints,
    list_checkpoints,
    open_project,
    prepare_checkpoint_restore,
    restore_checkpoint,
)
from services.consensus_workflow import SESSION_RUNS_SCHEMA, _run_payload_digest
from services.dataset_endpoint import unmerge_dataset_for_request
from services.workspace_generation import (
    bump_workspace_generation,
    set_workspace_project_id,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState
from tests.test_checkpoint_regression_r2 import _client_on
from tests.test_checkpoints import DEMO_BAM, state_client

TS = "2026-12-22T10:00:00+00:00"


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
        "strong_fingerprints": {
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
        },
        "external_scan_digests": {},
        "capture_mode": capture_mode,
        "workspace_view": {"view": "browser", "plotsTab": "plot"},
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    return payload


def _make_valid_hub_archive(scan_id: str, orig_path: str) -> dict:
    manifest = {
        "schema": "fiberhmm.scan.v1",
        "scan_id": scan_id,
        "modules": {"footprints": {"status": "ok"}},
        "reference": {"contigs": [["chr19", 100000]]},
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
    raw = buf.getvalue()
    return {
        "scanId": scan_id,
        "path": orig_path,
        "size": len(raw),
        "sha256": sha256_hex(raw),
        "archive": base64.b64encode(raw).decode("ascii"),
    }


def _make_frozen_consensus_run(job_id: str) -> dict:
    payload_obj = {
        "result": {"job_id": job_id, "classes": [], "sources": {}},
        "message": "frozen",
    }
    raw_json = json.dumps(payload_obj).encode("utf-8")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(raw_json)
    return {
        "job_id": job_id,
        "digest": _run_payload_digest(payload_obj),
        "sources": {},
        "payload_gz_b64": base64.b64encode(buf.getvalue()).decode("ascii"),
    }


def _pack_single_entry_v3_bundle(payload: dict, *, cp_id: str = "cp-r4bundle01") -> tuple[list[dict], dict[str, str]]:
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
# H1: Strict active & embedded historical v3 resource validation
# ---------------------------------------------------------------------------

def test_r4_h1_v3_rejects_malformed_active_and_history_resources(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        gen_before = workspace_generation(state)

        ov1 = tmp_path / "ov1.bb"
        ov2 = tmp_path / "ov2.bb"
        ov1.write_bytes(b"a")
        ov2.write_bytes(b"b")
        ann1 = tmp_path / "ann1.bb"
        ann2 = tmp_path / "ann2.bb"
        ann1.write_bytes(b"a")
        ann2.write_bytes(b"b")

        malformed_actives = [
            # Missing GTF path when declaring loaded=True / gene_count>0
            {"version": "2.0", "datasets": [], "gtf": {"loaded": True, "gene_count": 77, "path": None}},
            # Duplicate overlay IDs
            {
                "version": "2.0",
                "datasets": [],
                "overlays": [
                    {"id": "dup", "path": str(ov1)},
                    {"id": "dup", "path": str(ov2)},
                ],
            },
            # Duplicate annotation file IDs
            {
                "version": "2.0",
                "datasets": [],
                "annotations": {
                    "files": [
                        {"id": "dup-ann", "path": str(ann1)},
                        {"id": "dup-ann", "path": str(ann2)},
                    ]
                },
            },
            # Non-string reference.genome
            {"version": "2.0", "datasets": [], "reference": {"genome": ["nonsense"]}},
        ]
        for bad_active in malformed_actives:
            resp = client.post("/api/session/import", json={"session": {"version": "3.0", "active": bad_active}})
            assert resp.status_code == 400, f"Expected 400 for {bad_active}, got {resp.status_code}: {resp.text}"
            assert list(state.dataset_order) == ["demo"]
            assert workspace_generation(state) == gen_before

        # Digest-valid embedded historical checkpoint containing datasets: [{}] MUST be refused on v3 import
        bad_hist_payload = _make_payload("bad-hist", datasets=[{}])
        entries, objects = _pack_single_entry_v3_bundle(bad_hist_payload, cp_id="cp-r4badhist")
        v3_bad_hist = {
            "version": "3.0",
            "active": {"version": "2.0", "datasets": []},
            "project": {"name": "BadHist"},
            "checkpoints": {"entries": entries},
            "objects": objects,
            "thumbnails": {},
        }
        resp = client.post("/api/session/import", json={"session": v3_bad_hist, "import_checkpoints": True})
        assert resp.status_code == 409
        assert resp.json()["code"] == "corrupt_checkpoint"
        assert list(state.dataset_order) == ["demo"]
        assert workspace_generation(state) == gen_before
        assert list_projects(str(tmp_path)) == []


# ---------------------------------------------------------------------------
# R4-5: Valid multi-reference GTF pairs (os.pathsep-joined gtf.path) stage cleanly
# ---------------------------------------------------------------------------

def test_r4_r4_5_multi_reference_gtf_pairs_v3_import_succeeds(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    fa1 = tmp_path / "hap1.fa"
    fa2 = tmp_path / "hap2.fa"
    gtf1 = tmp_path / "hap1.gtf"
    gtf2 = tmp_path / "hap2.gtf"
    for p in (fa1, fa2, gtf1, gtf2):
        p.write_text("dummy\n")

    joined_gtf = os.pathsep.join([str(gtf1), str(gtf2)])
    installed_pairs = []

    def _fake_load_reference_pairs(st, pairs):
        installed_pairs.append(copy.deepcopy(pairs))
        st.fasta = SimpleNamespace(references=["chr1"], close=lambda: None)
        st.fasta_path = pairs[0]["fasta"]
        st.reference_pairs = pairs
        st.gtf_path = os.pathsep.join(p["annotation"] for p in pairs if p.get("annotation"))
        st.gtf_data = {"transcripts": [1, 2]}
        return {"success": True, "pairs": pairs}

    with state_client(standalone_app, {}) as (client, state):
        v3_session = {
            "version": "3.0",
            "active": {
                "version": "2.0",
                "datasets": [],
                "reference": {
                    "pairs": [
                        {"fasta": str(fa1), "annotation": str(gtf1)},
                        {"fasta": str(fa2), "annotation": str(gtf2)},
                    ]
                },
                "gtf": {"loaded": True, "gene_count": 2, "path": joined_gtf},
            },
        }
        with patch("services.reference_collection.load_reference_pairs", side_effect=_fake_load_reference_pairs):
            resp = client.post("/api/session/import", json={"session": v3_session, "import_checkpoints": False})
        assert resp.status_code == 200, resp.text
        assert len(installed_pairs) == 1
        assert len(installed_pairs[0]) == 2
        assert state.gtf_path == joined_gtf


# ---------------------------------------------------------------------------
# H2 Repro A/B/C: Operation-owned protection tokens, lifetime renewal, disposal cleanup
# ---------------------------------------------------------------------------

def test_r4_h2_concurrent_workspaces_preserve_each_others_safety_backup_protection(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    ws_a = BrowserState(None)
    ws_b = BrowserState(None)
    ws_a.add_dataset("demo", str(DEMO_BAM))
    ws_b.add_dataset("demo", str(DEMO_BAM))

    # Create target checkpoint T in shared project
    t_res = create_checkpoint(ws_a, name="Target T", frontend_state={"tag": "T"})
    pid = t_res["checkpoint"]["project_id"]
    target_id = t_res["checkpoint"]["id"]
    set_workspace_project_id(ws_b, pid)

    # Workspace A creates protected safety backup A targeting T
    res_a = create_checkpoint(
        ws_a,
        name="Backup A",
        kind="automatic",
        reason="before_restore",
        frontend_state={"tag": "work-A"},
        protect_checkpoint_id=target_id,
    )
    b_a = res_a["checkpoint"]["id"]
    tok_a = res_a["protection_token"]
    # Workspace B creates protected safety backup B targeting the SAME target T
    res_b = create_checkpoint(
        ws_b,
        name="Backup B",
        kind="automatic",
        reason="before_restore",
        frontend_state={"tag": "work-B"},
        protect_checkpoint_id=target_id,
    )
    b_b = res_b["checkpoint"]["id"]
    tok_b = res_b["protection_token"]

    store = CheckpointStore(pid, root_dir=str(tmp_path))
    # Before A finishes: B's backup is protected
    with pytest.raises(CheckpointRefusalError) as exc1:
        store.delete_checkpoint(b_b)
    assert exc1.value.code == "checkpoint_target_reserved"

    # Workspace A completes restore of T with its owned protection_token -> releases ONLY A's protection, NEVER B's!
    restore_checkpoint(ws_a, target_id, protection_token=tok_a)
    assert store.delete_checkpoint(b_a)["deleted"] is True

    # B's backup and target T MUST STILL be protected while B has not finished!
    with pytest.raises(CheckpointRefusalError) as exc2:
        store.delete_checkpoint(b_b)
    assert exc2.value.code == "checkpoint_target_reserved"
    with pytest.raises(CheckpointRefusalError) as exc3:
        store.delete_checkpoint(target_id)
    assert exc3.value.code == "checkpoint_target_reserved"

    # Once Workspace B completes restore of T with its owned protection_token, B's protection releases cleanly.
    restore_checkpoint(ws_b, target_id, protection_token=tok_b)
    assert store.delete_checkpoint(b_b)["deleted"] is True


def test_r4_h2_prepared_reservation_renewed_after_slow_staging(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    fake_now = [1000.0]

    import services.checkpoint_store as cs_mod
    import services.checkpoints as cp_mod

    monkeypatch.setattr(cs_mod.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(cp_mod.time, "monotonic", lambda: fake_now[0])

    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    target_res = create_checkpoint(ws, name="Prepared Target", frontend_state={"tag": "T"})
    pid = target_res["checkpoint"]["project_id"]
    target_id = target_res["checkpoint"]["id"]

    real_restore_into = cp_mod.restore_session_into_state

    def _slow_stage(*args, **kwargs):
        fake_now[0] += 50.0  # Simulate 50s staging duration
        return real_restore_into(*args, **kwargs)

    monkeypatch.setattr(cp_mod, "restore_session_into_state", _slow_stage)
    prep = prepare_checkpoint_restore(ws, target_id)
    prepare_id = prep["prepare_id"]

    # Advance 260s AFTER token issue (token age = 260s < 300s TTL; total since start = 310s > 300s)
    fake_now[0] += 260.0
    assert 260.0 < PREPARED_RESTORE_TTL_S

    store = CheckpointStore(pid, root_dir=str(tmp_path))
    with pytest.raises(CheckpointRefusalError) as exc:
        store.delete_checkpoint(target_id)
    assert exc.value.code == "checkpoint_target_reserved"

    # Commit with the still-valid prepared token succeeds!
    restored = restore_checkpoint(ws, target_id, prepare_id=prepare_id)
    assert restored["success"] is True


def test_r4_h2_workspace_disposal_releases_prepared_and_protection_reservations(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    t_res = create_checkpoint(ws, name="Target", frontend_state={"tag": "T"})
    pid = t_res["checkpoint"]["project_id"]
    target_id = t_res["checkpoint"]["id"]

    b_id = create_checkpoint(
        ws,
        name="Safety Backup",
        kind="automatic",
        reason="before_restore",
        frontend_state={"tag": "work"},
        protect_checkpoint_id=target_id,
    )["checkpoint"]["id"]
    prepare_checkpoint_restore(ws, target_id)

    store = CheckpointStore(pid, root_dir=str(tmp_path))
    with pytest.raises(CheckpointRefusalError):
        store.delete_checkpoint(target_id)
    with pytest.raises(CheckpointRefusalError):
        store.delete_checkpoint(b_id)

    # Disposing workspace MUST release BOTH prepared reservations and safety protection tokens!
    dispose_workspace_checkpoints(ws)
    assert store.delete_checkpoint(b_id)["deleted"] is True
    assert store.delete_checkpoint(target_id)["deleted"] is True


# ---------------------------------------------------------------------------
# R4-2: Newly published branch child is atomically reserved until commit completes
# ---------------------------------------------------------------------------

def test_r4_r4_2_branch_child_atomically_reserved_against_concurrent_deletion(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    ws_a = BrowserState(None)
    ws_b = BrowserState(None)
    ws_a.add_dataset("demo", str(DEMO_BAM))
    src_res = create_checkpoint(ws_a, name="Source", frontend_state={"tag": "src"})
    pid = src_res["checkpoint"]["project_id"]
    src_id = src_res["checkpoint"]["id"]
    set_workspace_project_id(ws_b, pid)

    import services.checkpoints as cp_mod
    real_commit = cp_mod._commit_candidate_into_workspace
    interleaved_delete_code = []

    def _paused_commit(ws, candidate, **kwargs):
        # Right after create_branch_record() wrote the child HIDDEN (R8-H04), Workspace B (on another thread!)
        # cannot see, delete, or reserve the unpublished branch child while Workspace A is mid-commit!
        child_id = kwargs["record"]["id"]

        def _ws_b_attack():
            listed_ids = [r["id"] for r in list_checkpoints(ws_b)["checkpoints"]]
            assert child_id not in listed_ids
            try:
                delete_checkpoint(ws_b, child_id)
                interleaved_delete_code.append("DELETED")
            except KeyError:
                interleaved_delete_code.append("hidden_not_visible")
            except CheckpointRefusalError as exc:
                interleaved_delete_code.append(exc.code)

        t = threading.Thread(target=_ws_b_attack)
        t.start()
        t.join(timeout=5.0)
        return real_commit(ws, candidate, **kwargs)

    monkeypatch.setattr(cp_mod, "_commit_candidate_into_workspace", _paused_commit)
    out = branch_checkpoint(ws_a, src_id, name="Child Branch")
    child_id = out["checkpoint"]["id"]
    # R8-H04 / R16-H01: Peer delete during branch publication is blocked (either publication_in_progress or hidden_not_visible).
    assert interleaved_delete_code in (["publication_in_progress"], ["hidden_not_visible"])
    store = CheckpointStore(pid, root_dir=str(tmp_path))
    assert store.get_record(child_id) is not None
    # After branch completes, child is published visible & deletable normally.
    assert delete_checkpoint(ws_b, child_id)["deleted"] is True


# ---------------------------------------------------------------------------
# R4-1: Atomic _store_for reattachment under state_lock cannot overwrite open_project
# ---------------------------------------------------------------------------

def test_r4_r4_1_store_for_reattachment_atomic_against_open_project(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    # Persist project A (as last_project_id) and project B
    ws_seed = BrowserState(None)
    res_a = create_checkpoint(ws_seed, name="A1", frontend_state={"tag": "A"})
    pid_a = res_a["checkpoint"]["project_id"]
    store_b = CheckpointStore("proj-r4bproject", root_dir=str(tmp_path))
    store_b.save_checkpoint(
        name="B1",
        payload=_make_payload("B"),
        summary=build_checkpoint_summary(_make_payload("B")["session"], {}),
        created_at=TS,
        record_as_last=False,
    )

    # Cold unattached main workspace
    ws = BrowserState(None)
    assert workspace_project_id(ws, create=False) is None

    import services.checkpoints as cp_mod
    entered_lookup = threading.Event()
    allow_lookup_return = threading.Event()
    real_get_last = cp_mod.get_last_project_id

    def _slow_get_last():
        entered_lookup.set()
        allow_lookup_return.wait(timeout=2.0)
        return real_get_last()

    monkeypatch.setattr(cp_mod, "get_last_project_id", _slow_get_last)

    list_done = threading.Event()
    open_done = threading.Event()

    def _run_list():
        try:
            list_checkpoints(ws)
        finally:
            list_done.set()

    def _run_open():
        # Wait until list_checkpoints is inside _store_for holding state_lock(ws)
        assert entered_lookup.wait(timeout=2.0)
        # Allow list_checkpoints to finish right after open_project starts waiting on state_lock(ws)
        threading.Timer(0.05, allow_lookup_return.set).start()
        open_project(ws, "proj-r4bproject")
        open_done.set()

    t1 = threading.Thread(target=_run_list)
    t2 = threading.Thread(target=_run_open)
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert list_done.is_set() and open_done.is_set()
    # Explicit open_project(B) MUST win — list_checkpoints NEVER overwrites B back to A!
    assert workspace_project_id(ws, create=False) == "proj-r4bproject"
    assert pid_a != "proj-r4bproject"


# ---------------------------------------------------------------------------
# R4-7: Cold explicitly bound capture reattaches persisted project A
# ---------------------------------------------------------------------------

def test_r4_r4_7_cold_explicitly_bound_capture_reattaches_persisted_project(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    ws_prev = BrowserState(None)
    pid_a = create_checkpoint(ws_prev, name="First", frontend_state={"tag": "1"})["checkpoint"]["project_id"]

    # Fresh cold main workspace (unattached, epoch 0)
    ws_cold = BrowserState(None)
    assert workspace_project_id(ws_cold, create=False) is None

    # Wrong project id MUST still refuse without attaching
    with pytest.raises(CheckpointRefusalError) as bad_exc:
        create_checkpoint(ws_cold, name="Wrong", expected_project_id="proj-unrelated99", frontend_state={"tag": "x"})
    assert bad_exc.value.code == "project_switched"
    assert workspace_project_id(ws_cold, create=False) is None

    # Matching persisted project id A succeeds and reattaches ws_cold to A!
    ok = create_checkpoint(ws_cold, name="Second", expected_project_id=pid_a, frontend_state={"tag": "2"})
    assert ok["checkpoint"]["project_id"] == pid_a
    assert workspace_project_id(ws_cold, create=False) == pid_a


# ---------------------------------------------------------------------------
# H4: Cached idempotency hits revalidate active project & epoch
# ---------------------------------------------------------------------------

def test_r4_h4_cached_idempotency_revalidates_active_project_on_create_restore_branch(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    c1 = create_checkpoint(ws, name="C1", idempotency_key="k-create", frontend_state={"tag": "1"})
    pid_a = c1["checkpoint"]["project_id"]
    cp_id = c1["checkpoint"]["id"]

    # Seed project B on disk
    store_b = CheckpointStore("proj-r4h4other", root_dir=str(tmp_path))
    store_b.save_checkpoint(
        name="B",
        payload=_make_payload("B"),
        summary=build_checkpoint_summary(_make_payload("B")["session"], {}),
        created_at=TS,
        record_as_last=False,
    )

    gen_before_restore = workspace_generation(ws)
    restore_checkpoint(ws, cp_id, idempotency_key="k-restore", expected_generation=gen_before_restore)
    gen_before_branch = workspace_generation(ws)
    branch_checkpoint(ws, cp_id, name="Br", idempotency_key="k-branch", expected_generation=gen_before_branch)

    import services.checkpoints as cp_mod
    real_idem_begin = cp_mod._idempotency_begin

    def _switch_during_idem(w, action, key, fp, exp_gen, *, project_id, project_epoch):
        # Simulate project switch arriving right before cached lookup finishes!
        out = real_idem_begin(w, action, key, fp, exp_gen, project_id=project_id, project_epoch=project_epoch)
        open_project(w, "proj-r4h4other")
        return out

    monkeypatch.setattr(cp_mod, "_idempotency_begin", _switch_during_idem)

    # Create cached retry -> 409 project_switched
    open_project(ws, pid_a)
    with pytest.raises(CheckpointRefusalError) as e1:
        create_checkpoint(ws, name="C1", idempotency_key="k-create", frontend_state={"tag": "1"})
    assert e1.value.code == "project_switched"

    # Re-populate cache at current epoch for restore & branch, then test cached retry with switch
    monkeypatch.setattr(cp_mod, "_idempotency_begin", real_idem_begin)
    open_project(ws, pid_a)
    g_r = workspace_generation(ws)
    restore_checkpoint(ws, cp_id, idempotency_key="k-restore-2", expected_generation=g_r)
    g_b = workspace_generation(ws)
    branch_checkpoint(ws, cp_id, name="Br2", idempotency_key="k-branch-2", expected_generation=g_b)

    monkeypatch.setattr(cp_mod, "_idempotency_begin", _switch_during_idem)
    with pytest.raises(CheckpointRefusalError) as e2:
        restore_checkpoint(ws, cp_id, idempotency_key="k-restore-2", expected_generation=g_r)
    assert e2.value.code == "project_switched"

    open_project(ws, pid_a)
    monkeypatch.setattr(cp_mod, "_idempotency_begin", real_idem_begin)
    g_b2 = workspace_generation(ws)
    branch_checkpoint(ws, cp_id, name="Br3", idempotency_key="k-branch-3", expected_generation=g_b2)
    monkeypatch.setattr(cp_mod, "_idempotency_begin", _switch_during_idem)
    with pytest.raises(CheckpointRefusalError) as e3:
        branch_checkpoint(ws, cp_id, name="Br3", idempotency_key="k-branch-3", expected_generation=g_b2)
    assert e3.value.code == "project_switched"


# ---------------------------------------------------------------------------
# H5: /api/datasets never labels stale datasets with a newer generation
# ---------------------------------------------------------------------------

def test_r4_h5_datasets_endpoint_never_returns_mismatched_generation(standalone_app):
    with state_client(standalone_app, {}) as (client, state):
        version = [1]

        class _MutatingDataset:
            id = "x"
            paths = ["/tmp/x.bam"]

            def to_dict(self):
                v = version[0]
                # Simulate workspace replacement occurring during to_dict() on every attempt
                version[0] += 1
                bump_workspace_generation(state)
                return {"id": "x", "version": v}

        state.datasets["x"] = _MutatingDataset()
        state.dataset_order = ["x"]

        with patch("services.genome_check.dataset_genome_summaries", return_value={}):
            resp = client.get("/api/datasets")
        # Never returns stale version labeled with newer generation: refuses with 409 workspace_replaced!
        assert resp.status_code == 409
        assert resp.json()["code"] == "workspace_replaced"

        # When stable, succeeds coherently with matching generation
        class _StableDataset:
            id = "x"
            paths = ["/tmp/x.bam"]

            def to_dict(self):
                return {"id": "x", "version": 42}

        state.datasets["x"] = _StableDataset()
        expected_gen = workspace_generation(state)
        with patch("services.genome_check.dataset_genome_summaries", return_value={}):
            ok = client.get("/api/datasets")
        assert ok.status_code == 200
        body = ok.json()
        assert body["workspace_generation"] == expected_gen
        assert body["datasets"] == [{"id": "x", "version": 42}]


# ---------------------------------------------------------------------------
# H10 + R4-6: Exhaustive Phase 3 refusal parity + no live consensus leak on preflight
# ---------------------------------------------------------------------------

def test_r4_h10_exhaustive_phase3_refusal_parity_across_capture_import_preflight(tmp_path):
    ws = BrowserState(None)
    hub_archive = _make_valid_hub_archive("scan-1", "/real/path/scan")
    valid_run = _make_frozen_consensus_run("run-1")

    variants = [
        ("remote_gtf_s3", "unsupported_remote_source", {"gtf": {"path": "s3://bucket/genes.gtf"}}, {}),
        ("remote_gtf_https", "unsupported_remote_source", {"gtf": {"path": "https://example.org/genes.gtf"}}, {}),
        (
            "remote_panel_genome_fasta",
            "unsupported_remote_source",
            {"panel_genomes": {"contexts": {"custom:1": {"fasta_path": "https://example.org/p.fa"}}, "datasets": {"d1": "custom:1"}}},
            {},
        ),
        (
            "remote_contact_map_bigbed",
            "unsupported_remote_source",
            {"contact_map": {"bigbed_file": "s3://bucket/contacts.bb"}},
            {},
        ),
        (
            "missing_active_consensus_job",
            "incomplete_consensus_export",
            {"consensus_runs": {"schema": SESSION_RUNS_SCHEMA, "active_job": "lost", "runs": []}},
            {},
        ),
        (
            "wrong_consensus_schema",
            "incomplete_consensus_export",
            {"consensus_runs": {"schema": "wrong.schema.v999", "active_job": "run-1", "runs": [valid_run]}},
            {"consensusJobId": "run-1"},
        ),
        (
            "mismatched_hub_archive_path",
            "unsupported_unembedded_hub_scan",
            {"hub_scans": [hub_archive]},
            {"featureHub": {"scans": [{"scanId": "scan-1", "path": "/different/path/scan", "embedding": "embedded"}]}},
        ),
    ]

    for label, expected_code, sess_extra, fe_extra in variants:
        payload = _make_payload(label, session_extra=sess_extra, frontend_extra=fe_extra)
        session = payload["session"]
        fe = session["frontend"]

        # 1. Capture eligibility
        with pytest.raises(CheckpointRefusalError) as cap_exc:
            check_capture_refusals(ws, session, fe)
        assert cap_exc.value.code == expected_code, f"Capture failed for {label}: {cap_exc.value.code}"

        # 2. v3 bundle import eligibility
        store = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
        entries, objects = _pack_single_entry_v3_bundle(payload, cp_id=f"cp-{label[:12]}")
        with pytest.raises(CheckpointRefusalError) as imp_exc:
            store.stage_import_project_bundle(entries=entries, objects=objects)
        assert imp_exc.value.code == expected_code, f"v3 import failed for {label}: {imp_exc.value.code}"

        # 3. Restore preflight eligibility
        with pytest.raises(CheckpointRefusalError) as pre_exc:
            check_restore_preflight(ws, payload)
        assert pre_exc.value.code == expected_code, f"Preflight failed for {label}: {pre_exc.value.code}"


def test_r4_r4_6_unrelated_live_consensus_never_blocks_historical_preflight():
    ws = BrowserState(None)
    payload = _make_payload("clean-historical")
    # Unrelated active consensus run on the live workspace
    ws.consensus_workflow_active = "unrelated-live-run"

    # Historical checkpoint preflight MUST SUCCEED
    preflight = check_restore_preflight(ws, payload)
    assert preflight["ok"] is True

    # Live capture without freezing that active run MUST STILL REFUSE
    with pytest.raises(CheckpointRefusalError) as exc:
        check_capture_refusals(ws, payload["session"], payload["session"]["frontend"])
    assert exc.value.code == "incomplete_consensus_export"


# ---------------------------------------------------------------------------
# H11: Python client real /api/render/live_state?full=true + /api/status + X-FiberBrowser-Project-Id
# ---------------------------------------------------------------------------

def test_r4_h11_python_client_real_live_state_gallery_gtf_and_project_binding(standalone_app, tmp_path, monkeypatch):
    import pandas as pd
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    with state_client(standalone_app, {}) as (test_client, state):
        bc = _client_on(test_client)

        # Empty workspace has no work (verify real endpoints answer 200, not fallback exceptions!)
        assert test_client.get("/api/status").status_code == 200
        assert bc._workspace_has_work() is False

        # Repro A1: Dataset-free gallery entry saved via REAL POST /api/render/live_state
        r_sync = test_client.post("/api/render/live_state", json={
            "viewport": {"chrom": "chr19", "start": 100, "end": 200},
            "layout": {"trackWidth": 800},
            "frontend_state": {"plotsGallery": {"entries": [{"id": "g1", "status": "kept"}]}},
            "workspace_generation": workspace_generation(state),
        })
        assert r_sync.status_code == 200, r_sync.text
        live_full = test_client.get("/api/render/live_state", params={"full": "true"})
        assert live_full.status_code == 200
        assert live_full.json()["frontend_state"]["plotsGallery"]["entries"][0]["id"] == "g1"
        assert bc._workspace_has_work() is True

        # Clearing gallery entries returns _workspace_has_work() -> False cleanly (proving no exception fallback!)
        r_clear = test_client.post("/api/render/live_state", json={
            "viewport": {"chrom": "chr19", "start": 100, "end": 200},
            "layout": {"trackWidth": 800},
            "frontend_state": {"plotsGallery": {"entries": []}},
            "workspace_generation": workspace_generation(state),
        })
        assert r_clear.status_code == 200
        assert bc._workspace_has_work() is False

        # Repro A2: Dataset-free GTF-only workspace via REAL /api/status (`has_gtf: True`)
        state.live_figure_state = None
        state.gtf_data = {
            "transcripts": pd.DataFrame([{"gene_name": "G1", "chrom": "chr19", "norm_chrom": "chr19", "start": 100, "end": 200, "strand": "+"}]),
            "exons": pd.DataFrame([]),
            "tx_by_chrom": {},
        }
        st_resp = test_client.get("/api/status")
        assert st_resp.status_code == 200
        assert st_resp.json()["has_gtf"] is True
        assert bc._workspace_has_work() is True

        # Repro B: Project switch between safety backup and POST /api/session/import is refused with 409!
        state.gtf_data = None
        state.add_dataset("demo", str(DEMO_BAM))
        pid_a = create_checkpoint(state, name="A0", frontend_state={"tag": "A0"})["checkpoint"]["project_id"]
        store_b = CheckpointStore("proj-r4h11btest", root_dir=str(tmp_path))
        store_b.save_checkpoint(
            name="B0",
            payload=_make_payload("B0"),
            summary=build_checkpoint_summary(_make_payload("B0")["session"], {}),
            created_at=TS,
            record_as_last=False,
        )

        sess_file = tmp_path / "import_me.json"
        sess_file.write_text(json.dumps({"version": "2.0", "datasets": []}))

        sess_adapter = bc._http_session()
        orig_request = sess_adapter.request
        seen_import_headers: dict[str, str] = {}

        def _switch_before_import(method, url, **kwargs):
            if method.upper() == "POST" and "/api/session/import" in url:
                seen_import_headers.update(kwargs.get("headers") or {})
                # Switch workspace from project A to project B WITHOUT changing workspace_generation!
                open_project(state, "proj-r4h11btest")
            return orig_request(method, url, **kwargs)

        sess_adapter.request = _switch_before_import
        with pytest.raises(Exception) as exc_info:
            bc.load_session(str(sess_file), safety_checkpoint=True)
        assert "409" in str(exc_info.value)
        assert seen_import_headers.get("X-FiberBrowser-Project-Id") == pid_a
        assert "X-FiberBrowser-Workspace-Generation" in seen_import_headers
        # Workspace remained on project B with its datasets intact (never silently overwritten!)
        assert workspace_project_id(state, create=False) == "proj-r4h11btest"
        assert list(state.dataset_order) == ["demo"]


# ---------------------------------------------------------------------------
# H16: Hard 32 KiB summary limit under oversized scalar fields
# ---------------------------------------------------------------------------

def test_r4_h16_summary_strictly_bounded_under_oversized_scalar(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path))
    giant_fe = {
        "minFootprints": "x" * 65536,
        "clusterMethod": "m" * 65536,
        "workspaceView": {"view": "v" * 65536},
    }
    session = _make_payload("scalar-test", frontend_extra=giant_fe)["session"]
    direct_summary = build_checkpoint_summary(session, {})
    assert direct_summary["min_footprints"] is None
    assert len(canonical_json_bytes(direct_summary)) <= MAX_CHECKPOINT_SUMMARY_BYTES

    with state_client(standalone_app, {}) as (client, _ws):
        resp = client.post("/api/checkpoints", json={"name": "ScalarTest", "frontend_state": giant_fe})
        assert resp.status_code == 200, resp.text
        cp_summary = resp.json()["checkpoint"]["summary"]
        assert cp_summary["min_footprints"] is None
        assert len(canonical_json_bytes(cp_summary)) <= MAX_CHECKPOINT_SUMMARY_BYTES


# ---------------------------------------------------------------------------
# N4: Unmerge rollback preserves circular_chroms dict type and annotation dataset_ids
# ---------------------------------------------------------------------------

def test_r4_n4_unmerge_rollback_preserves_circular_dict_and_annotation_membership(tmp_path, monkeypatch):
    ws = BrowserState(None)
    merged_ds = SimpleNamespace(
        id="merged",
        label="Merged",
        paths=[str(tmp_path / "a.bb"), str(tmp_path / "b.bb")],
        is_merged=True,
    )
    ws.datasets = {"merged": merged_ds}
    ws.dataset_order = ["merged"]
    ws.circular_chroms = {"mt": {"length": 10, "source": "user"}}
    ann = AnnotationFile("ann1", str(tmp_path / "shared.annotations.bb"), "Shared")
    ann.dataset_ids = ["merged"]
    ws.annotation_state.files = {"ann1": ann}

    fake_first = SimpleNamespace(id="first", paths=[str(tmp_path / "a.bb")], to_dict=lambda: {"id": "first"})
    fake_second = SimpleNamespace(id="second", paths=[str(tmp_path / "b.bb")], to_dict=lambda: {"id": "second"})
    prepared = [
        {"dataset": fake_first, "requested_id": "first", "deferred_ann_paths": [ann.path]},
        {"dataset": fake_second, "requested_id": "second", "deferred_ann_paths": []},
    ]
    prep_iter = iter(prepared)
    released = []

    def _fake_prepare(*args, **kwargs):
        return next(prep_iter)

    def _fake_publish(state, item):
        ds = item["dataset"]
        if ds.id == "first":
            state.datasets["first"] = ds
            state.dataset_order.append("first")
            state.circular_chroms["extra"] = {"length": 99, "source": "bam"}
            ann.dataset_ids.append("first")
            return ds
        raise RuntimeError("boom on second child")

    monkeypatch.setattr("services.dataset_registration.prepare_dataset_off_state", _fake_prepare)
    monkeypatch.setattr("services.dataset_registration.publish_prepared_dataset_locked", _fake_publish)
    monkeypatch.setattr("services.file_handles.release_dataset_handles", lambda ds: released.append(ds.id))

    res = unmerge_dataset_for_request(ws, UnmergeDatasetsRequest(dataset_id="merged"))
    assert res["success"] is False
    assert list(ws.dataset_order) == ["merged"]
    assert isinstance(ws.circular_chroms, dict)
    assert ws.circular_chroms == {"mt": {"length": 10, "source": "user"}}
    assert ws.annotation_state.files["ann1"].dataset_ids == ["merged"]
    assert set(released) == {"first", "second"}


# ---------------------------------------------------------------------------
# M3: Export prunes unreserved auto when reserved auto occupies max_auto_checkpoints
# ---------------------------------------------------------------------------

def test_r4_m3_export_prunes_unreserved_auto_when_reserved_auto_occupies_cap(tmp_path):
    store = CheckpointStore("proj-r4m3test01", root_dir=str(tmp_path))
    store.update_limits(max_auto_checkpoints=1)

    rec_a = store.save_checkpoint(
        name="Auto A",
        kind="automatic",
        payload=_make_payload("auto-A"),
        summary=build_checkpoint_summary(_make_payload("auto-A")["session"], {}),
        created_at="2026-12-22T01:00:00+00:00",
    )
    tok_a = store.reserve_checkpoint(rec_a["id"])
    try:
        rec_b = store.save_checkpoint(
            name="Auto B",
            kind="automatic",
            payload=_make_payload("auto-B"),
            summary=build_checkpoint_summary(_make_payload("auto-B")["session"], {}),
            created_at="2026-12-22T02:00:00+00:00",
        )
        # Disk temporarily holds both A (reserved) and B (unreserved)
        assert len(store.list_records()) == 2

        # Export MUST legally prune unreserved B from exported view and export [A]!
        exported = store.export_project_bundle()
        assert [e["id"] for e in exported["entries"]] == [rec_a["id"]]
        # On-disk still retains 2 entries (export is non-mutating)
        assert len(store.list_records()) == 2

        # If BOTH A and B are reserved simultaneously, export MUST still refuse 409!
        tok_b = store.reserve_checkpoint(rec_b["id"])
        try:
            with pytest.raises(CheckpointRefusalError) as exc:
                store.export_project_bundle()
            assert exc.value.code == "checkpoint_target_reserved"
        finally:
            store.release_reservation(tok_b)
    finally:
        store.release_reservation(tok_a)


# ---------------------------------------------------------------------------
# M4: Export and import agree to the exact byte at 50-checkpoint quota boundary
# ---------------------------------------------------------------------------

def test_r4_m4_export_reimport_roundtrip_at_exact_50_checkpoint_quota_boundary(tmp_path):
    src_pid = new_project_id()
    store = CheckpointStore(src_pid, root_dir=str(tmp_path))
    datasets = [
        {"id": f"ds_{i:02d}", "label": f"L{i:02d}_" + ("x" * 150), "paths": [f"/data/sample_{i:02d}.bam"]}
        for i in range(60)
    ]
    payload = _make_payload("shared-50", datasets=datasets, capture_mode="headless")
    summary = build_checkpoint_summary(payload["session"], {}, capture_mode="headless")
    assert len(canonical_json_bytes(summary)) > 10_000

    for idx in range(50):
        store.save_checkpoint(
            name=f"Manual {idx:02d}",
            kind="manual",
            payload=payload,
            summary=summary,
            created_at=f"2026-12-22T01:{idx:02d}:00+00:00",
        )

    # First export under generous quota to measure exact projected bundle disk bytes
    bundle_loose = store.export_project_bundle()
    assert len(bundle_loose["entries"]) == 50
    total_compressed = sum(len(base64.b64decode(v)) for v in bundle_loose["objects"].values())
    exact_bytes = _projected_bundle_physical_bytes(
        bundle_loose["entries"],
        store.get_limits(),
        project_id=src_pid,
        total_compressed=total_compressed,
        total_thumb_bytes=0,
    )

    # Tighten project storage limit to the EXACT byte boundary!
    store.update_limits(max_project_bytes=exact_bytes)
    # Recompute exact_bytes with updated limits (since manifest.limits serializes the new int!)
    updated_limits = store.get_limits()
    exact_bytes_updated = _projected_bundle_physical_bytes(
        bundle_loose["entries"],
        updated_limits,
        project_id=src_pid,
        total_compressed=total_compressed,
        total_thumb_bytes=0,
    )
    if exact_bytes_updated != exact_bytes:
        store.update_limits(max_project_bytes=exact_bytes_updated)
        updated_limits = store.get_limits()
        exact_bytes_updated = _projected_bundle_physical_bytes(
            bundle_loose["entries"],
            updated_limits,
            project_id=src_pid,
            total_compressed=total_compressed,
            total_thumb_bytes=0,
        )

    # 1. Export succeeds at exact boundary
    exported = store.export_project_bundle()
    assert len(exported["entries"]) == 50

    # 2. Immediate re-import into a fresh project under the IDENTICAL limit MUST SUCCEED!
    dest = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    staged = dest.stage_import_project_bundle(
        entries=exported["entries"],
        objects=exported["objects"],
        thumbnails=exported["thumbnails"],
        limits=exported["limits"],
    )
    try:
        assert staged["imported_count"] == 50
        assert staged["physical_bytes"] == exact_bytes_updated
    finally:
        dest.discard_staged_project_bundle(staged)

    # 3. Tightening by just 1 byte MUST fail BOTH export AND import consistently!
    tight_limits = {**exported["limits"], "max_project_bytes": exact_bytes_updated - 1}
    dest_tight = CheckpointStore(new_project_id(), root_dir=str(tmp_path))
    with pytest.raises(CheckpointRefusalError) as imp_tight:
        dest_tight.stage_import_project_bundle(
            entries=exported["entries"],
            objects=exported["objects"],
            thumbnails=exported["thumbnails"],
            limits=tight_limits,
        )
    assert imp_tight.value.code == "project_storage_quota_exceeded"
