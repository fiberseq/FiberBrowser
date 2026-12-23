"""Round 15 adversarial, fault-injection & concurrency regression tests covering ALL backend findings:
R15-H01..R15-H07, R15-H09..R15-H11, R15-M01..R15-M07, R15-M10.
"""
from __future__ import annotations

import asyncio
import copy
import errno
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pysam
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "browser"))

from models.requests import SessionExportRequest, SessionImportRequest
from realpath_helpers import DEMO_BAM, state_client
from services import checkpoint_store as cs_mod
from services import checkpoints as cp_mod
from services import consensus_workflow as cw_mod
from services import gene_annotations as ga_mod
from services import genome_loading as gl_mod
from services import panel_genomes as pg_mod
from services import recent_genomes as rg_mod
from services import reference_collection as rc_mod
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    build_checkpoint_summary,
    check_restore_preflight,
    compute_payload_content_digest,
    validate_frontend_state_types,
)
from services.checkpoint_store import (
    CheckpointStore,
    _activating_project_marker,
    new_project_id,
)
from services.checkpoints import (
    branch_checkpoint,
    create_checkpoint,
    delete_checkpoint,
    restore_checkpoint,
    save_recovery_snapshot,
    update_checkpoint_settings,
)
from services.genome_loading import reference_lock, state_lock
from services.session_files import fasta_sequence_digest
from services.sessions_endpoint import (
    build_live_figure_state,
    build_session_export_for_request,
    import_session_for_request,
)
from services.workspace_generation import (
    WorkspaceReplacedError,
    published_workspace_metadata,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState


def _make_payload(
    tag: str = "a",
    datasets=None,
    frontend=None,
    capture_mode: str = "headless",
    scopes=None,
):
    sess = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
        "datasets": list(datasets or []),
        "overlays": [],
        "orthogonal_tracks": [],
        "frontend": dict(frontend or {"tag": tag}),
    }
    p = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": sess,
        "read_settings": {},
        "panel_read_scopes": dict(scopes or {}),
        "strong_fingerprints": {},
        "external_scan_digests": {},
        "capture_mode": capture_mode,
    }
    p["content_digest"] = compute_payload_content_digest(p)
    return p


def _mini_fasta(path: Path, chrom: str = "chr19", seq: str = "ACGT" * 200) -> Path:
    path.write_text(f">{chrom}\n{seq}\n", encoding="utf-8")
    pysam.faidx(str(path))
    return path


def _mini_gtf(path: Path, chrom: str = "chr19", gene: str = "G1") -> Path:
    path.write_text(
        f'{chrom}\ttest\ttranscript\t10\t200\t.\t+\t.\tgene_id "{gene}"; transcript_id "{gene}.1"; gene_name "{gene}";\n'
        f'{chrom}\ttest\texon\t10\t200\t.\t+\t.\tgene_id "{gene}"; transcript_id "{gene}.1"; gene_name "{gene}";\n',
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# R15-H01: Canonical live_state capture contract — refuse incomplete, round-trip valid
# ---------------------------------------------------------------------------

def test_r15_h01_live_state_capture_enforces_scopes_and_completes_restore_and_v3_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    gen = workspace_generation(ws)

    # 1) live_figure_state WITH datasets + declared panel but MISSING panel_read_scopes MUST be refused
    #    for BOTH manual and automatic captures (NO checkpoint saved, NO protection token minted!).
    ws.live_figure_state = build_live_figure_state(
        viewport={"chrom": "chr19", "start": 1000, "end": 5000},
        frontend_state={
            "panels": [{"id": "p1", "contentType": "dataset", "datasetId": "demo", "visible": True}],
        },
        generation=gen,
        panel_read_scopes={},
    )
    with pytest.raises(CheckpointRefusalError) as exc_man:
        create_checkpoint(ws, name="IncompleteLiveManual")
    assert exc_man.value.code in ("no_displayed_read_scope", "incomplete_displayed_read_scope")

    with pytest.raises(CheckpointRefusalError) as exc_auto:
        create_checkpoint(
            ws,
            name="IncompleteLiveAuto",
            kind="automatic",
            reason="before_session_replace",
        )
    assert exc_auto.value.code in ("no_displayed_read_scope", "incomplete_displayed_read_scope")

    # 2) Complete live_figure_state WITH matching displayed_ids succeeds for BOTH manual and automatic
    #    captures AND passes preflight + restore + v3 export/import round-trip!
    valid_scopes = {
        "demo": {
            "panel_id": "p1",
            "dataset_id": "demo",
            "displayed_ids": ["r1", "r2"],
            "total_reads": 2,
            "is_truncated": False,
        }
    }
    ws.live_figure_state = build_live_figure_state(
        viewport={"chrom": "chr19", "start": 1000, "end": 5000},
        frontend_state={
            "panels": [{"id": "p1", "contentType": "dataset", "datasetId": "demo", "visible": True}],
        },
        generation=gen,
        panel_read_scopes=valid_scopes,
    )
    man = create_checkpoint(ws, name="CompleteLiveManual")
    auto = create_checkpoint(
        ws,
        name="CompleteLiveAuto",
        kind="automatic",
        reason="before_session_replace",
    )
    assert auto.get("protection_token")
    pid = workspace_project_id(ws)
    store = CheckpointStore(pid, root_dir=str(tmp_path / "projects"))
    for rec in (man["checkpoint"], auto["checkpoint"]):
        meta, payload = store.load_payload(rec["id"])
        assert payload["capture_mode"] == "live_state"
        assert meta["summary"]["capture_mode"] == "live_state"
        pre = check_restore_preflight(ws, payload, record=meta)
        assert pre["ok"] is True, pre

    # Full restore round-trip on live_state checkpoint
    rest = restore_checkpoint(ws, man["checkpoint"]["id"])
    assert rest["success"] is True

    # Full v3 bundle export & import validation on live_state checkpoint
    exp = build_session_export_for_request(
        ws,
        SessionExportRequest(
            chrom="chr19",
            start=1000,
            end=5000,
            frontend_state={"panels": [{"id": "p1", "contentType": "dataset", "datasetId": "demo", "visible": True}]},
            include_checkpoints=True,
        ),
    )
    ws2 = BrowserState(None)
    imp = import_session_for_request(
        ws2,
        SessionImportRequest(session=exp["session"], import_checkpoints=True),
    )
    assert imp["success"] is True
    assert imp["results"]["checkpoints_imported"] >= 1


# ---------------------------------------------------------------------------
# R15-H02: Recovery journal read failure / malformed journal fails closed & preserves A
# ---------------------------------------------------------------------------

def test_r15_h02_recovery_journal_read_error_and_malformed_schema_preserve_durable_recovery(tmp_path):
    root = str(tmp_path / "projects")
    store = CheckpointStore("proj-r15h02", root_dir=root)
    p_a = _make_payload("rec-A")
    p_b = _make_payload("rec-B")
    p_c = _make_payload("rec-C")

    rec_a = store.save_recovery(payload=p_a, summary={}, updated_at="2026-06-01T10:00:00+00:00")
    obj_a = store._object_path(rec_a["state_ref"])
    assert os.path.isfile(obj_a)

    # Replace A -> B and fail _fsync_dir(recovery_dir) after os.replace so recovery_prev_refs.json pins A.
    orig_fsync_dir = cs_mod._fsync_dir

    def _fail_rec_dir_fsync(dpath):
        if os.path.abspath(dpath) == os.path.abspath(store.recovery_dir):
            raise OSError(errno.EIO, "recovery dir fsync failed")
        return orig_fsync_dir(dpath)

    with patch.object(cs_mod, "_fsync_dir", side_effect=_fail_rec_dir_fsync):
        with pytest.raises(OSError):
            store.save_recovery(payload=p_b, summary={}, updated_at="2026-06-01T10:01:00+00:00")

    assert os.path.isfile(store.recovery_prev_refs_path)
    # Simulate process restart: clear in-memory uncertainty tracking!
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._UNCERTAIN_RECOVERY_SYNC.clear()
        cs_mod._UNCERTAIN_RECOVERY_REFS.clear()
        cs_mod._UNCERTAIN_RECOVERY_THUMBS.clear()

    # Inject EIO reading recovery_prev_refs.json -> save_recovery(C) MUST fail closed (503) and NOT overwrite journal!
    orig_open = open

    def _eio_on_prev_refs(path, *args, **kwargs):
        if os.path.abspath(str(path)) == os.path.abspath(store.recovery_prev_refs_path) and (not args or "r" in str(args[0])):
            raise OSError(errno.EIO, "journal read EIO")
        return orig_open(path, *args, **kwargs)

    with patch("builtins.open", side_effect=_eio_on_prev_refs):
        with pytest.raises(CheckpointRefusalError) as exc_save:
            store.save_recovery(payload=p_c, summary={}, updated_at="2026-06-01T10:02:00+00:00")
        assert exc_save.value.code == "corrupt_checkpoint"

    # Journal STILL pins A! Even after creating & deleting an unrelated manual checkpoint, A's object survives!
    m1 = store.save_checkpoint(name="M1", payload=_make_payload("m1"), summary={}, created_at="2026-06-01T10:03:00+00:00")
    store.delete_checkpoint(m1["id"])
    assert os.path.isfile(obj_a), "Recovery A object was destroyed after journal EIO!"

    # Also verify malformed recovery_prev_refs.json fails closed on GC and save_recovery!
    Path(store.recovery_prev_refs_path).write_text(json.dumps({"objects": ["not-a-hex-digest"]}), encoding="utf-8")
    with pytest.raises(CheckpointRefusalError) as exc_bad:
        store.save_recovery(payload=p_c, summary={}, updated_at="2026-06-01T10:04:00+00:00")
    assert exc_bad.value.code == "corrupt_checkpoint"
    assert os.path.isfile(obj_a)


# ---------------------------------------------------------------------------
# R15-H03: _fsync_dir propagates EPERM/EROFS/EBADF & stat error in dedup fails closed
# ---------------------------------------------------------------------------

def test_r15_h03_fsync_dir_propagates_eperm_and_dedup_journal_stat_error_fails_closed(tmp_path):
    root = str(tmp_path / "projects")
    store = CheckpointStore("proj-r15h03", root_dir=root)
    cp1 = store.save_checkpoint(name="One", payload=_make_payload("one"), summary={}, created_at="2026-06-01T10:00:00+00:00")
    obj1 = store._object_path(cp1["state_ref"])
    assert os.path.isfile(obj1)

    # 1) Inject EPERM on os.open(project_dir, O_RDONLY) during deletion -> MUST fail (NOT suppress & GC obj1!)
    orig_os_open = os.open

    def _eperm_open_proj(path, flags, *args, **kwargs):
        if os.path.abspath(str(path)) == os.path.abspath(store.project_dir):
            raise OSError(errno.EPERM, "Operation not permitted")
        return orig_os_open(path, flags, *args, **kwargs)

    with patch.object(os, "open", side_effect=_eperm_open_proj):
        with pytest.raises(OSError) as exc_eperm:
            store.delete_checkpoint(cp1["id"])
        assert exc_eperm.value.errno == errno.EPERM
    # Object 1 MUST still exist on disk because manifest dir sync failed!
    assert os.path.isfile(obj1)

    # 2) Recovery retry after failed sync + simulated restart with os.lstat EIO on journal MUST fail closed
    #    (never silently return deduplicated=True with zero dir syncs!).
    store2 = CheckpointStore("proj-r15h03b", root_dir=root)
    p_rec = _make_payload("rec-sync")
    orig_fsync_dir = cs_mod._fsync_dir
    with patch.object(cs_mod, "_fsync_dir", side_effect=lambda d: (_ for _ in ()).throw(OSError(errno.EIO, "fail")) if os.path.abspath(d) == os.path.abspath(store2.recovery_dir) else orig_fsync_dir(d)):
        with pytest.raises(OSError):
            store2.save_recovery(payload=p_rec, summary={}, updated_at="2026-06-01T10:05:00+00:00")
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._UNCERTAIN_RECOVERY_SYNC.clear()
    orig_lstat = os.lstat

    def _eio_lstat_journal(path, *args, **kwargs):
        if os.path.abspath(str(path)) == os.path.abspath(store2.recovery_prev_refs_path):
            raise OSError(errno.EIO, "stat failed")
        return orig_lstat(path, *args, **kwargs)

    with patch.object(os, "lstat", side_effect=_eio_lstat_journal):
        with pytest.raises(CheckpointRefusalError) as exc_stat:
            store2.save_recovery(payload=p_rec, summary={}, updated_at="2026-06-01T10:05:00+00:00")
        assert exc_stat.value.code == "storage_io_error"


# ---------------------------------------------------------------------------
# R15-H04: Missing or foreign project/branch activation markers fail closed without deletion
# ---------------------------------------------------------------------------

def test_r15_h04_missing_or_foreign_activation_markers_refuse_without_deleting_storage(tmp_path):
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    cp = store.save_checkpoint(name="P1", payload=_make_payload("p1"), summary={}, created_at="2026-06-01T10:00:00+00:00")

    # 1) Project manifest with activation_pending=True and ABSENT marker -> MUST raise corrupt_activation_marker (NOT list records!)
    mpath = Path(store.manifest_path)
    mdata = json.loads(mpath.read_text(encoding="utf-8"))
    mdata["activation_pending"] = True
    mpath.write_text(json.dumps(mdata), encoding="utf-8")
    act_marker = Path(_activating_project_marker(store.project_dir))
    assert not act_marker.exists()

    with pytest.raises(CheckpointRefusalError) as exc_miss:
        store.list_records()
    assert exc_miss.value.code == "corrupt_activation_marker"
    assert Path(store.project_dir).is_dir()

    # 2) Pending project with parseable activating marker belonging to ANOTHER project -> MUST raise corrupt_activation_marker & preserve dir!
    act_marker.write_text(json.dumps({"project_id": "proj-FOREIGN1234", "state": "activating"}), encoding="utf-8")
    with pytest.raises(CheckpointRefusalError) as exc_for:
        store.list_records()
    assert exc_for.value.code == "corrupt_activation_marker"
    assert Path(store.project_dir).is_dir(), "Foreign marker caused project deletion!"

    # Clean project pending flag and test branch markers!
    act_marker.unlink()
    mdata.pop("activation_pending", None)
    mdata["checkpoints"][0]["activation_pending"] = True
    mpath.write_text(json.dumps(mdata), encoding="utf-8")

    # 3) Branch with activation_pending=True and MISSING marker -> MUST raise corrupt_activation_marker!
    with pytest.raises(CheckpointRefusalError) as exc_bmiss:
        store.list_records()
    assert exc_bmiss.value.code == "corrupt_activation_marker"

    # 4) Branch with foreign checkpoint_id in marker -> MUST raise corrupt_activation_marker & preserve branch!
    bmarker = Path(store._activating_branch_path(cp["id"]))
    bmarker.parent.mkdir(parents=True, exist_ok=True)
    bmarker.write_text(json.dumps({"checkpoint_id": "cp-FOREIGN9999", "project_id": pid, "state": "activating"}), encoding="utf-8")
    with pytest.raises(CheckpointRefusalError) as exc_bfor:
        store.list_records()
    assert exc_bfor.value.code == "corrupt_activation_marker"
    assert len(json.loads(mpath.read_text(encoding="utf-8"))["checkpoints"]) == 1


# ---------------------------------------------------------------------------
# R15-H05: Duplicate panel IDs, duplicate effective stateKeys, and dangling fullViewPanelId refused
# ---------------------------------------------------------------------------

def test_r15_h05_duplicate_state_keys_and_dangling_full_view_panel_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    # 1) Duplicate effective stateKey across two datasets (p1->d1:k, p2->d2:k) with only 1 scope for d1
    dup_fe = {
        "panels": [
            {"id": "p1", "contentType": "dataset", "datasetId": "d1", "stateKey": "k", "visible": True},
            {"id": "p2", "contentType": "dataset", "datasetId": "d2", "stateKey": "k", "visible": True},
        ],
    }
    err_dup = validate_frontend_state_types(dup_fe, session_dataset_ids={"d1", "d2"})
    assert err_dup is not None and "duplicate" in err_dup.lower()

    payload = _make_payload(
        "dup-sk",
        datasets=[{"id": "d1", "paths": [str(DEMO_BAM)]}, {"id": "d2", "paths": [str(DEMO_BAM)]}],
        frontend=dup_fe,
        capture_mode="browser",
        scopes={"k": {"panel_id": "p1", "dataset_id": "d1", "displayed_ids": ["r1"], "total_reads": 1, "is_truncated": False}},
    )
    meta = {"id": "cp-dup1", "name": "Dup", "summary": build_checkpoint_summary(payload["session"], payload["panel_read_scopes"], capture_mode="browser")}
    with pytest.raises(CheckpointRefusalError) as exc_pre:
        check_restore_preflight(BrowserState(None), payload, record=meta)
    assert "duplicate" in str(exc_pre.value).lower()

    # 2) Duplicate panel IDs refused
    err_pid = validate_frontend_state_types(
        {
            "panels": [
                {"id": "same", "contentType": "dataset", "datasetId": "d1", "stateKey": "k1"},
                {"id": "same", "contentType": "dataset", "datasetId": "d2", "stateKey": "k2"},
            ],
        },
        session_dataset_ids={"d1", "d2"},
    )
    assert err_pid is not None and "duplicate" in err_pid.lower()

    # 3) Dangling fullViewPanelId refused
    err_fv = validate_frontend_state_types(
        {
            "panels": [{"id": "p1", "contentType": "dataset", "datasetId": "d1", "stateKey": "d1"}],
            "fullViewPanelId": "nonexistent-panel",
        },
        session_dataset_ids={"d1"},
    )
    assert err_fv is not None and "fullviewpanelid" in err_fv.lower()


# ---------------------------------------------------------------------------
# R15-H06: Backend & frontend refill consistency validated BEFORE activation
# ---------------------------------------------------------------------------

def test_r15_h06_inconsistent_backend_and_frontend_refill_refused_before_activation(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    gen_before = workspace_generation(ws)

    # 1) Backend clustering[ds].refill with unknown working_read_ids & mismatched working_count refused on v3 import!
    bad_v3 = {
        "version": "3.0",
        "active": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [{"id": "demo", "label": "demo", "paths": [str(DEMO_BAM)]}],
            "clustering": {
                "demo": {
                    "assignments": {"ra": 1},
                    "refill": {
                        "working_read_ids": ["ra", "unknown"],
                        "working_count": 99,
                        "added_assignments": {},
                    },
                },
            },
            "frontend": {},
        },
    }
    with pytest.raises(CheckpointRefusalError) as exc_imp:
        import_session_for_request(ws, SessionImportRequest(session=bad_v3, import_checkpoints=False))
    assert exc_imp.value.status_code in (400, 409, 422)
    assert workspace_generation(ws) == gen_before
    assert len(ws.datasets) == 0

    # 2) Frontend savedClusterRefills missing clusterFocus or incompatible viewport/maxDistance refused!
    base_fe = {
        "chrom": "chr19",
        "start": 1000,
        "end": 5000,
        "clusterRefill": True,
        "clusterRefillMaxDistance": 50.0,
        "clusterAssignments": {"ds1": {"r1": 0}},
        "clusterFocus": {"ds1": [0]},
        "clusterPatterns": {"0": [1, 0]},
        "clusterModelSignature": "sig-r15",
        "clusterPeakRegions": [{"start": 1000, "end": 1200}],
        "savedClusterRefills": {
            "ds1": {
                "datasetId": "ds1",
                "chrom": "chr19",
                "start": 1000,
                "end": 5000,
                "maxDistance": 50.0,
                "workingReadIds": ["r1", "r2"],
                "addedAssignments": {"r2": 1},
                "total": 2,
                "added": 1,
                "counts": {"0": 1, "1": 1},
            }
        },
    }
    assert validate_frontend_state_types(base_fe, session_dataset_ids={"ds1"}, session_viewport={"chrom": "chr19", "start": 1000, "end": 5000}) is None

    no_focus = copy.deepcopy(base_fe)
    no_focus["clusterFocus"] = {"ds1": []}
    assert validate_frontend_state_types(no_focus, session_dataset_ids={"ds1"}) is not None

    bad_vp = copy.deepcopy(base_fe)
    bad_vp["savedClusterRefills"]["ds1"]["chrom"] = "chr1"
    assert validate_frontend_state_types(bad_vp, session_dataset_ids={"ds1"}, session_viewport={"chrom": "chr19", "start": 1000, "end": 5000}) is not None

    bad_dist = copy.deepcopy(base_fe)
    bad_dist["savedClusterRefills"]["ds1"]["maxDistance"] = 999.0
    assert validate_frontend_state_types(bad_dist, session_dataset_ids={"ds1"}) is not None


# ---------------------------------------------------------------------------
# R15-H07: Registry recovery proves saved sequence identity via sequence_digest & rejects altered bases
# ---------------------------------------------------------------------------

def test_r15_h07_registry_recovery_verifies_sequence_digest_and_rejects_altered_bases(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    cache_dir = tmp_path / "home_r15h07" / ".fiberhmm" / "genomes"
    cache_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home_r15h07"))

    from services.genome_registry import GENOME_REGISTRY
    from state.browser_state import cached_fasta_path

    dm6_info = GENOME_REGISTRY["dm6"]
    fasta_urls = list(dm6_info.get("fasta_urls") or [])
    if dm6_info.get("fasta_url") and dm6_info["fasta_url"] not in fasta_urls:
        fasta_urls.insert(0, dm6_info["fasta_url"])
    cached_fa = Path(cached_fasta_path(str(cache_dir), fasta_urls))
    _mini_fasta(cached_fa, chrom="chr19", seq="ACGT" * 200)
    orig_digest = fasta_sequence_digest(str(cached_fa))
    assert isinstance(orig_digest, str) and len(orig_digest) == 64

    # 1) Exact matching digest succeeds!
    ws_ok = BrowserState(None)
    with patch("state.browser_state.verified_cached_fasta", return_value=str(cached_fa)):
        res_ok = import_session_for_request(
            ws_ok,
            SessionImportRequest(
                session={
                    "version": "2.0",
                    "viewport": {"chrom": "chr19", "start": 0, "end": 400},
                    "datasets": [],
                    "reference": {"genome": "dm6", "fasta_path": None, "sequence_digest": orig_digest},
                    "frontend": {},
                },
                strict_reference_identity=True,
            ),
        )
    assert res_ok["success"] is True
    assert res_ok.get("reference_sequence_digest") == orig_digest

    # 2) Replace cached FASTA bases with different sequence + freshly rebuilt valid .fai -> MUST REFUSE!
    _mini_fasta(cached_fa, chrom="chr19", seq="TGCA" * 200)
    altered_digest = fasta_sequence_digest(str(cached_fa))
    assert altered_digest != orig_digest

    ws_bad = BrowserState(None)
    gen_bad = workspace_generation(ws_bad)
    with patch("state.browser_state.verified_cached_fasta", return_value=str(cached_fa)):
        with pytest.raises(CheckpointRefusalError) as exc_mis:
            import_session_for_request(
                ws_bad,
                SessionImportRequest(
                    session={
                        "version": "2.0",
                        "viewport": {"chrom": "chr19", "start": 0, "end": 400},
                        "datasets": [],
                        "reference": {"genome": "dm6", "fasta_path": None, "sequence_digest": orig_digest},
                        "frontend": {},
                    },
                    strict_reference_identity=True,
                ),
            )
    assert exc_mis.value.code in ("stage_restore_failed", "session_import_failed")
    assert workspace_generation(ws_bad) == gen_bad

    # 3) strict_reference_identity=True WITHOUT sequence_digest and WITHOUT matching .source -> MUST REFUSE!
    ws_legacy = BrowserState(None)
    with patch("state.browser_state.verified_cached_fasta", return_value=str(cached_fa)):
        with pytest.raises(CheckpointRefusalError) as exc_nosrc:
            import_session_for_request(
                ws_legacy,
                SessionImportRequest(
                    session={
                        "version": "2.0",
                        "viewport": {"chrom": "chr19", "start": 0, "end": 400},
                        "datasets": [],
                        "reference": {"genome": "dm6", "fasta_path": None},
                        "frontend": {},
                    },
                    strict_reference_identity=True,
                ),
            )
    assert exc_nosrc.value.code in ("stage_restore_failed", "session_import_failed")


# ---------------------------------------------------------------------------
# R15-H09: Active v3 session import & strict exact legacy import refuse Phase 3 metaLocus
# ---------------------------------------------------------------------------

def test_r15_h09_v3_and_strict_exact_session_import_refuse_unsupported_meta_locus(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.orthogonal_tracks.append({"path": "dummy.bed", "label": "KeepTrack"})
    gen_before = workspace_generation(ws)

    meta_session = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
        "datasets": [],
        "frontend": {
            "metaLocus": {"active": True, "pool_id": "absent", "status": "ready"},
        },
    }

    # 1) v3 active-session import MUST refuse BEFORE activation without mutating tracks or generation!
    with pytest.raises(CheckpointRefusalError) as exc_v3:
        import_session_for_request(
            ws,
            SessionImportRequest(session={"version": "3.0", "active": meta_session}, import_checkpoints=False),
        )
    assert exc_v3.value.code == "unsupported_meta_locus"
    assert workspace_generation(ws) == gen_before
    assert len(ws.orthogonal_tracks) == 1

    # 2) Legacy transactional import with strict_exact_eligibility=True MUST also refuse!
    with pytest.raises(CheckpointRefusalError) as exc_leg:
        import_session_for_request(
            ws,
            SessionImportRequest(session=meta_session, strict_exact_eligibility=True),
        )
    assert exc_leg.value.code == "unsupported_meta_locus"
    assert workspace_generation(ws) == gen_before
    assert len(ws.orthogonal_tracks) == 1


# ---------------------------------------------------------------------------
# R15-H10 (Backend): Delayed reset_annotation and load_gtf cannot mutate replacement workspace
# ---------------------------------------------------------------------------

def test_r15_h10_delayed_reset_annotation_and_load_gtf_refused_after_workspace_replacement(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    gtf_file = _mini_gtf(tmp_path / "old.gtf", chrom="chr19", gene="OLDGENE")

    # 1) Delayed POST /api/genome/reset_annotation paused during _stage_registry_annotation_off_lock
    with state_client(standalone_app, {}) as (client, ws):
        ws.current_genome = "dm6"
        entered = threading.Event()
        release = threading.Event()
        fake_gtf_data = ga_mod.load_gtf(str(gtf_file))

        def _paused_stage(gid, info):
            entered.set()
            release.wait(timeout=5.0)
            return fake_gtf_data, str(gtf_file), {"gtf_loaded": True, "gene_count": 1}

        resp_box: dict = {}

        def _call_reset():
            resp_box["resp"] = client.post("/api/genome/reset_annotation?genome_id=dm6")

        with patch.object(gl_mod, "_stage_registry_annotation_off_lock", side_effect=_paused_stage):
            t = threading.Thread(target=_call_reset)
            t.start()
            assert entered.wait(timeout=3.0)
            # Commit legacy session replacement (gen 1 -> gen 2) with empty GTF!
            imp = import_session_for_request(
                ws,
                SessionImportRequest(session={"version": "2.0", "viewport": {"chrom": "chr19", "start": 0, "end": 500}, "datasets": [], "frontend": {}}),
            )
            assert imp["workspace_generation"] == 2
            assert ws.gtf_data is None
            release.set()
            t.join(timeout=5.0)

        assert resp_box["resp"].status_code == 409, resp_box["resp"].text
        assert ws.gtf_data is None, "Stale reset_annotation overwrote replacement workspace!"

    # 2) Delayed POST /api/load_gtf paused during load_gtf()
    with state_client(standalone_app, {}) as (client, ws):
        entered2 = threading.Event()
        release2 = threading.Event()
        orig_load_gtf = ga_mod.load_gtf

        def _paused_load_gtf(p):
            entered2.set()
            release2.wait(timeout=5.0)
            return orig_load_gtf(p)

        resp_box2: dict = {}

        def _call_gtf():
            resp_box2["resp"] = client.post(f"/api/load_gtf?path={gtf_file}")

        with patch.object(ga_mod, "load_gtf", side_effect=_paused_load_gtf):
            t2 = threading.Thread(target=_call_gtf)
            t2.start()
            assert entered2.wait(timeout=3.0)
            imp2 = import_session_for_request(
                ws,
                SessionImportRequest(session={"version": "2.0", "viewport": {"chrom": "chr19", "start": 0, "end": 500}, "datasets": [], "frontend": {}}),
            )
            assert imp2["workspace_generation"] == 2
            assert ws.gtf_data is None
            release2.set()
            t2.join(timeout=5.0)

        assert resp_box2["resp"].status_code == 409, resp_box2["resp"].text
        assert ws.gtf_data is None, "Stale /api/load_gtf overwrote replacement workspace!"


# ---------------------------------------------------------------------------
# R15-H11: Pending annotation confirmation clears foreign genome's annotation
# ---------------------------------------------------------------------------

def test_r15_h11_pending_annotation_confirmation_clears_foreign_genome_gtf(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    fa1 = _mini_fasta(tmp_path / "g1.fa", chrom="chr19", seq="ACGT" * 200)
    fa2 = _mini_fasta(tmp_path / "g2.fa", chrom="chr19", seq="TGCA" * 200)  # identical contig length!
    gtf1 = _mini_gtf(tmp_path / "g1.gtf", chrom="chr19", gene="HG38_GENE")

    ws = BrowserState(None)
    assert ws._load_fasta(str(fa1)) is None
    ws.current_genome = "hg38"
    ws.gtf_data = ga_mod.load_gtf(str(gtf1))
    ws.gtf_path = str(gtf1)

    fake_info = {
        "name": "Drosophila dm6",
        "fasta_urls": [str(fa2)],
        "gtf_url": "https://example.invalid/dm6.gtf.gz",
    }

    def _stage_fa2(*args, **kwargs):
        return BrowserState.stage_fasta_off_lock(ws, str(fa2))

    def _ann_needs_confirm(gid, info):
        return None, None, {
            "gtf_loaded": False,
            "needs_confirmation": True,
            "download": {"kind": "confirm", "url": info["gtf_url"], "bytes": 999999999, "threshold": 1000},
        }

    with patch.object(ws, "stage_fasta_off_lock", side_effect=_stage_fa2), \
            patch("state.browser_state.verified_cached_fasta", return_value=str(fa2)), \
            patch.object(gl_mod, "_stage_registry_annotation_off_lock", side_effect=_ann_needs_confirm):
        res = gl_mod.load_genome_blocking(ws, "dm6", fake_info)

    assert res["success"] is True
    assert res["fasta_loaded"] is True
    assert res["gtf_loaded"] is False
    assert res["needs_confirmation"] is True
    assert ws.current_genome == "dm6"
    assert ws.gtf_data is None, "Foreign hg38 GTF survived genome switch under pending dm6 annotation!"
    assert ws.gtf_path is None


# ---------------------------------------------------------------------------
# R15-M01: clear_recovery() checks missing manifest BEFORE unlinking recovery
# ---------------------------------------------------------------------------

def test_r15_m01_clear_recovery_checks_missing_manifest_before_unlinking(tmp_path):
    store = CheckpointStore("proj-r15m01", root_dir=str(tmp_path / "projects"))
    rec = store.save_recovery(payload=_make_payload("keep-rec"), summary={}, updated_at="2026-06-01T10:00:00+00:00")
    assert os.path.isfile(store.recovery_path)
    assert os.path.isfile(store._object_path(rec["state_ref"]))

    # Remove manifest.json to simulate corruption / missing manifest
    os.unlink(store.manifest_path)

    with pytest.raises(CheckpointRefusalError) as exc:
        store.clear_recovery()
    assert exc.value.code == "corrupt_checkpoint"
    # Recovery record and object MUST remain intact on disk!
    assert os.path.isfile(store.recovery_path), "clear_recovery destroyed recovery before detecting missing manifest!"
    assert os.path.isfile(store._object_path(rec["state_ref"]))


# ---------------------------------------------------------------------------
# R15-M02: Interrupted first save on fresh project leaves project usable & recoverable
# ---------------------------------------------------------------------------

def test_r15_m02_interrupted_first_save_on_fresh_project_remains_recoverable(tmp_path):
    root = str(tmp_path / "projects")
    store = CheckpointStore("proj-r15m02", root_dir=root)
    orig_fsync_dir = cs_mod._fsync_dir
    orig_unlink = os.unlink

    # Fail shard directory fsync AND fail unlink on rollback (simulating sudden crash after link!)
    def _fail_shard_fsync(dpath):
        if os.path.abspath(store.objects_dir) in os.path.abspath(dpath) and os.path.abspath(dpath) != os.path.abspath(store.objects_dir):
            raise OSError(errno.EIO, "shard fsync failed")
        return orig_fsync_dir(dpath)

    def _fail_obj_unlink(path, *args, **kwargs):
        if os.path.abspath(store.objects_dir) in os.path.abspath(str(path)):
            raise OSError(errno.EIO, "unlink failed after crash")
        return orig_unlink(path, *args, **kwargs)

    with patch.object(cs_mod, "_fsync_dir", side_effect=_fail_shard_fsync), \
            patch.object(os, "unlink", side_effect=_fail_obj_unlink):
        with pytest.raises(OSError):
            store.save_checkpoint(
                name="FirstFail",
                payload=_make_payload("first-fail"),
                summary={},
                created_at="2026-06-01T10:00:00+00:00",
            )

    # Fresh project MUST NOT be permanently bricked: list_records() and subsequent save succeed!
    reloaded = CheckpointStore("proj-r15m02", root_dir=root)
    assert reloaded.list_records() == []
    rec = reloaded.save_checkpoint(
        name="RetryOk",
        payload=_make_payload("retry-ok"),
        summary={},
        created_at="2026-06-01T10:01:00+00:00",
    )
    assert [r["id"] for r in reloaded.list_records()] == [rec["id"]]


# ---------------------------------------------------------------------------
# R15-M03: Aborted branch & aborted v3 project with ENOSPC rollback NEVER reappear after restart
# ---------------------------------------------------------------------------

def test_r15_m03_aborted_branch_and_v3_project_do_not_reappear_after_rollback_enospc_and_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")

    # 1) Branch: publish_checkpoint_visible(keep_hidden=True) -> commit refuses -> abort ENOSPC -> simulated restart!
    ws = BrowserState(None)
    base = create_checkpoint(ws, name="Parent")["checkpoint"]
    pid = workspace_project_id(ws)
    store = CheckpointStore(pid, root_dir=root)

    orig_commit = cp_mod._commit_candidate_into_workspace
    orig_write_json = cs_mod._atomic_write_json
    enospc_abort = {"armed": False}

    def _fail_live_commit(*args, **kwargs):
        enospc_abort["armed"] = True
        raise WorkspaceReplacedError(1, 2, "Simulated final commit refusal")

    def _enospc_on_abort_manifest(path, obj):
        if enospc_abort["armed"] and os.path.abspath(path) == os.path.abspath(store.manifest_path):
            raise OSError(errno.ENOSPC, "No space left during abort rollback")
        return orig_write_json(path, obj)

    with patch.object(cp_mod, "_commit_candidate_into_workspace", side_effect=_fail_live_commit), \
            patch.object(cs_mod, "_atomic_write_json", side_effect=_enospc_on_abort_manifest):
        with pytest.raises(WorkspaceReplacedError):
            branch_checkpoint(ws, base["id"], name="AbortedChild")

    # Simulate process restart (clear ALL process-local transaction sets)
    enospc_abort["armed"] = False
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._ABORTED_HIDDEN_BRANCHES.clear()
        cs_mod._PUBLISHING_CHECKPOINTS.clear()
        cs_mod._COMMITTED_BRANCHES.clear()

    reloaded = CheckpointStore(pid, root_dir=root)
    recs = reloaded.list_records()
    assert [r["id"] for r in recs] == [base["id"]], f"Aborted child reappeared after restart: {recs}"

    # 2) v3 project: finalize_staged_project_bundle(keep_hidden=True) -> abort before commit_and_reveal_project -> restart!
    v3_pid = new_project_id()
    v3_store = CheckpointStore(v3_pid, root_dir=root)
    bundle = reloaded.export_project_bundle()
    staged = v3_store.stage_import_project_bundle(
        entries=bundle["entries"],
        objects=bundle["objects"],
        thumbnails=bundle["thumbnails"],
        limits=bundle["limits"],
        defer_manifest=True,
        write_activating_marker=True,
    )
    v3_store.begin_project_publication()
    v3_store.publish_staged_project_bundle(staged, record_as_last=False)
    v3_store.finalize_staged_project_bundle(staged, keep_hidden=True)
    # Simulate live commit failing + cleanup interrupted before commit_and_reveal_project -> clear in-memory state!
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._PUBLISHING_PROJECTS.clear()
        cs_mod._COMMITTED_PROJECTS.clear()

    # On restart, marker is STILL state=="activating" -> recovery deterministically removes aborted v3 project!
    assert v3_pid not in {p["project_id"] for p in cs_mod.list_projects(root_dir=root)}
    assert not os.path.exists(v3_store.project_dir)


# ---------------------------------------------------------------------------
# R15-M04: Panel session export acquires Rank 1 -> Rank 2 -> Rank 3 (never Rank 3 -> Rank 2!)
# ---------------------------------------------------------------------------

def test_r15_m04_panel_session_export_respects_canonical_lock_rank_order(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    fa = _mini_fasta(tmp_path / "panel.fa", chrom="chr19")
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    # Attach a distinct panel genome context so ref_lock != state_lock(ws)
    ctx = pg_mod.attach(ws, ["demo"], fasta_path=str(fa))
    panel_key = ctx["genome"]["key"]
    pview = pg_mod.genome_view(ws, panel_key)
    panel_ref_lock = reference_lock(pview)
    assert panel_ref_lock is not state_lock(ws)

    # Initialize consensus_workflow_jobs + tracked consensus lock!
    jobs, orig_cw_lock = cw_mod._session(ws)
    jobs["job-1"] = {"status": "pending"}
    inversions: list[str] = []
    panel_lock_held = {"held": False}

    class _TrackedPanelLock:
        def __enter__(self):
            panel_ref_lock.__enter__()
            panel_lock_held["held"] = True
            return self

        def __exit__(self, *exc):
            panel_lock_held["held"] = False
            return panel_ref_lock.__exit__(*exc)

    class _TrackedConsensusLock:
        def __enter__(self):
            if panel_lock_held["held"]:
                inversions.append("Acquired Rank-2 consensus_workflow_lock while holding Rank-3 panel reference_lock!")
            return orig_cw_lock.__enter__()

        def __exit__(self, *exc):
            return orig_cw_lock.__exit__(*exc)

    ws.consensus_workflow_lock = _TrackedConsensusLock()
    tracked_panel = _TrackedPanelLock()
    orig_ref_lock_fn = gl_mod.reference_lock

    def _wrap_ref_lock(st):
        lk = orig_ref_lock_fn(st)
        return tracked_panel if lk is panel_ref_lock else lk

    with patch.object(gl_mod, "reference_lock", side_effect=_wrap_ref_lock):
        res = build_session_export_for_request(
            pview,
            SessionExportRequest(chrom="chr19", start=0, end=400, frontend_state={}),
        )
    assert res["session"]["version"] == "2.0"
    assert inversions == [], f"Lock rank inversion detected: {inversions}"


# ---------------------------------------------------------------------------
# R15-M05: Zero blocking filesystem/native I/O under workspace/reference locks
#          in /api/status, /api/recent_genomes/open, and /api/reference_pairs
# ---------------------------------------------------------------------------

def test_r15_m05_zero_blocking_io_under_locks_in_status_recent_genomes_and_reference_pairs(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("HOME", str(tmp_path / "home_r15m05"))
    fa1 = _mini_fasta(tmp_path / "ref1.fa", chrom="chr19")
    fa2 = _mini_fasta(tmp_path / "ref2.fa", chrom="chr20")
    gtf2 = _mini_gtf(tmp_path / "ref2.gtf", chrom="chr20", gene="G20")

    with state_client(standalone_app, {}) as (client, ws):
        assert ws._load_fasta(str(fa1)) is None

        # Spy on lock depth on the worker thread for ws's state_lock / reference_lock
        lock_depth = threading.local()
        orig_lock = state_lock(ws)
        violations: list[str] = []

        class _SpyLock:
            def __enter__(self):
                orig_lock.__enter__()
                lock_depth.n = getattr(lock_depth, "n", 0) + 1
                return self

            def __exit__(self, *exc):
                lock_depth.n = max(0, getattr(lock_depth, "n", 0) - 1)
                return orig_lock.__exit__(*exc)

            def acquire(self, *args, **kwargs):
                ok = orig_lock.acquire(*args, **kwargs)
                if ok:
                    lock_depth.n = getattr(lock_depth, "n", 0) + 1
                return ok

            def release(self):
                lock_depth.n = max(0, getattr(lock_depth, "n", 0) - 1)
                return orig_lock.release()

        spy_lock = _SpyLock()
        orig_ref_lock_fn = gl_mod.reference_lock

        def _wrap_ref_lock(st):
            lk = orig_ref_lock_fn(st)
            return spy_lock if lk is orig_lock else lk

        orig_stat = os.stat
        orig_realpath = os.path.realpath
        orig_load_gtf = ga_mod.load_gtf

        def _spy_stat(p, *a, **kw):
            if getattr(lock_depth, "n", 0) > 0:
                violations.append(f"os.stat({p}) under state_lock")
            return orig_stat(p, *a, **kw)

        def _spy_realpath(p, *a, **kw):
            if getattr(lock_depth, "n", 0) > 0:
                violations.append(f"os.path.realpath({p}) under state_lock")
            return orig_realpath(p, *a, **kw)

        def _spy_load_gtf(p, *a, **kw):
            if getattr(lock_depth, "n", 0) > 0:
                violations.append(f"load_gtf({p}) under state_lock")
            return orig_load_gtf(p, *a, **kw)

        with patch.object(gl_mod, "reference_lock", side_effect=_wrap_ref_lock), \
                patch.object(os, "stat", side_effect=_spy_stat), \
                patch.object(os.path, "realpath", side_effect=_spy_realpath), \
                patch.object(ga_mod, "load_gtf", side_effect=_spy_load_gtf):
            # 1) GET /api/status
            r_st = client.get("/api/status?initial_position=false")
            assert r_st.status_code == 200
            assert r_st.json().get("reference_sequence_digest") is not None

            # 2) POST /api/recent_genomes/open (local FASTA + GTF)
            entry = {"kind": "local", "key": "local-ref2", "fasta": str(fa2), "gtf": str(gtf2)}
            with patch.object(rg_mod, "find", return_value=entry), patch.object(rg_mod, "record"):
                r_rec = client.post("/api/recent_genomes/open", json={"key": "local-ref2"})
            assert r_rec.status_code == 200 and r_rec.json().get("success") is True

            # 3) POST /api/reference_pairs
            r_pairs = client.post(
                "/api/reference_pairs",
                json=[{"fasta": str(fa1), "annotation": None}, {"fasta": str(fa2), "annotation": str(gtf2)}],
            )
            assert r_pairs.status_code == 200 and r_pairs.json().get("success") is True

        assert violations == [], f"Blocking I/O detected under workspace/reference lock: {violations}"


# ---------------------------------------------------------------------------
# R15-M06: Status & heartbeat never expose torn generation vs datasets during publication
# ---------------------------------------------------------------------------

def test_r15_m06_status_and_heartbeat_remain_coherent_during_workspace_publication(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    with state_client(standalone_app, {}) as (client, ws):
        # Original workspace: gen 1, 0 datasets
        gen1 = workspace_generation(ws)
        st1 = client.get("/api/status?initial_position=false").json()
        hb1 = client.post("/api/tabs/heartbeat?tab=t-m06&visible=true").json()
        assert st1["workspace_generation"] == gen1 and st1["datasets"] == 0
        ds_key_1 = hb1["datasets"]

        # Pause RIGHT BEFORE end_workspace_publication AFTER legacy session import installed gen-2 dataset!
        paused = threading.Event()
        resume = threading.Event()
        import services.workspace_generation as wg_mod
        orig_end_pub = wg_mod.end_workspace_publication

        def _pause_end_pub(st):
            # Only pause on the outermost publication exit after datasets were swapped in!
            if len(getattr(st, "datasets", {}) or {}) == 1 and not paused.is_set():
                paused.set()
                resume.wait(timeout=5.0)
            return orig_end_pub(st)

        imp_box: dict = {}

        def _run_import():
            imp_box["res"] = import_session_for_request(
                ws,
                SessionImportRequest(
                    session={
                        "version": "2.0",
                        "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
                        "datasets": [{"id": "demo", "label": "demo", "paths": [str(DEMO_BAM)]}],
                        "frontend": {},
                    }
                ),
            )

        with patch.object(wg_mod, "end_workspace_publication", side_effect=_pause_end_pub):
            t = threading.Thread(target=_run_import)
            t.start()
            assert paused.wait(timeout=5.0)
            # Live workspace already has 1 dataset & gen 2, while publication is STILL paused!
            assert len(ws.datasets) == 1
            st_mid = client.get("/api/status?initial_position=false")
            hb_mid = client.post("/api/tabs/heartbeat?tab=t-m06&visible=true")
            assert st_mid.status_code == 200
            assert hb_mid.status_code == 200
            st_j = st_mid.json()
            hb_j = hb_mid.json()
            # MUST expose coherent gen-1 pre-publication state (0 datasets, ds_key_1 — NEVER gen 1 + 1 dataset!)
            assert st_j["workspace_generation"] == gen1
            assert st_j["datasets"] == 0, f"Torn status during publication: {st_j}"
            assert hb_j["workspace_generation"] == gen1
            assert hb_j["datasets"] == ds_key_1, f"Torn heartbeat datasets_key during publication: {hb_j}"

            resume.set()
            t.join(timeout=5.0)

        assert imp_box["res"]["workspace_generation"] == gen1 + 1
        st_after = client.get("/api/status?initial_position=false").json()
        assert st_after["workspace_generation"] == gen1 + 1
        assert st_after["datasets"] == 1


# ---------------------------------------------------------------------------
# R15-M07: Protected POST /api/load_genome with success=True + needs_confirmation=True
#          preserves and rebinds protection token for confirm_large=true retry
# ---------------------------------------------------------------------------

def test_r15_m07_protected_load_genome_annotation_confirmation_preserves_and_rebinds_token(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    fa = _mini_fasta(tmp_path / "dm6.fa", chrom="chr19")

    with state_client(standalone_app, {}) as (client, ws):
        update_checkpoint_settings(ws, max_auto_checkpoints=1)
        safety = create_checkpoint(
            ws,
            name="BeforeRefSwitch",
            kind="automatic",
            reason="before_reference_change",
        )
        tok = safety["protection_token"]
        pid = workspace_project_id(ws)
        gen = workspace_generation(ws)
        calls = {"n": 0}

        def _fake_load_genome(state, gid, info, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                # Phase 1: FASTA installs (mutating workspace!) while annotation needs confirmation!
                assert state._load_fasta(str(fa)) is None
                state.current_genome = gid
                from services.workspace_generation import bump_workspace_mutation_rev
                bump_workspace_mutation_rev(state)
                return {
                    "success": True,
                    "genome_id": gid,
                    "name": info["name"],
                    "fasta_loaded": True,
                    "fasta_path": str(fa),
                    "gtf_loaded": False,
                    "needs_confirmation": True,
                    "download": {"kind": "confirm", "url": "https://example.invalid/dm6.gtf.gz", "bytes": 999999999, "threshold": 1000},
                }
            # Phase 2: confirmed annotation succeeds!
            state.gtf_data = {"transcripts": [1]}
            return {
                "success": True,
                "genome_id": gid,
                "name": info["name"],
                "fasta_loaded": True,
                "fasta_path": str(fa),
                "gtf_loaded": True,
                "gene_count": 1,
            }

        headers = {
            "X-FiberBrowser-Protection-Token": tok,
            "X-FiberBrowser-Project-Id": pid,
            "X-FiberBrowser-Workspace-Generation": str(gen),
        }
        with patch("routers.genome.load_genome_blocking", side_effect=_fake_load_genome), \
                patch("services.recent_genomes.record"):
            r1 = client.post("/api/load_genome?genome_id=dm6", headers=headers)
            assert r1.status_code == 200, r1.text
            j1 = r1.json()
            assert j1["success"] is True and j1["needs_confirmation"] is True

            # Confirmed retry with the SAME protection token MUST succeed (NOT 409 reservation_expired / workspace_mutated!)
            r2 = client.post("/api/load_genome?genome_id=dm6&confirm_large=true", headers=headers)
            assert r2.status_code == 200, r2.text
            assert r2.json()["gtf_loaded"] is True
            assert calls["n"] == 2


# ---------------------------------------------------------------------------
# R15-M10: Delayed GET /api/sequence does NOT block asyncio event loop & detects mid-fetch replacement
# ---------------------------------------------------------------------------

def test_r15_m10_sequence_fetch_offloaded_off_event_loop_and_guards_replacement(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    fa = _mini_fasta(tmp_path / "seq.fa", chrom="chr19", seq="ACGT" * 200)

    with state_client(standalone_app, {}) as (client, ws):
        assert ws._load_fasta(str(fa)) is None
        orig_fasta = ws.fasta
        in_fetch = threading.Event()
        release_fetch = threading.Event()

        class _SlowFasta:
            references = orig_fasta.references
            lengths = orig_fasta.lengths
            nreferences = orig_fasta.nreferences

            def get_reference_length(self, name):
                return orig_fasta.get_reference_length(name)

            def fetch(self, ref, start, end):
                in_fetch.set()
                release_fetch.wait(timeout=5.0)
                return orig_fasta.fetch(ref, start, end)

            def close(self):
                orig_fasta.close()

        ws.fasta = _SlowFasta()
        seq_box: dict = {}

        def _do_seq():
            seq_box["resp"] = client.get("/api/sequence?chrom=chr19&start=0&end=40")

        t = threading.Thread(target=_do_seq)
        t.start()
        assert in_fetch.wait(timeout=3.0)

        # While /api/sequence is blocked inside slow FASTA fetch, heartbeat & workspace/revision MUST respond promptly!
        t0 = time.monotonic()
        r_hb = client.post("/api/tabs/heartbeat?tab=t-seq&visible=true")
        r_rev = client.get("/api/workspace/revision")
        dt = time.monotonic() - t0
        assert r_hb.status_code == 200
        assert r_rev.status_code == 200
        assert dt < 2.0, f"Event loop blocked by /api/sequence ({dt:.2f}s)!"

        # Replace workspace while /api/sequence is still mid-fetch -> /api/sequence MUST refuse with 409!
        imp = import_session_for_request(
            ws,
            SessionImportRequest(session={"version": "2.0", "viewport": {"chrom": "chr19", "start": 0, "end": 400}, "datasets": [], "frontend": {}}),
        )
        assert imp["workspace_generation"] == 2
        release_fetch.set()
        t.join(timeout=5.0)

        assert seq_box["resp"].status_code == 409, seq_box["resp"].text
