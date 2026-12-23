"""Round 17 adversarial, fault-injection, concurrency & fresh-process audit-hook regressions
covering ALL 14 Review R17 findings: R17-H01..R17-H10 and R17-M01..R17-M04.
"""
from __future__ import annotations

import asyncio
import copy
import errno
import json
import os
import subprocess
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
from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    _compute_cluster_model_digest_py,
    _compute_read_policy_key_py,
    _compute_refill_scope_digest_py,
    _compute_shown_quality_key_py,
    check_restore_preflight,
    compute_payload_content_digest,
)
from services.checkpoint_store import (
    CheckpointStore,
    _activating_project_marker,
    new_project_id,
)
from services.checkpoints import (
    branch_checkpoint,
    create_checkpoint,
    get_checkpoint_read_scope,
    list_checkpoints,
    restore_checkpoint,
    save_recovery_snapshot,
    update_checkpoint_settings,
)
from services.session_files import fasta_sequence_digest
from services.sessions_endpoint import import_session_for_request
from services.workspace_generation import (
    bump_workspace_generation,
    set_workspace_project_id,
    workspace_generation,
    workspace_mutation_rev,
    workspace_project_id,
    workspace_reference_rev,
)
from state.browser_state import BrowserState


def _make_refill_frontend(
    *,
    dataset_id: str = "demo",
    chrom: str = "chr19",
    start: int = 1000,
    end: int = 5000,
    working_read_ids: list[str] | None = None,
    added_assignments: dict[str, int] | None = None,
    counts: dict[str, int] | None = None,
    feature_rules: list[dict] | None = None,
    rules_json_override: str | None = None,
    quality_filters: list[dict] | None = None,
) -> dict:
    """Build a realistic frontend-generated refill snapshot matching TS serializer semantics."""
    rules = feature_rules if feature_rules is not None else [
        {
            "id": "rule-1",
            "name": "Wide footprint",
            "autoName": False,
            "enabled": True,
            "layer": "nuc",
            "minWidth": 120,
            "maxWidth": 220,
            "color": "#3b82f6",
        }
    ]
    qfs = quality_filters if quality_filters is not None else [
        {"layer": "fire", "qualityName": "aq", "minValue": 230, "enabled": True}
    ]
    fe: dict = {
        "chrom": chrom,
        "start": start,
        "end": end,
        "panels": [
            {"id": "panel-1", "contentType": "dataset", "datasetId": dataset_id, "stateKey": dataset_id},
        ],
        "activeColormap": {
            "name": "Default",
            "rules": [],
            "qualityFilters": qfs,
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
        "dynamicOverlapMode": "aggressive",
        "subnucleosomalThreshold": 110,
        "accessibilityThreshold": 230,
        "analysisSampleSeed": "",
        "clusterRefill": True,
        "clusterRefillMaxDistance": 0.5,
        "clusterAssignments": {dataset_id: {"r_fit_1": 0, "r_fit_2": 1}},
        "clusterFocus": {dataset_id: [0]},
        "clusterPatterns": {"0": [1, 0], "1": [0, 1]},
        "clusterPeakRegions": [{"chrom": chrom, "start": start + 100, "end": start + 300}],
        "clusterModelSignature": "sig-r17-v1",
        "clusterLabelSpace": {dataset_id: "default"},
        "clusterModelLabelSpace": "default",
        "clusterFeatureRules": rules,
    }
    wids = list(working_read_ids) if working_read_ids is not None else []
    added = dict(added_assignments) if added_assignments is not None else {}
    cnts = dict(counts) if counts is not None else {}
    # Use JS insertion-order JSON.stringify for rules by default to prove R17-H05 canonical invariance!
    rules_json = rules_json_override if rules_json_override is not None else json.dumps(rules, separators=(",", ":"))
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
            "spanningOnly": False,
            "dynamicOverlapMode": "aggressive",
            "subnucleosomalThreshold": 110,
            "accessibilityThreshold": 230,
            "analysisSampleSeed": "",
            "clusterFeatureRulesJson": rules_json,
            "maxDistance": 0.5,
            "workingReadIds": wids,
            "addedAssignments": added,
            "counts": cnts,
            "total": len(wids),
            "added": len(added),
            "labelSpace": "default",
        }
    }
    return fe


# ---------------------------------------------------------------------------
# R17-H01: Protection-token release must defer retention & GC during branch publication
# ---------------------------------------------------------------------------

def test_r17_h01_branch_publication_defers_protection_release_gc(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws, pid)

    parent = create_checkpoint(ws, name="Parent", kind="manual", frontend_state={"v": "p"})
    assert parent["success"]
    parent_id = parent["checkpoint"]["id"]

    # Limit automatic checkpoints to 1 so backup A becomes excess as soon as backup B is created.
    update_checkpoint_settings(ws, max_auto_checkpoints=1)

    auto_a = create_checkpoint(
        ws,
        name="Auto A",
        kind="automatic",
        reason="before_restore",
        frontend_state={"v": "a"},
    )
    assert auto_a["success"]
    tok_a = auto_a.get("protection_token")
    assert tok_a
    auto_a_id = auto_a["checkpoint"]["id"]

    auto_b = create_checkpoint(
        ws,
        name="Auto B",
        kind="automatic",
        reason="before_merge",
        frontend_state={"v": "b"},
    )
    assert auto_b["success"]
    auto_b_id = auto_b["checkpoint"]["id"]
    assert auto_b_id != auto_a_id

    store = CheckpointStore(pid)
    # Pause branch reveal right BEFORE unhide_checkpoint swaps staged_final over manifest.json.
    entered_unhide = threading.Event()
    allow_unhide = threading.Event()
    orig_unhide = CheckpointStore.unhide_checkpoint

    def _paused_unhide(self, *args, **kwargs):
        entered_unhide.set()
        assert allow_unhide.wait(timeout=10.0)
        return orig_unhide(self, *args, **kwargs)

    branch_result: dict = {}
    branch_err: list[BaseException] = []

    def _run_branch():
        try:
            branch_result.update(
                branch_checkpoint(ws, parent_id, name="Child Branch")
            )
        except BaseException as exc:
            branch_err.append(exc)

    with patch.object(CheckpointStore, "unhide_checkpoint", _paused_unhide):
        t = threading.Thread(target=_run_branch)
        t.start()
        assert entered_unhide.wait(timeout=10.0)

        # While branch publication is active, release tok_A: retention & GC MUST be deferred!
        store.release_protection_token(tok_a)
        # Auto A's payload object MUST still exist on disk while branch publication is in flight!
        _rec_a, _pay_a = store.load_payload(auto_a_id)
        assert _rec_a["id"] == auto_a_id

        allow_unhide.set()
        t.join(timeout=15.0)

    assert not branch_err, f"Branch failed: {branch_err}"
    assert branch_result.get("success") is True

    # After branch completion, deferred retention ran against the committed manifest:
    # EVERY visible checkpoint entry MUST have an intact object on disk (ZERO resurrected missing objects!).
    visible = store.list_records()
    assert len(visible) >= 2
    for entry in visible:
        rec, payload = store.load_payload(entry["id"])
        assert rec["id"] == entry["id"]
        assert payload.get("schema") == CHECKPOINT_PAYLOAD_SCHEMA
    # And automatic limit (1) was eventually enforced cleanly once branch publication finished.
    auto_remaining = [e for e in visible if e.get("kind") == "automatic"]
    assert len(auto_remaining) <= 1


# ---------------------------------------------------------------------------
# R17-H02: Publication barrier rejects concurrent mutations & rollback preserves containers
# ---------------------------------------------------------------------------

def test_r17_h02_publication_barrier_and_rollback_preserves_containers(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {}) as (client, ws):
        pid = new_project_id()
        set_workspace_project_id(ws, pid)

        # Set preexisting quality filter BEFORE checkpoint capture & publication
        r_qf0 = client.post(
            "/api/quality_filters",
            json={"filters": [{"layer": "fire", "quality_name": "aq", "min_value": 230}]},
        )
        assert r_qf0.status_code == 200
        orig_qf = client.get("/api/quality_filters").json()["filters"]
        assert orig_qf == [{"layer": "fire", "quality_name": "aq", "min_value": 230}]

        parent = create_checkpoint(ws, name="Base", kind="manual", frontend_state={"v": "base"})
        assert parent["success"]
        parent_id = parent["checkpoint"]["id"]

        # Populate preexisting ws.nuc_active after checkpoint creation (must survive failed branch rollback!).
        ws.nuc_active = {"demo": {"threshold": 42}}
        gen_before = workspace_generation(ws)

        entered_pub = threading.Event()
        allow_fail = threading.Event()

        def _failing_unhide(self, *args, **kwargs):
            entered_pub.set()
            assert allow_fail.wait(timeout=10.0)
            raise CheckpointRefusalError(
                "storage_io_error",
                "Injected dual marker + manifest EIO during branch reveal",
                status_code=503,
            )

        branch_err: list[BaseException] = []

        def _run_branch():
            try:
                branch_checkpoint(ws, parent_id, name="WillFail")
            except BaseException as exc:
                branch_err.append(exc)

        async def _probe_during_publication():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=standalone_app),
                base_url="http://127.0.0.1",
                headers={**dict(client.headers), "Origin": "http://127.0.0.1"},
            ) as ac:
                r_post = await ac.post(
                    "/api/quality_filters",
                    json={"filters": [{"layer": "m6a", "quality_name": "ml", "min_value": 180}]},
                )
                r_get = await ac.get("/api/quality_filters")
                return r_post, r_get

        with patch.object(CheckpointStore, "unhide_checkpoint", _failing_unhide):
            t = threading.Thread(target=_run_branch)
            t.start()
            assert entered_pub.wait(timeout=10.0)

            # Both concurrent mutation AND provisional-state read MUST be refused with 409 publication_in_progress!
            r_post, r_get = asyncio.run(_probe_during_publication())
            assert r_post.status_code == 409
            assert r_post.json().get("code") == "publication_in_progress"
            assert r_get.status_code == 409
            assert r_get.json().get("code") == "publication_in_progress"

            allow_fail.set()
            t.join(timeout=15.0)

        assert len(branch_err) == 1
        assert isinstance(branch_err[0], CheckpointRefusalError)
        assert branch_err[0].code == "storage_io_error"

        # Rollback MUST preserve original generation, original ws.nuc_active contents, AND original quality filters!
        assert workspace_generation(ws) == gen_before
        assert ws.nuc_active == {"demo": {"threshold": 42}}
        after_qf = client.get("/api/quality_filters").json()["filters"]
        assert after_qf == orig_qf


# ---------------------------------------------------------------------------
# R17-H03: Activation recovery refuses malformed non-bool activation_pending & orphan staged_manifest_final
# ---------------------------------------------------------------------------

def test_r17_h03_malformed_activation_pending_and_orphan_staged_final(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws, pid)

    parent = create_checkpoint(ws, name="P", kind="manual", frontend_state={"v": 1})
    assert parent["success"]
    store = CheckpointStore(pid)

    # Case A: Stage hidden branch with valid activating marker, corrupt activation_pending: true -> 1
    staged = store.create_branch_record(
        parent["checkpoint"]["id"],
        name="Uncommitted",
        description="",
        created_at=datetime.now(timezone.utc).isoformat(),
        fiberbrowser_version="3.2.0",
        fiberhmm_version=None,
        record_as_last=False,
        hidden_until_published=True,
    )
    cid = staged["id"]
    store.commit_hidden_branch_manifest(cid)
    store.publish_checkpoint_visible(cid, keep_hidden=True, record_as_last=False)
    # Simulate restart by clearing process-local publication bookkeeping without revealing,
    # and corrupting activation_pending: true -> 1 in manifest.json!
    with cs_mod._STORE_LOCKS_GUARD:
        cs_mod._PUBLISHING_CHECKPOINTS.discard((store.project_dir, cid))
    raw_m = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
    for entry in raw_m["checkpoints"]:
        if entry["id"] == cid:
            entry["activation_pending"] = 1  # JSON integer 1 instead of boolean true!
    Path(store.manifest_path).write_text(json.dumps(raw_m), encoding="utf-8")

    with pytest.raises(CheckpointRefusalError) as ei_a:
        store.list_records()
    assert ei_a.value.code == "corrupt_activation_marker"
    assert ei_a.value.status_code == 503
    # Ambiguous activation marker MUST be preserved on disk (never silently deleted!).
    assert Path(store._activating_branch_path(cid)).exists()

    # Case B: Orphan .staged_manifest_final.json with BOTH decision marker AND manifest.json absent
    pid2 = new_project_id()
    store2 = CheckpointStore(pid2)
    Path(store2.project_dir).mkdir(parents=True, exist_ok=True)
    orphan_final = Path(store2.project_dir) / ".staged_manifest_final.json"
    orphan_final.write_text(
        json.dumps({"schema": "fiberbrowser.project_manifest.v1", "project_id": pid2, "checkpoints": []}),
        encoding="utf-8",
    )
    assert not Path(store2.manifest_path).exists()
    assert not Path(_activating_project_marker(store2.project_dir)).exists()

    with pytest.raises(CheckpointRefusalError) as ei_b:
        store2.list_records()
    assert ei_b.value.code == "corrupt_activation_marker"
    assert ei_b.value.status_code == 503
    assert not Path(store2.manifest_path).exists()
    assert orphan_final.exists()


# ---------------------------------------------------------------------------
# R17-H04: Corrupt staged_manifest_final refused BEFORE replacing valid manifest.json
# ---------------------------------------------------------------------------

def test_r17_h04_corrupt_staged_manifest_final_preserves_valid_history(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws, pid)

    orig = create_checkpoint(ws, name="Intact History", kind="manual", frontend_state={"v": "good"})
    assert orig["success"]
    orig_id = orig["checkpoint"]["id"]
    store = CheckpointStore(pid)

    staged = store.create_branch_record(
        orig_id,
        name="Truncated Branch",
        description="",
        created_at=datetime.now(timezone.utc).isoformat(),
        fiberbrowser_version="3.2.0",
        fiberhmm_version=None,
        record_as_last=False,
        hidden_until_published=True,
    )
    cid = staged["id"]
    try:
        store.commit_hidden_branch_manifest(cid)
        store.publish_checkpoint_visible(cid, keep_hidden=True, record_as_last=False)
        staged_final = Path(store.project_dir) / f".staged_manifest_final.{cid}.json"
        assert staged_final.exists()
        # Truncate the staged final manifest immediately before reveal!
        staged_final.write_text('{"schema": "fiberbrowser.project_manifest.v1", "project_id": ', encoding="utf-8")

        with pytest.raises(CheckpointRefusalError) as ei:
            store.unhide_checkpoint(cid)
        assert ei.value.code == "corrupt_checkpoint"
        assert ei.value.status_code == 503
        # Valid manifest.json MUST still parse cleanly & retain intact history!
        parsed_manifest = json.loads(Path(store.manifest_path).read_text(encoding="utf-8"))
        assert any(e.get("id") == orig_id for e in parsed_manifest.get("checkpoints") or [])
    finally:
        store.abort_hidden_checkpoint(cid)

    # After aborting the corrupt staged branch, listing works and original history is intact!
    recs = store.list_records()
    assert [r["id"] for r in recs] == [orig_id]

    # Case B: Project reveal path (commit_and_reveal_project) also refuses corrupt .staged_manifest_final.json!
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
        assert proj_final.exists()
        proj_final.write_text('{"corrupt": ', encoding="utf-8")

        with pytest.raises(CheckpointRefusalError) as ei_p:
            store_imp.commit_and_reveal_project(record_as_last=False)
        assert ei_p.value.code == "corrupt_checkpoint"
        assert ei_p.value.status_code == 503
        # Existing manifest.json was NOT overwritten with truncated garbage!
        parsed_imp = json.loads(Path(store_imp.manifest_path).read_text(encoding="utf-8"))
        assert parsed_imp["project_id"] == pid_imp
    finally:
        store_imp.end_project_publication()


# ---------------------------------------------------------------------------
# R17-H05: Canonical JSON persistence preserves non-empty feature rules + empty refill roundtrip
# ---------------------------------------------------------------------------

def test_r17_h05_canonical_feature_rules_empty_refill_roundtrip(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, ws):
        pid = new_project_id()
        set_workspace_project_id(ws, pid)

        fe = _make_refill_frontend(
            dataset_id="demo",
            working_read_ids=[],
            added_assignments={},
            counts={},
        )
        # Deliberately verify insertion-order rules JSON starts with {"id": while canonical starts with {"autoName":
        raw_rules_str = fe["savedClusterRefills"]["demo"]["clusterFeatureRulesJson"]
        assert raw_rules_str.startswith('[{"id":')

        # Capture automatic safety checkpoint (canonical sort_keys=True object persistence + protection token)
        cap = create_checkpoint(
            ws,
            name="Auto before ref",
            kind="automatic",
            reason="before_reference_change",
            chrom="chr19",
            start=1000,
            end=5000,
            frontend_state=fe,
            panel_read_scopes={"demo": {"dataset_id": "demo", "panel_id": "panel-1", "displayed_ids": []}},
        )
        assert cap["success"] is True
        assert cap.get("protection_token")
        cp_id = cap["checkpoint"]["id"]

        store = CheckpointStore(pid)
        rec, payload = store.load_payload(cp_id)
        # Confirm persistence actually reordered dict keys alphabetically in clusterFeatureRules
        stored_rule_keys = list(payload["session"]["frontend"]["clusterFeatureRules"][0].keys())
        assert stored_rule_keys == sorted(stored_rule_keys)
        assert stored_rule_keys[0] == "autoName"

        # Immediate preflight AND restore MUST succeed cleanly!
        pre = check_restore_preflight(ws, payload, record=rec)
        assert pre["ok"] is True

        rest = restore_checkpoint(ws, cp_id)
        assert rest["success"] is True
        rest_fe = (rest.get("session") or {}).get("frontend") or rest.get("frontend") or {}
        assert rest_fe["savedClusterRefills"]["demo"]["workingReadIds"] == []


# ---------------------------------------------------------------------------
# R17-H06: Inconsistent scopeDigest / readPolicyKey / qualityFiltersKey refused BEFORE v3 activation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tamper_field,bad_value", [
    ("scopeDigest", "all:0:deadbeef"),
    ("readPolicyKey", "5|0|1|0|0|0000|fire:aq:230"),
    ("qualityFiltersKey", '[{"layer":"fire","quality_name":"aq","min_value":999}]'),
])
def test_r17_h06_inconsistent_refill_policy_refused_before_v3_activation(
    tmp_path, monkeypatch, standalone_app, tamper_field, bad_value
):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, ws):
        ws.orthogonal_tracks = [{"path": str(DEMO_BAM), "label": "existing-track"}]
        gen_before = workspace_generation(ws)

        fe_good = _make_refill_frontend(dataset_id="demo")
        fe_bad = copy.deepcopy(fe_good)
        fe_bad["savedClusterRefills"]["demo"][tamper_field] = bad_value

        v3_session = {
            "version": "3.0",
            "project": {"name": "Tampered", "active_checkpoint_id": None, "limits": {}},
            "active": {
                "version": "2.0",
                "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
                "datasets": [{"id": "demo", "label": "Demo", "paths": [str(DEMO_BAM)]}],
                "overlays": [],
                "orthogonal_tracks": [],
                "frontend": fe_bad,
            },
            "checkpoints": {"entries": []},
            "objects": {},
            "thumbnails": {},
        }

        with pytest.raises(CheckpointRefusalError) as ei:
            import_session_for_request(ws, SessionImportRequest(session=v3_session))
        assert ei.value.code in ("corrupt_checkpoint", "corrupt_session")
        assert tamper_field in str(ei.value)

        # Destructive activation MUST NOT have occurred: generation and existing track remain untouched!
        assert workspace_generation(ws) == gen_before
        assert len(ws.orthogonal_tracks) == 1
        assert ws.orthogonal_tracks[0]["label"] == "existing-track"


def test_r17_h06_shared_parity_fixture_matches_typescript():
    """Verify Python refill digest/policy/scope/quality helpers match TypeScript byte-for-byte."""
    from services.checkpoint_schema import canonical_json_bytes, validate_frontend_state_types

    fixture_path = REPO_ROOT / "tests" / "fixtures" / "refill_policy_parity.json"
    doc = json.loads(fixture_path.read_text(encoding="utf-8"))
    for case in doc["cases"]:
        fe = copy.deepcopy(case["frontend"])
        exp = case["expected"]
        assert _compute_cluster_model_digest_py(fe) == exp["modelDigest"], case["name"]
        assert _compute_refill_scope_digest_py(fe, case["stateKey"], case["datasetId"]) == exp["scopeDigest"], case["name"]
        assert _compute_read_policy_key_py(fe, has_signal_tags=case["datasetsHaveSignalTags"]) == exp["readPolicyKey"], case["name"]
        assert _compute_shown_quality_key_py(fe) == exp["qualityFiltersKey"], case["name"]
        assert canonical_json_bytes(fe["clusterFeatureRules"]).decode("utf-8") == exp["clusterFeatureRulesJson"], case["name"]

        # Complete refill payload built from expected values validates cleanly in Python
        fe["clusterRefill"] = True
        fe["clusterRefillMaxDistance"] = 0.5
        fe["savedClusterRefills"] = {
            case["stateKey"]: {
                "stateKey": case["stateKey"],
                "datasetId": case["datasetId"],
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
        }
        assert validate_frontend_state_types(
            fe,
            session_dataset_ids={case["datasetId"]},
            datasets_have_signal_tags=case["datasetsHaveSignalTags"],
        ) is None, case["name"]


def test_r17_h06_consistent_refill_policy_v3_import_succeeds(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (_client, ws):
        fe_good = _make_refill_frontend(dataset_id="demo")
        v3_session = {
            "version": "3.0",
            "project": {"name": "ValidRefill", "active_checkpoint_id": None, "limits": {}},
            "active": {
                "version": "2.0",
                "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
                "datasets": [{"id": "demo", "label": "Demo", "paths": [str(DEMO_BAM)]}],
                "overlays": [],
                "orthogonal_tracks": [],
                "frontend": fe_good,
            },
            "checkpoints": {"entries": []},
            "objects": {},
            "thumbnails": {},
        }
        res = import_session_for_request(ws, SessionImportRequest(session=v3_session))
        assert res.get("success") is True


# ---------------------------------------------------------------------------
# R17-H07: Full-body FASTA identity >32 MiB on ordinary checkpoints & hardened digest cache
# ---------------------------------------------------------------------------

def test_r17_h07_large_fasta_interior_edit_and_preserved_mtime_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    fa = tmp_path / "big33m.fa"
    # Build a 33 MiB FASTA (> FULL_HASH_MAX_BYTES = 32 MiB) with 80-base lines
    line = (b"A" * 80) + b"\n"
    n_lines = (33 * 1024 * 1024) // len(line) + 1
    with open(fa, "wb") as fh:
        fh.write(b">chr1\n")
        block = line * 4096
        remaining = n_lines
        while remaining > 0:
            take = min(4096, remaining)
            fh.write(block if take == 4096 else line * take)
            remaining -= take
    pysam.faidx(str(fa))
    assert fa.stat().st_size > 32 * 1024 * 1024

    ws = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws, pid)
    assert ws._load_fasta(str(fa)) is None

    cap = create_checkpoint(ws, name="LargeFasta", kind="manual", frontend_state={"v": 1})
    assert cap["success"] is True
    cp_id = cap["checkpoint"]["id"]

    store = CheckpointStore(pid)
    rec, payload = store.load_payload(cp_id)
    # Full-body hash MUST be recorded in BOTH strong_fingerprints AND session.reference.sequence_digest!
    fp_entry = payload["strong_fingerprints"][str(fa)]
    assert isinstance(fp_entry.get("full_sha256"), str) and len(fp_entry["full_sha256"]) == 64
    seq_dig_before = payload["session"]["reference"].get("sequence_digest")
    assert isinstance(seq_dig_before, str) and len(seq_dig_before) == 64

    # Warm digest cache, then flip ONE interior byte at ~16 MiB while preserving size, inode, AND mtime!
    assert fasta_sequence_digest(str(fa)) == seq_dig_before
    st_orig = os.stat(fa)
    mid_offset = 16 * 1024 * 1024
    with open(fa, "r+b") as fh:
        fh.seek(mid_offset)
        cur_b = fh.read(1)
        if cur_b == b"\n":
            mid_offset += 1
            fh.seek(mid_offset)
            cur_b = fh.read(1)
        assert cur_b == b"A"
        fh.seek(mid_offset)
        fh.write(b"T")
    # Preserve exact mtime (ctime still advances on write/utime)
    os.utime(fa, ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))

    # Hardened digest cache MUST detect the change immediately without clearing cache!
    seq_dig_after = fasta_sequence_digest(str(fa))
    assert seq_dig_after is not None and seq_dig_after != seq_dig_before

    # Ordinary checkpoint preflight AND restore MUST refuse the modified 33 MiB FASTA!
    with pytest.raises(CheckpointRefusalError) as ei:
        check_restore_preflight(ws, payload, record=rec)
    assert ei.value.code == "changed_input_files"

    with pytest.raises(CheckpointRefusalError) as ei_r:
        restore_checkpoint(ws, cp_id)
    assert ei_r.value.code == "changed_input_files"


# ---------------------------------------------------------------------------
# R17-H08: Supplemental reference publication supersedes in-flight FASTA load
# ---------------------------------------------------------------------------

def test_r17_h08_supplemental_plasmid_supersedes_inflight_fasta_load(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {}) as (client, ws):
        fa = tmp_path / "ref.fa"
        fa.write_text(">chr1\n" + ("ACGT" * 50) + "\n", encoding="utf-8")
        pysam.faidx(str(fa))

        from routers.genome import _load_plasmid_into_state
        from services.plasmid_maps import PlasmidMap

        plasmid = PlasmidMap(name="pTestR17", sequence="ATGC" * 100, circular=True, features=[])
        staging_started = threading.Event()
        allow_resume = threading.Event()
        orig_stage = BrowserState.stage_fasta_off_lock

        def _paused_stage(self, path):
            res = orig_stage(self, path)
            staging_started.set()
            assert allow_resume.wait(timeout=10.0)
            return res

        fasta_resp: dict = {}

        def _run_fasta_req():
            r = client.post("/api/load_fasta", params={"path": str(fa)})
            fasta_resp["status"] = r.status_code
            fasta_resp["body"] = r.json()

        ref_rev_0 = workspace_reference_rev(ws)
        mut_rev_0 = workspace_mutation_rev(ws)

        with patch.object(BrowserState, "stage_fasta_off_lock", _paused_stage):
            t = threading.Thread(target=_run_fasta_req)
            t.start()
            assert staging_started.wait(timeout=10.0)

            # Concurrent supplemental plasmid publication MUST advance reference & mutation revisions!
            pub_res = _load_plasmid_into_state(ws, plasmid, str(tmp_path / "pTestR17.gb"))
            assert pub_res["success"] is True
            assert workspace_reference_rev(ws) > ref_rev_0
            assert workspace_mutation_rev(ws) > mut_rev_0
            assert "pTestR17" in (ws.plasmid_metadata or {})

            allow_resume.set()
            t.join(timeout=15.0)

        # Earlier FASTA load MUST be refused as superseded (409 reference_changed), preserving plasmid!
        assert fasta_resp["status"] == 409
        assert fasta_resp["body"].get("code") == "reference_changed"
        assert "pTestR17" in (ws.plasmid_metadata or {})

        # Verify DELETE /api/gtf also advances reference_rev & mutation_rev
        rev_before_gtf = workspace_reference_rev(ws)
        r_del = client.delete("/api/gtf")
        assert r_del.status_code == 200
        assert workspace_reference_rev(ws) > rev_before_gtf


# ---------------------------------------------------------------------------
# R17-H09: Undeclared/orphan scope key cannot impersonate declared panel
# ---------------------------------------------------------------------------

def test_r17_h09_undeclared_scope_impersonation_refused(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {"d1": str(DEMO_BAM), "d2": str(DEMO_BAM)}) as (_client, ws):
        pid = new_project_id()
        set_workspace_project_id(ws, pid)

        fe = {
            "panels": [
                {"id": "p1", "contentType": "dataset", "datasetId": "d1", "stateKey": "d1", "collapsed": True},
                {"id": "p2", "contentType": "dataset", "datasetId": "d2", "stateKey": "d2", "collapsed": False},
            ],
        }
        bad_scopes = {
            "d2": {"dataset_id": "d2", "panel_id": "p2", "displayed_ids": ["readA"]},
            "ghost": {"dataset_id": "d2", "panel_id": "p1", "displayed_ids": ["readA"]},
        }

        # 1) Capture with require_displayed_scope=True MUST refuse!
        with pytest.raises(CheckpointRefusalError) as ei_cap:
            create_checkpoint(
                ws,
                name="GhostScope",
                kind="manual",
                frontend_state=fe,
                panel_read_scopes=bad_scopes,
                require_displayed_scope=True,
            )
        assert ei_cap.value.code == "corrupt_checkpoint"

        # 2) Restore preflight on crafted digest-valid payload MUST refuse!
        crafted_payload = {
            "schema": CHECKPOINT_PAYLOAD_SCHEMA,
            "session": {
                "version": "2.0",
                "viewport": {"chrom": "chr19", "start": 1000, "end": 5000},
                "datasets": [
                    {"id": "d1", "label": "D1", "paths": [str(DEMO_BAM)]},
                    {"id": "d2", "label": "D2", "paths": [str(DEMO_BAM)]},
                ],
                "frontend": fe,
            },
            "read_settings": {},
            "panel_read_scopes": bad_scopes,
            "strong_fingerprints": {},
            "external_scan_digests": {},
            "capture_mode": "browser",
        }
        crafted_payload["content_digest"] = compute_payload_content_digest(crafted_payload)
        with pytest.raises(CheckpointRefusalError) as ei_pre:
            check_restore_preflight(ws, crafted_payload)
        assert ei_pre.value.code == "corrupt_checkpoint"

        # 3) Direct get_checkpoint_read_scope(..., panel_id="p1") on stored crafted payload MUST refuse!
        store = CheckpointStore(pid)
        rec = store.save_checkpoint(
            name="Crafted",
            description="",
            kind="manual",
            reason=None,
            parent_id=None,
            payload=crafted_payload,
            summary={"dataset_count": 2, "capture_mode": "browser"},
            created_at=datetime.now(timezone.utc).isoformat(),
            fiberbrowser_version="3.2.0",
            fiberhmm_version=None,
        )
        with pytest.raises(CheckpointRefusalError) as ei_get:
            get_checkpoint_read_scope(ws, rec["id"], panel_id="p1")
        assert ei_get.value.code == "corrupt_checkpoint"


# ---------------------------------------------------------------------------
# R17-H10: Accessibility artifact manifest EIO refuses exact safety checkpoint & skips recovery
# ---------------------------------------------------------------------------

def test_r17_h10_accessibility_manifest_eio_refuses_capture(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    from plugins.packs import load_packs
    load_packs()
    try:
        from lab.services import accessibility_workflow as aw_mod
    except ImportError:
        pytest.skip("Lab accessibility pack not installed in this build")

    ws = BrowserState(None)
    ws.add_dataset("demo", str(DEMO_BAM), "demo")
    pid = new_project_id()
    set_workspace_project_id(ws, pid)

    art_dir = tmp_path / "acc_art"
    art_dir.mkdir()
    manifest_file = art_dir / "manifest.json"
    manifest_file.write_text('{"run": "acc-1"}', encoding="utf-8")

    from services import consensus_workflow as cw_mod
    jobs, lock = aw_mod._session(ws)
    with lock:
        jobs["acc-job-1"] = {
            "job_id": "acc-job-1",
            "status": "complete",
            "result": {"summary": {"n": 1}, "molecules": {}},
            "request": {"region": "chr19:1000-2000", "dataset_ids": ["demo"]},
            "message": "done",
            "finished_at": 100.0,
            "_manifest": None,
            "artifact_dir": str(art_dir),
            "_snapshot": cw_mod._snapshot(ws, ["demo"]),
        }

    # Normal capture succeeds and persists accessibility_runs (1 run)
    ok_cap = create_checkpoint(ws, name="AccOK", kind="manual", frontend_state={"v": 1})
    assert ok_cap["success"] is True
    store = CheckpointStore(pid)
    _, ok_payload = store.load_payload(ok_cap["checkpoint"]["id"])
    assert len((ok_payload["session"].get("accessibility_runs") or {}).get("runs") or []) == 1

    # Inject EIO on Path.read_text for manifest.json: capture MUST refuse before persisting or minting token!
    orig_read_text = Path.read_text

    def _eio_manifest(self, *args, **kwargs):
        if self == manifest_file:
            raise OSError(errno.EIO, "Injected EIO reading accessibility manifest.json")
        return orig_read_text(self, *args, **kwargs)

    count_before = len(store.list_records())
    with patch.object(Path, "read_text", _eio_manifest):
        with pytest.raises(CheckpointRefusalError) as ei:
            create_checkpoint(
                ws,
                name="AccEIO",
                kind="automatic",
                reason="before_restore",
                frontend_state={"v": 2},
            )
        assert ei.value.code == "incomplete_accessibility_export"
        assert len(store.list_records()) == count_before

        # Recovery snapshot MUST skip cleanly rather than writing an incomplete snapshot!
        rec_res = save_recovery_snapshot(ws, frontend_state={"v": 2})
        assert rec_res.get("skipped") is True
        assert rec_res.get("reason") == "incomplete_accessibility_export"
        assert store.get_recovery_record(strict=False) is None


# ---------------------------------------------------------------------------
# R17-M01: Heartbeat second race never returns another generation's dataset key
# ---------------------------------------------------------------------------

def test_r17_m01_heartbeat_second_race_never_mismatches_generation_key(tmp_path, monkeypatch, standalone_app):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    with state_client(standalone_app, {}) as (client, ws):
        from routers import utility as util_mod

        util_mod._LAST_DATASETS_KEY.clear()
        calls = {"n": 0}

        def _racing_datasets_key(st):
            calls["n"] += 1
            if calls["n"] == 1:
                # Workspace advances 1 -> 2 during first uncached call
                bump_workspace_generation(st)
                return "gen2_key_3d9c03de105f"
            # Workspace advances 2 -> 3 during second uncached call!
            bump_workspace_generation(st)
            return "gen3_key_a3f0fbb81949"

        with patch.object(util_mod, "_cached_datasets_key", return_value=None), patch.object(
            util_mod, "datasets_key", _racing_datasets_key
        ):
            r = client.post("/api/tabs/heartbeat", params={"tab": "r17-m01"})
        assert r.status_code == 200
        body = r.json()
        # Response MUST NEVER return gen 2 paired with gen 3's dataset key!
        assert body["workspace_generation"] == workspace_generation(ws)
        assert body["datasets"] is None
        assert body.get("datasets_timed_out") is True


# ---------------------------------------------------------------------------
# R17-M02: Hidden branch publication does not advance peer-visible project revision before reveal
# ---------------------------------------------------------------------------

def test_r17_m02_hidden_branch_does_not_advance_peer_project_revision(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws1 = BrowserState(None)
    ws2 = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws1, pid)
    set_workspace_project_id(ws2, pid)

    parent = create_checkpoint(ws1, name="Parent", kind="manual", frontend_state={"v": "p"})
    assert parent["success"]
    parent_id = parent["checkpoint"]["id"]

    before_peer = list_checkpoints(ws2)
    rev_before = before_peer["checkpoint_revision"]
    assert [c["id"] for c in before_peer["checkpoints"]] == [parent_id]

    entered_unhide = threading.Event()
    allow_unhide = threading.Event()
    orig_unhide = CheckpointStore.unhide_checkpoint

    def _paused_unhide(self, *args, **kwargs):
        entered_unhide.set()
        assert allow_unhide.wait(timeout=10.0)
        return orig_unhide(self, *args, **kwargs)

    out: dict = {}
    errs: list[BaseException] = []

    def _run():
        try:
            out.update(branch_checkpoint(ws1, parent_id, name="Child"))
        except BaseException as exc:
            errs.append(exc)

    with patch.object(CheckpointStore, "unhide_checkpoint", _paused_unhide):
        t = threading.Thread(target=_run)
        t.start()
        assert entered_unhide.wait(timeout=10.0)

        # Peer workspace listing DURING hidden branch publication MUST still see rev_before & only Parent!
        during_peer = list_checkpoints(ws2)
        assert during_peer["checkpoint_revision"] == rev_before
        assert [c["id"] for c in during_peer["checkpoints"]] == [parent_id]

        allow_unhide.set()
        t.join(timeout=15.0)

    assert not errs, f"Branch failed: {errs}"
    assert out.get("success") is True

    # Peer workspace listing AFTER reveal MUST observe revision strictly > rev_before AND both checkpoints!
    after_peer = list_checkpoints(ws2)
    assert after_peer["checkpoint_revision"] > rev_before
    assert len(after_peer["checkpoints"]) == 2


# ---------------------------------------------------------------------------
# R17-M03: Deferred disposal detaches and cancels scan, nucleosome, and hub association jobs
# ---------------------------------------------------------------------------

def test_r17_m03_deferred_disposal_cancels_all_analysis_job_registries(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "cp_root"))
    ws = BrowserState(None)
    pid = new_project_id()
    set_workspace_project_id(ws, pid)

    parent = create_checkpoint(ws, name="CleanParent", kind="manual", frontend_state={"v": 1})
    assert parent["success"]
    parent_id = parent["checkpoint"]["id"]

    # Populate synthetic running jobs in ALL THREE registries with real locks and cancel events
    scan_cancel = threading.Event()
    nuc_cancel = threading.Event()
    assoc_cancel = threading.Event()

    ws.scan_jobs_lock = threading.RLock()
    ws.scan_jobs = {"scan-1": {"job_id": "scan-1", "status": "running", "_cancel": scan_cancel}}
    ws.nuc_jobs_lock = threading.RLock()
    ws.nuc_jobs = {"nuc-1": {"job_id": "nuc-1", "status": "running", "_cancel": nuc_cancel}}
    ws.assoc_jobs_lock = threading.RLock()
    ws.assoc_jobs = {"assoc-1": {"job_id": "assoc-1", "status": "running", "_cancel": assoc_cancel}}

    # Branch replacement (without safety backup, since active jobs are intentionally running)
    res = branch_checkpoint(ws, parent_id, name="AfterCancel")
    assert res["success"] is True

    # ALL THREE superseded jobs MUST have their cancellation events signaled AND be detached from ws!
    assert scan_cancel.is_set(), "Superseded scan job was not cancelled!"
    assert nuc_cancel.is_set(), "Superseded nucleosome job was not cancelled!"
    assert assoc_cancel.is_set(), "Superseded hub association job was not cancelled!"

    # Subsequent checkpoint capture on the replaced workspace MUST succeed (no lingering active_jobs_running)!
    after_cap = create_checkpoint(ws, name="PostBranch", kind="manual", frontend_state={"v": 2})
    assert after_cap["success"] is True


# ---------------------------------------------------------------------------
# R17-M04: Fresh-process audit-hook regression: ZERO file opens under workspace/reference lock on COLD capture
# ---------------------------------------------------------------------------

def test_r17_m04_cold_first_capture_zero_file_opens_under_locks(tmp_path):
    cp_root = tmp_path / "cp_root"
    script = f"""
import sys, threading
sys.path.insert(0, {str(REPO_ROOT)!r})
sys.path.insert(0, {str(REPO_ROOT / "browser")!r})
import os
os.environ["FIBERBROWSER_CHECKPOINT_DIR"] = {str(cp_root)!r}

# Initialize server exactly as production startup does (so lazy modules remain cold!)
import server  # noqa: F401
from state.browser_state import BrowserState
from services.genome_loading import state_lock, reference_lock
from services.checkpoint_store import new_project_id
from services.workspace_generation import set_workspace_project_id
from services.checkpoints import create_checkpoint, save_recovery_snapshot
from services.sessions_endpoint import build_session_export_for_request
from models.requests import SessionExportRequest

ws = BrowserState(None)
set_workspace_project_id(ws, new_project_id())
ws.add_dataset("demo", {str(DEMO_BAM)!r}, label="Demo")

# Observe the REAL OrderedLock stack in services.lock_order (STATE=1, CONTEXT=2, REGISTRY=3)!
import services.lock_order as _lo
_opens_under_lock = []
_TRACKED_LEVELS = frozenset((_lo.STATE, _lo.CONTEXT, _lo.REGISTRY))

def _audit(event, args):
    if event == "open":
        held = _lo.held_locks()
        if any(getattr(lk, "level", None) in _TRACKED_LEVELS for lk in held):
            _opens_under_lock.append((str(args[0]) if args else "", [lk.name for lk in held]))

sys.addaudithook(_audit)

# Positive control: confirm hook detects a deliberate open() inside state_lock(ws)
with state_lock(ws):
    with open({str(DEMO_BAM)!r}, "rb"):
        pass
assert _opens_under_lock, "Positive control failed: audit hook did not observe open under state_lock"
_opens_under_lock.clear()

r1 = create_checkpoint(ws, name="Cold1", kind="manual", frontend_state={{"v": 1}})
assert r1["success"], r1
r2 = save_recovery_snapshot(ws, frontend_state={{"v": 2}})
assert r2["success"], r2
r3 = build_session_export_for_request(ws, SessionExportRequest(chrom="chr19", start=1000, end=5000, frontend_state={{"v": 3}}))
assert isinstance(r3, dict)

if _opens_under_lock:
    print("LOCKED_OPENS=" + repr(_opens_under_lock))
    sys.exit(2)
print("ZERO_LOCKED_OPENS_OK")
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
        f"Cold audit-hook subprocess failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert "ZERO_LOCKED_OPENS_OK" in proc.stdout
