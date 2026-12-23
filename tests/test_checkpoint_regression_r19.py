"""Comprehensive backend regression suite for Checkpoints Phase 2 Round 19 hardening:
H01..H09, M01, M03, M04 (with independent fresh-process real-lock audit hooks).
"""
from __future__ import annotations

import copy
import errno
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pysam
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BROWSER_DIR = REPO_ROOT / "browser"
if str(BROWSER_DIR) not in sys.path:
    sys.path.insert(0, str(BROWSER_DIR))

from models.requests import SessionExportRequest, SessionImportRequest
from services import checkpoint_store as cs_mod
from services import panel_genomes as pg_mod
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
    restore_checkpoint,
)
from services.session_files import (
    FULL_HASH_MAX_BYTES,
    validate_strong_fingerprints_block,
    verify_strong_fingerprints,
)
from services.sessions_endpoint import (
    build_session_export_for_request,
    import_session_for_request,
)
from services.workspace_generation import (
    WorkspaceReplacedError,
    begin_workspace_publication,
    bind_request_generation,
    bump_workspace_generation,
    end_workspace_publication,
    reset_request_generation,
    set_workspace_project_id,
    workspace_generation,
    workspace_mutation_rev,
    workspace_reference_rev,
)
from state.browser_state import BrowserState
from realpath_helpers import DEMO_BAM, state_client


def _make_payload(tag: str) -> dict:
    p = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "capture_mode": "headless",
        "session": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [],
            "overlays": [],
            "orthogonal_tracks": [],
            "frontend": {"tag": tag},
        },
        "read_settings": {},
        "panel_read_scopes": {},
        "strong_fingerprints": {},
        "external_scan_digests": {},
    }
    p["content_digest"] = compute_payload_content_digest(p)
    return p


# ---------------------------------------------------------------------------
# R19-H01: Activation integrity across branch recovery, hidden finalization, reveal, and project recovery
# ---------------------------------------------------------------------------

def test_r19_h01_branch_recovery_and_hidden_finalization_refuse_truncated_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    root = str(tmp_path / "cp_root")
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    parent = store.save_checkpoint(
        name="Parent",
        kind="manual",
        payload=_make_payload("p"),
        summary={},
        created_at=datetime.now(timezone.utc).isoformat(),
    )

    # Case A: Parent deleted from pending manifest BEFORE hidden finalization ->
    # publish_checkpoint_visible(keep_hidden=True) MUST refuse (503) and NEVER overwrite original marker digest!
    br = store.create_branch_record(
        parent["id"],
        name="ChildA",
        created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    store.commit_hidden_branch_manifest(br["id"])
    mpath = Path(store._activating_branch_path(br["id"]))
    orig_marker_text = mpath.read_text(encoding="utf-8")
    orig_sha = json.loads(orig_marker_text)["manifest_sha256"]

    mf = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
    mf["checkpoints"] = [e for e in mf["checkpoints"] if e["id"] == br["id"]]
    Path(store.manifest_path).write_text(json.dumps(mf), encoding="utf-8")

    with pytest.raises(CheckpointRefusalError) as ei_fin:
        store.publish_checkpoint_visible(br["id"], keep_hidden=True)
    assert ei_fin.value.status_code == 503
    assert ei_fin.value.code == "corrupt_checkpoint"
    # Original marker digest MUST be preserved untouched!
    assert json.loads(mpath.read_text(encoding="utf-8"))["manifest_sha256"] == orig_sha

    # Case B: Branch recovery with committed marker + truncated manifest (parent missing) ->
    # MUST refuse (503 corrupt_checkpoint) instead of accepting and writing truncated manifest as clean!
    committed_mk = json.loads(orig_marker_text)
    committed_mk["state"] = "committed"
    mpath.write_text(json.dumps(committed_mk), encoding="utf-8")
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._PUBLISHING_CHECKPOINTS.discard((store.project_dir, br["id"]))
        cs_mod._COMMITTED_BRANCHES.clear()

    with pytest.raises(CheckpointRefusalError) as ei_rec:
        CheckpointStore(pid, root_dir=root).list_records()
    assert ei_rec.value.status_code == 503
    assert ei_rec.value.code == "corrupt_checkpoint"
    # Pending flag MUST remain intact (never written as clean truncated history)!
    after_mf = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
    assert after_mf["checkpoints"][0].get("activation_pending") is True


def test_r19_h01_branch_and_project_reveal_refuse_missing_staged_final_and_objects(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    root = str(tmp_path / "cp_root")

    # Case A: Branch reveal with staged_final & object absent -> MUST refuse BEFORE flipping marker!
    pid = new_project_id()
    store = CheckpointStore(pid, root_dir=root)
    parent = store.save_checkpoint(
        name="Parent",
        kind="manual",
        payload=_make_payload("p2"),
        summary={},
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    br = store.create_branch_record(
        parent["id"],
        name="ChildReveal",
        created_at=datetime.now(timezone.utc).isoformat(),
        hidden_until_published=True,
    )
    store.commit_hidden_branch_manifest(br["id"])
    store.publish_checkpoint_visible(br["id"], keep_hidden=True)
    staged_final = Path(store._staged_branch_final_manifest_path(br["id"]))
    mpath = Path(store._activating_branch_path(br["id"]))
    assert staged_final.is_file()
    os.unlink(staged_final)

    with pytest.raises(CheckpointRefusalError) as ei_br:
        store.unhide_checkpoint(br["id"])
    assert ei_br.value.status_code == 503
    assert ei_br.value.code == "corrupt_checkpoint"
    # Marker MUST NOT have flipped to committed!
    assert json.loads(mpath.read_text(encoding="utf-8"))["state"] == "activating"

    # Case B: Project reveal with staged_final absent -> MUST refuse BEFORE flipping marker!
    bundle = CheckpointStore(pid, root_dir=root).export_project_bundle()
    # Recover clean single-entry bundle from a fresh source project
    src_pid = new_project_id()
    src_store = CheckpointStore(src_pid, root_dir=root)
    src_store.save_checkpoint(
        name="Src1", kind="manual", payload=_make_payload("s1"),
        summary={}, created_at=datetime.now(timezone.utc).isoformat(),
    )
    bundle = src_store.export_project_bundle()

    dst_pid = new_project_id()
    dst_store = CheckpointStore(dst_pid, root_dir=root)
    staged = dst_store.stage_import_project_bundle(
        entries=bundle["entries"],
        objects=bundle["objects"],
        thumbnails=bundle["thumbnails"],
        limits=bundle["limits"],
        defer_manifest=False,
        write_activating_marker=True,
    )
    dst_store.begin_project_publication()
    try:
        dst_store.publish_staged_project_bundle(staged, record_as_last=False)
        dst_store.finalize_staged_project_bundle(staged, keep_hidden=True)
        proj_final = Path(dst_store.project_dir) / ".staged_manifest_final.json"
        pmarker = Path(_activating_project_marker(dst_store.project_dir))
        os.unlink(proj_final)
        with pytest.raises(CheckpointRefusalError) as ei_pr:
            dst_store.commit_and_reveal_project(record_as_last=False)
        assert ei_pr.value.status_code == 503
        assert ei_pr.value.code == "corrupt_checkpoint"
        assert json.loads(pmarker.read_text(encoding="utf-8"))["state"] == "activating"
    finally:
        dst_store.end_project_publication()

    # Case C: Project recovery with committed marker bound to a different manifest ->
    # MUST raise 503 corrupt_checkpoint (NEVER return empty checkpoint list)!
    dst2_pid = new_project_id()
    dst2 = CheckpointStore(dst2_pid, root_dir=root)
    st2 = dst2.stage_import_project_bundle(
        entries=bundle["entries"],
        objects=bundle["objects"],
        thumbnails=bundle["thumbnails"],
        limits=bundle["limits"],
        defer_manifest=True,
        write_activating_marker=True,
    )
    dst2.begin_project_publication()
    dst2.publish_staged_project_bundle(st2, record_as_last=False)
    dst2.end_project_publication()
    pm2 = Path(_activating_project_marker(dst2.project_dir))
    pm2.write_text(
        json.dumps({"project_id": dst2_pid, "state": "committed", "manifest_sha256": "f" * 64}),
        encoding="utf-8",
    )
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._COMMITTED_PROJECTS.clear()
    with pytest.raises(CheckpointRefusalError) as ei_rec2:
        CheckpointStore(dst2_pid, root_dir=root).list_records()
    assert ei_rec2.value.status_code == 503
    assert ei_rec2.value.code == "corrupt_checkpoint"

    # Case D: _load_manifest .staged_manifest.json fallback with activation_pending=1 -> MUST refuse 503!
    dst3_pid = new_project_id()
    dst3 = CheckpointStore(dst3_pid, root_dir=root)
    os.makedirs(dst3.project_dir, exist_ok=True)
    bad_staged = {
        "schema": "fiberbrowser.project_manifest.v1",
        "project_id": dst3_pid,
        "limits": {},
        "settings_revision": 0,
        "checkpoints": [{"id": "cp-bad12345", "state_ref": "a" * 64, "activation_pending": 1}],
    }
    (Path(dst3.project_dir) / ".staged_manifest.json").write_text(json.dumps(bad_staged), encoding="utf-8")
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._COMMITTED_PROJECTS.add(dst3_pid)
    try:
        with pytest.raises(CheckpointRefusalError) as ei_fb:
            dst3.list_records()
        assert ei_fb.value.status_code == 503
        assert ei_fb.value.code == "corrupt_activation_marker"
    finally:
        with cs_mod._STORE_LOCKS_GUARD:
            cs_mod._COMMITTED_PROJECTS.discard(dst3_pid)


# ---------------------------------------------------------------------------
# R19-H02 & R19-M01: Panel annotation retry off-lock + gen >= 2 registry attachment
# ---------------------------------------------------------------------------

def test_r19_h02_and_m01_panel_annotation_retry_barrier_and_gen2_attach(tmp_path, monkeypatch):
    from services import genome_loading as gl
    from services import genome_registry

    fa = tmp_path / "pg.fa"
    fa.write_text(">chr1\n" + ("ACGT" * 50) + "\n", encoding="utf-8")
    pysam.faidx(str(fa))

    monkeypatch.setitem(
        genome_registry.GENOME_REGISTRY,
        "pg_r19",
        {"name": "PG R19", "fasta_url": "https://example.invalid/pg.fa", "gtf_url": "https://example.invalid/pg.gtf"},
    )
    fake_gtf = {"transcripts": [{"chrom": "chr1"}], "exons": [], "tx_by_chrom": {}}
    real_stage = BrowserState.stage_fasta_off_lock

    def _stage_good(self, path, **kw):
        return real_stage(self, str(fa))

    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM))
    bump_workspace_generation(ws)  # generation == 2!
    assert workspace_generation(ws) == 2

    # R19-M01: Ordinary registry panel attachment under gen-2 request header MUST succeed!
    tok = bind_request_generation(2)
    try:
        with patch.object(BrowserState, "stage_fasta_off_lock", _stage_good), patch.object(
            gl,
            "_stage_registry_annotation_off_lock",
            return_value=(None, None, {"gtf_loaded": False, "needs_confirmation": True, "download": {"url": "u", "bytes": 10000}}),
        ):
            res = pg_mod.attach(ws, ["demo"], genome_id="pg_r19", span=0)
        assert res["success"] is True, res
        assert res.get("needs_confirmation") is True
        ctx = pg_mod.contexts(ws)["pg_r19"]
        assert ctx.fasta is not None
        assert ctx.gtf_data is None
        assert gl.pending_annotation(ctx) == "pg_r19"

        # R19-H02: Start workspace publication, then attempt confirmed annotation retry:
        # MUST raise WorkspaceReplacedError WITHOUT mutating ctx.gtf_data or clearing pending_annotation!
        ref_rev_before = workspace_reference_rev(ws)
        begin_workspace_publication(ws)
        try:
            with patch.object(
                gl,
                "_stage_registry_annotation_off_lock",
                return_value=(fake_gtf, "/tmp/pg.gtf", {"gtf_loaded": True}),
            ):
                with pytest.raises(WorkspaceReplacedError):
                    pg_mod.attach(ws, ["demo"], genome_id="pg_r19", span=0)
        finally:
            end_workspace_publication(ws)

        assert ctx.gtf_data is None, "Rejected retry mutated live context gtf_data!"
        assert gl.pending_annotation(ctx) == "pg_r19", "Rejected retry cleared pending_annotation!"
        assert workspace_reference_rev(ws) == ref_rev_before

        # Once publication ends, confirmed retry succeeds and advances owning workspace revisions!
        with patch.object(
            gl,
            "_stage_registry_annotation_off_lock",
            return_value=(fake_gtf, "/tmp/pg.gtf", {"gtf_loaded": True}),
        ):
            res_ok = pg_mod.attach(ws, ["demo"], genome_id="pg_r19", span=0)
        assert res_ok["success"] is True
        assert ctx.gtf_data is fake_gtf
        assert gl.pending_annotation(ctx) is None
        assert workspace_reference_rev(ws) > ref_rev_before
    finally:
        reset_request_generation(tok)


# ---------------------------------------------------------------------------
# R19-H03: Delayed manual plasmid confirmation refused on workspace replacement
# ---------------------------------------------------------------------------

def test_r19_h03_delayed_plasmid_confirm_refused_with_409_on_replacement(tmp_path, standalone_app):
    from routers.genome import _load_plasmid_into_state
    from services.plasmid_maps import PlasmidMap
    from services.remote_sources import opening as open_mod

    # Create a tiny 200 bp BAM so header reads & plasmid creation are instantaneous!
    pbam = tmp_path / "plasmid_reads.bam"
    with pysam.AlignmentFile(str(pbam), "wb", header={"HD": {"VN": "1.6"}, "SQ": [{"SN": "pCtg", "LN": 200}]}) as out:
        pass
    pysam.index(str(pbam))

    with state_client(standalone_app, {"demo": str(pbam)}) as (client, ws):
        contig = "pCtg"
        pmap = PlasmidMap(name="pConfirm", sequence="A" * 200, circular=True, features=[])
        _load_plasmid_into_state(ws, pmap, str(tmp_path / "pConfirm.gb"))

        entered_bam = threading.Event()
        allow_resume = threading.Event()
        orig_open = open_mod.open_alignment_file
        paused_once = {"hit": False}

        def _paused_open(path, *a, **kw):
            if not paused_once["hit"]:
                paused_once["hit"] = True
                entered_bam.set()
                assert allow_resume.wait(timeout=10.0)
            return orig_open(path, *a, **kw)

        resp_holder: dict = {}

        def _do_confirm():
            r = client.post(
                "/api/plasmid/confirm",
                json={"chrom": "pConfirm", "dataset_id": "demo", "contig": contig, "offset": 0},
            )
            resp_holder["status"] = r.status_code
            resp_holder["body"] = r.json()

        with patch.object(open_mod, "open_alignment_file", _paused_open):
            t = threading.Thread(target=_do_confirm)
            t.start()
            assert entered_bam.wait(timeout=10.0)

            # Simulate workspace replacement reusing the same dataset_id with a new Dataset object + gen 2!
            bump_workspace_generation(ws)
            ws.datasets.pop("demo", None)
            ws.add_dataset("demo", str(pbam), label="ReplacementDemo")
            allow_resume.set()
            t.join(timeout=10.0)

        assert resp_holder["status"] == 409, resp_holder
        # Replacement dataset MUST NOT have any confirmed link attached!
        links = (ws.plasmid_metadata.get("pConfirm") or {}).get("links") or []
        assert links == []


# ---------------------------------------------------------------------------
# R19-H04: Concurrent Accessibility completion invalidates staged v3 replacement
# ---------------------------------------------------------------------------

def test_r19_h04_concurrent_accessibility_completion_blocks_v3_overwrite(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws = BrowserState(None)
    set_workspace_project_id(ws, new_project_id())
    ws.add_dataset("demo", str(DEMO_BAM), label="Demo")

    from services import sessions_endpoint as se_mod

    orig_restore = se_mod.restore_session_into_state
    injected = {"done": False}

    def _inject_accessibility_during_staging(*a, **kw):
        res = orig_restore(*a, **kw)
        if not injected["done"]:
            injected["done"] = True
            ws.accessibility_jobs = {
                "acc-live-1": {
                    "job_id": "acc-live-1",
                    "status": "complete",
                    "stage": "complete",
                    "message": "NFR variants ready",
                    "finished_at": 12345.0,
                    "artifact_dir": str(tmp_path / "acc_out"),
                    "result": {"molecules": {"m1": {}}, "nfrs": []},
                }
            }
            ws.accessibility_lock = threading.RLock()
        return res

    v3 = {
        "version": "3.0",
        "project": {"name": "V3Acc", "active_checkpoint_id": None, "limits": {}},
        "active": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [{"id": "demo", "label": "Demo", "paths": [str(DEMO_BAM)]}],
            "overlays": [],
            "orthogonal_tracks": [],
            "frontend": {"v": 1},
        },
        "checkpoints": {"entries": []},
        "objects": {},
        "thumbnails": {},
    }
    gen_before = workspace_generation(ws)
    with patch.object(se_mod, "restore_session_into_state", _inject_accessibility_during_staging):
        with pytest.raises(CheckpointRefusalError) as ei:
            import_session_for_request(ws, SessionImportRequest(session=v3, import_checkpoints=False))
    assert ei.value.code == "workspace_mutated"
    assert ei.value.status_code == 409
    assert workspace_generation(ws) == gen_before
    assert "acc-live-1" in ws.accessibility_jobs


# ---------------------------------------------------------------------------
# R19-H05: Strict v3 import refuses unknown Accessibility schema & missing job_id
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "acc_block",
    [
        {"schema": "fiberbrowser.accessibility_runs.v999", "runs": []},
        {"schema": "fiberbrowser.accessibility_runs.v1", "runs": [{"payload_gz_b64": "e30="}]},
        {"schema": "fiberbrowser.accessibility_runs.v1", "runs": ["not-an-object"]},
    ],
)
def test_r19_h05_strict_v3_import_refuses_malformed_accessibility_runs(tmp_path, monkeypatch, acc_block):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws = BrowserState(None)
    set_workspace_project_id(ws, new_project_id())
    gen_before = workspace_generation(ws)
    v3 = {
        "version": "3.0",
        "project": {"name": "BadAcc", "active_checkpoint_id": None, "limits": {}},
        "active": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [{"id": "demo", "label": "Demo", "paths": [str(DEMO_BAM)]}],
            "overlays": [],
            "orthogonal_tracks": [],
            "accessibility_runs": acc_block,
            "frontend": {"v": 1},
        },
        "checkpoints": {"entries": []},
        "objects": {},
        "thumbnails": {},
    }
    with pytest.raises(CheckpointRefusalError) as ei:
        import_session_for_request(ws, SessionImportRequest(session=v3, import_checkpoints=False))
    assert ei.value.code == "corrupt_checkpoint"
    assert workspace_generation(ws) == gen_before


# ---------------------------------------------------------------------------
# R19-H06: Exact v3 export refuses temporary tracks, nuc_active, and meta-locus
# ---------------------------------------------------------------------------

def test_r19_h06_exact_v3_export_enforces_symmetric_eligibility(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws = BrowserState(None)
    set_workspace_project_id(ws, new_project_id())
    ws.add_dataset("demo", str(DEMO_BAM), label="Demo")

    # 1) Temporary orthogonal track refused on include_checkpoints=True
    ws.orthogonal_tracks = [{"id": "tmp1", "label": "TempSearch", "temporary": True}]
    with pytest.raises(CheckpointRefusalError) as ei_tmp:
        build_session_export_for_request(
            ws,
            SessionExportRequest(chrom="chr19", start=1000, end=5000, frontend_state={"v": 1}, include_checkpoints=True),
        )
    assert ei_tmp.value.code == "unsupported_temporary_tracks"
    ws.orthogonal_tracks = []

    # 2) Active nucleosome calibration refused on include_checkpoints=True
    ws.nuc_active = {"demo": object()}
    with pytest.raises(CheckpointRefusalError) as ei_nuc:
        build_session_export_for_request(
            ws,
            SessionExportRequest(chrom="chr19", start=1000, end=5000, frontend_state={"v": 1}, include_checkpoints=True),
        )
    assert ei_nuc.value.code == "unsupported_nuc_configuration"
    ws.nuc_active = {}

    # 3) Active meta-locus refused on include_checkpoints=True (never emits an unimportable v3 file!)
    with pytest.raises(CheckpointRefusalError) as ei_ml:
        build_session_export_for_request(
            ws,
            SessionExportRequest(
                chrom="chr19",
                start=1000,
                end=5000,
                frontend_state={"metaLocus": {"bed_path": "/tmp/loci.bed", "name": "Loci"}},
                include_checkpoints=True,
            ),
        )
    assert ei_ml.value.code == "unsupported_meta_locus"


# ---------------------------------------------------------------------------
# R19-H07: Empty panel labelSpace & missing clusterModelSignature refused in Python + v3 activation
# ---------------------------------------------------------------------------

def test_r19_h07_empty_label_space_and_missing_model_signature_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    doc = json.loads((REPO_ROOT / "tests" / "fixtures" / "refill_policy_parity.json").read_text(encoding="utf-8"))
    by_name = {c["name"]: c for c in doc["cases"]}
    base = by_name["default_colormap_empty_refill_nonempty_rules"]
    exp = base["expected"]

    # Case 1: Empty string panel labelSpace against default model space -> refused in v3 import!
    fe_empty_ls = copy.deepcopy(base["frontend"])
    fe_empty_ls["clusterRefill"] = True
    fe_empty_ls["clusterRefillMaxDistance"] = 0.5
    fe_empty_ls["clusterLabelSpace"] = {"demo": ""}
    fe_empty_ls["savedClusterRefills"] = {
        "demo": {
            "stateKey": "demo",
            "datasetId": "demo",
            "chrom": fe_empty_ls["chrom"],
            "start": fe_empty_ls["start"],
            "end": fe_empty_ls["end"],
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
    }
    assert validate_frontend_state_types(fe_empty_ls, session_dataset_ids={"demo"}) is not None

    ws = BrowserState(None)
    set_workspace_project_id(ws, new_project_id())
    gen_before = workspace_generation(ws)
    v3_bad = {
        "version": "3.0",
        "project": {"name": "EmptyLS", "active_checkpoint_id": None, "limits": {}},
        "active": {
            "version": "2.0",
            "viewport": {"chrom": fe_empty_ls["chrom"], "start": fe_empty_ls["start"], "end": fe_empty_ls["end"]},
            "datasets": [{"id": "demo", "label": "Demo", "paths": [str(DEMO_BAM)]}],
            "overlays": [],
            "orthogonal_tracks": [],
            "frontend": fe_empty_ls,
        },
        "checkpoints": {"entries": []},
        "objects": {},
        "thumbnails": {},
    }
    with pytest.raises(CheckpointRefusalError):
        import_session_for_request(ws, SessionImportRequest(session=v3_bad, import_checkpoints=False))
    assert workspace_generation(ws) == gen_before

    # Case 2: Missing clusterModelSignature even with optional refill identity fields removed -> refused!
    fe_no_sig = copy.deepcopy(base["frontend"])
    fe_no_sig.pop("clusterModelSignature", None)
    fe_no_sig["clusterRefill"] = True
    fe_no_sig["clusterRefillMaxDistance"] = 0.5
    fe_no_sig["savedClusterRefills"] = {
        "demo": {
            "stateKey": "demo",
            "datasetId": "demo",
            "chrom": fe_no_sig["chrom"],
            "start": fe_no_sig["start"],
            "end": fe_no_sig["end"],
            "maxDistance": 0.5,
            "workingReadIds": [],
            "addedAssignments": {},
            "counts": {},
            "total": 0,
            "added": 0,
        }
    }
    err_no_sig = validate_frontend_state_types(fe_no_sig, session_dataset_ids={"demo"})
    assert err_no_sig is not None and "clusterModelSignature" in err_no_sig


# ---------------------------------------------------------------------------
# R19-H08: Main-reference sequence_digest NEVER exempts unrelated panel FASTA from full_sha256
# ---------------------------------------------------------------------------

def test_r19_h08_main_reference_digest_never_authorizes_unhashed_panel_fasta(tmp_path):
    main_fa = tmp_path / "main.fa"
    panel_fa = tmp_path / "panel.fa"
    main_fa.write_text(">chr1\n" + ("A" * 200) + "\n", encoding="utf-8")
    panel_fa.write_text(">chrP\n" + ("C" * 200) + "\n", encoding="utf-8")

    session = {
        "version": "2.0",
        "datasets": [],
        "reference": {
            "fasta_path": str(main_fa),
            "sequence_digest": "1" * 64,
        },
        "panel_genomes": {
            "contexts": {
                "fasta:panel": {"fasta_path": str(panel_fa)},
            },
            "datasets": {},
        },
    }
    large_size = FULL_HASH_MAX_BYTES + 1024
    fps = {
        str(main_fa): {
            "size": large_size,
            "head_sha256": "a" * 64,
            "tail_sha256": "b" * 64,
            "has_index": False,
        },
        str(panel_fa): {
            "size": large_size,
            "head_sha256": "c" * 64,
            "tail_sha256": "d" * 64,
            "has_index": False,
            # full_sha256 intentionally omitted!
        },
    }
    struct_errs = validate_strong_fingerprints_block(session, fps, require_complete=True)
    assert any(str(panel_fa) in e and "full_sha256" in e for e in struct_errs), struct_errs

    mismatches = verify_strong_fingerprints(session, fps)
    assert any(
        m["path"] == str(panel_fa) and m["reason"] == "missing_full_reference_hash"
        for m in mismatches
    ), mismatches


# ---------------------------------------------------------------------------
# R19-H09: Missing panel FASTA refused in strict v3 import; plasmid-only workspaces supported & unbacked refused
# ---------------------------------------------------------------------------

def test_r19_h09_panel_missing_fasta_refused_and_plasmid_only_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    from routers.genome import _load_plasmid_into_state
    from services import genome_loading as gl
    from services import genome_registry
    from services.plasmid_maps import PlasmidMap

    # Part A: Registry panel where FASTA fails & annotation succeeds -> strict v3 import MUST refuse!
    monkeypatch.setitem(
        genome_registry.GENOME_REGISTRY,
        "pg_nofa",
        {"name": "NoFasta", "fasta_url": "https://example.invalid/no.fa", "gtf_url": "https://example.invalid/yes.gtf"},
    )
    fake_gtf = {"transcripts": [{"chrom": "chr1"}], "exons": [], "tx_by_chrom": {}}
    ws1 = BrowserState(None)
    set_workspace_project_id(ws1, new_project_id())
    gen1 = workspace_generation(ws1)

    v3_panel = {
        "version": "3.0",
        "project": {"name": "PanelNoFa", "active_checkpoint_id": None, "limits": {}},
        "active": {
            "version": "2.0",
            "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
            "datasets": [{"id": "demo", "label": "Demo", "paths": [str(DEMO_BAM)]}],
            "panel_genomes": {
                "contexts": {"pg_nofa": {"genome_id": "pg_nofa", "has_fasta": True}},
                "datasets": {"demo": "pg_nofa"},
            },
            "overlays": [],
            "orthogonal_tracks": [],
            "frontend": {"v": 1},
        },
        "checkpoints": {"entries": []},
        "objects": {},
        "thumbnails": {},
    }
    with patch.object(BrowserState, "stage_fasta_off_lock", return_value=(None, "FASTA failed")), patch.object(
        gl,
        "_stage_registry_annotation_off_lock",
        return_value=(fake_gtf, "/tmp/yes.gtf", {"gtf_loaded": True}),
    ):
        with pytest.raises(CheckpointRefusalError) as ei_p:
            import_session_for_request(
                ws1,
                SessionImportRequest(
                    session=v3_panel,
                    import_checkpoints=False,
                    strict_reference_identity=True,
                    strict_exact_eligibility=True,
                ),
            )
    assert ei_p.value.code == "stage_restore_failed"
    assert workspace_generation(ws1) == gen1
    assert "pg_nofa" not in (getattr(ws1, "genome_contexts", None) or {})

    # Part B: Legitimate file-backed plasmid-only workspace (current_genome="plasmids") captures, preflights, AND restores!
    gb = tmp_path / "pOnly.gbk"
    gb.write_text(
        'LOCUS       pOnly       40 bp    DNA     circular SYN 01-JAN-2000\n'
        'FEATURES             Location/Qualifiers\n'
        '     gene            5..20\n'
        '                     /gene="g1"\n'
        'ORIGIN\n'
        '        1 ' + ('acgt' * 10) + '\n'
        '//\n',
        encoding="utf-8",
    )
    ws2 = BrowserState(None)
    pid2 = new_project_id()
    set_workspace_project_id(ws2, pid2)
    pmap = PlasmidMap(name="pOnly", sequence="ACGT" * 10, circular=True, features=[])
    _load_plasmid_into_state(ws2, pmap, str(gb))
    assert ws2.current_genome == "plasmids"

    cap = create_checkpoint(
        ws2,
        name="PlasmidBackup",
        kind="automatic",
        reason="before_reference_change",
        frontend_state={"v": 1},
    )
    assert cap["success"] is True, cap
    cp_id = cap["checkpoint"]["id"]

    # Preflight AND restore MUST succeed cleanly!
    rec, payload = CheckpointStore(pid2).load_payload(cp_id)
    pf = check_restore_preflight(ws2, payload, record=rec)
    assert pf["ok"] is True
    rst = restore_checkpoint(ws2, cp_id)
    assert rst["success"] is True
    assert ws2.current_genome == "plasmids"
    assert "pOnly" in (ws2.plasmid_sequences or {})

    # Part C: Unbacked in-memory plasmid-only reference (path=None) MUST be refused BEFORE saving!
    ws3 = BrowserState(None)
    pid3 = new_project_id()
    set_workspace_project_id(ws3, pid3)
    ws3.add_supplemental_plasmid_reference("pMemOnly", "ACGT" * 10, source="synthetic", path=None, circular=True)
    ws3.current_genome = "plasmids"
    with pytest.raises(CheckpointRefusalError) as ei_unb:
        create_checkpoint(ws3, name="UnbackedPlasmid", kind="manual", frontend_state={"v": 1})
    assert ei_unb.value.code == "unsupported_unbacked_plasmid_reference"
    assert CheckpointStore(pid3).list_records() == []


# ---------------------------------------------------------------------------
# R19-M03: Independent fresh-process real-lock audit-hook verification (one process per cold operation!)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "case_name",
    [
        "cold_plasmid_reconcile",
        "cold_relative_declarations",
        "cold_supplemental_plasmid",
        "cold_checkpoint_create",
        "cold_recovery_capture",
        "cold_v3_activation",
    ],
)
def test_r19_m03_isolated_cold_process_zero_locked_fs_and_cwd(tmp_path, case_name):
    cp_root = tmp_path / f"cp_{case_name}"
    plasmid_file = tmp_path / "pCold.gb"
    plasmid_file.write_text("dummy", encoding="utf-8")

    harness = f"""
import os, sys
sys.path.insert(0, {str(REPO_ROOT)!r})
sys.path.insert(0, {str(REPO_ROOT / "browser")!r})
os.environ["FIBERBROWSER_CHECKPOINT_DIR"] = {str(cp_root)!r}

import server  # noqa: F401
from services import genome_loading as gl
from services import lock_order as lo
from state.browser_state import BrowserState
from services.checkpoint_store import new_project_id
from services.workspace_generation import set_workspace_project_id

_TRACKED_LEVELS = frozenset((lo.STATE, lo.CONTEXT, lo.REGISTRY))
_AUDIT_EVENTS = frozenset((
    "open", "os.stat", "os.lstat", "os.scandir", "os.listdir",
    "os.readlink", "os.unlink", "os.remove",
))
_events = []

def _check_held(ev_name, detail):
    held = lo.held_locks()
    if any(getattr(lk, "level", None) in _TRACKED_LEVELS for lk in held):
        _events.append((ev_name, detail, [lk.name for lk in held]))

def _audit(event, args):
    if event in _AUDIT_EVENTS:
        _check_held(event, str(args[0]) if args else "")

_orig_getcwd = os.getcwd
def _tracked_getcwd():
    _check_held("os.getcwd", "")
    return _orig_getcwd()
os.getcwd = _tracked_getcwd

sys.addaudithook(_audit)

ws = BrowserState(None)
set_workspace_project_id(ws, new_project_id())

# Positive control in THIS fresh process: confirm hook catches both open() AND os.getcwd() under state_lock!
with gl.state_lock(ws):
    with open({str(plasmid_file)!r}, "rb"):
        pass
    _ = os.getcwd()
assert any(e[0] == "open" for e in _events), f"Positive control missed open: {{_events!r}}"
assert any(e[0] == "os.getcwd" for e in _events), f"Positive control missed getcwd: {{_events!r}}"
_events.clear()

case = {case_name!r}
if case == "cold_plasmid_reconcile":
    from models.domain import Dataset
    from services.plasmid_maps import PlasmidMap
    from routers.genome import _load_plasmid_into_state
    from services.plasmid_reconcile import apply_link, _set_plasmid_frame
    pmap = PlasmidMap(name="pRec", sequence="ACGT" * 20, circular=True, features=[])
    _load_plasmid_into_state(ws, pmap, {str(plasmid_file)!r})
    ws.datasets["demo"] = Dataset("demo", ["relative_demo.bam"], "RelDemo", data_type="bam")
    _events.clear()
    _set_plasmid_frame(ws, "pRec", "pRec", 4)
    apply_link(ws, "pRec", "demo", "pRec", 8, method="confirmed", verified=False)
elif case == "cold_relative_declarations":
    from services.motifs import declare_genome, restore_declarations
    ws.fasta_path = "relative/path/custom.fa"
    declare_genome(ws, "hg38")
    restore_declarations(ws, [{{"fasta_path": "relative/other.fa", "genome": "mm39"}}])
elif case == "cold_supplemental_plasmid":
    from services.plasmid_maps import PlasmidMap
    from routers.genome import _load_plasmid_into_state
    pmap = PlasmidMap(name="pSup", sequence="ACGT" * 20, circular=True, features=[])
    r = _load_plasmid_into_state(ws, pmap, {str(plasmid_file)!r})
    assert r["success"] is True, r
elif case == "cold_checkpoint_create":
    from services.checkpoints import create_checkpoint
    ws.add_dataset("demo", {str(DEMO_BAM)!r}, label="Demo")
    _events.clear()
    r = create_checkpoint(ws, name="ColdCreate", kind="manual", frontend_state={{"v": 1}})
    assert r["success"] is True, r
elif case == "cold_recovery_capture":
    from services.checkpoints import save_recovery_snapshot
    ws.add_dataset("demo", {str(DEMO_BAM)!r}, label="Demo")
    _events.clear()
    r = save_recovery_snapshot(ws, frontend_state={{"v": 2}})
    assert r["success"] is True, r
elif case == "cold_v3_activation":
    from services.sessions_endpoint import import_session_for_request
    from models.requests import SessionImportRequest
    ws.add_dataset("demo", {str(DEMO_BAM)!r}, label="Demo")
    _events.clear()
    v3 = {{
        "version": "3.0",
        "project": {{"name": "ColdV3", "active_checkpoint_id": None, "limits": {{}}}},
        "active": {{
            "version": "2.0",
            "viewport": {{"chrom": "chr19", "start": 1000, "end": 5000}},
            "datasets": [{{"id": "demo", "label": "Demo", "paths": [{str(DEMO_BAM)!r}]}}],
            "overlays": [],
            "orthogonal_tracks": [],
            "frontend": {{"v": 3}},
        }},
        "checkpoints": {{"entries": []}},
        "objects": {{}},
        "thumbnails": {{}},
    }}
    r = import_session_for_request(ws, SessionImportRequest(session=v3))
    assert r.get("success") is True, r

assert not _events, f"Locked FS/cwd events during {{case}}: {{_events!r}}"
print("COLD_ISOLATED_OK:" + case)
"""
    env = dict(os.environ)
    env["FIBERBROWSER_CHECKPOINT_DIR"] = str(cp_root)
    proc = subprocess.run(
        [sys.executable, "-c", harness],
        capture_output=True,
        text=True,
        timeout=90,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, (
        f"Isolated cold-process audit failed for {case_name} (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert f"COLD_ISOLATED_OK:{case_name}" in proc.stdout


# ---------------------------------------------------------------------------
# R19-M04: _BRIDGE_LOCK stores ONLY inert deferred data — ZERO callables!
# ---------------------------------------------------------------------------

def test_r19_m04_deferred_hydration_stores_inert_data_not_callable(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    from services import checkpoints as cp_mod

    ws = BrowserState(None)
    set_workspace_project_id(ws, new_project_id())
    ws.add_dataset("demo", str(DEMO_BAM), label="Demo")
    base = create_checkpoint(ws, name="BaseM04", kind="manual", frontend_state={"v": 1})["checkpoint"]

    seen_hydrations: list[dict] = []
    orig_pub = cp_mod._publish_deferred_hydration

    def _inspect_pub(state, hydration, **kw):
        seen_hydrations.append(dict(hydration))
        return orig_pub(state, hydration, **kw)

    with patch.object(cp_mod, "_publish_deferred_hydration", _inspect_pub):
        res = branch_checkpoint(ws, base["id"], name="ChildM04")
    assert res["success"] is True
    assert len(seen_hydrations) == 1
    hyd = seen_hydrations[0]
    assert "_deferred_bridge_commit" not in hyd
    assert isinstance(hyd.get("_deferred_bridge_spec"), dict)
    assert not callable(hyd["_deferred_bridge_spec"])
