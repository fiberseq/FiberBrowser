"""Round 18 adversarial, fault-injection, concurrency & positive-control audit-hook regressions
covering ALL 12 Review R18 findings: R18-H01..R18-H08, R18-M01..R18-M02, R18-L01.
"""
from __future__ import annotations

import asyncio
import copy
import errno
import json
import os
import shutil
import subprocess
import sys
import threading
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
from services import motifs as motifs_mod
from services import panel_genomes as pg_mod
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    _compute_cluster_model_digest_py,
    _compute_read_policy_key_py,
    _compute_refill_scope_digest_py,
    _compute_shown_quality_key_py,
    canonical_json_bytes,
    check_restore_preflight,
    compute_payload_content_digest,
    validate_frontend_state_types,
)
from services.checkpoint_store import CheckpointStore, new_project_id
from services.checkpoints import (
    branch_checkpoint,
    create_checkpoint,
    get_checkpoint_read_scope,
    restore_checkpoint,
)
from services.session_files import fasta_sequence_digest
from services.sessions_endpoint import (
    build_session_export_for_request,
    import_session_for_request,
)
from services.workspace_generation import (
    bump_workspace_generation,
    current_manifest_revision,
    current_project_revision,
    set_workspace_project_id,
    workspace_generation,
    workspace_mutation_rev,
    workspace_reference_rev,
)
from state.browser_state import BrowserState


def _make_refill_frontend_r18(*, dataset_id: str = "demo", chrom: str = "chr19", start: int = 1000, end: int = 5000) -> dict:
    rules = [
        {
            "autoName": "Wide nuc",
            "enabled": True,
            "id": "r1",
            "name": "Wide nuc",
            "nameEdited": False,
            "scope": {
                "geneId": None,
                "geneName": None,
                "genePart": "full",
                "kind": "selectedPeaks",
                "peakLevelMax": None,
                "peakLevelMin": None,
                "region": None,
                "regionLabel": None,
                "transcriptId": None,
                "transcriptName": None,
            },
            "terms": [],
        }
    ]
    fe: dict = {
        "chrom": chrom,
        "start": start,
        "end": end,
        "panels": [{"id": "p1", "contentType": "dataset", "datasetId": dataset_id, "stateKey": dataset_id}],
        "activeColormap": {
            "name": "Default",
            "rules": [],
            "qualityFilters": [{"layer": "fire", "qualityName": "aq", "minValue": 230, "enabled": True}],
        },
        "minFootprints": 5,
        "minFpQuality": 0,
        "spanningOnly": False,
        "showDuplicateReads": False,
        "showQcFailReads": False,
        "hideTerminalGaps": True,
        "terminalGapThreshold": 500,
        "signalFilters": {
            "hideBackground": False,
            "excludeUnscored": False,
            "requireDetectable": False,
            "requireStructure": False,
        },
        "clusterRefill": True,
        "clusterRefillMaxDistance": 0.5,
        "clusterAssignments": {dataset_id: {"r1": 0, "r2": 1}},
        "clusterFocus": {dataset_id: [0]},
        "clusterPatterns": {"0": [1, 0], "1": [0, 1]},
        "clusterPeakRegions": [{"chrom": chrom, "start": start + 100, "end": start + 300}],
        "clusterModelSignature": "sig-r18",
        "clusterModelLabelSpace": "default",
        "clusterLabelSpace": {dataset_id: "default"},
        "clusterFeatureRules": rules,
    }
    fe["savedClusterRefills"] = {
        dataset_id: {
            "stateKey": dataset_id,
            "datasetId": dataset_id,
            "chrom": chrom,
            "start": start,
            "end": end,
            "modelDigest": _compute_cluster_model_digest_py(fe),
            "scopeDigest": _compute_refill_scope_digest_py(fe, dataset_id, dataset_id),
            "readPolicyKey": _compute_read_policy_key_py(fe, has_signal_tags=False),
            "qualityFiltersKey": _compute_shown_quality_key_py(fe),
            "clusterFeatureRulesJson": canonical_json_bytes(rules).decode("utf-8"),
            "maxDistance": 0.5,
            "workingReadIds": [],
            "addedAssignments": {},
            "counts": {},
            "total": 0,
            "added": 0,
            "labelSpace": "default",
        }
    }
    return fe


# ---------------------------------------------------------------------------
# R18-H01: Synchronized declaration request during publication + detached _dataset_generations + main-genome attach rev
# ---------------------------------------------------------------------------

def test_r18_h01_publication_admitted_declaration_rejected_and_alias_preserved(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, ws):
        pid = new_project_id()
        set_workspace_project_id(ws, pid)

        base = create_checkpoint(ws, name="Base", kind="manual", frontend_state={"v": 1})
        assert base["success"]
        base_id = base["checkpoint"]["id"]

        # Hold a direct reference alias to preexisting _dataset_generations BEFORE branch reveal fails!
        ws._dataset_generations = {"demo": 7}
        ds_gens_alias = ws._dataset_generations
        gen_before = workspace_generation(ws)

        # Synchronize a genome_declarations HTTP request: admitted at middleware under gen 1,
        # paused right BEFORE acquiring state_lock in restore_declarations, resumed DURING publication!
        decl_admitted = threading.Event()
        allow_decl_resume = threading.Event()
        entered_pub = threading.Event()
        allow_pub_fail = threading.Event()

        orig_restore_decl = motifs_mod.restore_declarations

        def _paused_restore_decl(st, raw):
            decl_admitted.set()
            assert allow_decl_resume.wait(timeout=10.0)
            return orig_restore_decl(st, raw)

        def _failing_unhide(self, *args, **kwargs):
            entered_pub.set()
            assert allow_pub_fail.wait(timeout=10.0)
            raise CheckpointRefusalError("storage_io_error", "Injected reveal EIO", status_code=503)

        decl_resp: dict = {}
        branch_errs: list[BaseException] = []

        def _run_decl():
            r = client.post(
                "/api/reference/genome_declarations",
                json={"declarations": [{"fasta_path": "/tmp/custom.fa", "genome": "hg38"}]},
                headers={"X-FiberBrowser-Workspace-Generation": str(gen_before)},
            )
            decl_resp["status"] = r.status_code
            decl_resp["body"] = r.json()

        def _run_branch():
            try:
                branch_checkpoint(ws, base_id, name="FailReveal")
            except BaseException as exc:
                branch_errs.append(exc)

        with patch.object(motifs_mod, "restore_declarations", _paused_restore_decl), patch.object(
            CheckpointStore, "unhide_checkpoint", _failing_unhide
        ):
            t_decl = threading.Thread(target=_run_decl)
            t_decl.start()
            assert decl_admitted.wait(timeout=10.0)

            t_br = threading.Thread(target=_run_branch)
            t_br.start()
            assert entered_pub.wait(timeout=10.0)

            # Resume admitted request while publication is active: MUST be refused with HTTP 409!
            allow_decl_resume.set()
            t_decl.join(timeout=10.0)

            allow_pub_fail.set()
            t_br.join(timeout=10.0)

        assert decl_resp["status"] == 409, f"Expected 409 refusal during publication, got {decl_resp}"
        assert decl_resp["body"].get("code") in ("publication_in_progress", "workspace_replaced")
        assert len(branch_errs) == 1 and isinstance(branch_errs[0], CheckpointRefusalError)

        # Rollback preserved generation, declaration absence, AND original _dataset_generations alias!
        assert workspace_generation(ws) == gen_before
        assert ds_gens_alias["demo"] == 7
        assert ws._dataset_generations["demo"] == 7
        assert not (getattr(ws, "genome_declarations", None) or {})


def test_r18_h01_panel_genomes_attach_main_genome_bumps_revisions(tmp_path):
    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    ws.current_genome = "hg38"
    pg_mod.assignments(ws)["demo"] = "fasta:custom_panel"
    ref_before = workspace_reference_rev(ws)
    mut_before = workspace_mutation_rev(ws)

    key, followed_main = pg_mod._attach_locked(
        ws,
        ["demo"],
        genome_id="hg38",
        fasta_path=None,
        gtf_path=None,
        contigs=False,
        key_hint=None,
    )
    assert key is None and followed_main is True
    assert "demo" not in pg_mod.assignments(ws)
    assert workspace_reference_rev(ws) > ref_before
    assert workspace_mutation_rev(ws) > mut_before


# ---------------------------------------------------------------------------
# R18-H02: Missing .activating_branches directory MUST NOT bypass malformed activation_pending check
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_flag", [1, "true", None])
def test_r18_h02_missing_marker_dir_still_refuses_malformed_activation_pending(tmp_path, monkeypatch, bad_flag):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws, pid)

    parent = create_checkpoint(ws, name="P", kind="manual", frontend_state={"v": 1})
    assert parent["success"]
    store = CheckpointStore(pid)

    br = store.create_branch_record(
        parent["checkpoint"]["id"],
        name="PendingChild",
        created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    cid = br["id"]
    store.commit_hidden_branch_manifest(cid)
    store.publish_checkpoint_visible(cid, keep_hidden=True, record_as_last=False)

    # Clear process-local publication bookkeeping, REMOVE entire .activating_branches directory,
    # and corrupt activation_pending to non-boolean value!
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._PUBLISHING_CHECKPOINTS.discard((store.project_dir, cid))
    shutil.rmtree(store._activating_branch_dir(), ignore_errors=True)
    assert not os.path.exists(store._activating_branch_dir())

    raw_m = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
    for entry in raw_m["checkpoints"]:
        if entry["id"] == cid:
            entry["activation_pending"] = bad_flag
    Path(store.manifest_path).write_text(json.dumps(raw_m), encoding="utf-8")

    with pytest.raises(CheckpointRefusalError) as ei:
        store.list_records()
    assert ei.value.code == "corrupt_activation_marker"
    assert ei.value.status_code == 503


# ---------------------------------------------------------------------------
# R18-H03: Valid-JSON substituted staged_manifest_final refused BEFORE replacing valid history
# ---------------------------------------------------------------------------

def test_r18_h03_valid_json_substituted_staged_manifests_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws, pid)

    orig = create_checkpoint(ws, name="Original", kind="manual", frontend_state={"v": "orig"})
    assert orig["success"]
    orig_id = orig["checkpoint"]["id"]
    store = CheckpointStore(pid)

    # Case A: Branch manifest substituted with valid JSON dropping parent & replacing child state_ref with 64 zeroes!
    br = store.create_branch_record(
        orig_id,
        name="SubBranch",
        created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    cid = br["id"]
    try:
        store.commit_hidden_branch_manifest(cid)
        store.publish_checkpoint_visible(cid, keep_hidden=True, record_as_last=False)
        staged_final = Path(store._staged_branch_final_manifest_path(cid))
        good_sf = json.loads(staged_final.read_text(encoding="utf-8"))
        child_only = [copy.deepcopy(e) for e in good_sf["checkpoints"] if e["id"] == cid]
        assert len(child_only) == 1
        child_only[0]["state_ref"] = "0" * 64
        good_sf["checkpoints"] = child_only
        staged_final.write_text(json.dumps(good_sf), encoding="utf-8")

        with pytest.raises(CheckpointRefusalError) as ei:
            store.unhide_checkpoint(cid)
        assert ei.value.code == "corrupt_checkpoint"
        assert ei.value.status_code == 503
        # Parent MUST STILL exist in intact manifest.json!
        live_m = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
        assert any(e["id"] == orig_id for e in live_m["checkpoints"])
    finally:
        store.abort_hidden_checkpoint(cid)

    assert [r["id"] for r in store.list_records()] == [orig_id]

    # Case B: Imported project staged_manifest_final substituted with empty checkpoints list!
    bundle = store.export_project_bundle()
    pid_imp = new_project_id()
    store_imp = CheckpointStore(pid_imp)
    staged_proj = store_imp.stage_import_project_bundle(
        entries=bundle["entries"],
        objects=bundle["objects"],
        thumbnails=bundle["thumbnails"],
        limits=bundle["limits"],
        defer_manifest=False,
        write_activating_marker=True,
    )
    store_imp.begin_project_publication()
    try:
        store_imp.publish_staged_project_bundle(staged_proj, record_as_last=False)
        store_imp.finalize_staged_project_bundle(staged_proj, keep_hidden=True)
        proj_final = Path(store_imp.project_dir) / ".staged_manifest_final.json"
        tampered_proj = json.loads(proj_final.read_text(encoding="utf-8"))
        tampered_proj["checkpoints"] = []
        proj_final.write_text(json.dumps(tampered_proj), encoding="utf-8")

        with pytest.raises(CheckpointRefusalError) as ei_p:
            store_imp.commit_and_reveal_project(record_as_last=False)
        assert ei_p.value.code == "corrupt_checkpoint"
        assert ei_p.value.status_code == 503
    finally:
        store_imp.end_project_publication()


# ---------------------------------------------------------------------------
# R18-H04: Panel labelSpace mismatch & fractional viewport refused BEFORE destructive v3 activation
# ---------------------------------------------------------------------------

def test_r18_h04_label_space_and_fractional_viewport_refused_before_v3_activation(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, ws):
        ws.orthogonal_tracks = [{"path": str(DEMO_BAM), "label": "stay-intact"}]
        gen_before = workspace_generation(ws)

        # Case 1: Panel labelSpace changed to "other" while model stays "default"
        fe_bad_ls = _make_refill_frontend_r18(dataset_id="demo")
        fe_bad_ls["clusterLabelSpace"] = {"demo": "other"}
        fe_bad_ls["savedClusterRefills"]["demo"]["labelSpace"] = "other"

        # Case 2: Refill start changed from 1000 to 1000.5 (fractional viewport mismatch!)
        fe_bad_vp = _make_refill_frontend_r18(dataset_id="demo")
        fe_bad_vp["savedClusterRefills"]["demo"]["start"] = 1000.5

        for label, bad_fe in (("labelSpace", fe_bad_ls), ("fractional_start", fe_bad_vp)):
            v3 = {
                "version": "3.0",
                "project": {"name": f"Bad-{label}", "active_checkpoint_id": None, "limits": {}},
                "active": {
                    "version": "2.0",
                    "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
                    "datasets": [{"id": "demo", "label": "Demo", "paths": [str(DEMO_BAM)]}],
                    "overlays": [],
                    "orthogonal_tracks": [],
                    "frontend": bad_fe,
                },
                "checkpoints": {"entries": []},
                "objects": {},
                "thumbnails": {},
            }
            with pytest.raises(CheckpointRefusalError) as ei:
                import_session_for_request(ws, SessionImportRequest(session=v3))
            assert ei.value.code in ("corrupt_checkpoint", "corrupt_session"), f"{label}: {ei.value}"
            assert workspace_generation(ws) == gen_before
            assert ws.orthogonal_tracks[0]["label"] == "stay-intact"


def test_r18_h04_shared_parity_fixture_negative_cases_rejected_in_python():
    doc = json.loads((REPO_ROOT / "tests" / "fixtures" / "refill_policy_parity.json").read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in doc["cases"]}
    for neg in doc["negative_cases"]:
        base = by_name[neg["baseCase"]]
        fe = copy.deepcopy(base["frontend"])
        exp = base["expected"]
        for dk in (neg.get("frontendDeleteKeys") or []):
            fe.pop(dk, None)
        fe.update(copy.deepcopy(neg["frontendPatch"]))
        fe["clusterRefill"] = True
        fe["clusterRefillMaxDistance"] = 0.5
        rf = {
            "stateKey": base["stateKey"],
            "datasetId": base["datasetId"],
            "chrom": fe["chrom"],
            "start": fe["start"],
            "end": fe["end"],
            "modelDigest": exp["modelDigest"],
            "scopeDigest": exp["scopeDigest"],
            "readPolicyKey": exp["readPolicyKey"],
            "qualityFiltersKey": exp["qualityFiltersKey"],
            "clusterFeatureRulesJson": exp["clusterFeatureRulesJson"],
            "maxDistance": 0.5,
            "workingReadIds": [],
            "addedAssignments": {},
            "counts": {},
            "total": 0,
            "added": 0,
        }
        for dk in (neg.get("refillDeleteKeys") or []):
            rf.pop(dk, None)
        rf.update(copy.deepcopy(neg["refillPatch"]))
        fe["savedClusterRefills"] = {base["stateKey"]: rf}
        err = validate_frontend_state_types(
            fe,
            session_dataset_ids={base["datasetId"]},
            datasets_have_signal_tags=base["datasetsHaveSignalTags"],
        )
        assert err is not None, f"Negative parity case {neg['name']} should be refused!"


# ---------------------------------------------------------------------------
# R18-H05: Cross-stage FASTA mutation refused before token + strict v3 rejects missing reference identity
# ---------------------------------------------------------------------------

def test_r18_h05_cross_stage_fasta_mutation_and_strict_v3_reference_identity(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    fa = tmp_path / "cross.fa"
    fa.write_text(">chr1\n" + ("A" * 200) + "\n", encoding="utf-8")
    pysam.faidx(str(fa))

    ws = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws, pid)
    assert ws._load_fasta(str(fa)) is None

    # Part A: Rewrite FASTA same-length between finalize_session_core_io and session_strong_fingerprints!
    from services import session_files as sf_mod
    orig_session_strong = sf_mod.session_strong_fingerprints

    def _mutate_before_strong_fp(session, *, strict=True):
        with open(fa, "r+b") as fh:
            fh.seek(10)
            fh.write(b"T")
        return orig_session_strong(session, strict=strict)

    store = CheckpointStore(pid)
    with patch.object(sf_mod, "session_strong_fingerprints", _mutate_before_strong_fp):
        with pytest.raises(CheckpointRefusalError) as ei:
            create_checkpoint(
                ws,
                name="AutoCrossStage",
                kind="automatic",
                reason="before_reference_change",
                frontend_state={"v": 1},
            )
    assert ei.value.code == "unstable_dependency_file"
    assert store.list_records() == []

    # Part B: Strict v3 import with missing sequence_digest MUST refuse before destructive activation!
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, ws2):
        ws2.orthogonal_tracks = [{"path": str(DEMO_BAM), "label": "existing-v3-track"}]
        gen_before = workspace_generation(ws2)
        v3_no_digest = {
            "version": "3.0",
            "project": {"name": "NoDigest", "active_checkpoint_id": None, "limits": {}},
            "active": {
                "version": "2.0",
                "viewport": {"chrom": "chr1", "start": 0, "end": 100},
                "datasets": [{"id": "demo", "label": "Demo", "paths": [str(DEMO_BAM)]}],
                "reference": {"genome": None, "fasta_path": str(fa)},
                "overlays": [],
                "orthogonal_tracks": [],
                "frontend": {"v": 1},
            },
            "checkpoints": {"entries": []},
            "objects": {},
            "thumbnails": {},
        }
        with pytest.raises(CheckpointRefusalError):
            import_session_for_request(
                ws2,
                SessionImportRequest(
                    session=v3_no_digest,
                    strict_reference_identity=True,
                    strict_exact_eligibility=True,
                ),
            )
        assert workspace_generation(ws2) == gen_before
        assert ws2.orthogonal_tracks[0]["label"] == "existing-v3-track"


# ---------------------------------------------------------------------------
# R18-H06: Plot-only panel declarations still refuse orphan ghost scopes
# ---------------------------------------------------------------------------

def test_r18_h06_plot_only_panel_declarations_refuse_ghost_scope(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {"d": str(DEMO_BAM)}) as (_client, ws):
        pid = new_project_id()
        set_workspace_project_id(ws, pid)

        fe_plot_only = {"panels": [{"id": "plot-1", "contentType": "plot"}]}
        ghost_scopes = {"ghost": {"dataset_id": "d", "panel_id": "plot-1", "displayed_ids": ["r1"]}}

        # 1) Capture MUST refuse
        with pytest.raises(CheckpointRefusalError) as ei_cap:
            create_checkpoint(
                ws,
                name="PlotGhost",
                kind="manual",
                frontend_state=fe_plot_only,
                panel_read_scopes=ghost_scopes,
                require_displayed_scope=True,
            )
        assert ei_cap.value.code == "corrupt_checkpoint"

        # 2) Preflight MUST refuse
        crafted = {
            "schema": CHECKPOINT_PAYLOAD_SCHEMA,
            "session": {
                "version": "2.0",
                "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
                "datasets": [{"id": "d", "label": "D", "paths": [str(DEMO_BAM)]}],
                "frontend": fe_plot_only,
            },
            "read_settings": {},
            "panel_read_scopes": ghost_scopes,
            "strong_fingerprints": {},
            "external_scan_digests": {},
            "capture_mode": "browser",
        }
        crafted["content_digest"] = compute_payload_content_digest(crafted)
        with pytest.raises(CheckpointRefusalError) as ei_pre:
            check_restore_preflight(ws, crafted)
        assert ei_pre.value.code == "corrupt_checkpoint"

        # 3) Direct lookup for plot-1 MUST refuse
        store = CheckpointStore(pid)
        rec = store.save_checkpoint(
            name="CraftedPlot",
            description="",
            kind="manual",
            reason=None,
            parent_id=None,
            payload=crafted,
            summary={"dataset_count": 1, "capture_mode": "browser"},
            created_at=datetime.now(timezone.utc).isoformat(),
            fiberbrowser_version="3.2.0",
            fiberhmm_version=None,
        )
        with pytest.raises(CheckpointRefusalError) as ei_lk:
            get_checkpoint_read_scope(ws, rec["id"], panel_id="plot-1")
        assert ei_lk.value.code == "corrupt_checkpoint"


# ---------------------------------------------------------------------------
# R18-H07: Accessibility >6 runs, preparation failure, and v3 export EIO refused explicitly
# ---------------------------------------------------------------------------

def test_r18_h07_accessibility_overflow_prep_error_and_v3_export_eio_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    from plugins.packs import load_packs
    load_packs()
    try:
        from lab.services import accessibility_workflow as aw_mod
    except ImportError:
        pytest.skip("Lab accessibility pack not installed")

    ws = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws, pid)

    # 1) 7 completed runs (> MAX_SESSION_RUNS = 6) -> MUST refuse instead of silently dropping run 0!
    jobs, lock = aw_mod._session(ws)
    with lock:
        for i in range(7):
            jobs[f"acc-{i}"] = {
                "job_id": f"acc-{i}",
                "status": "complete",
                "result": {"summary": {"idx": i}},
                "request": {},
                "message": "done",
                "finished_at": float(100 + i),
                "_manifest": "{}",
                "artifact_dir": None,
                "_snapshot": {"datasets": []},
            }
    with pytest.raises(CheckpointRefusalError) as ei_cnt:
        create_checkpoint(ws, name="SevenRuns", kind="automatic", reason="before_restore", frontend_state={"v": 1})
    assert ei_cnt.value.code == "unsupported_accessibility_run_count"
    assert CheckpointStore(pid).list_records() == []

    # 2) Preparation raising ValueError -> MUST refuse with incomplete_pack_export (no protection token!)
    with lock:
        jobs.clear()
        art_dir = tmp_path / "acc_v3"
        art_dir.mkdir()
        mf_path = art_dir / "manifest.json"
        mf_path.write_text('{"ok": true}', encoding="utf-8")
        jobs["acc-0"] = {
            "job_id": "acc-0",
            "status": "complete",
            "result": {"summary": {"idx": 0}},
            "request": {},
            "message": "done",
            "finished_at": 100.0,
            "_manifest": None,
            "artifact_dir": str(art_dir),
            "_snapshot": {"datasets": []},
        }

    with patch.object(aw_mod, "snapshot_session_runs_locked", side_effect=ValueError("boom")):
        with pytest.raises(CheckpointRefusalError) as ei_prep:
            create_checkpoint(ws, name="PrepBoom", kind="automatic", reason="before_restore", frontend_state={"v": 2})
    assert ei_prep.value.code == "incomplete_pack_export"
    assert CheckpointStore(pid).list_records() == []

    # 3) Exact v3 export (include_checkpoints=True) with EIO reading manifest.json -> MUST refuse!
    orig_read_text = Path.read_text

    def _eio_mf(self, *args, **kwargs):
        if self == mf_path:
            raise OSError(errno.EIO, "EIO on v3 accessibility manifest")
        return orig_read_text(self, *args, **kwargs)

    with patch.object(Path, "read_text", _eio_mf):
        with pytest.raises(CheckpointRefusalError) as ei_v3:
            build_session_export_for_request(
                ws,
                SessionExportRequest(chrom="chr19", start=1000, end=5000, frontend_state={"v": 1}, include_checkpoints=True),
            )
    assert ei_v3.value.code == "incomplete_accessibility_export"


# ---------------------------------------------------------------------------
# R18-H08: Monotonic scan_generation & nuc_session_generation survive branch replacement
# ---------------------------------------------------------------------------

def test_r18_h08_generations_stay_monotonic_and_reject_stale_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    from services.nuc import jobs as nuc_jobs
    from services.scan import registry as scan_reg

    ws = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws, pid)

    parent = create_checkpoint(ws, name="Parent", kind="manual", frontend_state={"v": 1})
    assert parent["success"]
    parent_id = parent["checkpoint"]["id"]

    old_scan_gen = scan_reg.generation(ws)
    old_nuc_gen = nuc_jobs.session_generation(ws)
    assert old_scan_gen == 0
    assert old_nuc_gen == 0

    res = branch_checkpoint(ws, parent_id, name="Child")
    assert res["success"] is True

    # Generations MUST have advanced monotonically AND remain > old after registry access!
    assert scan_reg.generation(ws) > old_scan_gen
    assert nuc_jobs.session_generation(ws) > old_nuc_gen

    # Also verify lazy re-init on a state whose registry was cleared NEVER resets generation to 0!
    cur_sg = scan_reg.generation(ws)
    ws.__dict__.pop("scan_registry", None)
    assert scan_reg.generation(ws) == cur_sg

    cur_ng = nuc_jobs.session_generation(ws)
    ws.__dict__.pop("nuc_jobs", None)
    assert nuc_jobs.session_generation(ws) == cur_ng

    # Delayed open_scan() with old_scan_gen=0 MUST be refused with ScanOpenError and NOT register!
    scan_dir = tmp_path / "stale_scan"
    scan_dir.mkdir()
    (scan_dir / "manifest.json").write_text(
        json.dumps({
            "schema": scan_reg.SCHEMA,
            "scan_id": "stale-scan-1",
            "module": "test",
            "settings_hash": "abc",
            "reference": {},
            "datasets": [],
            "modules": [],
            "outputs": {"tables": {}, "annotated": []},
        }),
        encoding="utf-8",
    )
    with pytest.raises(scan_reg.ScanOpenError, match="previous"):
        scan_reg.open_scan(ws, str(scan_dir), generation=old_scan_gen)
    assert scan_reg.list_scans(ws) == []


# ---------------------------------------------------------------------------
# R18-M01: Terminal heartbeat fallback never mixes gen 3 with gen 4 key
# ---------------------------------------------------------------------------

def test_r18_m01_terminal_heartbeat_fallback_never_calls_unqualified_cache(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {}) as (client, ws):
        from routers import utility as util_mod

        util_mod._LAST_DATASETS_KEY.clear()
        calls = {"dk": 0, "cache": 0}

        def _racing_dk(st):
            calls["dk"] += 1
            bump_workspace_generation(st)
            return f"key_call_{calls['dk']}"

        def _racing_cached(st):
            calls["cache"] += 1
            # On first two calls return None so both uncached fetches run;
            # if terminal fallback erroneously called _cached_datasets_key, it would return a gen-4 key!
            if calls["cache"] <= 2:
                return None
            bump_workspace_generation(st)
            return "WRONG_GEN4_KEY_e02807f008e4"

        with patch.object(util_mod, "_cached_datasets_key", _racing_cached), patch.object(
            util_mod, "datasets_key", _racing_dk
        ):
            r = client.post("/api/tabs/heartbeat", params={"tab": "r18-m01"})
        assert r.status_code == 200
        body = r.json()
        assert body["datasets"] is None
        assert body.get("datasets_timed_out") is True
        assert calls["cache"] == 2  # Terminal fallback MUST NOT call unqualified _cached_datasets_key!


# ---------------------------------------------------------------------------
# R18-M02: Positive-control fresh-process audit-hook regression on REAL OrderedLock registry
# ---------------------------------------------------------------------------

def test_r18_m02_real_lock_registry_audit_hook_zero_locked_io(tmp_path):
    cp_root = tmp_path / "cp_root"
    plasmid_path = tmp_path / "pR18.gb"
    plasmid_path.write_text("dummy", encoding="utf-8")
    script = f"""
import os, sys, threading
sys.path.insert(0, {str(REPO_ROOT)!r})
sys.path.insert(0, {str(REPO_ROOT / "browser")!r})
os.environ["FIBERBROWSER_CHECKPOINT_DIR"] = {str(cp_root)!r}

import server  # noqa: F401
from services import genome_loading as gl
from services import lock_order as lo
from state.browser_state import BrowserState
from services.checkpoint_store import new_project_id
from services.workspace_generation import set_workspace_project_id
from services.checkpoints import create_checkpoint, save_recovery_snapshot
from services.sessions_endpoint import build_session_export_for_request, import_session_for_request
from services.plasmid_maps import PlasmidMap
from services.motifs import declare_genome, restore_declarations
from routers.genome import _load_plasmid_into_state
from models.requests import SessionExportRequest, SessionImportRequest

# Observe the REAL OrderedLock stack in services.lock_order (STATE=1, CONTEXT=2, REGISTRY=3)!
_events = []
_TRACKED_LEVELS = frozenset((lo.STATE, lo.CONTEXT, lo.REGISTRY))
_FS_AUDIT_EVENTS = frozenset({{"open", "os.stat", "os.lstat", "os.scandir", "os.listdir"}})
def _audit(event, args):
    if event in _FS_AUDIT_EVENTS:
        held = lo.held_locks()
        if any(getattr(lk, "level", None) in _TRACKED_LEVELS for lk in held):
            _events.append((event, str(args[0]) if args else "", [lk.name for lk in held]))

sys.addaudithook(_audit)

ws = BrowserState(None)
set_workspace_project_id(ws, new_project_id())
ws.add_dataset("demo", {str(DEMO_BAM)!r}, label="Demo")

# 0) Positive control: verify our hook ACTUALLY catches an open() under the real state_lock(ws)!
with gl.state_lock(ws):
    with open({str(plasmid_path)!r}, "rb"):
        pass
assert any(ev[0] == "open" for ev in _events), f"Positive control failed: {{_events!r}}"
_events.clear()

# 1) Cold supplemental plasmid publication (BEFORE anything warms snapshot modules!)
pmap = PlasmidMap(name="pCold", sequence="ACGT" * 50, circular=True, features=[])
r5 = _load_plasmid_into_state(ws, pmap, {str(plasmid_path)!r})
assert r5["success"] is True, r5
assert not _events, f"Locked FS I/O during cold supplemental plasmid publication: {{_events!r}}"

# 2) Cold genome declaration & restore_declarations (BEFORE anything warms snapshot modules!)
ws.fasta_path = {str(plasmid_path)!r}
declare_genome(ws, "hg38")
restore_declarations(ws, [{{"fasta_path": {str(plasmid_path)!r}, "genome": "mm39"}}])
assert not _events, f"Locked FS I/O during cold genome declaration refresh: {{_events!r}}"

# 3) Cold checkpoint creation
ws2 = BrowserState(None)
set_workspace_project_id(ws2, new_project_id())
ws2.add_dataset("demo", {str(DEMO_BAM)!r}, label="Demo")
r1 = create_checkpoint(ws2, name="Cold1", kind="manual", frontend_state={{"v": 1}})
assert r1["success"], r1
assert not _events, f"Locked FS I/O during cold create_checkpoint: {{_events!r}}"

# 4) Cold recovery capture
r2 = save_recovery_snapshot(ws2, frontend_state={{"v": 2}})
assert r2["success"], r2
assert not _events, f"Locked FS I/O during cold save_recovery_snapshot: {{_events!r}}"

# 5) Cold session export
r3 = build_session_export_for_request(ws2, SessionExportRequest(chrom="chr19", start=1000, end=5000, frontend_state={{"v": 3}}))
assert isinstance(r3, dict)
assert not _events, f"Locked FS I/O during cold build_session_export_for_request: {{_events!r}}"

# 6) Cold v3 activation WITHOUT imported checkpoint history (defer_hydration_publish=False)!
v3 = {{
    "version": "3.0",
    "project": {{"name": "EmptyHist", "active_checkpoint_id": None, "limits": {{}}}},
    "active": {{
        "version": "2.0",
        "viewport": {{"chrom": "chr19", "start": 1000, "end": 5000}},
        "datasets": [{{"id": "demo", "label": "Demo", "paths": [{str(DEMO_BAM)!r}]}}],
        "overlays": [],
        "orthogonal_tracks": [],
        "frontend": {{"v": 4}},
    }},
    "checkpoints": {{"entries": []}},
    "objects": {{}},
    "thumbnails": {{}},
}}
r4 = import_session_for_request(ws2, SessionImportRequest(session=v3))
assert r4.get("success") is True, r4
assert not _events, f"Locked FS I/O during cold v3 activation: {{_events!r}}"

print("ALL_SIX_ZERO_LOCKED_IO_OK")
"""
    env = dict(os.environ)
    env["FIBERBROWSER_CHECKPOINT_DIR"] = str(cp_root)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=90,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Real-lock audit-hook subprocess failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert "ALL_SIX_ZERO_LOCKED_IO_OK" in proc.stdout


# ---------------------------------------------------------------------------
# R18-L01: Hidden project staging advances manifest_rev only, NOT peer-visible project_revision
# ---------------------------------------------------------------------------

def test_r18_l01_hidden_project_staging_does_not_bump_project_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws = BrowserState(None)
    src_pid = new_project_id()
    set_workspace_project_id(ws, src_pid)
    assert create_checkpoint(ws, name="Src", kind="manual", frontend_state={"v": 1})["success"]
    bundle = CheckpointStore(src_pid).export_project_bundle()

    dst_pid = new_project_id()
    store_dst = CheckpointStore(dst_pid)
    proj_rev_0 = current_project_revision(dst_pid)
    man_rev_0 = current_manifest_revision(dst_pid)

    staged = store_dst.stage_import_project_bundle(
        entries=bundle["entries"],
        objects=bundle["objects"],
        thumbnails=bundle["thumbnails"],
        limits=bundle["limits"],
        defer_manifest=False,
        write_activating_marker=True,
    )
    store_dst.begin_project_publication()
    try:
        store_dst.publish_staged_project_bundle(staged, record_as_last=False)
        store_dst.finalize_staged_project_bundle(staged, keep_hidden=True)
        # While still hidden, ONLY internal manifest_rev advances; project_revision MUST stay unchanged!
        assert current_manifest_revision(dst_pid) == man_rev_0 + 1
        assert current_project_revision(dst_pid) == proj_rev_0

        store_dst.commit_and_reveal_project(record_as_last=False)
        # Strictly upon reveal, peer-visible project_revision advances by 1!
        assert current_project_revision(dst_pid) == proj_rev_0 + 1
    finally:
        store_dst.end_project_publication()
