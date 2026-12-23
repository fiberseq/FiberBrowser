"""Round 20 regression tests for Checkpoints Phase 2 (R20-H01..H09, R20-M01..M05)."""
from __future__ import annotations

import base64
import copy
import errno
import gzip
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
BROWSER_DIR = REPO_ROOT / "browser"
TESTS_DIR = REPO_ROOT / "tests"
for _p in (str(BROWSER_DIR), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from realpath_helpers import DEMO_BAM, state_client

from models.requests import SessionExportRequest, SessionImportRequest
from services import checkpoint_store as cs_mod
from services import panel_genomes as pg_mod
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    _compute_cluster_model_digest_py,
    _compute_read_policy_key_py,
    _compute_refill_scope_digest_py,
    _compute_shown_quality_key_py,
    _ecmascript_number_str,
    build_checkpoint_summary,
    check_restore_preflight,
    check_serialized_session_eligibility,
    compute_payload_content_digest,
    required_visible_panel_targets,
    validate_frontend_state_types,
)
from services.checkpoint_store import (
    CheckpointStore,
    _activating_project_marker,
    _validate_staged_manifest_obj,
    canonical_json_bytes,
    new_project_id,
    sha256_hex,
)
from services.checkpoints import (
    _BRIDGE_LOCK,
    _validate_staged_candidate,
    acknowledge_browser_capture,
    acknowledge_browser_restore,
    branch_checkpoint,
    create_checkpoint,
    get_checkpoint_op_status,
    pending_checkpoint_op,
    get_recovery_status,
    get_workspace_hydration,
    list_persisted_projects,
    open_project,
    prepare_checkpoint_restore,
    note_browser_tab,
    request_browser_capture,
    restore_checkpoint,
    register_restore_op,
)
from services.session_files import (
    FULL_HASH_MAX_BYTES,
    session_file_refs,
    validate_strong_fingerprints_block,
    verify_strong_fingerprints,
)
from services.sessions_endpoint import (
    build_session_export_for_request,
    import_session_for_request,
)
from services.workspace_generation import (
    WorkspaceReplacedError,
    active_checkpoint_id,
    begin_workspace_publication,
    bump_workspace_generation,
    end_workspace_publication,
    set_workspace_project_id,
    workspace_generation,
    workspace_project_epoch,
    workspace_project_id,
    workspace_reference_rev,
)
from state.browser_state import BrowserState

def _make_payload(tag: str) -> dict:
    # Include a large clusterAssignments offload slot (>4KB) so _extract_dedup_objects offloads child sub-objects!
    big_assigns = {f"read_{tag}_{i:04d}": (i % 3) for i in range(400)}
    big_fe = {"tag": tag, "clusterAssignments": {"demo": big_assigns}}
    payload = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "schema_version": 1,
        "session": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [],
            "overlays": [],
            "orthogonal_tracks": [],
            "frontend": copy.deepcopy(big_fe),
        },
        "panel_read_scopes": {},
        "strong_fingerprints": {},
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    return payload


def _write_mini_fasta(path: Path, chrom: str = "chrP", seq: str = "ACGT" * 200) -> str:
    path.write_text(f">{chrom}\n{seq}\n", encoding="utf-8")
    import pysam
    pysam.faidx(str(path))
    return str(path)


# ---------------------------------------------------------------------------
# R20-H01: Pending branch rollback MUST verify bound manifest digest BEFORE rewriting/GC
# ---------------------------------------------------------------------------

def test_r20_h01_pending_branch_rollback_verifies_digest_and_preserves_history(tmp_path):
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    p = _make_payload("parent-keep")
    parent = store.save_checkpoint(
        name="Parent",
        kind="manual",
        payload=p,
        summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    parent_objs = list(parent["object_refs"])
    assert len(parent_objs) >= 2

    br = store.create_branch_record(
        parent["id"],
        name="PendingChild",
        created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    store.commit_hidden_branch_manifest(br["id"])
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._PUBLISHING_CHECKPOINTS.discard((store.project_dir, br["id"]))
        cs_mod._COMMITTED_BRANCHES.clear()

    # Tamper pending manifest so retained parent entry disappears while pending child remains!
    mf = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
    mf["checkpoints"] = [e for e in mf["checkpoints"] if e["id"] == br["id"]]
    tampered_text = json.dumps(mf)
    Path(store.manifest_path).write_text(tampered_text, encoding="utf-8")

    gc_called = [False]
    real_gc = CheckpointStore._gc_unreferenced_locked

    def _spy_gc(self, entries):
        gc_called[0] = True
        return real_gc(self, entries)

    with patch.object(CheckpointStore, "_gc_unreferenced_locked", _spy_gc):
        with pytest.raises(CheckpointRefusalError) as exc:
            CheckpointStore(pid, root_dir=root).list_records()
    assert exc.value.code == "corrupt_checkpoint"
    assert exc.value.status_code == 503
    assert gc_called[0] is False
    # Tampered manifest & ALL parent objects MUST remain untouched on disk!
    assert Path(store.manifest_path).read_text(encoding="utf-8") == tampered_text
    for digest in parent_objs:
        assert Path(store._object_path(digest)).is_file()


# ---------------------------------------------------------------------------
# R20-H02: Activation verifies object_refs + skeleton children, requires marker, validates pending flags
# ---------------------------------------------------------------------------

def test_r20_h02_activation_validates_child_objects_required_markers_and_flags(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    p = _make_payload("child-objects-test")
    rec = store.save_checkpoint(
        name="Base",
        kind="manual",
        payload=p,
        summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    child_objs = [d for d in rec["object_refs"] if d != rec["state_ref"]]
    assert child_objs, "Expected offloaded child object in object_refs"

    # 1) Delete a child object referenced by object_refs & skeleton -> _validate_staged_manifest_obj MUST return False!
    child_path = Path(store._object_path(child_objs[0]))
    saved_child_bytes = child_path.read_bytes()
    mf = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
    expected_sha = sha256_hex(canonical_json_bytes(mf))
    assert _validate_staged_manifest_obj(mf, project_id=pid, project_dir=store.project_dir, expected_manifest_sha256=expected_sha) is True
    child_path.unlink()
    assert _validate_staged_manifest_obj(mf, project_id=pid, project_dir=store.project_dir, expected_manifest_sha256=expected_sha) is False
    # Restore corrupt bytes in child object -> SHA-256 mismatch MUST also return False!
    child_path.write_bytes(gzip.compress(b'{"corrupt":true}'))
    assert _validate_staged_manifest_obj(mf, project_id=pid, project_dir=store.project_dir, expected_manifest_sha256=expected_sha) is False
    child_path.write_bytes(saved_child_bytes)

    # 2) Missing activating marker on pending branch during unhide_checkpoint MUST fail 503 (never recompute hash!)
    br = store.create_branch_record(
        rec["id"],
        name="MissingMarkerBranch",
        created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    store.commit_hidden_branch_manifest(br["id"])
    store.publish_checkpoint_visible(br["id"], keep_hidden=True)
    bmarker = Path(store._activating_branch_path(br["id"]))
    orig_bmarker = bmarker.read_bytes()
    bmarker.unlink()
    with pytest.raises(CheckpointRefusalError) as exc_bm:
        store.unhide_checkpoint(br["id"])
    assert exc_bm.value.code == "corrupt_activation_marker"
    assert exc_bm.value.status_code == 503
    bmarker.write_bytes(orig_bmarker)
    store.unhide_checkpoint(br["id"])

    # 3) Malformed activation_pending flag in .staged_manifest.json MUST fail 503 BEFORE stripping!
    pid2 = new_project_id()
    pdir2 = Path(root) / pid2
    pdir2.mkdir(parents=True)
    clean_mf2 = {
        "schema": "fiberbrowser.project_manifest.v1",
        "project_id": pid2,
        "limits": store.get_limits(),
        "settings_revision": 0,
        "checkpoints": [],
    }
    sha2 = sha256_hex(canonical_json_bytes(clean_mf2))
    bad_staged = {**clean_mf2, "activation_pending": "yes-malformed"}
    (pdir2 / ".staged_manifest.json").write_text(json.dumps(bad_staged), encoding="utf-8")
    Path(_activating_project_marker(str(pdir2))).write_text(
        json.dumps({"project_id": pid2, "state": "committed", "manifest_sha256": sha2}),
        encoding="utf-8",
    )
    with pytest.raises(CheckpointRefusalError) as exc_st:
        CheckpointStore(pid2, root_dir=root).list_records()
    assert exc_st.value.code == "corrupt_activation_marker"
    assert exc_st.value.status_code == 503


# ---------------------------------------------------------------------------
# R20-H03: Failed marker cleanup blocks subsequent writes until marker is durably removed
# ---------------------------------------------------------------------------

def test_r20_h03_failed_marker_cleanup_blocks_writes_without_poisoning_store(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    ws = BrowserState(None)
    create_checkpoint(ws, name="Initial")
    exported = build_session_export_for_request(
        ws, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True)
    )["session"]

    real_unlink = os.unlink
    unlink_order: list[str] = []
    block_marker = [True]

    def _controlled_unlink(path):
        unlink_order.append(os.path.basename(str(path)))
        if block_marker[0] and ".activating_project.json" in str(path):
            raise OSError(errno.EIO, "injected marker unlink failure")
        return real_unlink(path)

    with patch.object(cs_mod.os, "unlink", side_effect=_controlled_unlink):
        imp = import_session_for_request(ws, SessionImportRequest(session=exported, import_checkpoints=True))
    assert imp["success"] is True
    new_pid = workspace_project_id(ws)
    new_store = CheckpointStore(new_pid, root_dir=root)
    assert Path(_activating_project_marker(new_store.project_dir)).is_file()
    # Dependent staged files MUST be unlinked BEFORE attempting to unlink .activating_project.json!
    if ".staged_manifest.json" in unlink_order and ".activating_project.json" in unlink_order:
        assert unlink_order.index(".staged_manifest.json") < unlink_order.index(".activating_project.json")

    # While marker unlink keeps failing: reads succeed, writes (update_limits) MUST refuse 503 BEFORE mutating manifest!
    with patch.object(cs_mod.os, "unlink", side_effect=_controlled_unlink):
        assert len(new_store.list_records()) == 1
        with pytest.raises(CheckpointRefusalError) as exc_w:
            new_store.update_limits(max_manual_checkpoints=25)
        assert exc_w.value.code == "storage_io_error"
        assert exc_w.value.status_code == 503
        # Store MUST remain readable & unpoisoned at settings_revision 0!
        assert new_store.get_settings_revision() == 0
        assert len(new_store.list_records()) == 1

    # Once transient unlink error clears, update_limits completes cleanup and succeeds cleanly!
    block_marker[0] = False
    new_store.update_limits(max_manual_checkpoints=25)
    assert new_store.get_settings_revision() == 1
    assert not Path(_activating_project_marker(new_store.project_dir)).is_file()
    assert len(CheckpointStore(new_pid, root_dir=root).list_records()) == 1


# ---------------------------------------------------------------------------
# R20-H04: Accessibility submission serialized with workspace replacement (zero lost jobs)
# ---------------------------------------------------------------------------

def test_r20_h04_accessibility_submit_serialized_against_workspace_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from lab.services import accessibility_workflow as aw

    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM), "demo")
    ws.datasets["demo"].consensus_chemistry = "ddda"
    cp = create_checkpoint(ws, name="Base")["checkpoint"]

    # Fake minimal FiberHMM accessibility runtime so submit() executes the full locking path
    class _FakeOpt:
        def as_dict(self):
            return {"mode": "test"}

    class _FakeAcc:
        class NFROptions:
            mode: str = "test"
            @staticmethod
            def from_params(_p):
                return _FakeOpt()

        @staticmethod
        def run_accessibility(*_a, **_kw):
            return {"nfrs": [], "molecules": {}, "parameters": {}}

    import dataclasses
    _FakeNFROptions = dataclasses.make_dataclass("NFROptions", [("mode", str, "test")])
    _FakeNFROptions.from_params = staticmethod(lambda _p: _FakeOpt())
    _FakeAcc.NFROptions = _FakeNFROptions

    req = {"dataset_ids": ["demo"], "chrom": "chr19", "start": 47514500, "end": 47518500, "parameters": {}}

    # 1) While workspace is mid-publication, submit() MUST refuse with 409 publication_in_progress!
    monkeypatch.setattr(aw, "_runtime", lambda: _FakeAcc)
    monkeypatch.setattr("services.consensus_workflow.load_payload", lambda *a, **kw: {"strata": [{"units": [{"u": 1}]}]})
    begin_workspace_publication(ws)
    try:
        with pytest.raises((WorkspaceReplacedError, CheckpointRefusalError)) as exc_pub:
            aw.submit(ws, req)
        assert getattr(exc_pub.value, "status_code", 409) == 409
    finally:
        end_workspace_publication(ws)

    # 2) Deterministic concurrency test: submit() races with restore_checkpoint(cp) —
    #    EITHER submit fails with 409 (job never acknowledged) OR restore fails with 409 workspace_mutated
    #    (so an acknowledged job is NEVER silently lost in generation 2)!
    prep = prepare_checkpoint_restore(ws, cp["id"])
    start_barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def _run_submit():
        start_barrier.wait(timeout=5.0)
        try:
            outcomes["submit"] = ("ok", aw.submit(ws, req))
        except Exception as exc:
            outcomes["submit"] = ("err", exc)

    def _run_restore():
        start_barrier.wait(timeout=5.0)
        try:
            outcomes["restore"] = ("ok", restore_checkpoint(ws, cp["id"], prepare_id=prep["prepare_id"], wait_for_browser=False))
        except Exception as exc:
            outcomes["restore"] = ("err", exc)

    t1 = threading.Thread(target=_run_submit)
    t2 = threading.Thread(target=_run_restore)
    t1.start()
    t2.start()
    t1.join(timeout=15.0)
    t2.join(timeout=15.0)

    sub_kind, sub_val = outcomes["submit"]
    rst_kind, rst_val = outcomes["restore"]
    # Wait briefly for any admitted worker thread to settle before asserting
    if sub_kind == "ok":
        jid = sub_val["job_id"]
        assert rst_kind == "err", "Acknowledged Accessibility job MUST block replacement commit instead of disappearing!"
        assert isinstance(rst_val, CheckpointRefusalError)
        assert rst_val.status_code == 409
        assert jid in (ws.__dict__.get("accessibility_jobs") or {})
        aw.dispose_session(ws)
    else:
        assert rst_kind == "ok"
        assert isinstance(sub_val, (CheckpointRefusalError, WorkspaceReplacedError))
        assert getattr(sub_val, "status_code", 409) == 409


# ---------------------------------------------------------------------------
# R20-H05: /api/checkpoints/projects & /api/checkpoints/recovery gated during publication
# ---------------------------------------------------------------------------

def test_r20_h05_projects_and_recovery_gated_during_publication(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from conftest import auth_headers
    from fastapi.testclient import TestClient
    import server as server_mod
    from state import runtime_state
    from state.dependencies import get_state

    ws = BrowserState(None)
    create_checkpoint(ws, name="OldProj")
    old_pid = workspace_project_id(ws)
    exported = build_session_export_for_request(
        ws, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True)
    )["session"]

    paused_entered = threading.Event()
    resume_reveal = threading.Event()

    def _paused_failing_reveal(self, *args, **kwargs):
        paused_entered.set()
        resume_reveal.wait(timeout=10.0)
        raise CheckpointRefusalError("storage_io_error", "injected reveal failure", status_code=503, category="storage")

    prev_srv_state = server_mod.state
    prev_rt_state = runtime_state.get_browser_state()
    orig_override = server_mod.app.dependency_overrides.get(get_state)
    server_mod.state = ws
    runtime_state.set_browser_state(ws)
    server_mod.app.dependency_overrides[get_state] = lambda: ws
    try:
        client = TestClient(server_mod.app, headers=auth_headers())
        import_outcome: list[object] = []

        def _do_import():
            try:
                import_session_for_request(ws, SessionImportRequest(session=exported, import_checkpoints=True))
                import_outcome.append("unexpected_ok")
            except CheckpointRefusalError as exc:
                import_outcome.append(exc.code)

        with patch.object(CheckpointStore, "commit_and_reveal_project", _paused_failing_reveal):
            t = threading.Thread(target=_do_import)
            t.start()
            assert paused_entered.wait(timeout=10.0), "Deferred v3 reveal did not pause"

            # Direct Python readers AND HTTP endpoints MUST ALL refuse 409 during publication!
            with pytest.raises(CheckpointRefusalError) as e_proj:
                list_persisted_projects(ws)
            assert e_proj.value.code == "publication_in_progress" and e_proj.value.status_code == 409
            with pytest.raises(CheckpointRefusalError) as e_rec:
                get_recovery_status(ws)
            assert e_rec.value.code == "publication_in_progress" and e_rec.value.status_code == 409

            r_proj = client.get("/api/checkpoints/projects")
            assert r_proj.status_code == 409 and r_proj.json()["code"] == "publication_in_progress"
            r_rec = client.get("/api/checkpoints/recovery")
            assert r_rec.status_code == 409 and r_rec.json()["code"] == "publication_in_progress"

            resume_reveal.set()
            t.join(timeout=10.0)

        assert import_outcome == ["storage_io_error"]
        # After rollback, peers observe the restored old project binding cleanly!
        assert list_persisted_projects(ws)["current_project_id"] == old_pid
        assert get_recovery_status(ws)["project_id"] == old_pid
    finally:
        server_mod.state = prev_srv_state
        runtime_state.set_browser_state(prev_rt_state)
        if orig_override is None:
            server_mod.app.dependency_overrides.pop(get_state, None)
        else:
            server_mod.app.dependency_overrides[get_state] = orig_override


# ---------------------------------------------------------------------------
# R20-H06: Failed open_project leaves live workspace binding & active checkpoint untouched
# ---------------------------------------------------------------------------

def test_r20_h06_failed_open_project_preserves_live_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    ws = BrowserState(None)
    cp_a = create_checkpoint(ws, name="ProjectA")["checkpoint"]
    pid_a = workspace_project_id(ws)
    assert active_checkpoint_id(ws) == cp_a["id"]
    epoch_before = workspace_project_epoch(ws)

    # Create a second persisted project B on disk
    pid_b = new_project_id()
    store_b = CheckpointStore(pid_b, root_dir=root)
    p = _make_payload("proj-b")
    store_b.save_checkpoint(
        name="ProjectB",
        kind="manual",
        payload=p,
        summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
        created_at=datetime.now(timezone.utc).isoformat(),
    )

    real_list = CheckpointStore.list_records

    def _fail_b_list(self, *args, **kwargs):
        if self.project_id == pid_b:
            raise CheckpointRefusalError("corrupt_checkpoint", "injected B refusal", status_code=503, category="storage")
        return real_list(self, *args, **kwargs)

    with patch.object(CheckpointStore, "list_records", _fail_b_list):
        with pytest.raises(CheckpointRefusalError) as exc:
            open_project(ws, pid_b)
    assert exc.value.code == "corrupt_checkpoint"
    assert workspace_project_id(ws) == pid_a
    assert active_checkpoint_id(ws) == cp_a["id"]
    assert workspace_project_epoch(ws) == epoch_before


# ---------------------------------------------------------------------------
# R20-H07: Panel annotation retry rejects stale generation (even without header) & removed dataset
# ---------------------------------------------------------------------------

def test_r20_h07_panel_annotation_retry_rejects_stale_gen_and_removed_dataset(tmp_path, monkeypatch):
    from services import genome_loading as gl
    from services import genome_registry

    fa = _write_mini_fasta(tmp_path / "dm_test.fa", chrom="chr2L")
    monkeypatch.setitem(
        genome_registry.GENOME_REGISTRY,
        "dm_r20",
        {"name": "DM R20", "fasta_url": "https://example.invalid/dm.fa", "gtf_url": "https://example.invalid/dm.gtf"},
    )
    fake_gtf = {"transcripts": [{"chrom": "chr2L"}], "exons": [], "tx_by_chrom": {}}

    # Setup shared panel context with pending annotation on d1 & d2
    ws = BrowserState(None)
    ws.add_dataset("d1", str(DEMO_BAM), "d1")
    ws.add_dataset("d2", str(DEMO_BAM), "d2")

    def _initial_load(genome_id):
        ctx = pg_mod._load_fasta_context(fa, None)
        ctx.current_genome = genome_id
        ctx._panel_genome_spec = {
            "kind": "registry",
            "genome_id": genome_id,
            "assembly": genome_id,
            "label": genome_id,
            "source": {"genome_id": genome_id},
            "annotation_pending": {"url": "https://example.invalid/dm.gtf", "bytes": 123},
        }
        gl.set_pending_annotation(ctx, genome_id)
        return ctx

    with patch.object(pg_mod, "_load_registry", _initial_load):
        r0 = pg_mod.attach(ws, ["d1", "d2"], genome_id="dm_r20", span=0)
    assert r0["success"] is True
    ctx = pg_mod.contexts(ws)["dm_r20"]
    assert ctx.gtf_data is None

    # Case A: Remove d1 during annotation staging while d2 still retains shared context -> 409 BEFORE mutating ctx or revisions!
    ref_rev_before = workspace_reference_rev(ws)
    ctx_rev_before = workspace_reference_rev(ctx)

    def _stage_and_remove_d1(*_a, **_kw):
        ws.datasets.pop("d1", None)
        if "d1" in ws.dataset_order:
            ws.dataset_order.remove("d1")
        return fake_gtf, "/tmp/dm.gtf", {"gtf_loaded": True}

    with patch.object(gl, "_stage_registry_annotation_off_lock", _stage_and_remove_d1):
        with pytest.raises(CheckpointRefusalError) as exc_rm:
            pg_mod.attach(ws, ["d1"], genome_id="dm_r20", span=0)
    assert exc_rm.value.status_code == 409
    assert ctx.gtf_data is None
    assert workspace_reference_rev(ws) == ref_rev_before
    assert workspace_reference_rev(ctx) == ctx_rev_before

    # Case B: Generation change during annotation staging WITHOUT any HTTP request-generation header -> 409 WorkspaceReplacedError!
    def _stage_and_bump_gen(*_a, **_kw):
        bump_workspace_generation(ws)
        return fake_gtf, "/tmp/dm.gtf", {"gtf_loaded": True}

    with patch.object(gl, "_stage_registry_annotation_off_lock", _stage_and_bump_gen):
        with pytest.raises(WorkspaceReplacedError) as exc_gen:
            pg_mod.attach(ws, ["d2"], genome_id="dm_r20", span=0)
    assert exc_gen.value.status_code == 409
    assert ctx.gtf_data is None
    assert workspace_reference_rev(ws) == ref_rev_before
    assert workspace_reference_rev(ctx) == ctx_rev_before


# ---------------------------------------------------------------------------
# R20-H08: Circular chrom generation guard + explicit linear override persistence & restore
# ---------------------------------------------------------------------------

def test_r20_h08_circular_chrom_gen_guard_and_linear_override_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from conftest import auth_headers
    from fastapi.testclient import TestClient
    import server as server_mod
    from routers.genome import _load_plasmid_into_state, _parse_map
    from state import runtime_state
    from state.dependencies import get_state

    gb = tmp_path / "pCirc.gbk"
    gb.write_text(
        'LOCUS       pCirc       40 bp    DNA     circular SYN 01-JAN-2000\n'
        'FEATURES             Location/Qualifiers\n'
        '     gene            5..20\n'
        '                     /gene="g1"\n'
        'ORIGIN\n'
        '        1 ' + ('acgt' * 10) + '\n'
        '//\n',
        encoding="utf-8",
    )
    ws = BrowserState(None)
    set_workspace_project_id(ws, new_project_id())
    _load_plasmid_into_state(ws, _parse_map(str(gb)), str(gb))
    assert "pCirc" in ws.circular_chroms

    # 1) Stale request generation header MUST be rejected with 409 even inside writer!
    gen1 = workspace_generation(ws)
    gen2 = bump_workspace_generation(ws)
    assert gen2 > gen1

    prev_srv_state = server_mod.state
    prev_rt_state = runtime_state.get_browser_state()
    orig_override = server_mod.app.dependency_overrides.get(get_state)
    server_mod.state = ws
    runtime_state.set_browser_state(ws)
    server_mod.app.dependency_overrides[get_state] = lambda: ws
    try:
        client = TestClient(server_mod.app, headers=auth_headers())
        resp_stale = client.post(
            "/api/circular_chrom",
            params={"chrom": "pCirc", "circular": "false"},
            headers={"X-FiberBrowser-Workspace-Generation": str(gen1)},
        )
        assert resp_stale.status_code == 409
        assert "pCirc" in ws.circular_chroms

        # Also test the inside-writer generation check directly (bypassing HTTP middleware)!
        import asyncio
        from routers.genome import set_circular_chrom_endpoint
        from services.workspace_generation import bind_request_generation, reset_request_generation
        tok = bind_request_generation(gen1)
        try:
            direct_resp = asyncio.run(set_circular_chrom_endpoint(chrom="pCirc", circular=False, state=ws))
        finally:
            reset_request_generation(tok)
        assert getattr(direct_resp, "status_code", 200) == 409
        assert "pCirc" in ws.circular_chroms

        # 2) Identical-timestamp exact v3 exports BEFORE and AFTER disabling circular mode MUST differ!
        fixed_ts = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
        exp_before = build_session_export_for_request(
            ws, SessionExportRequest(chrom="pCirc", start=0, end=40, include_checkpoints=True), now=fixed_ts
        )["session"]

        resp_ok = client.post(
            "/api/circular_chrom",
            params={"chrom": "pCirc", "circular": "false"},
            headers={"X-FiberBrowser-Workspace-Generation": str(gen2)},
        )
        assert resp_ok.status_code == 200 and resp_ok.json()["success"] is True
        assert "pCirc" not in ws.circular_chroms

        exp_after = build_session_export_for_request(
            ws, SessionExportRequest(chrom="pCirc", start=0, end=40, include_checkpoints=True), now=fixed_ts
        )["session"]
        assert exp_before["active"] != exp_after["active"]
        assert "pCirc" in (exp_after["active"]["reference"].get("linear_overrides") or [])

        # 3) Save checkpoint in linear-overridden state, flip back to circular, restore checkpoint -> linear restored!
        cp_linear = create_checkpoint(ws, name="LinearPlasmid")["checkpoint"]
        ws.set_circular_chrom("pCirc", source="user", size=40)
        assert "pCirc" in ws.circular_chroms
        restore_checkpoint(ws, cp_linear["id"], wait_for_browser=False)
        assert "pCirc" not in ws.circular_chroms
        p_info = next(c for c in ws.chroms if c.name == "pCirc")
        assert p_info.circular is False
    finally:
        server_mod.state = prev_srv_state
        runtime_state.set_browser_state(prev_rt_state)
        if orig_override is None:
            server_mod.app.dependency_overrides.pop(get_state, None)
        else:
            server_mod.app.dependency_overrides[get_state] = orig_override


# ---------------------------------------------------------------------------
# R20-H09: Multi-role reference full-hash, required local panel digest, panel GTF failure refusal
# ---------------------------------------------------------------------------

def test_r20_h09_multi_role_ref_strict_panel_digest_and_panel_gtf_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from services import genome_loading as gl
    from services import genome_registry

    panel_fa = _write_mini_fasta(tmp_path / "dual_role_panel.fa", chrom="chr2L")

    # 1) Same path declared FIRST as orthogonal track AND SECOND as panel reference -> MUST enforce full_sha256!
    dual_session = {
        "version": "2.0",
        "datasets": [],
        "orthogonal_tracks": [{"path": panel_fa, "label": "TrackAlias"}],
        "reference": {},
        "panel_genomes": {
            "contexts": {"fasta:dual": {"fasta_path": panel_fa}},
            "datasets": {},
        },
    }
    refs = session_file_refs(dual_session)
    matched = [r for r in refs if r["path"] == panel_fa]
    assert len(matched) == 1 and matched[0]["kind"] == "reference"

    large_fp = {
        panel_fa: {
            "size": FULL_HASH_MAX_BYTES + 2048,
            "head_sha256": "a" * 64,
            "tail_sha256": "b" * 64,
            "has_index": False,
        }
    }
    struct_errs = validate_strong_fingerprints_block(dual_session, large_fp, require_complete=True)
    assert any(panel_fa in e and "full_sha256" in e for e in struct_errs), struct_errs
    mismatches = verify_strong_fingerprints(dual_session, large_fp)
    assert any(m["path"] == panel_fa and m["reason"] == "missing_full_reference_hash" for m in mismatches), mismatches

    # 2) Strict local panel FASTA missing sequence_digest MUST be refused by preflight AND candidate validation!
    from services.session_files import session_strong_fingerprints
    ws_local = BrowserState(None)
    ws_local.add_dataset("demo", str(DEMO_BAM), "demo")
    pg_mod.attach(ws_local, ["demo"], fasta_path=panel_fa, span=0)
    missing_dig_session = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
        "datasets": [{"id": "demo", "label": "demo", "paths": [str(DEMO_BAM)]}],
        "overlays": [],
        "orthogonal_tracks": [],
        "panel_genomes": {
            "contexts": {"fasta:dual_role_panel": {"fasta_path": panel_fa, "circular_chroms": {}}},
            "datasets": {"demo": "fasta:dual_role_panel"},
        },
    }
    payload_missing_dig = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "schema_version": 1,
        "session": missing_dig_session,
        "frontend_state": {},
        "panel_read_scopes": {},
        "strong_fingerprints": session_strong_fingerprints(missing_dig_session),
    }
    payload_missing_dig["content_digest"] = compute_payload_content_digest(payload_missing_dig)
    with pytest.raises(CheckpointRefusalError) as exc_cand:
        _validate_staged_candidate(ws_local, payload_missing_dig, {"success": True, "results": {}})
    assert exc_cand.value.code == "stage_restore_failed"
    assert "sequence_digest" in str(exc_cand.value)

    with pytest.raises(CheckpointRefusalError) as exc_pre:
        check_restore_preflight(ws_local, payload_missing_dig)
    assert exc_pre.value.code == "changed_input_files"
    assert any(
        c.get("reason") == "missing_panel_reference_sequence_digest"
        for c in (exc_pre.value.details or {}).get("changed_files", [])
    )

    # 3) Registry panel whose FASTA succeeds and default GTF fails -> session_restore reports failed AND v3 import refuses!
    monkeypatch.setitem(
        genome_registry.GENOME_REGISTRY,
        "pg_nogtf",
        {"name": "NoGtf", "fasta_url": "https://example.invalid/yes.fa", "gtf_url": "https://example.invalid/no.gtf"},
    )
    ws_reg = BrowserState(None)
    set_workspace_project_id(ws_reg, new_project_id())
    gen_before = workspace_generation(ws_reg)

    v3_nogtf = {
        "version": "3.0",
        "project": {"name": "PanelNoGtf", "active_checkpoint_id": None, "limits": {}},
        "active": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [{"id": "demo", "label": "Demo", "paths": [str(DEMO_BAM)]}],
            "panel_genomes": {
                "contexts": {"pg_nogtf": {"genome_id": "pg_nogtf", "has_fasta": True, "has_gtf": True}},
                "datasets": {"demo": "pg_nogtf"},
            },
            "overlays": [],
            "orthogonal_tracks": [],
            "frontend": {"v": 1},
        },
        "checkpoints": {"entries": []},
        "objects": {},
        "thumbnails": {},
    }
    import pysam

    def _stage_ok_fasta(self, _path):
        return pysam.FastaFile(panel_fa), None

    with patch.object(BrowserState, "stage_fasta_off_lock", _stage_ok_fasta), patch.object(
        BrowserState, "_download_fasta_to_cache", return_value=(panel_fa, None)
    ), patch.object(
        gl, "_stage_registry_annotation_off_lock", return_value=(None, None, {"gtf_loaded": False, "gtf_error": "GTF download failed"})
    ):
        with pytest.raises(CheckpointRefusalError) as exc_gtf:
            import_session_for_request(
                ws_reg,
                SessionImportRequest(
                    session=v3_nogtf,
                    import_checkpoints=False,
                    strict_reference_identity=True,
                    strict_exact_eligibility=True,
                ),
            )
    assert exc_gtf.value.code in ("session_import_failed", "stage_restore_failed")
    assert workspace_generation(ws_reg) == gen_before


# ---------------------------------------------------------------------------
# R20-M01: Relative-path session export & autoload_declared_maps perform ZERO locked getcwd/I/O
# ---------------------------------------------------------------------------

def test_r20_m01_relative_path_export_and_autoload_zero_locked_io(tmp_path):
    script = r'''
import json, os, sys
from pathlib import Path
from unittest.mock import patch

tmp = Path(sys.argv[1])
browser_dir = Path(sys.argv[2])
demo_bam = Path(sys.argv[3])
sys.path.insert(0, str(browser_dir))

from services.lock_order import held_locks
from models.requests import SessionExportRequest
from routers.genome import _load_plasmid_into_state, _parse_map
from services import plasmid_reconcile as pr
from services.sessions_endpoint import build_session_export_for_request
from services.workspace_generation import set_workspace_project_id
from services.checkpoint_store import new_project_id
from state.browser_state import BrowserState

# Create a real relative-path BAM copy/symlink and plasmid map inside tmp
os.chdir(str(tmp))
rel_dir = Path("rel_inputs")
rel_dir.mkdir()
rel_bam = rel_dir / "demo.bam"
rel_bai = rel_dir / "demo.bam.bai"
os.symlink(str(demo_bam), str(rel_bam))
if Path(str(demo_bam) + ".bai").is_file():
    os.symlink(str(demo_bam) + ".bai", str(rel_bai))
rel_gb = rel_dir / "pRel.gbk"
rel_gb.write_text(
    'LOCUS       pRel        40 bp    DNA     circular SYN 01-JAN-2000\n'
    'FEATURES             Location/Qualifiers\n'
    '     gene            5..20\n'
    '                     /gene="g1"\n'
    'ORIGIN\n'
    '        1 ' + ('acgt' * 10) + '\n'
    '//\n',
    encoding="utf-8",
)

ws = BrowserState(None)
set_workspace_project_id(ws, new_project_id())
ws.add_dataset("rel_ds", "rel_inputs/demo.bam", "rel_ds")
_load_plasmid_into_state(ws, _parse_map("rel_inputs/pRel.gbk"), "rel_inputs/pRel.gbk")
# Attach a synthetic relative-path plasmid link directly on plasmid_metadata
ws.plasmid_metadata["pRel"]["links"] = [{
    "dataset_id": "rel_ds",
    "map_chrom": "pRel",
    "paths": ["rel_inputs/demo.bam"],
    "contig": "chr19",
    "offset": 0,
    "method": "manual",
    "verified": True,
    "detail": "rel",
}]

# Warm library_hooks & autoload modules before arming hook
import services.library_hooks

violations = []
real_getcwd = os.getcwd

def _spy_getcwd():
    locks = held_locks()
    if locks:
        violations.append(("os.getcwd", [l[0] for l in locks]))
    return real_getcwd()

def _audit(event, args):
    if event in ("open", "os.stat", "os.scandir", "os.listdir", "os.mkdir", "os.unlink", "os.rename", "os.replace"):
        locks = held_locks()
        if locks:
            violations.append((event, [l[0] for l in locks], str(args[0]) if args else ""))

os.getcwd = _spy_getcwd
sys.addaudithook(_audit)

# 1) Relative-path v2 AND v3 session exports MUST trigger ZERO locked getcwd or filesystem events!
build_session_export_for_request(ws, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=False))
build_session_export_for_request(ws, SessionExportRequest(chrom="chr19", start=1000, end=5000, include_checkpoints=True))

# 2) autoload_declared_maps MUST trigger ZERO locked getcwd or library filesystem events under state_lock!
ws2 = BrowserState(None)
ws2.add_dataset("rel_ds2", "rel_inputs/demo.bam", "rel_ds2")
with patch.object(pr, "parse_reference_comments", return_value=[{"map": "pRel.gbk"}]):
    loaded = pr.autoload_declared_maps(ws2, ws2.datasets["rel_ds2"])
assert len(loaded) == 1 and loaded[0].get("success") is True

print(json.dumps({"violations": violations}))
'''
    env = dict(os.environ)
    env["HOME"] = str(tmp_path / "home")
    env["FIBERBROWSER_CHECKPOINT_DIR"] = str(tmp_path / "cp_root")
    (tmp_path / "home").mkdir()
    out = subprocess.check_output(
        [sys.executable, "-c", script, str(tmp_path), str(BROWSER_DIR), str(DEMO_BAM)],
        env=env,
        text=True,
    )
    data = json.loads(out.strip().splitlines()[-1])
    assert data["violations"] == [], f"Forbidden locked I/O / getcwd detected: {data['violations']}"


# ---------------------------------------------------------------------------
# R20-M02: Pure leaf-only _BRIDGE_LOCK (zero __deepcopy__ or callbacks under lock)
# ---------------------------------------------------------------------------

def test_r20_m02_bridge_lock_never_executes_deepcopy_or_callbacks_under_lock():
    ws = BrowserState(None)
    note_browser_tab(ws, tab_id="win-1", window_id="win-1")
    op_id = register_restore_op(ws, new_generation=workspace_generation(ws), checkpoint_id="cp-probe")

    hook_saw_bridge_locked = []

    class _ProbeDict(dict):
        def __deepcopy__(self, memo):
            hook_saw_bridge_locked.append(_BRIDGE_LOCK.locked())
            return dict(self)

    probe = _ProbeDict(verified=True, nested={"ok": 1})
    ack = acknowledge_browser_restore(ws, op_id=op_id, workspace_gen=workspace_generation(ws), verification=probe)
    assert ack["success"] is True
    assert all(locked is False for locked in hook_saw_bridge_locked)

    status = get_checkpoint_op_status(ws, op_id)
    assert status["found"] is True and status["done"] is True
    assert status["result"]["hydrated"] is True
    assert get_workspace_hydration(ws)["workspace_generation"] == workspace_generation(ws)

    # Also verify capture ACK normalizes probe dict strictly outside _BRIDGE_LOCK
    cap_res: list[object] = []

    def _run_cap():
        cap_res.append(request_browser_capture(ws, timeout=5.0, window_id="win-1"))

    t_cap = threading.Thread(target=_run_cap)
    t_cap.start()
    cap_id = None
    for _ in range(100):
        pop = pending_checkpoint_op(ws)
        if isinstance(pop, dict) and pop.get("type") == "capture":
            cap_id = pop["op_id"]
            break
        time.sleep(0.01)
    assert cap_id is not None
    cap_probe = _ProbeDict(
        workspace_generation=workspace_generation(ws),
        frontend_state=_ProbeDict(panels=[]),
        panel_read_scopes=_ProbeDict(),
        window_id="win-1",
    )
    cap_ack = acknowledge_browser_capture(ws, op_id=cap_id, payload=cap_probe, window_id="win-1")
    t_cap.join(timeout=5.0)
    assert cap_ack["success"] is True
    assert all(locked is False for locked in hook_saw_bridge_locked)


# ---------------------------------------------------------------------------
# R20-M03: Malformed Accessibility dataset_ids & sources refused cleanly (zero TypeError)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_ids,bad_sources",
    [
        (123, {"d": {"paths": ["/tmp/a.bam"], "files": []}}),
        ("ds1", {"d": {"paths": ["/tmp/a.bam"], "files": []}}),
        (["ds1", "ds1"], {"ds1": {"paths": ["/tmp/a.bam"], "files": []}}),
        (["ds1"], {}),
        (["ds1"], {"other": {"paths": ["/tmp/a.bam"], "files": []}}),
    ],
)
def test_r20_m03_malformed_accessibility_dataset_ids_and_sources_refused(bad_ids, bad_sources):
    from lab.services.accessibility_workflow import SESSION_RUNS_SCHEMA, validate_accessibility_runs_block

    raw_payload = {
        "request": {"dataset_ids": bad_ids, "chrom": "chr1", "start": 0, "end": 100},
        "result": {"molecules": {}},
    }
    blob = base64.b64encode(gzip.compress(json.dumps(raw_payload).encode("utf-8"))).decode("ascii")
    session = {
        "version": "2.0",
        "datasets": [{"id": "ds1", "paths": [str(DEMO_BAM)]}],
        "accessibility_runs": {
            "schema": SESSION_RUNS_SCHEMA,
            "runs": [{"job_id": "job-bad-1", "sources": bad_sources, "payload_gz_b64": blob}],
        },
    }
    err = validate_accessibility_runs_block(session)
    assert isinstance(err, str) and err
    with pytest.raises(CheckpointRefusalError) as exc:
        check_serialized_session_eligibility(session, {"panels": []})
    assert exc.value.code == "corrupt_checkpoint"


# ---------------------------------------------------------------------------
# R20-M04: Refill digest ECMAScript float (1e-6, 1e-7) & UTF-16 non-BMP parity
# ---------------------------------------------------------------------------

def test_r20_m04_refill_digest_ecmascript_float_and_non_bmp_parity():
    assert _ecmascript_number_str(1e-6) == "0.000001"
    assert _ecmascript_number_str(1e-7) == "1e-7"
    assert _ecmascript_number_str(1e21) == "1e+21"
    assert _ecmascript_number_str(-0.0) == "0"

    fixture_path = REPO_ROOT / "tests" / "fixtures" / "refill_policy_parity.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    cases = {c["name"]: c for c in fixture["cases"]}
    assert "small_exponent_and_non_bmp_parity" in cases
    for name, case in cases.items():
        fe = case["frontend"]
        exp = case["expected"]
        assert _compute_cluster_model_digest_py(fe) == exp["modelDigest"], name
        assert _compute_refill_scope_digest_py(fe, case["stateKey"], case["datasetId"]) == exp["scopeDigest"], name
        assert _compute_read_policy_key_py(fe, has_signal_tags=bool(case["datasetsHaveSignalTags"])) == exp["readPolicyKey"], name
        assert _compute_shown_quality_key_py(fe) == exp["qualityFiltersKey"], name


# ---------------------------------------------------------------------------
# R20-M05: Explicit null/false/"" panel contentType rejected; omitted still defaults to dataset
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_ct", [None, False, "", "   ", 123])
def test_r20_m05_malformed_explicit_panel_content_type_rejected(bad_ct):
    fe_bad = {
        "panels": [{"id": "p1", "contentType": bad_ct, "datasetId": "demo", "stateKey": "demo"}],
    }
    err = validate_frontend_state_types(fe_bad, session_dataset_ids={"demo"})
    assert err is not None and "contentType" in err

    with pytest.raises(CheckpointRefusalError) as exc:
        required_visible_panel_targets({"datasets": [{"id": "demo"}]}, fe_bad, strict=True)
    assert exc.value.code == "corrupt_checkpoint"

    # Control: omitted contentType STILL defaults cleanly to "dataset"!
    fe_omitted = {"panels": [{"id": "p1", "datasetId": "demo", "stateKey": "demo"}]}
    assert validate_frontend_state_types(fe_omitted, session_dataset_ids={"demo"}) is None
    assert required_visible_panel_targets({"datasets": [{"id": "demo"}]}, fe_omitted, strict=True) == [("demo", "demo")]
