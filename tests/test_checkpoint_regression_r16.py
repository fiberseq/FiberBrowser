"""Round 16 adversarial, fault-injection & concurrency regression tests covering ALL backend findings:
R16-H01..R16-H07, R16-H09..R16-H10, R16-M01..R16-M06, R16-L01..R16-L02.
"""
from __future__ import annotations

import asyncio
import copy
import errno
import gzip
import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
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
    list_projects,
    new_project_id,
)
from services.checkpoints import (
    branch_checkpoint,
    create_checkpoint,
    delete_checkpoint,
    get_checkpoint_read_scope,
    restore_checkpoint,
    save_recovery_snapshot,
    update_checkpoint,
    update_checkpoint_settings,
)
from services.genome_loading import reference_lock, state_lock
from services.session_files import fasta_collection_sequence_digest, fasta_sequence_digest
from services.sessions_endpoint import (
    build_session_export_for_request,
    import_session_for_request,
)
from services.workspace_generation import (
    active_checkpoint_id,
    bump_workspace_generation,
    bump_workspace_mutation_rev,
    set_workspace_project_id,
    workspace_generation,
    workspace_project_id,
)
from state.browser_state import BrowserState


def _make_payload(
    tag: str = "a",
    datasets=None,
    frontend=None,
    capture_mode="headless",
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
# R16-H01: Concurrent manifest writers serialized throughout branch publication
# ---------------------------------------------------------------------------

def test_r16_h01_concurrent_manifest_writers_serialized_during_branch_publication(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    parent = create_checkpoint(ws, name="parent", frontend_state={"v": 1})["checkpoint"]
    other = create_checkpoint(ws, name="other", frontend_state={"v": 2})["checkpoint"]
    pid = workspace_project_id(ws)

    ws_peer = BrowserState(None)
    set_workspace_project_id(ws_peer, pid)
    ws_peer.add_dataset("demo", str(DEMO_BAM))

    peer_codes: dict[str, str] = {}
    orig_pub = CheckpointStore.publish_checkpoint_visible

    def _pause_and_race(self, cid, *a, **kw):
        for op_name, fn in (
            ("rename", lambda: update_checkpoint(ws_peer, parent["id"], name="renamed")),
            ("delete", lambda: delete_checkpoint(ws_peer, other["id"])),
            ("save", lambda: create_checkpoint(ws_peer, name="concurrent_save", frontend_state={"v": 99})),
            ("limits", lambda: update_checkpoint_settings(ws_peer, max_manual_checkpoints=10)),
        ):
            try:
                fn()
                peer_codes[op_name] = "ALLOWED"
            except CheckpointRefusalError as exc:
                peer_codes[op_name] = f"{exc.status_code}:{exc.code}"
        return orig_pub(self, cid, *a, **kw)

    with patch.object(CheckpointStore, "publish_checkpoint_visible", _pause_and_race):
        br = branch_checkpoint(ws, parent["id"], name="child")

    assert br["success"] is True
    assert peer_codes == {
        "rename": "409:publication_in_progress",
        "delete": "409:publication_in_progress",
        "save": "409:publication_in_progress",
        "limits": "409:publication_in_progress",
    }
    store = CheckpointStore(pid)
    recs = {r["id"]: r for r in store.list_records()}
    assert set(recs) == {parent["id"], other["id"], br["checkpoint"]["id"]}
    assert recs[parent["id"]]["name"] == "parent"
    # `other` was never deleted or resurrected as a dangling entry; its payload loads intact!
    _rec_other, loaded_other = store.load_payload(other["id"])
    assert loaded_other["session"]["frontend"]["v"] == 2
    # Subsequent saves and storage measurements work cleanly.
    after = create_checkpoint(ws, name="after_branch", frontend_state={"v": 3})
    assert after["success"] is True


# ---------------------------------------------------------------------------
# R16-H02: Durable commit decision & atomic rollback on reveal I/O failure + strict stat
# ---------------------------------------------------------------------------

def test_r16_h02_branch_and_v3_reveal_io_failure_rolls_back_workspace_and_stat_eio_preserves_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")

    # 1) Branch reveal dual EIO (both committed marker write & manifest replace fail):
    #    MUST raise 503 storage_io_error, roll back live ws to gen 1, and clean up on restart!
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    base = create_checkpoint(ws, name="Base", frontend_state={"v": 1})["checkpoint"]
    pid = workspace_project_id(ws)
    ws.orthogonal_tracks.append({"id": "live-track", "label": "LiveTrack", "path": "/tmp/live.bw"})
    gen_before = workspace_generation(ws)
    active_before = active_checkpoint_id(ws)

    orig_unhide = CheckpointStore.unhide_checkpoint
    real_atomic_json = cs_mod._atomic_write_json
    real_replace = os.replace

    def _inject_dual_eio_branch(self, cid, *a, **kw):
        def _fail_atomic(path, obj, *ma, **mkw):
            if isinstance(obj, dict) and obj.get("state") == "committed":
                raise OSError(errno.EIO, "injected marker EIO")
            return real_atomic_json(path, obj, *ma, **mkw)

        def _fail_replace(src, dst):
            if str(dst).endswith("manifest.json"):
                raise OSError(errno.EIO, "injected manifest replace EIO")
            return real_replace(src, dst)

        with patch.object(cs_mod, "_flip_marker_committed_inplace", return_value=False), \
             patch.object(cs_mod, "_atomic_write_json", side_effect=_fail_atomic), \
             patch.object(cs_mod.os, "replace", side_effect=_fail_replace):
            return orig_unhide(self, cid, *a, **kw)

    with patch.object(CheckpointStore, "unhide_checkpoint", _inject_dual_eio_branch):
        with pytest.raises(CheckpointRefusalError) as exc_br:
            branch_checkpoint(ws, base["id"], name="FailRevealBranch")
    assert exc_br.value.status_code == 503
    assert exc_br.value.code == "storage_io_error"
    # Live workspace MUST be completely rolled back to gen_before!
    assert workspace_generation(ws) == gen_before
    assert active_checkpoint_id(ws) == active_before
    assert any(t.get("id") == "live-track" for t in ws.orthogonal_tracks)
    # Simulated restart sees only Base (uncommitted child cleanly rolled back).
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._COMMITTED_BRANCHES.clear()
        cs_mod._PUBLISHING_CHECKPOINTS.clear()
        cs_mod._ABORTED_HIDDEN_BRANCHES.clear()
    assert [r["id"] for r in CheckpointStore(pid, root_dir=root).list_records()] == [base["id"]]

    # 2) V3 import reveal dual EIO: MUST raise 503 and roll back live ws cleanly!
    # Remove the fake non-existent live-track before exporting a valid v3 bundle!
    ws.orthogonal_tracks = [t for t in ws.orthogonal_tracks if t.get("id") != "live-track"]
    exported = build_session_export_for_request(
        ws,
        SessionExportRequest(chrom="chr19", start=1000, end=5000, frontend_state={"v": 1}, include_checkpoints=True),
    )["session"]
    ws_imp = BrowserState(None)
    ws_imp.orthogonal_tracks.append({"id": "pre-existing", "label": "Stay", "path": "/tmp/stay.bw"})
    imp_gen_before = workspace_generation(ws_imp)

    orig_reveal = CheckpointStore.commit_and_reveal_project

    def _inject_dual_eio_v3(self, *a, **kw):
        def _fail_atomic(path, obj, *ma, **mkw):
            if isinstance(obj, dict) and obj.get("state") == "committed":
                raise OSError(errno.EIO, "injected v3 marker EIO")
            return real_atomic_json(path, obj, *ma, **mkw)

        def _fail_replace(src, dst):
            if str(dst).endswith("manifest.json"):
                raise OSError(errno.EIO, "injected v3 manifest replace EIO")
            return real_replace(src, dst)

        with patch.object(cs_mod, "_flip_marker_committed_inplace", return_value=False), \
             patch.object(cs_mod, "_atomic_write_json", side_effect=_fail_atomic), \
             patch.object(cs_mod.os, "replace", side_effect=_fail_replace):
            return orig_reveal(self, *a, **kw)

    with patch.object(CheckpointStore, "commit_and_reveal_project", _inject_dual_eio_v3):
        with pytest.raises(CheckpointRefusalError) as exc_v3:
            import_session_for_request(ws_imp, SessionImportRequest(session=exported, import_checkpoints=True))
    assert exc_v3.value.status_code == 503
    assert exc_v3.value.code == "storage_io_error"
    assert workspace_generation(ws_imp) == imp_gen_before
    assert any(t.get("id") == "pre-existing" for t in ws_imp.orthogonal_tracks)
    assert len(ws_imp.datasets) == 0

    # 3) Indeterminate stat EIO on staged_final during unhide_checkpoint MUST NOT unlink committed marker!
    store = CheckpointStore(pid, root_dir=root)
    br_rec = store.create_branch_record(
        base["id"],
        name="StatEioBranch",
        created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    store.commit_hidden_branch_manifest(br_rec["id"])
    store.publish_checkpoint_visible(br_rec["id"], keep_hidden=True)
    staged_final = store._staged_branch_final_manifest_path(br_rec["id"])
    marker_path = store._activating_branch_path(br_rec["id"])
    assert os.path.isfile(staged_final) and os.path.isfile(marker_path)

    real_lstat = os.lstat

    def _fail_lstat_staged(p, *sa, **skw):
        if str(p) == str(staged_final):
            raise OSError(errno.EIO, "indeterminate lstat EIO")
        return real_lstat(p, *sa, **skw)

    with patch.object(cs_mod.os, "lstat", side_effect=_fail_lstat_staged):
        store.unhide_checkpoint(br_rec["id"])
    # Committed marker MUST STILL exist because manifest_clean was indeterminate!
    assert os.path.isfile(marker_path)
    marker_data = json.loads(Path(marker_path).read_text(encoding="utf-8"))
    assert marker_data.get("state") == "committed"
    # Restart promotes the committed branch cleanly (never corrupt_activation_marker)!
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._COMMITTED_BRANCHES.clear()
        cs_mod._PUBLISHING_CHECKPOINTS.clear()
    promoted = {r["id"] for r in CheckpointStore(pid, root_dir=root).list_records()}
    assert br_rec["id"] in promoted


# ---------------------------------------------------------------------------
# R16-H03: Structurally incomplete GC journals ({} or {"objects": null}) fail closed
# ---------------------------------------------------------------------------

def test_r16_h03_structurally_incomplete_gc_journals_fail_closed_and_preserve_previous_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)

    p_a = _make_payload("recA")
    rec_a = store.save_recovery(
        payload=p_a,
        summary=build_checkpoint_summary(p_a["session"], {}, capture_mode="headless"),
        updated_at=datetime.now(timezone.utc).isoformat(),
    )
    rec_a_entry = store.get_recovery_record()
    assert rec_a_entry is not None
    obj_a = rec_a_entry["state_ref"]
    obj_a_path = store._object_path(obj_a)
    assert os.path.isfile(obj_a_path)

    # Substitute malformed journals ({} and {"objects": None, "thumbnails": []}) in recovery_prev_refs.json
    jpath = store.recovery_prev_refs_path
    os.makedirs(os.path.dirname(jpath), exist_ok=True)
    for bad_journal in ({}, {"objects": None, "thumbnails": []}, {"objects": [], "thumbnails": None}):
        Path(jpath).write_text(json.dumps(bad_journal), encoding="utf-8")
        with cs_mod._STORE_LOCKS_GUARD:
            cs_mod._UNCERTAIN_RECOVERY_REFS.clear()
            cs_mod._UNCERTAIN_RECOVERY_THUMBS.clear()
            cs_mod._UNCERTAIN_RECOVERY_SYNC.clear()
        p_b = _make_payload("recB")
        with pytest.raises(CheckpointRefusalError) as exc:
            store.save_recovery(
                payload=p_b,
                summary=build_checkpoint_summary(p_b["session"], {}, capture_mode="headless"),
                updated_at=datetime.now(timezone.utc).isoformat(),
            )
        assert exc.value.code == "corrupt_checkpoint"
        assert exc.value.status_code == 503
        # Recovery A's object MUST remain intact on disk!
        assert os.path.isfile(obj_a_path)


# ---------------------------------------------------------------------------
# R16-H04: Explicit null project_id on branch marker & discovery EIO fail closed
# ---------------------------------------------------------------------------

def test_r16_h04_null_project_id_branch_marker_and_discovery_io_error_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    p = _make_payload("base")
    rec = store.save_checkpoint(
        name="Base", kind="manual", payload=p,
        summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
        created_at=datetime.now(timezone.utc).isoformat(),
    )

    # 1) Pending branch marker with explicit "project_id": null MUST fail closed (503) and NOT delete branch!
    br = store.create_branch_record(
        rec["id"],
        name="NullPidBranch",
        created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    store.commit_hidden_branch_manifest(br["id"])
    bmarker = store._activating_branch_path(br["id"])
    orig_bmarker_bytes = Path(bmarker).read_bytes()
    Path(bmarker).write_text(
        json.dumps({"checkpoint_id": br["id"], "project_id": None, "state": "activating"}),
        encoding="utf-8",
    )
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._PUBLISHING_CHECKPOINTS.discard((store.project_dir, br["id"]))
        cs_mod._COMMITTED_BRANCHES.clear()

    with pytest.raises(CheckpointRefusalError) as exc_b:
        CheckpointStore(pid, root_dir=root).list_records()
    assert exc_b.value.code == "corrupt_activation_marker"
    assert exc_b.value.status_code == 503
    assert any(c["id"] == br["id"] for c in json.loads(Path(store.manifest_path).read_text())["checkpoints"])

    # Clean up branch validly so we can test pending project discovery EIO next.
    Path(bmarker).write_bytes(orig_bmarker_bytes)
    assert [c["id"] for c in CheckpointStore(pid, root_dir=root).list_records()] == [rec["id"]]

    # 2) Pending project manifest with NO decision marker + single transient EIO during discovery:
    #    MUST NEVER return pending records!
    mf = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
    mf["activation_pending"] = True
    Path(store.manifest_path).write_text(json.dumps(mf), encoding="utf-8")
    pmarker = _activating_project_marker(store.project_dir)
    if os.path.exists(pmarker):
        os.unlink(pmarker)
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._COMMITTED_PROJECTS.clear()

    calls = [0]
    real_stat = os.stat

    def _one_eio_on_marker(path, *sa, **skw):
        if str(path) == str(pmarker) and calls[0] == 0:
            calls[0] += 1
            raise OSError(errno.EIO, "transient discovery EIO")
        return real_stat(path, *sa, **skw)

    with patch.object(cs_mod.os, "stat", side_effect=_one_eio_on_marker):
        with pytest.raises(CheckpointRefusalError) as exc_p:
            CheckpointStore(pid, root_dir=root).list_records()
    assert exc_p.value.status_code == 503
    assert exc_p.value.code in ("corrupt_activation_marker", "storage_io_error")


# ---------------------------------------------------------------------------
# R16-H05: Empty completed refill round-trips; malformed refill refused before token
# ---------------------------------------------------------------------------

def test_r16_h05_empty_completed_refill_roundtrips_and_malformed_refill_refused_before_token(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    ds = ws.datasets["demo"]
    ds.cluster_assignments = {"ra": 0}
    ds.cluster_peak_regions = [{"start": 1000, "end": 1200}]
    ds.cluster_model = {"patterns": {"0": [1, 0]}}
    # Exact live state produced by clustering_endpoint._publish_assign_result on an empty working set:
    ds.cluster_refill_added = (ds.cluster_assignments, {})
    ds.cluster_refill_meta = {
        "working_read_ids": [],
        "working_count": 0,
        "max_distance": 0.5,
        "chrom": "chr19",
        "start": 1000,
        "end": 5000,
    }
    fe_empty = {
        "chrom": "chr19",
        "start": 1000,
        "end": 5000,
        "clusterRefill": True,
        "clusterRefillMaxDistance": 0.5,
        "clusterAssignments": {"demo": {"ra": 0}},
        "clusterFocus": {"demo": [0]},
        "clusterPatterns": {"0": [1, 0]},
        "clusterModelSignature": "sig-r16",
        "clusterPeakRegions": [{"start": 1000, "end": 1200}],
        "savedClusterRefills": {
            "demo": {
                "datasetId": "demo",
                "chrom": "chr19",
                "start": 1000,
                "end": 5000,
                "maxDistance": 0.5,
                "workingReadIds": [],
                "addedAssignments": {},
                "counts": {},
                "total": 0,
                "added": 0,
            }
        },
    }

    # 1) Empty completed refill captures cleanly, issues protection token, preflights & restores!
    cap = create_checkpoint(
        ws,
        name="Auto before ref",
        kind="automatic",
        reason="before_reference_change",
        chrom="chr19",
        start=1000,
        end=5000,
        frontend_state=fe_empty,
    )
    assert cap["success"] is True
    assert cap.get("protection_token")
    cp_id = cap["checkpoint"]["id"]
    pid = workspace_project_id(ws)

    _rec_empty, payload = CheckpointStore(pid).load_payload(cp_id)
    pre = check_restore_preflight(ws, payload)
    assert pre["ok"] is True

    restored = restore_checkpoint(ws, cp_id)
    assert restored["success"] is True
    assert ws.datasets["demo"].cluster_refill_meta["working_read_ids"] == []
    assert ws.datasets["demo"].cluster_refill_meta["working_count"] == 0

    # 2) Malformed backend refill MUST be refused at capture BEFORE saving record or issuing token!
    ds2 = ws.datasets["demo"]
    ds2.cluster_refill_added = (ds2.cluster_assignments, {})
    ds2.cluster_refill_meta = {
        "working_read_ids": ["ra", "unknown_read"],
        "working_count": 99,
        "max_distance": 0.5,
    }
    count_before = len(CheckpointStore(pid).list_records())
    with pytest.raises(CheckpointRefusalError) as exc_bad:
        create_checkpoint(
            ws,
            name="BadAuto",
            kind="automatic",
            reason="before_reference_change",
            chrom="chr19",
            start=1000,
            end=5000,
            frontend_state={"tag": "bad"},
        )
    assert exc_bad.value.status_code in (400, 409)
    assert len(CheckpointStore(pid).list_records()) == count_before


# ---------------------------------------------------------------------------
# R16-H06: Inconsistent refills rejected on strict legacy & v3 before activation
# ---------------------------------------------------------------------------

def test_r16_h06_inconsistent_refills_rejected_on_strict_legacy_and_v3_before_activation(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("existing", str(DEMO_BAM))
    gen_before = workspace_generation(ws)

    # 1) Strict legacy import with inconsistent working_read_ids & count -> refused BEFORE activation!
    bad_legacy = {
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
            }
        },
        "frontend": {},
    }
    with pytest.raises(CheckpointRefusalError):
        import_session_for_request(
            ws,
            SessionImportRequest(session=bad_legacy, import_checkpoints=False, strict_exact_eligibility=True),
        )
    assert workspace_generation(ws) == gen_before
    assert "existing" in ws.datasets and "demo" not in ws.datasets

    # 2) V3 refill with added_assignments outside working_read_ids -> refused BEFORE activation!
    bad_outside_v3 = {
        "version": "3.0",
        "active": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [{"id": "demo", "label": "demo", "paths": [str(DEMO_BAM)]}],
            "clustering": {
                "demo": {
                    "assignments": {"ra": 1},
                    "refill": {
                        "working_read_ids": ["ra"],
                        "working_count": 1,
                        "added_assignments": {"outside": 2},
                    },
                }
            },
            "frontend": {},
        },
    }
    with pytest.raises(CheckpointRefusalError):
        import_session_for_request(ws, SessionImportRequest(session=bad_outside_v3, import_checkpoints=False))
    assert workspace_generation(ws) == gen_before
    assert "existing" in ws.datasets

    # 3) V3 empty `{}` refill object -> refused BEFORE activation!
    bad_empty_obj_v3 = copy.deepcopy(bad_outside_v3)
    bad_empty_obj_v3["active"]["clustering"]["demo"]["refill"] = {}
    with pytest.raises(CheckpointRefusalError):
        import_session_for_request(ws, SessionImportRequest(session=bad_empty_obj_v3, import_checkpoints=False))
    assert workspace_generation(ws) == gen_before

    # 4) V3 frontend savedClusterRefills with missing model prerequisites OR mismatched modelDigest -> refused!
    bad_model_v3 = {
        "version": "3.0",
        "active": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [{"id": "demo", "label": "demo", "paths": [str(DEMO_BAM)]}],
            "frontend": {
                "chrom": "chr19",
                "start": 1000,
                "end": 5000,
                "clusterRefill": True,
                "clusterAssignments": {"demo": {"ra": 0}},
                "clusterFocus": {"demo": [0]},
                "savedClusterRefills": {
                    "demo": {
                        "datasetId": "demo",
                        "chrom": "chr19",
                        "start": 1000,
                        "end": 5000,
                        "workingReadIds": ["ra"],
                        "addedAssignments": {},
                        "counts": {"0": 1},
                        "total": 1,
                        "added": 0,
                        "modelDigest": "deadbeef",
                    }
                },
            },
        },
    }
    with pytest.raises(CheckpointRefusalError):
        import_session_for_request(ws, SessionImportRequest(session=bad_model_v3, import_checkpoints=False))
    assert workspace_generation(ws) == gen_before

    bad_digest_v3 = copy.deepcopy(bad_model_v3)
    bad_digest_v3["active"]["frontend"]["clusterPatterns"] = {"0": [1, 0]}
    bad_digest_v3["active"]["frontend"]["clusterPeakRegions"] = [{"start": 1000, "end": 1200}]
    with pytest.raises(CheckpointRefusalError):
        import_session_for_request(ws, SessionImportRequest(session=bad_digest_v3, import_checkpoints=False))
    assert workspace_generation(ws) == gen_before


# ---------------------------------------------------------------------------
# R16-H07: Full-body 33 MiB FASTA digest & strict local + collection identity
# ---------------------------------------------------------------------------

def test_r16_h07_full_body_fasta_digest_and_strict_local_and_collection_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))

    # 1) Two 33 MiB FASTAs differing by ONE base in the middle (byte ~16.5 MiB) with identical length & .fai!
    fa1 = tmp_path / "big1.fa"
    fa2 = tmp_path / "big2.fa"
    line = ("A" * 80 + "\n").encode("ascii")  # 81 bytes
    total_lines = 430_000  # ~34.8 MiB (> 32 MiB threshold!)
    mid = total_lines // 2
    header = b">chr1\n"
    chunk_half = line * mid
    chunk_rest = line * (total_lines - mid - 1)
    mut_line = (b"A" * 40 + b"C" + b"A" * 39 + b"\n")

    fa1.write_bytes(header + chunk_half + line + chunk_rest)
    fa2.write_bytes(header + chunk_half + mut_line + chunk_rest)
    fai_text = f"chr1\t{total_lines * 80}\t{len(header)}\t80\t81\n"
    Path(f"{fa1}.fai").write_text(fai_text, encoding="utf-8")
    Path(f"{fa2}.fai").write_text(fai_text, encoding="utf-8")

    d1 = fasta_sequence_digest(str(fa1))
    d2 = fasta_sequence_digest(str(fa2))
    assert d1 and d2 and d1 != d2

    # 2) Strict import refuses local FASTA without sequence_digest AND collection with wrong/missing digest!
    small1 = _mini_fasta(tmp_path / "s1.fa", "chr19", "ACGT" * 100)
    small2 = _mini_fasta(tmp_path / "s2.fa", "chr20", "TGCA" * 100)
    ws = BrowserState(None)
    ws.add_dataset("keep", str(DEMO_BAM))
    gen_before = workspace_generation(ws)

    no_digest_local = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 0, "end": 200},
        "datasets": [],
        "reference": {"fasta_path": str(small1)},
        "frontend": {},
    }
    with pytest.raises(CheckpointRefusalError) as exc_local:
        import_session_for_request(
            ws,
            SessionImportRequest(session=no_digest_local, strict_reference_identity=True),
        )
    assert "sequence digest" in json.dumps(exc_local.value.details).lower()
    assert workspace_generation(ws) == gen_before
    assert "keep" in ws.datasets

    pairs = [{"fasta": str(small1), "annotation": None}, {"fasta": str(small2), "annotation": None}]
    bad_pair_sess = {
        "version": "2.0",
        "viewport": {"chrom": "chr19", "start": 0, "end": 200},
        "datasets": [],
        "reference": {"pairs": pairs, "sequence_digest": "0" * 64},
        "frontend": {},
    }
    with pytest.raises(CheckpointRefusalError) as exc_pairs:
        import_session_for_request(
            ws,
            SessionImportRequest(session=bad_pair_sess, strict_reference_identity=True),
        )
    assert "sequence digest" in json.dumps(exc_pairs.value.details).lower()
    assert workspace_generation(ws) == gen_before

    # Valid collection digest succeeds!
    good_pair_sess = copy.deepcopy(bad_pair_sess)
    good_pair_sess["reference"]["sequence_digest"] = fasta_collection_sequence_digest(pairs)
    res_ok = import_session_for_request(
        ws,
        SessionImportRequest(session=good_pair_sess, strict_reference_identity=True),
    )
    assert res_ok["success"] is True


# ---------------------------------------------------------------------------
# R16-H09: Same-generation supersession for GTF & recent-genome opening
# ---------------------------------------------------------------------------

def test_r16_h09_same_generation_gtf_and_recent_genome_supersession_prevent_mixed_state(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("HOME", str(tmp_path / "home_h09"))
    fa_a = _mini_fasta(tmp_path / "fa_a.fa", "chr19", "ACGT" * 200)
    fa_b = _mini_fasta(tmp_path / "fa_b.fa", "chr19", "TTTT" * 200)
    gtf_old = _mini_gtf(tmp_path / "old.gtf", "chr19", "OLD_GENE")
    gtf_new = _mini_gtf(tmp_path / "new.gtf", "chr19", "NEW_GENE")

    with state_client(standalone_app, {}) as (client, ws):
        assert client.post("/api/load_fasta", params={"path": str(fa_a)}).status_code == 200

        # 1) Competing GTF loads: pause old.gtf while new.gtf completes -> old.gtf MUST fail 409!
        old_entered = threading.Event()
        release_old = threading.Event()
        real_load_gtf = ga_mod.load_gtf

        def _paused_gtf(path, *a, **kw):
            if str(path) == str(gtf_old):
                old_entered.set()
                release_old.wait(timeout=5.0)
            return real_load_gtf(path, *a, **kw)

        old_resp: list = []
        with patch.object(ga_mod, "load_gtf", side_effect=_paused_gtf):
            t_old = threading.Thread(
                target=lambda: old_resp.append(client.post("/api/load_gtf", params={"path": str(gtf_old)})),
            )
            t_old.start()
            assert old_entered.wait(timeout=5.0)
            r_new = client.post("/api/load_gtf", params={"path": str(gtf_new)})
            assert r_new.status_code == 200 and r_new.json()["success"] is True
            release_old.set()
            t_old.join(timeout=5.0)

        assert old_resp and old_resp[0].status_code == 409
        assert ws.gtf_path == str(gtf_new)

        # 2) Recent-genome open A (FASTA A already loaded, parsing GTF A) raced by FASTA B load:
        #    Recent-open A MUST fail 409 and NEVER pair GTF A onto FASTA B!
        ws.gtf_data = None
        ws.gtf_path = None
        recent_entry = {"key": "local:A", "kind": "local", "fasta": str(fa_a), "gtf": str(gtf_old)}
        rec_entered = threading.Event()
        release_rec = threading.Event()

        def _paused_recent_gtf(path, *a, **kw):
            if str(path) == str(gtf_old):
                rec_entered.set()
                release_rec.wait(timeout=5.0)
            return real_load_gtf(path, *a, **kw)

        rec_resp: list = []
        with patch.object(rg_mod, "find", return_value=recent_entry), \
             patch.object(ga_mod, "load_gtf", side_effect=_paused_recent_gtf):
            t_rec = threading.Thread(
                target=lambda: rec_resp.append(
                    client.post("/api/recent_genomes/open", json={"key": "local:A"}),
                ),
            )
            t_rec.start()
            assert rec_entered.wait(timeout=5.0)
            r_b = client.post("/api/load_fasta", params={"path": str(fa_b)})
            assert r_b.status_code == 200 and r_b.json()["success"] is True
            release_rec.set()
            t_rec.join(timeout=5.0)

        assert rec_resp and rec_resp[0].status_code == 409
        assert ws.fasta_path == str(fa_b)
        assert ws.gtf_path != str(gtf_old)


# ---------------------------------------------------------------------------
# R16-H10: Cross-namespace panel.id/stateKey collision & read-scope lookup
# ---------------------------------------------------------------------------

def test_r16_h10_cross_namespace_panel_id_collision_swapped_scope_and_read_scope_lookup(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    ws = BrowserState(None)
    ws.add_dataset("d1", str(DEMO_BAM))
    ws.add_dataset("d2", str(DEMO_BAM))

    # 1) Cross-namespace collision: panel1.id=="d2" collides with panel2.stateKey=="d2"!
    colliding_panels = [
        {"id": "d2", "contentType": "dataset", "datasetId": "d1", "stateKey": "d1"},
        {"id": "p2", "contentType": "dataset", "datasetId": "d2", "stateKey": "d2"},
    ]
    with pytest.raises(CheckpointRefusalError):
        create_checkpoint(
            ws,
            name="Colliding",
            frontend_state={"panels": colliding_panels},
            panel_read_scopes={
                "d1": {"panel_id": "d2", "dataset_id": "d1", "displayed_ids": ["r0"]},
                "d2": {"panel_id": "p2", "dataset_id": "d2", "displayed_ids": ["r1"]},
            },
        )

    # 2) Swapped embedded panel_id rejected at capture & preflight!
    clean_panels = [
        {"id": "p1", "contentType": "dataset", "datasetId": "d1", "stateKey": "d1"},
        {"id": "p2", "contentType": "dataset", "datasetId": "d2", "stateKey": "d2"},
    ]
    with pytest.raises(CheckpointRefusalError):
        create_checkpoint(
            ws,
            name="Swapped",
            frontend_state={"panels": clean_panels},
            panel_read_scopes={
                "d1": {"panel_id": "p2", "dataset_id": "d1", "displayed_ids": ["r0"]},
                "d2": {"panel_id": "p1", "dataset_id": "d2", "displayed_ids": ["r1"]},
            },
        )

    # 3) Clean panels capture & resolve strictly by panel_id!
    ok = create_checkpoint(
        ws,
        name="CleanPanels",
        frontend_state={"panels": clean_panels},
        panel_read_scopes={
            "d1": {"panel_id": "p1", "dataset_id": "d1", "displayed_ids": ["r0"]},
            "d2": {"panel_id": "p2", "dataset_id": "d2", "displayed_ids": ["r1"]},
        },
    )
    assert ok["success"] is True
    cid = ok["checkpoint"]["id"]
    s1 = get_checkpoint_read_scope(ws, cid, panel_id="p1")
    s2 = get_checkpoint_read_scope(ws, cid, panel_id="p2")
    assert s1["panel_id"] == "p1" and s1["scope"]["dataset_id"] == "d1" and s1["scope"]["displayed_ids"] == ["r0"]
    assert s2["panel_id"] == "p2" and s2["scope"]["dataset_id"] == "d2" and s2["scope"]["displayed_ids"] == ["r1"]


# ---------------------------------------------------------------------------
# R16-M01: Fresh-project rollback fsyncs object shard dirs BEFORE unlinking empty manifest
# ---------------------------------------------------------------------------

def test_r16_m01_fresh_project_rollback_syncs_object_shards_before_unlinking_initial_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")

    # 1) Observe ordering: shard _fsync_dir happens strictly BEFORE manifest.json unlink!
    pid1 = new_project_id()
    store1 = CheckpointStore(pid1, root_dir=root)
    events: list[tuple[str, str]] = []
    real_fsync_dir = cs_mod._fsync_dir
    real_unlink = os.unlink

    def _spy_fsync(path):
        events.append(("fsync", str(path)))
        return real_fsync_dir(path)

    def _spy_unlink(path, *a, **kw):
        events.append(("unlink", str(path)))
        return real_unlink(path, *a, **kw)

    tiny_limits = {
        "max_manual_checkpoints": 50,
        "max_auto_checkpoints": 10,
        "auto_retention_days": 14,
        "max_project_bytes": 10,
    }
    p = _make_payload("big" * 50)
    with patch.object(cs_mod, "_fsync_dir", side_effect=_spy_fsync), \
         patch.object(cs_mod.os, "unlink", side_effect=_spy_unlink), \
         patch.object(CheckpointStore, "_effective_limits", return_value=tiny_limits):
        with pytest.raises(CheckpointRefusalError) as exc:
            store1.save_checkpoint(
                name="OverQuota", kind="manual", payload=p,
                summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
                created_at=datetime.now(timezone.utc).isoformat(),
            )
    assert exc.value.code == "project_storage_quota_exceeded"
    manifest_unlinks = [i for i, (ev, path) in enumerate(events) if ev == "unlink" and path.endswith("manifest.json")]
    shard_fsyncs = [i for i, (ev, path) in enumerate(events) if ev == "fsync" and "/objects/" in path]
    assert manifest_unlinks and shard_fsyncs
    assert max(shard_fsyncs) < min(manifest_unlinks)

    # 2) If shard _fsync_dir fails during fresh recovery rollback, valid empty manifest.json is RETAINED!
    pid2 = new_project_id()
    store2 = CheckpointStore(pid2, root_dir=root)
    unlinked_obj = [False]

    def _spy_unlink2(path, *a, **kw):
        if "/objects/" in str(path):
            unlinked_obj[0] = True
        return real_unlink(path, *a, **kw)

    def _fail_shard_fsync(path):
        if unlinked_obj[0] and "/objects/" in str(path):
            raise OSError(errno.EIO, "shard fsync failed during rollback")
        return real_fsync_dir(path)

    with patch.object(cs_mod.os, "unlink", side_effect=_spy_unlink2), \
         patch.object(cs_mod, "_fsync_dir", side_effect=_fail_shard_fsync), \
         patch.object(CheckpointStore, "_effective_limits", return_value=tiny_limits):
        with pytest.raises(CheckpointRefusalError):
            store2.save_recovery(
                payload=p,
                summary=build_checkpoint_summary(p["session"], {}, capture_mode="headless"),
                updated_at=datetime.now(timezone.utc).isoformat(),
            )
    assert os.path.isfile(store2.manifest_path)
    assert CheckpointStore(pid2, root_dir=root).list_records() == []


# ---------------------------------------------------------------------------
# R16-M02: Panel export & checkpoint capture obey Rank 1->2->3 & zero disk I/O under locks
# ---------------------------------------------------------------------------

def test_r16_m02_panel_export_and_checkpoint_capture_respect_lock_order_and_zero_disk_io_under_locks(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    from plugins.packs import load_packs
    from lab.services import accessibility_workflow as aw_mod
    from services.scan import registry as scan_reg

    packs = load_packs()
    assert any(p.name == "lab" for p in packs), "Lab pack must be loaded to test accessibility export hook"

    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    fa_panel = _mini_fasta(tmp_path / "panel_ref.fa", "chr19", "ACGT" * 200)
    pg_mod.attach(ws, ["demo"], fasta_path=str(fa_panel))
    panel_key = pg_mod.assignments(ws)["demo"]
    panel_view = pg_mod.genome_view(ws, panel_key)

    # Populate completed accessibility job with _manifest=None and real manifest.json on disk!
    acc_dir = tmp_path / "acc_art"
    acc_dir.mkdir()
    (acc_dir / "manifest.json").write_text('{"engine":"test-nfr"}', encoding="utf-8")
    acc_jobs, acc_lock = aw_mod._session(ws)
    acc_jobs["acc-1"] = {
        "job_id": "acc-1",
        "status": "complete",
        "finished_at": 100.0,
        "artifact_dir": str(acc_dir),
        "request": {"chrom": "chr19", "start": 1000, "end": 2000, "dataset_ids": ["demo"]},
        "result": {"nfrs": [], "molecules": {}},
        "_manifest": None,
        "_snapshot": cw_mod._snapshot(ws, ["demo"]),
    }

    # Populate completed lattice recaller consensus job with uncached _scored_units and real molecules.tsv.gz!
    cons_dir = tmp_path / "cons_art"
    cons_dir.mkdir()
    with gzip.open(cons_dir / "molecules.tsv.gz", "wt", encoding="utf-8") as fh:
        fh.write("dataset\tunit_id\tclass\n")
    cons_jobs, cons_lock = cw_mod._session(ws)
    ws.consensus_workflow_active = "cons-1"
    cons_jobs["cons-1"] = {
        "job_id": "cons-1",
        "status": "complete",
        "finished_at": 100.0,
        "artifact_dir": str(cons_dir),
        "request": {"chrom": "chr19", "start": 1000, "end": 2000, "dataset_ids": ["demo"]},
        "result": {
            "mode": cw_mod.RECALLER_MODE,
            "final_stage": "s1",
            "datasets": ["demo"],
            "stage_results": {"s1": {"rows": []}},
        },
        "_snapshot": cw_mod._snapshot(ws, ["demo"]),
    }

    ws_lock = state_lock(ws)
    ref_lock = reference_lock(panel_view)
    assert ref_lock is not ws_lock

    held = {"ws": 0, "ref": 0}
    violations: list[str] = []

    class _TrackedLock:
        def __init__(self, inner, tag):
            self._inner = inner
            self._tag = tag

        def acquire(self, *a, **kw):
            ok = self._inner.acquire(*a, **kw)
            if ok:
                held[self._tag] += 1
            return ok

        def release(self):
            held[self._tag] = max(0, held[self._tag] - 1)
            return self._inner.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *exc):
            self.release()
            return False

    class _Rank2SpyLock:
        def __init__(self, inner, name):
            self._inner = inner
            self._name = name

        def __enter__(self):
            if held["ref"] > 0:
                violations.append(f"rank2:{self._name}_under_ref_lock")
            self._inner.acquire()
            return self

        def __exit__(self, *exc):
            self._inner.release()
            return False

    ws.accessibility_lock = _Rank2SpyLock(acc_lock, "accessibility")
    ws.consensus_workflow_lock = _Rank2SpyLock(cons_lock, "consensus")
    orig_list_scans = scan_reg.list_scans

    def _spy_list_scans(st):
        if held["ref"] > 0:
            violations.append("rank2:scan_registry_under_ref_lock")
        return orig_list_scans(st)

    real_is_file = Path.is_file
    real_read_text = Path.read_text

    def _spy_is_file(self_p):
        if (held["ws"] > 0 or held["ref"] > 0) and self_p.name in ("manifest.json", "molecules.tsv.gz"):
            violations.append(f"io:is_file({self_p.name})_under_lock")
        return real_is_file(self_p)

    def _spy_read_text(self_p, *a, **kw):
        if (held["ws"] > 0 or held["ref"] > 0) and self_p.name in ("manifest.json", "molecules.tsv.gz"):
            violations.append(f"io:read_text({self_p.name})_under_lock")
        return real_read_text(self_p, *a, **kw)

    tracked_ws = _TrackedLock(ws_lock, "ws")
    tracked_ref = _TrackedLock(ref_lock, "ref")

    def _tracked_state_lock(st):
        return tracked_ws if state_lock(st) is ws_lock else state_lock(st)

    def _tracked_ref_lock(st):
        rl = reference_lock(st)
        if rl is ref_lock:
            return tracked_ref
        if rl is ws_lock:
            return tracked_ws
        return rl

    with patch("services.genome_loading.state_lock", side_effect=_tracked_state_lock), \
         patch("services.genome_loading.reference_lock", side_effect=_tracked_ref_lock), \
         patch.object(scan_reg, "list_scans", side_effect=_spy_list_scans), \
         patch.object(Path, "is_file", _spy_is_file), \
         patch.object(Path, "read_text", _spy_read_text):
        exported = build_session_export_for_request(
            panel_view,
            SessionExportRequest(chrom="chr19", start=1000, end=2000, frontend_state={"v": 1}),
        )["session"]
        # Clear synthetic stub consensus job before testing checkpoint & recovery capture (accessibility + scans stay active!)
        cons_jobs.clear()
        ws.consensus_workflow_active = None
        cp_res = create_checkpoint(ws, name="NoIoUnderLock", frontend_state={"v": 1})
        rec_res = save_recovery_snapshot(ws, frontend_state={"v": 1})

    assert violations == [], f"Lock-order or disk-I/O-under-lock violations: {violations}"
    assert exported.get("accessibility_runs", {}).get("runs")
    assert exported.get("consensus_runs", {}).get("runs")
    assert "accessibility_runs" in exported.get("packs", {}).get("lab", {}).get("parts", [])
    assert cp_res["success"] is True and rec_res["success"] is True


# ---------------------------------------------------------------------------
# R16-M03: Heartbeat timeout never returns stale dataset key; status revalidates after digest
# ---------------------------------------------------------------------------

def test_r16_m03_heartbeat_timeout_never_mixes_old_dataset_key_and_status_revalidates_after_digest(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    import routers.utility as util_mod
    import services.session_files as sf_mod

    fa1 = _mini_fasta(tmp_path / "st1.fa", "chr19", "ACGT" * 200)
    fa2 = _mini_fasta(tmp_path / "st2.fa", "chr19", "TGCA" * 200)

    with state_client(standalone_app, {"ds1": str(DEMO_BAM)}) as (client, ws):
        # 1) Warm heartbeat cache at gen 1, then replace dataset + bump gen to 2, delay datasets_key 390ms
        hb1 = client.post("/api/tabs/heartbeat", params={"tab": "t-m03"}).json()
        assert hb1["workspace_generation"] == 1
        key_gen1 = hb1["datasets"]
        assert key_gen1

        ws.remove_dataset("ds1")
        ws.add_dataset("ds2", str(DEMO_BAM))
        bump_workspace_generation(ws)
        util_mod._REVISIONS.clear()

        real_ds_key = util_mod.datasets_key

        def _slow_ds_key(st):
            time.sleep(0.39)
            return real_ds_key(st)

        with patch.object(util_mod, "datasets_key", side_effect=_slow_ds_key):
            hb2 = client.post("/api/tabs/heartbeat", params={"tab": "t-m03"}).json()
        assert hb2["workspace_generation"] == 2
        assert hb2["datasets"] is None
        assert hb2.get("datasets_timed_out") is True
        assert hb2["datasets"] != key_gen1

        # 2) GET /api/status revalidates after off-lock fasta_sequence_digest!
        assert client.post("/api/load_fasta", params={"path": str(fa1)}).status_code == 200
        d2_expected = fasta_sequence_digest(str(fa2))
        gen_before_status = workspace_generation(ws)
        switched = [False]
        real_digest = sf_mod.fasta_sequence_digest

        def _switch_during_digest(path):
            out = real_digest(path)
            if not switched[0] and str(path) == str(fa1):
                switched[0] = True
                staged, err = ws.stage_fasta_off_lock(str(fa2))
                assert err is None
                with state_lock(ws):
                    old = ws.install_staged_fasta_locked(staged)
                    bump_workspace_generation(ws)
                if old is not None:
                    old.close()
            return out

        with patch.object(sf_mod, "fasta_sequence_digest", side_effect=_switch_during_digest):
            st_resp = client.get("/api/status", params={"initial_position": "false"}).json()
        assert switched[0] is True
        assert st_resp["workspace_generation"] == gen_before_status + 1
        assert st_resp["fasta_path"] == str(fa2)
        assert st_resp["reference_sequence_digest"] == d2_expected


# ---------------------------------------------------------------------------
# R16-M04: Protection-token continuation rejects intervening edits, wrong genome & wrong phase
# ---------------------------------------------------------------------------

def test_r16_m04_protection_token_continuation_rejects_intervening_edits_and_wrong_genome_or_phase(
    standalone_app, tmp_path, monkeypatch,
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    import routers.genome as genome_router
    import services.session_files as sf_mod

    fa = _mini_fasta(tmp_path / "dm6_sim.fa", "chr19", "ACGT" * 200)

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, ws):
        # Case A: Unrelated track mutation during off-lock digest calculation after phase-1 install
        #         MUST prevent token rebinding so confirmed retry fails 409 and never runs loader twice!
        cap = create_checkpoint(
            ws,
            name="AutoRef",
            kind="automatic",
            reason="before_reference_change",
            frontend_state={"v": 1},
        )
        tok = cap["protection_token"]
        pid = workspace_project_id(ws)
        loader_calls = [0]

        def _phase_loader(state, gid, info, **kw):
            loader_calls[0] += 1
            if loader_calls[0] == 1:
                with state_lock(state):
                    state.current_genome = gid
                    state.fasta_path = str(fa)
                    bump_workspace_mutation_rev(state)
                return {
                    "success": True,
                    "genome_id": gid,
                    "fasta_loaded": True,
                    "fasta_path": str(fa),
                    "gtf_loaded": False,
                    "needs_confirmation": True,
                    "download": {"kind": "confirm", "url": "https://example.test/dm6.gtf", "bytes": 999999999, "threshold": 100},
                }
            return {"success": True, "genome_id": gid, "fasta_loaded": True, "fasta_path": str(fa), "gtf_loaded": True}

        real_digest = sf_mod.fasta_sequence_digest

        def _mutate_during_digest(path):
            with state_lock(ws):
                ws.orthogonal_tracks.append({"id": "sneaky", "label": "Sneaky", "path": "/tmp/sneaky.bw"})
                bump_workspace_mutation_rev(ws)
            return real_digest(path)

        headers = {"X-FiberBrowser-Project-Id": pid, "X-FiberBrowser-Protection-Token": tok}
        with patch.object(genome_router, "load_genome_blocking", side_effect=_phase_loader), \
             patch.object(sf_mod, "fasta_sequence_digest", side_effect=_mutate_during_digest):
            r1 = client.post("/api/load_genome", params={"genome_id": "dm6", "confirm_large": "false"}, headers=headers)
            assert r1.status_code == 200 and r1.json().get("needs_confirmation") is True
            r2 = client.post("/api/load_genome", params={"genome_id": "dm6", "confirm_large": "true"}, headers=headers)
            assert r2.status_code == 409
            assert loader_calls[0] == 1

        # Case B: Clean phase-1 rebinds strictly to genome_id="dm6" + confirm_large=true!
        ws.orthogonal_tracks.clear()
        cap2 = create_checkpoint(
            ws,
            name="AutoRef2",
            kind="automatic",
            reason="before_reference_change",
            frontend_state={"v": 2},
        )
        tok2 = cap2["protection_token"]
        headers2 = {"X-FiberBrowser-Project-Id": pid, "X-FiberBrowser-Protection-Token": tok2}
        loader_calls[0] = 0
        with patch.object(genome_router, "load_genome_blocking", side_effect=_phase_loader):
            r_p1 = client.post("/api/load_genome", params={"genome_id": "dm6", "confirm_large": "false"}, headers=headers2)
            assert r_p1.status_code == 200 and r_p1.json().get("needs_confirmation") is True
            # Wrong genome (hg38) -> 409!
            r_wrong_g = client.post("/api/load_genome", params={"genome_id": "hg38", "confirm_large": "true"}, headers=headers2)
            assert r_wrong_g.status_code == 409
            # Wrong phase (confirm_large=false) -> 409!
            r_wrong_p = client.post("/api/load_genome", params={"genome_id": "dm6", "confirm_large": "false"}, headers=headers2)
            assert r_wrong_p.status_code == 409
            assert loader_calls[0] == 1
            # Exact matching genome + confirm_large=true -> 200!
            r_ok = client.post("/api/load_genome", params={"genome_id": "dm6", "confirm_large": "true"}, headers=headers2)
            assert r_ok.status_code == 200 and r_ok.json().get("gtf_loaded") is True
            assert loader_calls[0] == 2


# ---------------------------------------------------------------------------
# R16-M05: Supplemental sequence fetch detects mid-call replacement
# ---------------------------------------------------------------------------

def test_r16_m05_supplemental_sequence_fetch_detects_mid_call_replacement(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    import routers.genome as genome_router

    with state_client(standalone_app, {}) as (client, ws):
        ws.plasmid_sequences = {"pTest": "ACGTACGT"}
        ws.plasmid_metadata = {"pTest": {"size": 8, "circular": False}}
        real_resp = genome_router._sequence_response_from_string

        def _replace_mid_call(seq, **kw):
            out = real_resp(seq, **kw)
            with state_lock(ws):
                ws.plasmid_sequences = {"pTest": "GGGGGGGG"}
                bump_workspace_generation(ws)
            return out

        with patch.object(genome_router, "_sequence_response_from_string", side_effect=_replace_mid_call):
            resp = client.get("/api/sequence", params={"chrom": "pTest", "start": 0, "end": 4})
        assert resp.status_code == 409


# ---------------------------------------------------------------------------
# R16-M06: POST /api/recent_genomes/open runs find(key) off asyncio event loop
# ---------------------------------------------------------------------------

def test_r16_m06_recent_genomes_open_runs_find_off_event_loop(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("HOME", str(tmp_path / "home_m06"))

    observed: dict[str, object] = {}

    async def _probe(auth_headers: dict[str, str]):
        loop_thread = threading.current_thread().ident

        def _slow_find(key):
            observed["find_thread"] = threading.current_thread().ident
            time.sleep(0.18)
            return None

        transport = httpx.ASGITransport(app=standalone_app)
        hdrs = {**auth_headers, "Origin": "http://127.0.0.1"}
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1", headers=hdrs) as ac:
            with patch.object(rg_mod, "find", side_effect=_slow_find):
                req_task = asyncio.create_task(ac.post("/api/recent_genomes/open", json={"key": "missing"}))
                await asyncio.sleep(0.01)
                t0 = time.monotonic()
                await asyncio.sleep(0.01)
                timer_elapsed = time.monotonic() - t0
                resp = await req_task
        return loop_thread, timer_elapsed, resp

    with state_client(standalone_app, {}) as (client, _ws):
        loop_tid, timer_elapsed, resp = asyncio.run(_probe(dict(client.headers)))
    assert resp.status_code == 200 and resp.json()["success"] is False
    assert observed.get("find_thread") is not None
    assert observed["find_thread"] != loop_tid
    assert timer_elapsed < 0.08, f"Event-loop 10ms timer stalled for {timer_elapsed:.3f}s"


# ---------------------------------------------------------------------------
# R16-L01: Malformed list/dict capture_mode produces typed CheckpointRefusalError
# ---------------------------------------------------------------------------

def test_r16_l01_malformed_capture_mode_containers_return_typed_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    ws = BrowserState(None)

    # Also verify v3 bundle import with list/dict capture_mode produces typed corrupt_checkpoint (never TypeError)!
    ws_exp = BrowserState(None)
    ws_exp.add_dataset("demo", str(DEMO_BAM))
    create_checkpoint(ws_exp, name="Good", frontend_state={"v": 1})
    bundle = build_session_export_for_request(
        ws_exp,
        SessionExportRequest(chrom="chr19", start=1000, end=5000, frontend_state={"v": 1}, include_checkpoints=True),
    )["session"]

    for bad_mode in (["browser"], {"mode": "browser"}):
        p = _make_payload("badmode", capture_mode=bad_mode)
        with pytest.raises(CheckpointRefusalError) as exc_pre:
            check_restore_preflight(ws, p)
        assert exc_pre.value.code == "corrupt_checkpoint"

        bad_bundle = copy.deepcopy(bundle)
        bad_bundle["checkpoints"]["entries"][0]["summary"]["capture_mode"] = bad_mode
        ws_imp = BrowserState(None)
        with pytest.raises(CheckpointRefusalError) as exc_imp:
            import_session_for_request(ws_imp, SessionImportRequest(session=bad_bundle, import_checkpoints=True))
        assert exc_imp.value.code == "corrupt_checkpoint"


# ---------------------------------------------------------------------------
# R16-L02: list_projects() excludes unpublished staged branch records from counts
# ---------------------------------------------------------------------------

def test_r16_l02_list_projects_excludes_unpublished_branch_records(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    root = str(tmp_path / "projects")
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    c1 = create_checkpoint(ws, name="C1", frontend_state={"v": 1})["checkpoint"]
    create_checkpoint(ws, name="C2", frontend_state={"v": 2})
    pid = workspace_project_id(ws)

    observed_counts: dict[str, int] = {}
    orig_pub = CheckpointStore.publish_checkpoint_visible

    def _spy_counts(self, cid, *a, **kw):
        projs = {p["project_id"]: p for p in list_projects(root_dir=root)}
        observed_counts["checkpoint_count"] = projs[pid]["checkpoint_count"]
        observed_counts["manual_count"] = projs[pid]["manual_count"]
        observed_counts["list_records"] = len(self.list_records())
        return orig_pub(self, cid, *a, **kw)

    with patch.object(CheckpointStore, "publish_checkpoint_visible", _spy_counts):
        br = branch_checkpoint(ws, c1["id"], name="C3")
    assert br["success"] is True
    assert observed_counts == {"checkpoint_count": 2, "manual_count": 2, "list_records": 2}
    projs_after = {p["project_id"]: p for p in list_projects(root_dir=root)}
    assert projs_after[pid]["checkpoint_count"] == 3
    assert projs_after[pid]["manual_count"] == 3
