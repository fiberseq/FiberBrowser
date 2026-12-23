"""Checkpoints Phase 1 orchestration service: capture, preflight, staged restore, commit, and browser bridge.

Uses the shared session-core serializer (``services.sessions_endpoint.build_session_core``
and ``restore_session_into_state``) so session export and checkpoints never drift.
Restore is strictly transactional:
  Phase A (Preflight): schema, digest, dependency files, strong fingerprints, packs, refusals.
  Phase B (Stage): build and validate an isolated candidate ``BrowserState`` off the active workspace.
  Phase C (Commit): under ``state_lock``, re-verify workspace generation, dispose old jobs,
      bump workspace generation, swap candidate state atomically, and retire old handles/pools.
"""
from __future__ import annotations

import copy
import math
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CheckpointRefusalError,
    build_checkpoint_comparison,
    build_checkpoint_summary,
    check_capture_refusals,
    check_mode_allowed,
    check_restore_preflight,
    compute_displayed_digest,
    compute_payload_content_digest,
    compute_working_set_digest,
    decode_thumbnail_data_url,
    find_active_jobs,
    normalize_panel_read_scopes,
    sanitize_frontend_state,
)
from services.checkpoint_store import (
    CheckpointStore,
    DEFAULT_RESERVATION_TTL_SECONDS,
    get_last_project_id,
    is_checkpoint_publishing,
    is_project_publishing,
    list_projects,
    record_project_in_index,
    valid_checkpoint_id,
    valid_project_id,
)
from services.genome_loading import state_lock
from services.sessions_endpoint import (
    _fiberbrowser_version,
    _fiberhmm_version,
    build_session_core,
    clear_contact_map,
    restore_session_into_state,
    state_import_payload,
    workspace_state,
    _same_contact_map,
)
from services.workspace_generation import (
    WorkspaceReplacedError,
    active_checkpoint_id,
    bump_checkpoint_revision,
    bump_workspace_generation,
    check_expected_generation,
    checkpoint_revision,
    current_project_revision,
    set_active_checkpoint_id,
    set_workspace_project_id,
    workspace_generation,
    workspace_mutation_rev,
    workspace_project_epoch,
    workspace_project_id,
)

BROWSER_TAB_ACTIVE_S = 30.0
PREPARED_RESTORE_TTL_S = 300.0
MAX_PREPARED_PER_WORKSPACE = 4
MAX_IDEMPOTENCY_CACHE = 64

_BRIDGE_LOCK = threading.Lock()


def _is_main_workspace() -> bool:
    from services.runtime import current_sandbox_id, current_workspace_id
    return current_workspace_id() is None and current_sandbox_id() is None


def _resolve_cold_reattach_off_lock(
    ws: Any,
    *,
    expected_project_id: Optional[str] = None,
) -> Optional[str]:
    """Resolve initial persisted-project reattachment strictly OUTSIDE ``state_lock(ws)`` (M01).

    When ``expected_project_id`` is explicitly supplied, ONLY reattach if the persisted last project
    matches ``expected_project_id`` — never mutate a cold workspace on a mismatched request (R4-7).
    """
    with state_lock(ws):
        pid = workspace_project_id(ws, create=False)
        epoch = workspace_project_epoch(ws)
    if pid is None and epoch == 0 and _is_main_workspace():
        last_pid = get_last_project_id()
        if last_pid and (expected_project_id is None or last_pid == str(expected_project_id)):
            with state_lock(ws):
                if workspace_project_id(ws, create=False) is None and workspace_project_epoch(ws) == 0:
                    set_workspace_project_id(ws, last_pid)
                return workspace_project_id(ws, create=False)
    return pid


def _store_for(state: Any, *, auto_reattach: bool = True) -> CheckpointStore:
    ws = workspace_state(state)
    if auto_reattach:
        _resolve_cold_reattach_off_lock(ws)
    with state_lock(ws):
        project_id = workspace_project_id(ws, create=True)
    return CheckpointStore(project_id)


_RECOVERY_TX_LOCKS_GUARD = threading.Lock()
_RECOVERY_TX_LOCKS: dict[str, threading.RLock] = {}


def recovery_tx_lock(project_id: Optional[str]) -> threading.RLock:
    """Rank -1 project-scoped lock coordinating recovery save, clear, and restore admission
    across all workspaces attached to ``project_id`` strictly OUTSIDE ``workspace_tx_lock`` (Rank 0),
    ``store._lock`` (Rank 1), and ``state_lock`` (Rank 2) (R9-H03)."""
    key = str(project_id or "__default__")
    with _RECOVERY_TX_LOCKS_GUARD:
        lk = _RECOVERY_TX_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _RECOVERY_TX_LOCKS[key] = lk
        return lk


def workspace_tx_lock(state: Any) -> threading.RLock:
    """Rank-0 per-workspace transaction lock serializing checkpoint/branch/recovery/import commits
    strictly OUTSIDE ``store._lock`` (Rank 1) and ``state_lock(ws)`` (Rank 2) (R8-H04, R8-H05, R8-M01).

    Read/render endpoints NEVER acquire ``workspace_tx_lock``, and ``state_lock`` NEVER nests
    around ``store._lock`` or disk I/O.
    """
    return _runtime_bucket(state)["workspace_tx_lock"]


MAX_BROWSER_TIMEOUT_SECONDS = 3600.0


def validate_browser_timeout(timeout: Any, *, max_seconds: float = MAX_BROWSER_TIMEOUT_SECONDS) -> float:
    """Validate a finite, positive, bounded browser timeout BEFORE any staging or mutation (R10-H13)."""
    import math as _math
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise CheckpointRefusalError(
            "invalid_timeout",
            f"browser_timeout must be a finite number between 0.5 and {max_seconds:.0f} seconds.",
            status_code=400,
            category="validation",
        )
    val = float(timeout)
    if not _math.isfinite(val) or val <= 0.0 or val > float(max_seconds):
        raise CheckpointRefusalError(
            "invalid_timeout",
            f"browser_timeout ({timeout!r}) must be finite and within (0, {max_seconds:.0f}] seconds.",
            status_code=400,
            category="validation",
        )
    return max(0.5, val)


def _live_mutation_signature_locked(ws: Any) -> str:
    """Pure in-memory deterministic SHA-256 signature detecting ANY same-generation workspace edit
    between staging/prepare and commit across ALL destructive replacement paths (R8-H06, R9-H04, R10-H03).

    Covers datasets, chemistry, read_pool state, membership/assignments/refills/cluster_peak_regions/
    companions/derived layers/available_layers, overlays, orthogonal tracks, annotations, read settings,
    references, plasmids, panel genomes, consensus runs, catalog membership, and current-generation
    live_figure_state analysis fields. Zero filesystem I/O.
    """
    from services.checkpoint_schema import canonical_json_bytes, sha256_hex
    from services.read_auxiliary_endpoint import read_settings_revision
    from services.workspace_generation import workspace_mutation_rev

    def _safe_json_obj(val: Any) -> Any:
        if val is None or isinstance(val, (bool, int, float, str)):
            return val
        if isinstance(val, (list, tuple)):
            return [_safe_json_obj(x) for x in val]
        if isinstance(val, (set, frozenset)):
            return sorted(_safe_json_obj(x) for x in val)
        if isinstance(val, dict):
            return {str(k): _safe_json_obj(v) for k, v in sorted(val.items(), key=lambda kv: str(kv[0]))}
        return repr(val)

    ds_order = list(getattr(ws, "dataset_order", None) or ())
    ds_map = getattr(ws, "datasets", None) or {}
    ds_sig = []
    for did in ds_order:
        ds = ds_map.get(did)
        if ds is None:
            ds_sig.append({"id": did, "missing": True})
            continue
        ca = getattr(ds, "cluster_assignments", None)
        ra = getattr(ds, "cluster_refill_added", None)
        ra_dict = ra[1] if (isinstance(ra, tuple) and len(ra) == 2 and isinstance(ra[1], dict)) else (ra if isinstance(ra, dict) else None)
        ds_sig.append({
            "id": did,
            "obj_id": id(ds),
            "label": getattr(ds, "label", None),
            "color": getattr(ds, "color", None),
            "paths": list(getattr(ds, "paths", None) or ()),
            "consensus_chemistry": getattr(ds, "consensus_chemistry", None),
            "family_scan_chemistry": getattr(ds, "family_scan_chemistry", None),
            "chemistry_metadata": _safe_json_obj(getattr(ds, "chemistry_metadata", None)),
            "molecule_groups": _safe_json_obj(getattr(ds, "molecule_groups", None)),
            "joint_dedup": getattr(ds, "joint_dedup", None),
            "read_pool": _safe_json_obj(getattr(ds, "read_pool", None)),
            "available_layers": _safe_json_obj(getattr(ds, "available_layers", None)),
            "companion_layers": _safe_json_obj(getattr(ds, "companion_layers", None)),
            "derived_layers": _safe_json_obj(getattr(ds, "derived_layers", None)),
            "cluster_fit_id": getattr(ds, "cluster_fit_id", None),
            "cluster_fit_revision": getattr(ds, "cluster_fit_revision", None),
            "cluster_assignments": _safe_json_obj(ca) if isinstance(ca, dict) else None,
            "cluster_refill_added": _safe_json_obj(ra_dict),
            "cluster_refill_meta": _safe_json_obj(getattr(ds, "cluster_refill_meta", None)),
            "cluster_element_info": _safe_json_obj(getattr(ds, "cluster_element_info", None)),
            "cluster_model": _safe_json_obj(getattr(ds, "cluster_model", None)),
            "cluster_peak_regions": _safe_json_obj(getattr(ds, "cluster_peak_regions", None)),
            "cluster_feature_settings": _safe_json_obj(getattr(ds, "cluster_feature_settings", None)),
            "peak_regions": _safe_json_obj(getattr(ds, "peak_regions", None)),
        })
    ov_sig = _safe_json_obj(getattr(ws, "modification_overlays", None) or {})
    tr_sig = _safe_json_obj(getattr(ws, "orthogonal_tracks", None) or [])
    ann_state = getattr(ws, "annotation_state", None)
    ann_files = getattr(ann_state, "files", None) or {}
    ann_sig = {
        "files": sorted((str(k), str(getattr(v, "path", "")), bool(getattr(v, "active", False))) for k, v in ann_files.items()),
        "enabled_types": _safe_json_obj(getattr(ann_state, "enabled_types", None)),
        "confidence_thresholds": _safe_json_obj(getattr(ann_state, "confidence_thresholds", None)),
        "type_colors": _safe_json_obj(getattr(ann_state, "type_colors", None)),
    }
    rs_sig = {
        "quality_filters": _safe_json_obj(getattr(ws, "quality_filters", None)),
        "infer_legacy_layers": bool(getattr(ws, "infer_legacy_layers", True)),
        "legacy_nuc_min_size": int(getattr(ws, "legacy_nuc_min_size", 90)),
        "drop_short_terminal_footprints": bool(getattr(ws, "drop_short_terminal_footprints", True)),
        "short_terminal_footprint_bp": int(getattr(ws, "short_terminal_footprint_bp", 90)),
        "revision": read_settings_revision(ws),
    }
    # Include actual panel_genomes storage (dataset_genomes, panel_genome_loci, genome_contexts)
    # and full mutable consensus_workflow_jobs state (filters, curation, stages) (R11-H04).
    raw_ctxs = getattr(ws, "genome_contexts", None) or {}
    ctx_sig = sorted(
        (
            str(k),
            str(getattr(c, "fasta_path", "") or ""),
            str(getattr(c, "gtf_path", "") or ""),
            _safe_json_obj(getattr(c, "circular_chroms", None)),
            _safe_json_obj(getattr(c, "_panel_genome_spec", None)),
        )
        for k, c in (raw_ctxs.items() if isinstance(raw_ctxs, dict) else [])
    )
    ref_sig = {
        "fasta_path": getattr(ws, "fasta_path", None),
        "current_genome": getattr(ws, "current_genome", None),
        "gtf_path": getattr(ws, "gtf_path", None),
        "reference_pairs": _safe_json_obj(getattr(ws, "reference_pairs", None)),
        "plasmid_metadata": _safe_json_obj(getattr(ws, "plasmid_metadata", None)),
        "circular_chroms": _safe_json_obj(getattr(ws, "circular_chroms", None)),
        "linear_chrom_overrides": sorted(str(x) for x in (getattr(ws, "linear_chrom_overrides", None) or ())),
        "genome_declaration_rev": int(getattr(ws, "genome_declaration_rev", 0) or 0),
        "genome_declarations": _safe_json_obj(getattr(ws, "genome_declarations", None)),
        "genome_contexts": ctx_sig,
        "dataset_genomes": _safe_json_obj(ws.__dict__.get("dataset_genomes")),
        "panel_genome_loci": _safe_json_obj(ws.__dict__.get("panel_genome_loci")),
        "ws_peak_regions": _safe_json_obj(getattr(ws, "peak_regions", None)),
    }
    cw_jobs = ws.__dict__.get("consensus_workflow_jobs")
    cw_items = []
    if isinstance(cw_jobs, dict):
        for jid, j in sorted(cw_jobs.items()):
            if isinstance(j, dict):
                cur_obj = j.get("_curation")
                cur_hist = cur_obj.get("history") if isinstance(cur_obj, dict) else None
                cur_undo = cur_obj.get("undo_stack") if isinstance(cur_obj, dict) else None
                cw_items.append((
                    str(jid),
                    str(j.get("status") or ""),
                    str(j.get("artifact_dir") or ""),
                    str(j.get("view_stage") or ""),
                    str(j.get("message") or ""),
                    _safe_json_obj(j.get("filters")),
                    _safe_json_obj(j.get("_assignment_view_refs")),
                    _safe_json_obj(cur_hist),
                    _safe_json_obj(cur_undo),
                ))
            else:
                cw_items.append((
                    str(jid),
                    str(getattr(j, "status", "")),
                    str(getattr(j, "artifact_dir", "")),
                    "",
                    "",
                    None,
                    None,
                    None,
                    None,
                ))
    cw_sig = {
        "active": ws.__dict__.get("consensus_workflow_active"),
        "jobs": cw_items,
    }
    # R19-H04: Include Accessibility jobs in live mutation signature so concurrent job
    # submission/completion/removal cannot be silently overwritten by staged replacement!
    acc_jobs = ws.__dict__.get("accessibility_jobs")
    acc_items = []
    if isinstance(acc_jobs, dict):
        for jid, j in sorted(acc_jobs.items()):
            if isinstance(j, dict):
                acc_items.append((
                    str(jid),
                    str(j.get("status") or ""),
                    str(j.get("artifact_dir") or ""),
                    str(j.get("message") or ""),
                    j.get("finished_at"),
                    bool(isinstance(j.get("result"), dict)),
                ))
            else:
                acc_items.append((
                    str(jid),
                    str(getattr(j, "status", "")),
                    str(getattr(j, "artifact_dir", "")),
                    "",
                    None,
                    False,
                ))
    acc_sig = {"jobs": acc_items}
    # Include workspace-owned nucleosome calibration configurations so same-generation nuc_active
    # installations invalidate earlier safety receipts before destructive replacement (R12-H03).
    nuc_active_raw = getattr(ws, "nuc_active", None)
    nuc_items = []
    if isinstance(nuc_active_raw, dict):
        for ds_k, cfg in sorted(nuc_active_raw.items(), key=lambda kv: str(kv[0])):
            cals_obj = getattr(cfg, "calibrations", None)
            if isinstance(cals_obj, dict):
                cal_sig = sorted((str(p), str(getattr(c, "settings_hash", "")), str(getattr(c, "digest", c))) for p, c in cals_obj.items())
            else:
                cal_sig = _safe_json_obj(getattr(cfg, "calibration", None))
            nuc_items.append((
                str(ds_k),
                str(getattr(cfg, "settings_hash", "")),
                _safe_json_obj(getattr(cfg, "settings", None)),
                _safe_json_obj(getattr(cfg, "policy", None)),
                cal_sig,
            ))
    nuc_sig = {
        "session_gen": int(getattr(ws, "nuc_session_generation", 0) or 0),
        "active": nuc_items,
    }
    cat_sig = _safe_json_obj(getattr(ws, "_catalog_members", None))
    # Include current-generation live frontend analysis state (excluding pure viewport pan chrom/start/end).
    live_fe_sig: Any = None
    raw_live = getattr(ws, "live_figure_state", None)
    if isinstance(raw_live, dict):
        live_gen = raw_live.get("workspace_generation")
        if live_gen is None or int(live_gen) == workspace_generation(ws):
            fe = raw_live.get("frontend_state")
            if isinstance(fe, dict):
                live_fe_sig = _safe_json_obj({
                    k: v for k, v in fe.items()
                    if k not in ("chrom", "start", "end", "viewport", "sessionManifest", "timestamp")
                })
    return sha256_hex(canonical_json_bytes({
        "mut_rev": workspace_mutation_rev(ws),
        "ds": ds_sig,
        "ov": ov_sig,
        "tr": tr_sig,
        "ann": ann_sig,
        "rs": rs_sig,
        "ref": ref_sig,
        "cw": cw_sig,
        "acc": acc_sig,
        "nuc": nuc_sig,
        "cat": cat_sig,
        "live_fe": live_fe_sig,
    }))


def _runtime_bucket_locked(state: Any) -> dict[str, Any]:
    """Return (or lazily attach) the workspace runtime bucket; caller MUST already hold ``_BRIDGE_LOCK`` (R14-L02)."""
    ws = workspace_state(state)
    bucket = ws.__dict__.get("_checkpoint_runtime")
    if not isinstance(bucket, dict):
        bucket = {
            "tabs": {},            # tab_id -> {last_seen, window_id, visible}
            "pending_op": None,    # legacy alias kept in sync with pending_hydrate / pending_captures[0]
            "pending_hydrate": None,
            "pending_captures": [],  # FIFO queue of active capture ops (M11)
            "ops": {},             # op_id -> {op_id, type, event, result, error, created_at}
            "prepared": {},        # prepare_id -> {candidate, checkpoint_id, base_gen, ...}
            "idempotency": {},     # (action, key) -> {fingerprint, base_generation, response}
            "idempotency_inflight": {},  # (action, key) -> {fingerprint, event}
            # Per-operation protection tokens owned by ws:
            # token -> {"store": store, "project_id": pid, "owner_epoch": int, "owner_generation": int|None, ...}
            "protection_tokens": {},
            "committed_hydration": None,
            "recovery_seq": 0,
            "last_committed_recovery_seq": 0,
            "recovery_write_lock": threading.Lock(),
            "workspace_tx_lock": threading.RLock(),
        }
        ws.__dict__["_checkpoint_runtime"] = bucket
    elif "workspace_tx_lock" not in bucket:
        bucket["workspace_tx_lock"] = threading.RLock()
    return bucket


def _runtime_bucket(state: Any) -> dict[str, Any]:
    with _BRIDGE_LOCK:
        return _runtime_bucket_locked(state)


def _ws_owner_id(ws: Any) -> str:
    """Stable per-workspace identity for ownership checks on safety protection tokens."""
    return f"ws:{id(ws)}"


def _frontend_has_protectable_work(fe: Any) -> bool:
    """Delegate to canonical protectable-work predicate shared with checkpoint/recovery summaries (R8-H07, R8-M15)."""
    from services.checkpoint_schema import frontend_has_protectable_work
    if not isinstance(fe, dict):
        return False
    if frontend_has_protectable_work(fe):
        return True
    for extra_key in ("datasets", "orthogonalTracks", "annotationFiles", "modificationOverlays"):
        val = fe.get(extra_key)
        if isinstance(val, list) and len(val) > 0:
            return True
    if fe.get("fastaPath") or fe.get("currentGenome") or fe.get("hasFasta"):
        return True
    hub = fe.get("featureHub")
    if isinstance(hub, dict):
        if isinstance(hub.get("pinned"), list) and len(hub["pinned"]) > 0:
            return True
        if hub.get("overlay") or hub.get("find"):
            return True
    return False


def _workspace_is_empty_locked(ws: Any, dafc_state: Any = None) -> bool:
    """Caller must hold ``state_lock(ws)``. Returns True iff NO protectable work is loaded (H01)."""
    if getattr(ws, "datasets", None):
        return False
    if getattr(ws, "orthogonal_tracks", None):
        return False
    if getattr(ws, "modification_overlays", None):
        return False
    ann_state = getattr(ws, "annotation_state", None)
    if ann_state is not None and getattr(ann_state, "files", None):
        return False
    if dafc_state is not None and getattr(dafc_state, "cool_file", None):
        return False
    # Reference-only work: FASTA, genome, GTF, reference pairs, plasmids, panel genomes (H01).
    if (
        getattr(ws, "fasta_path", None)
        or getattr(ws, "current_genome", None)
        or getattr(ws, "gtf_path", None)
        or getattr(ws, "reference_pairs", None)
        or getattr(ws, "plasmid_metadata", None)
        or getattr(ws, "plasmid_sequences", None)
    ):
        return False
    for ctx in (getattr(ws, "genome_contexts", None) or {}).values():
        if (
            getattr(ctx, "fasta_path", None)
            or getattr(ctx, "current_genome", None)
            or getattr(ctx, "gtf_path", None)
            or getattr(ctx, "datasets", None)
        ):
            return False
    # Completed/active consensus runs or opened Hub scans.
    if ws.__dict__.get("consensus_workflow_jobs"):
        return False
    if ws.__dict__.get("scan_registry"):
        return False
    # Durable frontend-only work recorded for the current generation (Hub, selectedFeatures, etc.) (H01).
    cur_gen = workspace_generation(ws)
    live = getattr(ws, "live_figure_state", None)
    if isinstance(live, dict):
        live_gen = live.get("workspace_generation")
        if live_gen is None or int(live_gen) == cur_gen:
            if _frontend_has_protectable_work(live.get("frontend_state")):
                return False
    return True


def _record_protection_token(
    ws: Any,
    target_checkpoint_id: str,
    store: CheckpointStore,
    protection_token: str,
    *,
    owner_epoch: int,
    owner_generation: Optional[int] = None,
    backup_id: Optional[str] = None,
    ttl_seconds: float = 180.0,
) -> None:
    """Track an operation-owned safety protection token on ``ws`` for disposal/project-switch cleanup."""
    if not target_checkpoint_id or not protection_token:
        return
    now_mono = time.monotonic()
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        prot_map = bucket.setdefault("protection_tokens", {})
        # Prune expired unclaimed workspace bookkeeping alongside store reservations (R12-M04).
        for old_tok, old_ent in list(prot_map.items()):
            if not isinstance(old_ent, dict):
                prot_map.pop(old_tok, None)
                continue
            exp_ts = old_ent.get("expires")
            if old_ent.get("claimed_by") is None and isinstance(exp_ts, (int, float)) and exp_ts <= now_mono:
                prot_map.pop(old_tok, None)
        prot_map[str(protection_token)] = {
            "store": store,
            "project_id": store.project_id,
            "owner_epoch": int(owner_epoch),
            "owner_generation": int(owner_generation) if owner_generation is not None else None,
            "target_id": str(target_checkpoint_id),
            "backup_id": str(backup_id) if backup_id else None,
            "claimed_by": None,
            "expires": now_mono + max(1.0, float(ttl_seconds)),
        }


def _claim_protection_tokens_for_op(
    ws: Any,
    op_id: str,
    store: CheckpointStore,
    target_checkpoint_id: Optional[str],
    *,
    owner_epoch: int,
    owner_generation: Optional[int] = None,
    expected_mutation_sig: Optional[str] = None,
    expected_continuation_genome_id: Optional[str] = None,
    is_continuation_confirm: bool = False,
    explicit_token: Optional[str],
    ttl_seconds: Optional[float],
) -> list[tuple[CheckpointStore, str]]:
    """Atomically claim exclusive operation ownership of an explicitly supplied protection token (H02, R8-H08, R11-H04, R16-M04).

    Tokenless operations NEVER steal or claim another operation's protection token.
    Raises ``CheckpointRefusalError`` (409) if the token is already owned by another operation,
    originated from a superseded workspace generation, workspace mutated after safety capture,
    or is expired/mismatched/missing.
    """
    if not explicit_token:
        return []
    tok = str(explicit_token)
    owner_id = _ws_owner_id(ws)
    status = store.claim_protection_token(
        tok,
        op_id=op_id,
        ttl_seconds=ttl_seconds,
        expected_target_id=target_checkpoint_id,
        expected_owner_ws_id=owner_id,
        expected_owner_epoch=owner_epoch,
        expected_owner_generation=owner_generation,
        expected_mutation_sig=expected_mutation_sig,
        expected_continuation_genome_id=expected_continuation_genome_id,
        is_continuation_confirm=is_continuation_confirm,
    )
    if status == "in_use":
        raise CheckpointRefusalError(
            "reservation_in_use",
            "Safety checkpoint protection token is already in use by another active operation.",
            remediation="Wait for the other operation to finish or create a new safety checkpoint.",
            status_code=409,
            category="conflict",
        )
    if status == "mutated":
        raise CheckpointRefusalError(
            "workspace_mutated",
            "Workspace state changed after the safety backup was captured; refusing to proceed with an outdated backup.",
            remediation="Capture a fresh safety checkpoint and retry.",
            status_code=409,
            category="conflict",
        )
    if status != "ok":
        raise CheckpointRefusalError(
            "reservation_expired",
            "Safety checkpoint protection expired or does not match this target/workspace.",
            remediation="Create a fresh safety checkpoint and retry.",
            status_code=409,
            category="conflict",
        )
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        prot_map = bucket.setdefault("protection_tokens", {})
        entry = prot_map.get(tok)
        if isinstance(entry, dict):
            entry["claimed_by"] = op_id
    return [(store, tok)]


def release_protection_token_for_request(
    state: Any,
    protection_token: str,
    *,
    project_id: Optional[str] = None,
    request: Any = None,
) -> dict[str, Any]:
    """Explicitly release an UNCLAIMED safety protection token (R11-H10, R11-M02, R12-H09).

    NEVER cancels a token actively claimed by an in-flight backend operation; returns
    ``released: False`` when the token is claimed, unknown, or owned by another workspace.
    """
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    owner_id = _ws_owner_id(ws)
    tok = str(protection_token or "").strip()
    if not tok:
        return {"success": True, "released": False}
    store: Optional[CheckpointStore] = None
    now_mono = time.monotonic()
    with _BRIDGE_LOCK:
        bucket = ws.__dict__.get("_checkpoint_runtime")
        prot_map = bucket.get("protection_tokens") if isinstance(bucket, dict) else None
        if isinstance(prot_map, dict):
            for old_tok, old_ent in list(prot_map.items()):
                if not isinstance(old_ent, dict):
                    prot_map.pop(old_tok, None)
                    continue
                exp_ts = old_ent.get("expires")
                if old_ent.get("claimed_by") is None and isinstance(exp_ts, (int, float)) and exp_ts <= now_mono:
                    prot_map.pop(old_tok, None)
            if tok in prot_map:
                ent = prot_map.get(tok)
                if isinstance(ent, dict):
                    if ent.get("claimed_by") is not None:
                        # Actively claimed by an in-flight backend operation: refuse generic cancellation (R12-H09)!
                        return {"success": True, "released": False}
                    store = ent.get("store")
    if store is None:
        pid = project_id or workspace_project_id(ws, create=False)
        if pid and valid_project_id(pid):
            store = CheckpointStore(pid)
    released = False
    if store is not None:
        released = bool(store.release_protection_token(tok, expected_owner_ws_id=owner_id))
    if released:
        with _BRIDGE_LOCK:
            bucket = ws.__dict__.get("_checkpoint_runtime")
            prot_map = bucket.get("protection_tokens") if isinstance(bucket, dict) else None
            if isinstance(prot_map, dict):
                ent = prot_map.get(tok)
                if isinstance(ent, dict) and ent.get("claimed_by") is None:
                    prot_map.pop(tok, None)
    return {"success": True, "released": released}


def _release_protection_tokens(
    ws: Any,
    tokens: list[tuple[CheckpointStore, str]],
    *,
    op_id: Optional[str] = None,
) -> None:
    """Release ONLY the protection tokens exclusively owned by ``op_id`` (outside ``_BRIDGE_LOCK``) (H02)."""
    if not tokens:
        return
    owner_id = _ws_owner_id(ws)
    to_release: list[tuple[CheckpointStore, str]] = []
    with _BRIDGE_LOCK:
        bucket = ws.__dict__.get("_checkpoint_runtime")
        prot_map = bucket.get("protection_tokens") if isinstance(bucket, dict) else None
        for pstore, ptok in tokens:
            tok = str(ptok)
            if isinstance(prot_map, dict):
                entry = prot_map.get(tok)
                if isinstance(entry, dict):
                    if op_id is not None and entry.get("claimed_by") not in (None, op_id):
                        continue
                    prot_map.pop(tok, None)
                    to_release.append((entry["store"], tok))
                    continue
            to_release.append((pstore, tok))
    for pstore, ptok in to_release:
        try:
            pstore.release_protection_token(ptok, op_id=op_id, expected_owner_ws_id=owner_id)
        except Exception:
            pass


def _release_protection_claim_for_continuation(
    ws: Any,
    tokens: list[tuple[CheckpointStore, str]],
    *,
    op_id: str,
    ttl_seconds: float = 180.0,
    new_mutation_sig: Optional[str] = None,
    new_owner_generation: Optional[int] = None,
    continuation_genome_id: Optional[str] = None,
    continuation_confirm_only: bool = False,
) -> None:
    """Downgrade an actively claimed protection token back to an unclaimed bounded reservation
    when an operation pauses for explicit user confirmation (R14-M10, R15-M07, R16-M04)."""
    if not tokens:
        return
    owner_id = _ws_owner_id(ws)
    exp = time.monotonic() + max(1.0, float(ttl_seconds))
    for pstore, ptok in tokens:
        tok = str(ptok)
        try:
            kept = pstore.release_protection_claim_keep_reservation(
                tok,
                op_id=op_id,
                ttl_seconds=ttl_seconds,
                expected_owner_ws_id=owner_id,
                new_mutation_sig=new_mutation_sig,
                new_owner_generation=new_owner_generation,
                continuation_genome_id=continuation_genome_id,
                continuation_confirm_only=continuation_confirm_only,
            )
        except Exception:
            kept = False
        with _BRIDGE_LOCK:
            bucket = ws.__dict__.get("_checkpoint_runtime")
            prot_map = bucket.get("protection_tokens") if isinstance(bucket, dict) else None
            if isinstance(prot_map, dict):
                entry = prot_map.get(tok)
                if isinstance(entry, dict) and entry.get("claimed_by") == op_id:
                    if kept:
                        entry["claimed_by"] = None
                        entry["expires"] = exp
                        if new_mutation_sig is not None:
                            entry["owner_mutation_sig"] = str(new_mutation_sig)
                        if new_owner_generation is not None:
                            entry["owner_generation"] = int(new_owner_generation)
                    else:
                        prot_map.pop(tok, None)


def _release_workspace_protection_tokens(
    ws: Any,
    *,
    exclude_project_id: Optional[str] = None,
    max_owner_epoch: Optional[int] = None,
) -> None:
    """Pop protection tokens owned by ``ws`` (scoped by ``max_owner_epoch``) and release OUTSIDE (H02)."""
    owner_id = _ws_owner_id(ws)
    to_release: list[tuple[CheckpointStore, str]] = []
    with _BRIDGE_LOCK:
        bucket = ws.__dict__.get("_checkpoint_runtime")
        if isinstance(bucket, dict):
            prot_map = bucket.get("protection_tokens")
            if isinstance(prot_map, dict):
                for tok, entry in list(prot_map.items()):
                    if not isinstance(entry, dict):
                        prot_map.pop(tok, None)
                        continue
                    if max_owner_epoch is not None and int(entry.get("owner_epoch", 0)) > int(max_owner_epoch):
                        continue
                    if exclude_project_id is not None and entry.get("project_id") == exclude_project_id:
                        continue
                    prot_map.pop(tok, None)
                    to_release.append((entry["store"], tok))
    for pstore, ptok in to_release:
        try:
            pstore.release_protection_token(
                ptok,
                expected_owner_ws_id=owner_id,
                max_owner_epoch=max_owner_epoch,
            )
        except Exception:
            pass


def _sync_pending_op_locked(bucket: dict[str, Any]) -> None:
    """Caller holds ``_BRIDGE_LOCK``. Keep ``pending_op`` synchronized with ``pending_hydrate`` + FIFO ``pending_captures`` (M11)."""
    hyd = bucket.get("pending_hydrate")
    if isinstance(hyd, dict) and (hyd.get("done") or hyd.get("superseded")):
        bucket["pending_hydrate"] = None
        hyd = None
    caps = bucket.get("pending_captures")
    if isinstance(caps, list):
        caps[:] = [c for c in caps if isinstance(c, dict) and not c.get("done")]
    else:
        caps = []
        bucket["pending_captures"] = caps
    if isinstance(hyd, dict):
        bucket["pending_op"] = hyd
    elif caps:
        bucket["pending_op"] = caps[0]
    else:
        bucket["pending_op"] = None


def retire_obsolete_bridge_ops_locked(
    state: Any,
    *,
    new_generation: int,
) -> tuple[list[threading.Event], list[dict[str, Any]]]:
    """Caller holds ``state_lock(ws)``. Atomically mark older hydrate ops superseded and pop
    obsolete prepared entries under ``_BRIDGE_LOCK``. Caller MUST signal the returned events
    and dispose the returned prepared items AFTER releasing locks (R5-8, R5-9)."""
    ws = workspace_state(state)
    new_pid = workspace_project_id(ws, create=False)
    new_epoch = workspace_project_epoch(ws)
    events_to_set: list[threading.Event] = []
    stale_prepared: list[dict[str, Any]] = []
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        for existing_op in list((bucket.get("ops") or {}).values()):
            if (
                isinstance(existing_op, dict)
                and existing_op.get("type") == "hydrate"
                and int(existing_op.get("workspace_generation", -1)) < int(new_generation)
            ):
                existing_op["superseded"] = True
                if not existing_op.get("done"):
                    existing_op["done"] = True
                    existing_op["result"] = {
                        "hydrated": False,
                        "stale": True,
                        "superseded_by_generation": int(new_generation),
                        "workspace_generation": existing_op.get("workspace_generation"),
                    }
                    events_to_set.append(existing_op["event"])
                if bucket.get("pending_hydrate") is existing_op:
                    bucket["pending_hydrate"] = None
        _sync_pending_op_locked(bucket)
        prepared_map = bucket.get("prepared") or {}
        for prep_key in list(prepared_map):
            item = prepared_map[prep_key]
            if (
                int(item.get("base_generation", -1)) < int(new_generation)
                or item.get("project_id") != new_pid
                or int(item.get("project_epoch", -1)) != int(new_epoch)
            ):
                stale_prepared.append(prepared_map.pop(prep_key))
    return events_to_set, stale_prepared


def record_committed_hydration(state: Any, hydration: dict[str, Any]) -> None:
    """Record the committed hydration payload for the workspace's current generation."""
    if state is None or not isinstance(hydration, dict):
        return
    ws = workspace_state(state)
    hydration_copy = copy.deepcopy(hydration)
    with _BRIDGE_LOCK:
        _runtime_bucket_locked(ws)["committed_hydration"] = hydration_copy


def _rollback_deferred_commit(state: Any, hydration: Optional[dict[str, Any]]) -> None:
    """Atomically roll back an unpublished live workspace swap when durable reveal fails (R16-H02)."""
    if not isinstance(hydration, dict):
        return
    rb = hydration.pop("_deferred_rollback", None)
    hydration.pop("_deferred_finalize", None)
    hydration.pop("_deferred_hydrate_op", None)
    hydration.pop("_deferred_committed_copy", None)
    hydration.pop("_deferred_bridge_spec", None)
    if callable(rb):
        rb()


def _apply_bridge_replacement_locked(
    bucket: dict[str, Any],
    *,
    new_gen: int,
    new_pid: Optional[str],
    new_epoch: int,
    prev_ws_info: dict[str, Any],
) -> tuple[list[threading.Event], list[dict[str, Any]]]:
    """Fixed pure-in-memory bookkeeping applied inside ``_BRIDGE_LOCK`` (leaf-only, zero callbacks, R19-M04)."""
    ev_list: list[threading.Event] = []
    prep_list: list[dict[str, Any]] = []
    bucket["last_replacement"] = {
        "workspace_generation": int(new_gen),
        **prev_ws_info,
    }
    for existing_op in list((bucket.get("ops") or {}).values()):
        if (
            isinstance(existing_op, dict)
            and existing_op.get("type") == "hydrate"
            and int(existing_op.get("workspace_generation", -1)) < int(new_gen)
        ):
            existing_op["superseded"] = True
            if not existing_op.get("done"):
                existing_op["done"] = True
                existing_op["result"] = {
                    "hydrated": False,
                    "stale": True,
                    "superseded_by_generation": int(new_gen),
                    "workspace_generation": existing_op.get("workspace_generation"),
                }
                ev_list.append(existing_op["event"])
            if bucket.get("pending_hydrate") is existing_op:
                bucket["pending_hydrate"] = None
    prepared_map = bucket.get("prepared") or {}
    for prep_key in list(prepared_map):
        item = prepared_map[prep_key]
        if (
            int(item.get("base_generation", -1)) < int(new_gen)
            or item.get("project_id") != new_pid
            or int(item.get("project_epoch", -1)) != int(new_epoch)
        ):
            prep_list.append(prepared_map.pop(prep_key))
    return ev_list, prep_list


def _publish_deferred_hydration(
    state: Any,
    hydration: dict[str, Any],
    *,
    expected_manifest_rev: Optional[int] = None,
    manifest_project_id: Optional[str] = None,
) -> None:
    """Publish deferred hydration payload & pending hydrate op AFTER durable commit completes (R10-H02, R12-M01, R16-H02).

    When ``expected_manifest_rev`` and ``manifest_project_id`` are supplied, re-verifies inside
    ``state_lock(ws)`` that no concurrent peer rename/edit advanced the manifest revision between
    the pre-publish check and sampling ``final_rev``. If a concurrent edit intervened, marks
    ``metadata_stale=True`` and publishes a revision strictly below the newer authoritative revision
    so NO consumer can ever cache stale checkpoint metadata at the latest revision!
    """
    from services.workspace_generation import current_manifest_revision
    ws = workspace_state(state)
    hydration.pop("_deferred_rollback", None)
    deferred_finalize = hydration.pop("_deferred_finalize", None)
    deferred_bridge_spec = hydration.pop("_deferred_bridge_spec", None)
    new_op = hydration.pop("_deferred_hydrate_op", None)
    committed_copy = hydration.pop("_deferred_committed_copy", None)
    superseded_events: list[threading.Event] = []
    stale_prepared_to_dispose: list[dict[str, Any]] = []
    with state_lock(ws):
        final_rev = checkpoint_revision(ws)
        stale_now = bool(hydration.get("metadata_stale"))
        if (
            not stale_now
            and manifest_project_id
            and expected_manifest_rev is not None
            and current_manifest_revision(manifest_project_id) != expected_manifest_rev
        ):
            stale_now = True
            hydration["metadata_stale"] = True
        if stale_now:
            final_rev = max(0, int(final_rev) - 1)
        hydration["checkpoint_revision"] = final_rev
        if isinstance(committed_copy, dict):
            if stale_now:
                committed_copy["metadata_stale"] = True
            committed_copy["checkpoint_revision"] = final_rev
        else:
            committed_copy = copy.deepcopy(hydration)
        new_gen = int(hydration.get("workspace_generation", workspace_generation(ws)))
        with _BRIDGE_LOCK:
            bucket = _runtime_bucket_locked(ws)
            if isinstance(deferred_bridge_spec, dict):
                superseded_events, stale_prepared_to_dispose = _apply_bridge_replacement_locked(
                    bucket,
                    new_gen=int(deferred_bridge_spec["new_gen"]),
                    new_pid=deferred_bridge_spec["new_pid"],
                    new_epoch=int(deferred_bridge_spec["new_epoch"]),
                    prev_ws_info=deferred_bridge_spec["prev_ws_info"],
                )
            if isinstance(new_op, dict):
                bucket["ops"][new_op["op_id"]] = new_op
                cur_hyd = bucket.get("pending_hydrate")
                if not isinstance(cur_hyd, dict) or int(cur_hyd.get("workspace_generation", -1)) <= new_gen:
                    bucket["pending_hydrate"] = new_op
                _prune_ops_locked(bucket)
            _sync_pending_op_locked(bucket)
            bucket["committed_hydration"] = committed_copy
    for ev in superseded_events:
        try:
            ev.set()
        except Exception:
            pass
    if stale_prepared_to_dispose:
        _dispose_prepared_items(stale_prepared_to_dispose, ws)
    if callable(deferred_finalize):
        deferred_finalize()
    if isinstance(new_op, dict):
        _wake_jupyter_pollers()


def dispose_workspace_checkpoints(state: Any) -> None:
    """Dispose any prepared candidate states, target reservations, and runtime bridge entries when a workspace expires."""
    if state is None:
        return
    ws = workspace_state(state)
    with _BRIDGE_LOCK:
        bucket = ws.__dict__.get("_checkpoint_runtime")
        if not isinstance(bucket, dict):
            return
        prepared = bucket.get("prepared") or {}
        items = [prepared.pop(pid) for pid in list(prepared)]
        bucket["pending_hydrate"] = None
        bucket["pending_captures"] = []
        bucket["pending_op"] = None
    _dispose_prepared_items(items, ws)
    _release_workspace_protection_tokens(ws)


# ---------------------------------------------------------------------------
# Connected browser tab & acknowledged capture/restore bridge
# ---------------------------------------------------------------------------

def note_browser_tab(
    state: Any,
    tab_id: Optional[str],
    *,
    window_id: Optional[str] = None,
    visible: Optional[bool] = None,
) -> None:
    """Record a lock-free heartbeat from an active browser tab on this workspace."""
    if state is None or not tab_id:
        return
    ws = workspace_state(state)
    now = time.monotonic()
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        entry = bucket["tabs"].get(str(tab_id)) or {}
        entry["last_seen"] = now
        if window_id:
            entry["window_id"] = str(window_id)
        if visible is not None:
            entry["visible"] = bool(visible)
        bucket["tabs"][str(tab_id)] = entry
        # Prune stale tabs
        cutoff = now - (BROWSER_TAB_ACTIVE_S * 4)
        for tid in [k for k, v in bucket["tabs"].items() if v.get("last_seen", 0) < cutoff]:
            bucket["tabs"].pop(tid, None)


def active_browser_tabs(state: Any) -> list[dict[str, Any]]:
    if state is None:
        return []
    ws = workspace_state(state)
    now = time.monotonic()
    with _BRIDGE_LOCK:
        bucket = ws.__dict__.get("_checkpoint_runtime")
        if not isinstance(bucket, dict):
            return []
        out = []
        for tid, info in list((bucket.get("tabs") or {}).items()):
            if now - float(info.get("last_seen", 0)) <= BROWSER_TAB_ACTIVE_S:
                out.append({"tab_id": tid, **info})
        return out


def pending_checkpoint_op(state: Any) -> Optional[dict[str, Any]]:
    """Lock-free peek of the next pending hydrate or FIFO-queued capture op awaiting a browser tab (M11)."""
    if state is None:
        return None
    ws = workspace_state(state)
    now = time.monotonic()
    with _BRIDGE_LOCK:
        bucket = ws.__dict__.get("_checkpoint_runtime")
        if not isinstance(bucket, dict):
            return None
        hyd = bucket.get("pending_hydrate")
        if isinstance(hyd, dict) and not hyd.get("done") and not hyd.get("superseded"):
            hyd_deadline = float(hyd.get("deadline", float(hyd.get("created_at", 0)) + 120.0))
            if int(hyd.get("active_waiters", 0)) > 0 or now <= hyd_deadline:
                return {
                    "op_id": hyd["op_id"],
                    "type": hyd["type"],
                    "workspace_generation": hyd.get("workspace_generation"),
                    "checkpoint_id": hyd.get("checkpoint_id"),
                    "target_window_id": hyd.get("target_window_id"),
                }
        caps = bucket.get("pending_captures") or []
        for op in caps:
            if not isinstance(op, dict) or op.get("done"):
                continue
            op_deadline = float(op.get("deadline", float(op.get("created_at", 0)) + 120.0))
            if now > op_deadline:
                continue
            return {
                "op_id": op["op_id"],
                "type": op["type"],
                "workspace_generation": op.get("workspace_generation"),
                "checkpoint_id": op.get("checkpoint_id"),
                "target_window_id": op.get("target_window_id"),
            }
        # Fallback for any direct test setting bucket["pending_op"] manually
        op = bucket.get("pending_op")
        if not isinstance(op, dict) or op.get("done") or op.get("superseded"):
            return None
        op_deadline = float(op.get("deadline", float(op.get("created_at", 0)) + 120.0))
        if now > op_deadline:
            return None
        return {
            "op_id": op["op_id"],
            "type": op["type"],
            "workspace_generation": op.get("workspace_generation"),
            "checkpoint_id": op.get("checkpoint_id"),
            "target_window_id": op.get("target_window_id"),
        }


def _wake_jupyter_pollers() -> None:
    """Nudge local JupyterState.version so useJupyterPolling reacts without waiting for the 10s heartbeat."""
    try:
        from services.runtime import current_workspace_id, get_lab_mode, get_public_mode
        if get_public_mode() or get_lab_mode() or current_workspace_id() is not None:
            return
        from state.runtime_state import get_jupyter_runtime_state
        jstate = get_jupyter_runtime_state()
        if jstate is not None and hasattr(jstate, "version"):
            jstate.version = int(jstate.version) + 1
    except Exception:
        pass


def request_browser_capture(
    state: Any,
    *,
    timeout: float = 30.0,
    window_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Ask a single unambiguous browser tab on ``state`` to settle pending refills and push fresh capture state.

    Returns the acknowledged browser payload dict, or None when no browser tab is connected.
    Raises ``CheckpointRefusalError`` on ambiguous multi-window capture or capture timeout.
    """
    ws = workspace_state(state)
    tabs = active_browser_tabs(ws)
    if not tabs:
        return None
    visible_tabs = [t for t in tabs if t.get("visible", True)]
    resolved_target = window_id
    if not resolved_target:
        if len(visible_tabs) > 1:
            raise CheckpointRefusalError(
                "ambiguous_browser_window",
                f"Multiple active browser windows ({len(visible_tabs)}) are connected to this workspace.",
                remediation="Close extra windows or specify window_id to choose which window to capture.",
                details={"windows": [t.get("window_id") or t["tab_id"] for t in visible_tabs]},
            )
        if len(visible_tabs) == 1:
            resolved_target = visible_tabs[0].get("window_id") or visible_tabs[0]["tab_id"]
        elif len(tabs) == 1:
            resolved_target = tabs[0].get("window_id") or tabs[0]["tab_id"]
        else:
            raise CheckpointRefusalError(
                "ambiguous_browser_window",
                f"Multiple background browser windows ({len(tabs)}) are connected to this workspace.",
                remediation="Focus one browser window, close extras, or specify window_id to capture.",
                details={"windows": [t.get("window_id") or t["tab_id"] for t in tabs]},
            )

    eff_timeout = validate_browser_timeout(timeout)
    op_id = "op-" + secrets.token_urlsafe(12)
    event = threading.Event()
    cur_gen = workspace_generation(ws)
    now_m = time.monotonic()
    op = {
        "op_id": op_id,
        "type": "capture",
        "workspace_generation": cur_gen,
        "target_window_id": resolved_target,
        "created_at": now_m,
        "deadline": now_m + max(120.0, eff_timeout),
        "event": event,
        "done": False,
        "result": None,
        "error": None,
    }
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        _prune_ops_locked(bucket)
        live_caps = [
            c for c in (bucket.get("pending_captures") or [])
            if isinstance(c, dict) and not c.get("done")
        ]
        if len(live_caps) >= 64:
            raise CheckpointRefusalError(
                "too_many_pending_captures",
                "Too many concurrent browser capture operations are pending on this workspace.",
                remediation="Wait for in-flight checkpoint captures to complete before starting more.",
                status_code=429,
                category="conflict",
            )
        bucket["ops"][op_id] = op
        bucket.setdefault("pending_captures", []).append(op)
        _sync_pending_op_locked(bucket)
    _wake_jupyter_pollers()

    completed = False
    try:
        completed = event.wait(eff_timeout)
    finally:
        with _BRIDGE_LOCK:
            bucket = _runtime_bucket_locked(ws)
            caps = bucket.get("pending_captures")
            if isinstance(caps, list):
                bucket["pending_captures"] = [c for c in caps if c is not op]
            if not completed:
                op["done"] = True
            _sync_pending_op_locked(bucket)
    if not completed:
        raise CheckpointRefusalError(
            "browser_capture_timeout",
            f"Timed out after {timeout:.1f}s waiting for the connected browser tab to settle and capture state.",
            remediation="Check that the browser tab is responsive (or pass wait_for_browser=False for a headless snapshot).",
            details={"op_id": op_id},
        )
    if op.get("error") is not None:
        err = op["error"]
        if isinstance(err, dict):
            raw_details = err.get("details")
            safe_details = dict(raw_details) if isinstance(raw_details, dict) else ({"raw": str(raw_details)} if raw_details is not None else {})
            raise CheckpointRefusalError(
                str(err.get("code") or "browser_capture_failed"),
                str(err.get("message") or "Browser capture failed."),
                remediation=str(err.get("remediation") or ""),
                details=safe_details,
            )
        raise CheckpointRefusalError("browser_capture_failed", str(err) or "Browser capture failed.")
    return op.get("result")


def _to_inert_json_value(value: Any, *, _depth: int = 0) -> Any:
    """Copy caller-provided bridge payloads into pure built-in JSON primitives BEFORE acquiring
    ``state_lock`` or ``_BRIDGE_LOCK`` so custom ``__deepcopy__``/mapping hooks can NEVER run
    under any lock (R20-M02)."""
    if _depth > 64:
        raise ValueError("Bridge payload nesting depth exceeded.")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return float(value)
    if isinstance(value, str):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _to_inert_json_value(v, _depth=_depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_inert_json_value(item, _depth=_depth + 1) for item in value]
    return str(value)


def acknowledge_browser_capture(
    state: Any,
    *,
    op_id: str,
    payload: Optional[dict[str, Any]] = None,
    error: Optional[Any] = None,
    has_error: Optional[bool] = None,
    window_id: Optional[str] = None,
) -> dict[str, Any]:
    """Acknowledge a pending browser capture op.

    Successful ACKs MUST explicitly supply both non-boolean integer ``workspace_generation``
    matching the issued op AND live workspace generation, and ``window_id`` matching
    ``target_window_id`` when targeted. Error ACKs ALSO validate ``window_id`` and distinguish
    absent (``None``) from empty/falsy errors (H11, R8-H14).
    """
    ws = workspace_state(state)
    ev_to_set: Optional[threading.Event] = None
    live_gen = workspace_generation(ws)
    live_ds_ids = list((getattr(ws, "datasets", None) or {}).keys())
    has_live_datasets = bool(live_ds_ids)
    is_error = bool(has_error) if has_error is not None else (error is not None)

    # R20-M02: Normalize and validate incoming payload/error completely BEFORE acquiring _BRIDGE_LOCK!
    safe_payload = _to_inert_json_value(payload) if isinstance(payload, dict) else None
    ack_win = (
        str(window_id)
        if isinstance(window_id, str)
        else (
            window_id
            if window_id is not None
            else (safe_payload.get("window_id") if isinstance(safe_payload, dict) else None)
        )
    )
    pre_validation_err: Optional[dict[str, Any]] = None
    raw_ack_gen: Any = None
    safe_error_obj: Any = None
    if not is_error:
        fe_val = safe_payload.get("frontend_state") if isinstance(safe_payload, dict) else None
        if not isinstance(safe_payload, dict) or not isinstance(fe_val, dict) or len(fe_val) == 0:
            pre_validation_err = {
                "success": False,
                "error": "Successful capture acknowledgement must include a non-empty frontend_state object.",
                "code": "capture_payload_required",
                "status_code": 400,
            }
        elif safe_payload.get("viewport") is not None and not isinstance(safe_payload.get("viewport"), dict):
            pre_validation_err = {
                "success": False,
                "error": "Capture acknowledgement viewport must be an object.",
                "code": "invalid_capture_ack",
                "status_code": 400,
            }
        elif safe_payload.get("panel_read_scopes") is not None and not isinstance(safe_payload.get("panel_read_scopes"), dict):
            pre_validation_err = {
                "success": False,
                "error": "Capture acknowledgement panel_read_scopes must be an object.",
                "code": "invalid_capture_ack",
                "status_code": 400,
            }
        elif has_live_datasets:
            scopes_val = safe_payload.get("panel_read_scopes")
            from services.checkpoint_schema import required_visible_panel_targets
            req_targets = required_visible_panel_targets(
                {"datasets": [{"id": did} for did in live_ds_ids]},
                fe_val,
            )
            if not isinstance(scopes_val, dict):
                pre_validation_err = {
                    "success": False,
                    "error": "Capture acknowledgement for a workspace with datasets must include panel_read_scopes.",
                    "code": "capture_scope_incomplete",
                    "status_code": 400,
                }
            elif req_targets:
                missing_or_unsettled: list[str] = []
                for skey, did in req_targets:
                    sv = scopes_val.get(skey)
                    if not isinstance(sv, dict) or not isinstance(sv.get("displayed_ids"), list):
                        missing_or_unsettled.append(skey)
                    elif sv.get("dataset_id") is not None and str(sv.get("dataset_id")) != did:
                        missing_or_unsettled.append(skey)
                if missing_or_unsettled:
                    pre_validation_err = {
                        "success": False,
                        "error": f"Capture acknowledgement is missing settled displayed_ids for visible panel(s): {missing_or_unsettled!r}.",
                        "code": "capture_scope_incomplete",
                        "status_code": 400,
                    }
        if pre_validation_err is None and isinstance(safe_payload, dict):
            raw_ack_gen = safe_payload.get("workspace_generation")
    else:
        if isinstance(error, dict):
            if "details" in error and error["details"] is not None and not isinstance(error["details"], dict):
                pre_validation_err = {
                    "success": False,
                    "error": "Capture error details must be an object.",
                    "code": "invalid_capture_ack",
                    "status_code": 400,
                }
            else:
                safe_error_obj = _to_inert_json_value(error) if error else {
                    "code": "browser_capture_failed",
                    "message": "Browser reported an unspecified capture failure.",
                }
        elif isinstance(error, str):
            safe_error_obj = str(error) if error.strip() else {
                "code": "browser_capture_failed",
                "message": "Browser reported an empty capture error.",
            }
        else:
            safe_error_obj = {
                "code": "browser_capture_failed",
                "message": str(error) if error else "Browser capture failed.",
            }

    safe_op_id = str(op_id)
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        op = bucket["ops"].get(safe_op_id)
        if not isinstance(op, dict) or op.get("type") != "capture":
            return {"success": False, "error": "Unknown or expired capture operation", "status_code": 404}
        if op.get("done"):
            return {"success": False, "error": "Capture operation already completed", "status_code": 409}
        issued_gen = int(op.get("workspace_generation", -1))
        target_win = op.get("target_window_id")
        if not is_error:
            if pre_validation_err is not None:
                return pre_validation_err
            if isinstance(raw_ack_gen, bool) or not isinstance(raw_ack_gen, int):
                return {
                    "success": False,
                    "error": "Capture acknowledgement requires explicit integer workspace_generation",
                    "code": "workspace_generation_required",
                    "expected_generation": issued_gen,
                    "status_code": 409,
                }
            if int(raw_ack_gen) != issued_gen or issued_gen != live_gen:
                return {
                    "success": False,
                    "error": "Capture acknowledgement workspace_generation mismatch",
                    "code": "workspace_replaced" if issued_gen != live_gen else "workspace_generation_mismatch",
                    "expected_generation": issued_gen,
                    "current_generation": live_gen,
                    "received_generation": int(raw_ack_gen),
                    "status_code": 409,
                }
            if target_win:
                if not isinstance(ack_win, str) or str(ack_win) != str(target_win):
                    return {
                        "success": False,
                        "error": "Capture acknowledgement window_id missing or mismatched",
                        "code": "window_id_mismatch",
                        "expected_window_id": str(target_win),
                        "status_code": 409,
                    }
            op["result"] = safe_payload
        else:
            if target_win:
                if not isinstance(ack_win, str) or str(ack_win) != str(target_win):
                    return {
                        "success": False,
                        "error": "Capture acknowledgement window_id missing or mismatched",
                        "code": "window_id_mismatch",
                        "expected_window_id": str(target_win),
                        "status_code": 409,
                    }
            if pre_validation_err is not None:
                return pre_validation_err
            op["error"] = safe_error_obj
        op["done"] = True
        caps = bucket.get("pending_captures")
        if isinstance(caps, list):
            bucket["pending_captures"] = [c for c in caps if c is not op]
        _sync_pending_op_locked(bucket)
        ev_to_set = op["event"]
    # Signal OUTSIDE _BRIDGE_LOCK so _BRIDGE_LOCK remains strictly pure leaf-only (R5-8).
    if ev_to_set is not None:
        ev_to_set.set()
    _wake_jupyter_pollers()
    return {"success": True, "op_id": op_id}


def register_restore_op(state: Any, *, checkpoint_id: str, new_generation: int) -> str:
    ws = workspace_state(state)
    op_id = "op-" + secrets.token_urlsafe(12)
    op = {
        "op_id": op_id,
        "type": "hydrate",
        "checkpoint_id": checkpoint_id,
        "workspace_generation": int(new_generation),
        "created_at": time.monotonic(),
        "event": threading.Event(),
        "done": False,
        "superseded": False,
        "result": None,
        "error": None,
    }
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        bucket["ops"][op_id] = op
        cur_hyd = bucket.get("pending_hydrate")
        if not isinstance(cur_hyd, dict) or int(cur_hyd.get("workspace_generation", -1)) <= int(new_generation):
            bucket["pending_hydrate"] = op
        _sync_pending_op_locked(bucket)
        _prune_ops_locked(bucket)
    _wake_jupyter_pollers()
    return op_id


def acknowledge_browser_restore(
    state: Any,
    *,
    op_id: Optional[str] = None,
    workspace_gen: Optional[int] = None,
    verification: Optional[dict[str, Any]] = None,
    error: Optional[str] = None,
) -> dict[str, Any]:
    ws = workspace_state(state)
    ev_to_set: Optional[threading.Event] = None
    response: dict[str, Any]
    # R20-M02: Normalize and copy caller verification/error strictly BEFORE acquiring state_lock or _BRIDGE_LOCK!
    safe_error: Optional[str] = (
        (str(error) if str(error).strip() else "Browser restore failed.")
        if error is not None
        else None
    )
    verification_valid = (
        isinstance(verification, dict)
        and isinstance(verification.get("verified"), bool)
    )
    safe_verification = _to_inert_json_value(verification) if (safe_error is None and verification_valid) else None
    safe_verified_bool = bool(safe_verification["verified"]) if isinstance(safe_verification, dict) else False
    safe_op_id = str(op_id) if op_id else None
    safe_ws_gen = int(workspace_gen) if workspace_gen is not None else None
    with state_lock(ws):
        live_gen = workspace_generation(ws)
        with _BRIDGE_LOCK:
            bucket = _runtime_bucket_locked(ws)
            target = None
            if safe_op_id:
                cand = bucket["ops"].get(safe_op_id)
                if isinstance(cand, dict) and cand.get("type") == "hydrate":
                    target = cand
            elif safe_ws_gen is not None:
                for candidate_op in reversed(list(bucket["ops"].values())):
                    if (
                        candidate_op.get("type") == "hydrate"
                        and int(candidate_op.get("workspace_generation", -1)) == safe_ws_gen
                    ):
                        target = candidate_op
                        break
            if not isinstance(target, dict):
                if safe_ws_gen is not None and safe_ws_gen < live_gen:
                    response = {
                        "success": False,
                        "matched": False,
                        "stale": True,
                        "code": "workspace_replaced",
                        "workspace_generation": live_gen,
                        "received_generation": safe_ws_gen,
                        "status_code": 409,
                    }
                else:
                    response = {"success": False, "matched": False, "error": "Unknown or wrong-type restore operation"}
            else:
                target_gen = int(target.get("workspace_generation", -1))
                # Only mark target superseded when TARGET itself is older than live_gen (never let
                # an inconsistent caller-supplied workspace_gen corrupt a genuinely current op!) (R5-3).
                is_superseded = bool(target.get("superseded")) or target_gen < live_gen
                if is_superseded:
                    target["superseded"] = True
                    if not target.get("done"):
                        target["done"] = True
                        target["result"] = {
                            "hydrated": False,
                            "stale": True,
                            "superseded_by_generation": live_gen,
                            "workspace_generation": target_gen,
                        }
                        if bucket.get("pending_hydrate") is target:
                            bucket["pending_hydrate"] = None
                        _sync_pending_op_locked(bucket)
                        ev_to_set = target["event"]
                    response = {
                        "success": False,
                        "matched": False,
                        "stale": True,
                        "code": "workspace_replaced",
                        "workspace_generation": live_gen,
                        "expected_generation": target_gen,
                        "op_id": target["op_id"],
                        "status_code": 409,
                    }
                elif safe_ws_gen is not None and safe_ws_gen != target_gen:
                    response = {
                        "success": False,
                        "matched": False,
                        "error": "workspace_generation_mismatch",
                        "expected_generation": target_gen,
                        "received_generation": safe_ws_gen,
                        "status_code": 409,
                    }
                elif target.get("done"):
                    response = {"success": True, "matched": True, "already_completed": True, "op_id": target["op_id"]}
                elif safe_error is None and safe_verification is None:
                    response = {
                        "success": False,
                        "matched": False,
                        "error": "Restore acknowledgement requires explicit verification object with boolean 'verified' field.",
                        "code": "verification_required",
                        "status_code": 400,
                    }
                else:
                    if safe_error is not None:
                        target["error"] = safe_error
                    else:
                        target["result"] = {
                            "hydrated": safe_verified_bool,
                            "verification_failed": not safe_verified_bool,
                            "workspace_generation": target_gen,
                            "verification": safe_verification,
                        }
                    target["done"] = True
                    if bucket.get("pending_hydrate") is target:
                        bucket["pending_hydrate"] = None
                    _sync_pending_op_locked(bucket)
                    ev_to_set = target["event"]
                    response = {"success": True, "matched": True, "op_id": target["op_id"]}
    # Signal OUTSIDE both _BRIDGE_LOCK and state_lock (R5-8).
    if ev_to_set is not None:
        ev_to_set.set()
    return response


def _normalize_op_terminal_result(op: dict[str, Any], live_gen: int) -> tuple[bool, Optional[dict[str, Any]]]:
    """Shared terminal normalization for ``wait_for_restore_ack`` and ``get_checkpoint_op_status`` (L01)."""
    op_gen = int(op.get("workspace_generation", -1))
    res = dict(op.get("result") or {}) if isinstance(op.get("result"), dict) else None
    is_superseded = (
        op.get("type") == "hydrate"
        and (
            bool(op.get("superseded"))
            or bool((res or {}).get("stale"))
            or live_gen > op_gen
        )
    )
    if is_superseded:
        base = dict(res or {})
        if base.get("hydrated") is True:
            base["prior_acknowledged"] = True
        base.update({
            "status": "superseded",
            "hydrated": False,
            "stale": True,
            "superseded_by_generation": base.get("superseded_by_generation") or live_gen,
            "workspace_generation": op_gen,
            "op_id": op.get("op_id"),
        })
        return True, base
    return False, res


def wait_for_restore_ack(state: Any, op_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
    eff_timeout = validate_browser_timeout(timeout)
    ws = workspace_state(state)
    now_m = time.monotonic()
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        op = bucket["ops"].get(op_id)
        if not isinstance(op, dict):
            return {"hydrated": False, "status": "unknown_op"}
        # Unify wait & visibility/pruning deadline and track active waiter so polling/pruning
        # NEVER expire an operation while this waiter is active (R11-M08).
        op_wait_deadline = op.get("wait_deadline")
        if isinstance(op_wait_deadline, (int, float)) and math.isfinite(op_wait_deadline):
            wait_deadline = float(op_wait_deadline)
        else:
            wait_deadline = now_m + eff_timeout
            op["wait_deadline"] = wait_deadline
        op["deadline"] = max(float(op.get("deadline", 0.0)), wait_deadline)
        op["active_waiters"] = int(op.get("active_waiters", 0)) + 1
    try:
        if not op.get("done") and not active_browser_tabs(ws):
            return {"hydrated": False, "status": "headless"}
        remaining = max(0.0, wait_deadline - time.monotonic())
        try:
            done = op["event"].wait(remaining)
        except Exception as exc:
            return {"hydrated": False, "status": "wait_error", "error": str(exc), "op_id": op_id, "committed": True}
    finally:
        with _BRIDGE_LOCK:
            op["active_waiters"] = max(0, int(op.get("active_waiters", 1)) - 1)
    if not done:
        return {"hydrated": False, "status": "timeout", "op_id": op_id}
    live_gen = workspace_generation(ws)
    is_sup, norm_res = _normalize_op_terminal_result(op, live_gen)
    if is_sup and norm_res is not None:
        return norm_res
    if op.get("error"):
        return {"hydrated": False, "status": "error", "error": op["error"], "op_id": op_id}
    res = dict(norm_res or {})
    if res.get("verification_failed") or res.get("hydrated") is False:
        return {**res, "status": "verification_failed", "hydrated": False}
    return {**res, "status": "hydrated"}


def get_checkpoint_op_status(state: Any, op_id: str) -> dict[str, Any]:
    ws = workspace_state(state)
    live_gen = workspace_generation(ws)
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        op = bucket["ops"].get(op_id)
        if not isinstance(op, dict):
            return {"found": False, "op_id": op_id}
        op_snap = {
            "op_id": op.get("op_id"),
            "type": op.get("type"),
            "done": bool(op.get("done")),
            "superseded": bool(op.get("superseded")),
            "workspace_generation": op.get("workspace_generation"),
            "checkpoint_id": op.get("checkpoint_id"),
            "error": op.get("error"),
        }
        raw_result = op.get("result")
    # R20-M02: Perform copy.deepcopy strictly AFTER releasing _BRIDGE_LOCK!
    op_snap["result"] = copy.deepcopy(raw_result)
    is_sup, norm_res = _normalize_op_terminal_result(op_snap, live_gen)
    return {
        "found": True,
        "op_id": op_id,
        "type": op_snap["type"],
        "done": op_snap["done"] or is_sup,
        "superseded": is_sup,
        "workspace_generation": op_snap["workspace_generation"],
        "checkpoint_id": op_snap["checkpoint_id"],
        "result": norm_res,
        "error": op_snap["error"],
    }


def _prune_ops_locked(bucket: dict[str, Any]) -> None:
    """Prune ONLY completed or past-deadline operations — NEVER evict active waiters or run callbacks (R8-M11, R11-M08, R20-M02)."""
    ops = bucket.get("ops") or {}
    if len(ops) <= 64:
        return
    now = time.monotonic()
    completed: list[tuple[float, str]] = [
        (float(v.get("created_at", 0)), str(k))
        for k, v in ops.items()
        if isinstance(v, dict)
        and int(v.get("active_waiters", 0)) <= 0
        and (v.get("done") or now > float(v.get("deadline", float(v.get("created_at", 0)) + 300.0)))
    ]
    completed.sort()
    excess = max(0, len(ops) - 32)
    for _ts, k in completed[:excess]:
        ops.pop(k, None)


# ---------------------------------------------------------------------------
# Capture (Create Checkpoint)
# ---------------------------------------------------------------------------

def _default_checkpoint_name(now: datetime) -> str:
    return f"Checkpoint {now.strftime('%Y-%m-%d %H:%M:%S')}"


def _require_project_binding_locked(ws: Any, expected_project_id: Optional[str]) -> None:
    """Caller must hold ``state_lock(ws)`` (after ``_resolve_cold_reattach_off_lock(ws)``). Pure in-memory (M01)."""
    if not expected_project_id:
        return
    actual_pid = workspace_project_id(ws, create=False)
    if actual_pid != str(expected_project_id):
        raise CheckpointRefusalError(
            "project_switched",
            f"Workspace is attached to project {actual_pid or 'none'}, not {expected_project_id}.",
            remediation="Refresh checkpoints to view the currently attached project.",
            status_code=409,
            category="conflict",
        )


def _validate_reference_claim_from_snapshot(
    ref_snapshot: tuple[Optional[str], Optional[str], Any],
    claimed: Optional[dict[str, Any]],
) -> None:
    """Validate a claimed reference strictly OUTSIDE ``state_lock(ws)`` (zero os.stat under lock) (R8-M01)."""
    if not isinstance(claimed, dict) or not claimed:
        return
    from services.reference_contract import active_reference_from_snapshot, mismatch as ref_mismatch
    active_ref = active_reference_from_snapshot(*ref_snapshot)
    why = ref_mismatch(claimed, active_ref)
    if not why and any(k in claimed for k in ("assembly", "fasta", "sequence")):
        claimed_has_ref = bool(claimed.get("assembly") or claimed.get("fasta") or claimed.get("sequence"))
        active_has_ref = bool(active_ref.get("assembly") or active_ref.get("fasta") or active_ref.get("sequence"))
        if not claimed_has_ref and active_has_ref:
            why = (
                f"the request names no reference, the server has "
                f"{active_ref.get('assembly') or active_ref.get('fasta') or 'a custom FASTA'} loaded"
            )
        elif claimed_has_ref and not active_has_ref:
            why = "the request names a reference, the server has no reference loaded"
    if why:
        raise CheckpointRefusalError(
            "reference_mismatch",
            f"Refused: {why}. Reload or recapture after reference change.",
            status_code=409,
            category="conflict",
            details={"reference": active_ref},
        )


def _header_reference_claim(request: Any) -> Optional[dict[str, Any]]:
    """Decode ``X-FiberBrowser-Reference`` header if present so checkpoint endpoints enforce
    presence transitions on header claims too."""
    if request is None:
        return None
    import json
    from services.reference_contract import HEADER
    raw = request.headers.get(HEADER)
    if not raw:
        return None
    try:
        from urllib.parse import unquote
        parsed = json.loads(unquote(raw) if raw.lstrip().startswith("%7B") else raw)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _idempotency_begin(
    ws: Any,
    action: str,
    idempotency_key: Optional[str],
    request_fingerprint: str,
    expected_generation: Optional[int],
    *,
    project_id: Optional[str],
    project_epoch: int,
) -> tuple[Optional[dict[str, Any]], Optional[threading.Event]]:
    """Lookup or reserve a project-scoped idempotency slot; rejects conflicting reuse and coordinates retries."""
    if not idempotency_key:
        return None, None
    key = (action, str(project_id or ""), int(project_epoch), str(idempotency_key))
    while True:
        wait_event: Optional[threading.Event] = None
        cached_response = None
        with _BRIDGE_LOCK:
            bucket = _runtime_bucket_locked(ws)
            cached = bucket["idempotency"].get(key)
            if isinstance(cached, dict):
                if cached.get("fingerprint") != request_fingerprint:
                    raise CheckpointRefusalError(
                        "idempotency_key_conflict",
                        "Idempotency key was already used with a different checkpoint request.",
                        status_code=409,
                    )
                if expected_generation is not None and int(expected_generation) != int(cached.get("base_generation", -1)):
                    raise WorkspaceReplacedError(int(expected_generation), workspace_generation(ws))
                cached_response = cached["response"]
            else:
                inflight = bucket["idempotency_inflight"].get(key)
                if isinstance(inflight, dict):
                    if inflight.get("fingerprint") != request_fingerprint:
                        raise CheckpointRefusalError(
                            "idempotency_key_conflict",
                            "Idempotency key is already in flight for a different checkpoint request.",
                            status_code=409,
                        )
                    wait_event = inflight["event"]
                else:
                    ev = threading.Event()
                    bucket["idempotency_inflight"][key] = {"fingerprint": request_fingerprint, "event": ev}
                    return None, ev
        if cached_response is not None:
            return copy.deepcopy(cached_response), None
        if wait_event is not None:
            wait_event.wait(30.0)


def _idempotency_finish(
    ws: Any,
    action: str,
    idempotency_key: Optional[str],
    request_fingerprint: str,
    base_generation: Optional[int],
    response: Optional[dict[str, Any]],
    ev: Optional[threading.Event],
    *,
    project_id: Optional[str],
    project_epoch: int,
) -> None:
    if not idempotency_key or ev is None:
        return
    key = (action, str(project_id or ""), int(project_epoch), str(idempotency_key))
    response_copy = copy.deepcopy(response) if (response is not None and base_generation is not None) else None
    with _BRIDGE_LOCK:
        bucket = _runtime_bucket_locked(ws)
        if response_copy is not None and base_generation is not None:
            idem = bucket["idempotency"]
            if len(idem) >= MAX_IDEMPOTENCY_CACHE:
                idem.pop(next(iter(idem)), None)
            idem[key] = {
                "fingerprint": request_fingerprint,
                "base_generation": int(base_generation),
                "response": response_copy,
            }
        bucket["idempotency_inflight"].pop(key, None)
    # Signal OUTSIDE _BRIDGE_LOCK so _BRIDGE_LOCK remains pure leaf-only (R5-8).
    ev.set()


def create_checkpoint(
    state: Any,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    kind: str = "manual",
    reason: Optional[str] = None,
    chrom: Optional[str] = None,
    start: Optional[int] = None,
    end: Optional[int] = None,
    frontend_state: Optional[dict[str, Any]] = None,
    panel_read_scopes: Optional[dict[str, Any]] = None,
    thumbnail_data_url: Optional[str] = None,
    deduplicate: bool = False,
    protect_checkpoint_id: Optional[str] = None,
    expected_generation: Optional[int] = None,
    expected_project_id: Optional[str] = None,
    reference_claim: Optional[dict[str, Any]] = None,
    require_displayed_scope: bool = False,
    wait_for_browser: bool = False,
    browser_timeout: float = 30.0,
    window_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    request: Any = None,
    dafc_state: Any = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Capture an immutable, verified checkpoint of the current workspace experiment."""
    check_mode_allowed(request=request)
    browser_timeout = validate_browser_timeout(browser_timeout)
    ws = workspace_state(state)
    decoded_thumb = decode_thumbnail_data_url(thumbnail_data_url) if thumbnail_data_url else None

    _resolve_cold_reattach_off_lock(ws, expected_project_id=expected_project_id)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        idem_pid = workspace_project_id(ws, create=True)
        idem_epoch = workspace_project_epoch(ws)

    from services.checkpoint_schema import canonical_json_bytes, sha256_hex
    req_fp = sha256_hex(canonical_json_bytes({
        "name": name,
        "description": description,
        "kind": kind,
        "reason": reason,
        "chrom": chrom,
        "start": start,
        "end": end,
        "frontend_state": frontend_state,
        "panel_read_scopes": panel_read_scopes,
        "thumbnail_digest": sha256_hex(decoded_thumb[0]) if decoded_thumb is not None else None,
        "deduplicate": bool(deduplicate),
        "protect_checkpoint_id": protect_checkpoint_id,
        "reference_claim": reference_claim,
        "require_displayed_scope": bool(require_displayed_scope),
        "wait_for_browser": bool(wait_for_browser),
        "browser_timeout": float(browser_timeout),
        "window_id": window_id,
    }))
    cached_resp, idem_ev = _idempotency_begin(
        ws,
        "create",
        idempotency_key,
        req_fp,
        expected_generation,
        project_id=idem_pid,
        project_epoch=idem_epoch,
    )
    if cached_resp is not None:
        with state_lock(ws):
            _require_project_binding_locked(ws, expected_project_id)
            if workspace_project_id(ws, create=False) != idem_pid or workspace_project_epoch(ws) != idem_epoch:
                raise CheckpointRefusalError(
                    "project_switched",
                    "Workspace project changed while this checkpoint request was being processed.",
                    remediation="Refresh checkpoints and retry in the current project.",
                    status_code=409,
                    category="conflict",
                )
        return cached_resp

    cur_gen: Optional[int] = None
    response: Optional[dict[str, Any]] = None
    try:
        check_expected_generation(ws, expected_generation, context="Create checkpoint")

        capture_mode = "browser" if frontend_state is not None else "headless"
        ack_gen: Optional[int] = None
        ack_ref_claim: Optional[dict[str, Any]] = None
        if frontend_state is None and wait_for_browser:
            acked = request_browser_capture(ws, timeout=browser_timeout, window_id=window_id)
            if acked is not None:
                capture_mode = "browser"
                raw_ack_gen = acked.get("workspace_generation")
                if isinstance(raw_ack_gen, bool) or not isinstance(raw_ack_gen, int):
                    raise CheckpointRefusalError(
                        "browser_capture_failed",
                        "Browser capture acknowledgement is missing a valid workspace_generation.",
                        status_code=409,
                        category="conflict",
                    )
                ack_gen = int(raw_ack_gen)
                check_expected_generation(ws, ack_gen, context="Browser capture")
                if isinstance(acked.get("reference_claim"), dict):
                    ack_ref_claim = acked["reference_claim"]
                frontend_state = acked.get("frontend_state")
                if panel_read_scopes is None and isinstance(acked.get("panel_read_scopes"), dict):
                    panel_read_scopes = acked.get("panel_read_scopes")
                vp = acked.get("viewport") or {}
                if chrom is None and vp.get("chrom"):
                    chrom = vp.get("chrom")
                    start = vp.get("start")
                    end = vp.get("end")

        timestamp = now or datetime.now(timezone.utc)
        clean_name = (str(name).strip() if name else "") or _default_checkpoint_name(timestamp)

        # Validate raw frontend/scope types BEFORE serialization so malformed inputs return 400 (M02, R8-M02).
        if frontend_state is not None and not isinstance(frontend_state, dict):
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                "frontend_state must be an object.",
                status_code=400,
                category="validation",
            )
        from services.checkpoint_schema import validate_frontend_state_types
        fe_type_err = validate_frontend_state_types(frontend_state)
        if fe_type_err:
            is_gallery = "Gallery entry" in fe_type_err
            raise CheckpointRefusalError(
                "incomplete_gallery_entry" if is_gallery else "corrupt_checkpoint",
                fe_type_err,
                status_code=409 if is_gallery else 400,
                category="unsupported" if is_gallery else "validation",
            )
        if panel_read_scopes is not None and not isinstance(panel_read_scopes, dict):
            raise CheckpointRefusalError(
                "invalid_panel_read_scope",
                "panel_read_scopes must be an object.",
                status_code=400,
                category="validation",
            )

        # Track whether the CALLER explicitly supplied frontend_state, panel_read_scopes, or declared panels BEFORE
        # optional live_figure_state fallback so headless calls without browser capture never accidentally
        # inherit live_figure_state as a hard browser-scope requirement (R12-H04, R13-H15).
        caller_supplied_frontend = frontend_state is not None
        caller_supplied_scopes = panel_read_scopes is not None
        caller_declared_panels = bool(
            isinstance(frontend_state, dict)
            and isinstance(frontend_state.get("panels"), list)
            and len(frontend_state["panels"]) > 0
        )
        # 1) Warm all lazy snapshot modules & capture cwd BEFORE entering state_lock(ws) (ZERO disk I/O or os.getcwd() under lock!) (R8-M01, R17-M04, R20-M01).
        from plugins.packs import prepare_pack_session_exports
        from services.consensus_workflow import snapshot_session_runs_locked as snapshot_consensus_runs_locked
        from services.panel_genomes import snapshot_panel_gtf_paths_locked
        from services.reference_contract import snapshot_reference_fields_locked
        from services.scan.session import snapshot_opened_scans
        from services.sessions_endpoint import _warm_snapshot_modules, finalize_session_core_io
        _warm_snapshot_modules()
        capture_cwd = os.getcwd()
        header_ref_claim = _header_reference_claim(request)
        with state_lock(ws):
            ref_snapshot = snapshot_reference_fields_locked(ws)
            _require_project_binding_locked(ws, expected_project_id)
            check_expected_generation(ws, expected_generation, context="Create checkpoint")
            if ack_gen is not None:
                check_expected_generation(ws, ack_gen, context="Browser capture snapshot")
            active_jobs = find_active_jobs(ws)
            if active_jobs:
                raise CheckpointRefusalError(
                    "active_jobs_running",
                    "Cannot capture a checkpoint while analysis jobs are still running on this workspace.",
                    remediation="Wait for running consensus, scan, nucleosome, or clustering jobs to finish or cancel them first.",
                    details={"active_jobs": active_jobs},
                    category="active_job",
                )
            cur_gen = workspace_generation(ws)
            if frontend_state is None:
                live = getattr(ws, "live_figure_state", None)
                if isinstance(live, dict):
                    live_gen = live.get("workspace_generation")
                    if live_gen is None or int(live_gen) == cur_gen:
                        frontend_state = live.get("frontend_state")
                        if panel_read_scopes is None and isinstance(live.get("panel_read_scopes"), dict):
                            panel_read_scopes = live.get("panel_read_scopes")
                        vp = live.get("viewport") or {}
                        if chrom is None and vp.get("chrom"):
                            chrom = vp.get("chrom")
                            start = vp.get("start")
                            end = vp.get("end")
                        capture_mode = "live_state"
            if chrom is None:
                chrom = getattr(ws, "_current_chrom", None)
                if start is None:
                    start = getattr(ws, "_current_start", None)
                if end is None:
                    end = getattr(ws, "_current_end", None)
            sanitized_frontend = sanitize_frontend_state(frontend_state)
            captured_pid = workspace_project_id(ws, create=False)
            captured_epoch = workspace_project_epoch(ws)
            if captured_pid != idem_pid or captured_epoch != idem_epoch:
                raise CheckpointRefusalError(
                    "project_switched",
                    "Workspace project changed while this checkpoint was being captured.",
                    remediation="Retry saving the checkpoint in the current project.",
                    status_code=409,
                    category="conflict",
                )
            parent_id = active_checkpoint_id(ws)
            captured_mut_rev = workspace_mutation_rev(ws)
            captured_mut_sig = _live_mutation_signature_locked(ws)
            captured_has_signal_tags = any(
                bool(getattr(d, "has_signal_tags", False) or getattr(d, "signal_tags", False))
                for d in (getattr(ws, "datasets", None) or {}).values()
            )
            consensus_snap = snapshot_consensus_runs_locked(ws, sanitized_frontend or {})
            opened_scans = snapshot_opened_scans(ws)
            pack_export_snap = prepare_pack_session_exports(ws, sanitized_frontend or {}, strict=True)
            panel_gtf_paths = snapshot_panel_gtf_paths_locked(ws)
            session = build_session_core(
                ws,
                chrom=chrom,
                start=start,
                end=end,
                frontend_state=sanitized_frontend if sanitized_frontend else None,
                now=timestamp,
                dafc_state=dafc_state,
                include_read_settings=True,
                include_refill=True,
                export_hub_scans=False,
                compute_file_fingerprints=False,
                pre_exported_consensus=None,
                defer_pack_exports=True,
                cwd=capture_cwd,
                strict_panel_metadata=True,
            )

        # 2) Validate reference claims, finalize workflow/pack artifacts, Hub scan zips, file fingerprints,
        #    scope validation & refusal checks strictly OUTSIDE state_lock(ws) (R8-M01, R16-M02).
        captured_store = CheckpointStore(captured_pid)
        _validate_reference_claim_from_snapshot(ref_snapshot, header_ref_claim)
        _validate_reference_claim_from_snapshot(ref_snapshot, reference_claim)
        _validate_reference_claim_from_snapshot(ref_snapshot, ack_ref_claim)
        finalize_session_core_io(
            session,
            opened_scans,
            consensus_snap=consensus_snap,
            pack_export_snap=pack_export_snap,
            panel_gtf_paths=panel_gtf_paths,
            strict=True,
        )
        normalized_scopes = normalize_panel_read_scopes(panel_read_scopes, session)
        # Apply visible-target displayed-read contract whenever caller declared panels, caller supplied
        # panel_read_scopes (even empty {}), browser capture ACK ran, an HTTP browser request supplied
        # frontend_state on a populated workspace, or caller explicitly requested it (R12-H04, R13-H15).
        # Use ONE consistent capture_mode value across BOTH payload and summary!
        from services.checkpoint_schema import capture_mode_requires_displayed_scope
        is_http_browser_capture = bool(request is not None and caller_supplied_frontend)
        if ack_gen is not None or caller_supplied_scopes or caller_declared_panels or is_http_browser_capture:
            effective_capture_mode = "browser"
        elif capture_mode == "live_state":
            effective_capture_mode = "live_state"
        else:
            effective_capture_mode = "headless"
        effective_require_scope = bool(
            require_displayed_scope
            or capture_mode_requires_displayed_scope(effective_capture_mode, session, normalized_scopes)
            or (
                session.get("datasets")
                and (caller_supplied_scopes or caller_declared_panels or ack_gen is not None or is_http_browser_capture)
            )
        )
        check_capture_refusals(
            ws,
            session,
            sanitized_frontend,
            panel_read_scopes=normalized_scopes,
            require_displayed_scope=effective_require_scope,
            dafc_state=dafc_state,
        )

        from services.session_files import (
            UnstableFileError,
            external_hub_scan_digests,
            fasta_collection_sequence_digest,
            fasta_sequence_digest,
            session_strong_fingerprints,
        )
        try:
            strong_fps = session_strong_fingerprints(session, strict=True)
        except UnstableFileError as exc:
            raise CheckpointRefusalError(
                "unstable_dependency_file",
                str(exc),
                remediation="Wait for data files and companion indexes to finish writing before capturing a checkpoint.",
                status_code=409,
                category="integrity",
            ) from exc
        # R18-H05: Verify reference sequence_digest stayed 100% consistent across finalize_session_core_io
        # and session_strong_fingerprints (catches same-length cross-stage FASTA mutation before commit/token!).
        ref_blk_cap = session.get("reference")
        if isinstance(ref_blk_cap, dict):
            cap_pairs = ref_blk_cap.get("pairs")
            cap_fasta = ref_blk_cap.get("fasta_path")
            if isinstance(cap_pairs, list) and cap_pairs:
                post_dig = fasta_collection_sequence_digest(cap_pairs)
                if not post_dig or post_dig != ref_blk_cap.get("sequence_digest"):
                    raise CheckpointRefusalError(
                        "unstable_dependency_file",
                        "Reference collection FASTA changed during checkpoint capture; aborting to avoid inconsistent identity.",
                        remediation="Wait for reference files to finish writing and retry.",
                        status_code=409,
                        category="integrity",
                    )
            elif isinstance(cap_fasta, str) and cap_fasta and "://" not in cap_fasta:
                post_dig = fasta_sequence_digest(cap_fasta)
                if not post_dig or post_dig != ref_blk_cap.get("sequence_digest"):
                    raise CheckpointRefusalError(
                        "unstable_dependency_file",
                        f"Reference FASTA {cap_fasta!r} changed during checkpoint capture; aborting to avoid inconsistent identity.",
                        remediation="Wait for reference files to finish writing and retry.",
                        status_code=409,
                        category="integrity",
                    )
        external_scan_digests = external_hub_scan_digests(session)

        payload: dict[str, Any] = {
            "schema": CHECKPOINT_PAYLOAD_SCHEMA,
            "session": session,
            "read_settings": copy.deepcopy(session.get("read_settings") or {}),
            "panel_read_scopes": normalized_scopes,
            "strong_fingerprints": strong_fps,
            "external_scan_digests": external_scan_digests,
            "capture_mode": effective_capture_mode,
            "workspace_view": copy.deepcopy(sanitized_frontend.get("workspaceView")) if isinstance(sanitized_frontend.get("workspaceView"), dict) else None,
        }
        # R17-H05: Validate the actual canonical JSON representation that will be stored on disk
        # BEFORE committing or minting any safety protection token!
        import json as _json
        from services.checkpoint_schema import canonical_json_bytes
        from services.sessions_endpoint import validate_session_structure
        persisted_session = _json.loads(canonical_json_bytes(session).decode("utf-8"))
        persisted_err = validate_session_structure(
            persisted_session,
            validate_consensus=False,
            datasets_have_signal_tags=captured_has_signal_tags,
        )
        if persisted_err:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Persisted checkpoint representation failed restore validation: {persisted_err}",
                status_code=409,
                category="validation",
            )
        payload["content_digest"] = compute_payload_content_digest(payload)

        summary = build_checkpoint_summary(session, normalized_scopes, capture_mode=effective_capture_mode)
        protected = {str(protect_checkpoint_id)} if protect_checkpoint_id else None

        # 3) Serialize commit under workspace_tx_lock(ws) OUTSIDE state_lock(ws) so a concurrent
        #    workspace replacement can NEVER run after manifest publication & automatic eviction (R8-H04, R8-M01).
        with workspace_tx_lock(ws):
            with state_lock(ws):
                check_expected_generation(ws, cur_gen, context="Create checkpoint commit")
                if workspace_project_id(ws, create=False) != captured_pid or workspace_project_epoch(ws) != captured_epoch:
                    raise CheckpointRefusalError(
                        "project_switched",
                        "Workspace project changed while this checkpoint was being captured.",
                        remediation="Retry saving the checkpoint in the current project.",
                        status_code=409,
                        category="conflict",
                    )

            is_safety_auto = bool(kind == "automatic" and reason and str(reason).startswith("before_"))
            record = captured_store.save_checkpoint(
                name=clean_name,
                description=description,
                kind=kind,
                reason=reason,
                parent_id=parent_id,
                payload=payload,
                summary=summary,
                created_at=timestamp.isoformat(),
                fiberbrowser_version=_fiberbrowser_version(),
                fiberhmm_version=_fiberhmm_version(),
                thumbnail=decoded_thumb,
                deduplicate=bool(deduplicate),
                protected_ids=protected,
                owner_ws_id=_ws_owner_id(ws),
                owner_epoch=captured_epoch,
                owner_generation=cur_gen,
                owner_mutation_rev=captured_mut_rev,
                owner_mutation_sig=captured_mut_sig,
                mint_protection_token=bool(protected or is_safety_auto),
                reserve_pinned=True,
                record_as_last=_is_main_workspace(),
            )
            deduplicated = bool(record.pop("deduplicated", False))
            prot_tok = record.pop("protection_token", None)
            pin_res_tok = record.pop("reservation_token", None)
            publish_err: Optional[BaseException] = None
            try:
                with state_lock(ws):
                    if workspace_generation(ws) != cur_gen:
                        publish_err = WorkspaceReplacedError(cur_gen, workspace_generation(ws), "Create checkpoint commit: workspace was replaced.")
                    elif workspace_project_id(ws, create=False) != captured_pid or workspace_project_epoch(ws) != captured_epoch:
                        publish_err = CheckpointRefusalError(
                            "project_switched",
                            "Workspace project changed while this checkpoint was being captured.",
                            remediation="Retry saving the checkpoint in the current project.",
                            status_code=409,
                            category="conflict",
                        )
                    else:
                        if kind == "manual":
                            set_active_checkpoint_id(ws, record["id"])
                        cp_rev = checkpoint_revision(ws) if deduplicated else bump_checkpoint_revision(ws)
            finally:
                if pin_res_tok is not None:
                    captured_store.release_reservation(pin_res_tok)
            if publish_err is not None:
                if prot_tok:
                    captured_store.release_protection_token(str(prot_tok), expected_owner_ws_id=_ws_owner_id(ws))
                if not deduplicated:
                    try:
                        captured_store.delete_checkpoint(record["id"], record_as_last=_is_main_workspace())
                    except Exception:
                        pass
                raise publish_err

            if prot_tok:
                _record_protection_token(
                    ws,
                    str(protect_checkpoint_id or record.get("id") or "safety"),
                    captured_store,
                    str(prot_tok),
                    owner_epoch=captured_epoch,
                    owner_generation=cur_gen,
                    backup_id=record.get("id"),
                )

        response = {
            "success": True,
            "checkpoint": record,
            "deduplicated": deduplicated,
            "workspace_generation": cur_gen,
            "checkpoint_revision": cp_rev,
        }
        if prot_tok:
            response["protection_token"] = str(prot_tok)
        return response
    finally:
        _idempotency_finish(
            ws,
            "create",
            idempotency_key,
            req_fp,
            cur_gen,
            response,
            idem_ev,
            project_id=idem_pid,
            project_epoch=idem_epoch,
        )


# ---------------------------------------------------------------------------
# Inspect / List / Update / Compare / Thumbnail / Settings / Delete / Branch
# ---------------------------------------------------------------------------

def list_checkpoints(state: Any, *, request: Any = None) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    _resolve_cold_reattach_off_lock(ws)
    _assert_not_mid_publication(ws)
    for _attempt in range(5):
        with state_lock(ws):
            _assert_not_mid_publication(
                ws,
                project_id=workspace_project_id(ws, create=False),
                active_id=active_checkpoint_id(ws),
            )
            pid = workspace_project_id(ws, create=True)
            epoch = workspace_project_epoch(ws)
            rev_before = checkpoint_revision(ws)
        _assert_not_mid_publication(ws, project_id=pid)
        store = CheckpointStore(pid)
        records = store.list_records(prune_expired=True)
        limits, settings_rev = store.get_limits_and_revision()
        phys = store.physical_bytes()
        recovery = store.get_recovery_record(strict=False)
        with state_lock(ws):
            _assert_not_mid_publication(ws, project_id=pid, active_id=active_checkpoint_id(ws))
            if (
                workspace_project_id(ws, create=False) == pid
                and workspace_project_epoch(ws) == epoch
                and checkpoint_revision(ws) == rev_before
            ):
                active_id = active_checkpoint_id(ws)
                cp_rev = rev_before
                # Reconcile dangling active_checkpoint_id if expiry pruning just evicted it (R5-2),
                # NEVER clearing a branch record that is still mid-publication (R9-H02).
                if (
                    active_id is not None
                    and active_id not in {str(r.get("id")) for r in records}
                    and not is_checkpoint_publishing(store.project_dir, active_id)
                    and not is_project_publishing(store.project_id)
                ):
                    set_active_checkpoint_id(ws, None)
                    active_id = None
                    cp_rev = bump_checkpoint_revision(ws)
                gen = workspace_generation(ws)
                manual_count = sum(1 for r in records if r.get("kind", "manual") == "manual")
                auto_count = sum(1 for r in records if r.get("kind") == "automatic")
                return {
                    "success": True,
                    "project_id": pid,
                    "active_checkpoint_id": active_id,
                    "workspace_generation": gen,
                    "checkpoint_revision": cp_rev,
                    "settings_revision": settings_rev,
                    "physical_bytes": phys,
                    "limits": limits,
                    "manual_count": manual_count,
                    "auto_count": auto_count,
                    "recovery": recovery,
                    "checkpoints": records,
                }
    raise CheckpointRefusalError(
        "project_switched",
        "Workspace project or checkpoint revision changed repeatedly while collecting checkpoint metadata.",
        remediation="Retry listing checkpoints once concurrent updates settle.",
        status_code=409,
        category="conflict",
    )


def update_checkpoint(
    state: Any,
    checkpoint_id: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    description_set: bool = False,
    pinned: Optional[bool] = None,
    expected_project_id: Optional[str] = None,
    request: Any = None,
) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    store = _store_for(ws)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        pid = workspace_project_id(ws, create=False)
        epoch = workspace_project_epoch(ws)
    if pid != store.project_id:
        store = CheckpointStore(pid)
    # Persist record mutation strictly OUTSIDE state_lock(ws) (M01).
    record = store.update_record(
        checkpoint_id,
        name=name,
        description=description,
        description_set=description_set,
        pinned=pinned,
        record_as_last=_is_main_workspace(),
    )
    with state_lock(ws):
        if workspace_project_id(ws, create=False) == pid and workspace_project_epoch(ws) == epoch:
            cp_rev = checkpoint_revision(ws)
        else:
            cp_rev = checkpoint_revision(ws)
    return {
        "success": True,
        "checkpoint": record,
        "checkpoint_revision": cp_rev,
    }


def get_checkpoint_thumbnail(state: Any, checkpoint_id: str, *, request: Any = None) -> Optional[tuple[bytes, str]]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    store = _store_for(ws)
    return store.load_thumbnail(checkpoint_id)


def get_checkpoint_thumbnail_with_ref(
    state: Any,
    checkpoint_id: str,
    *,
    expected_project_id: Optional[str] = None,
    request: Any = None,
) -> Optional[tuple[bytes, str, Optional[str]]]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    _resolve_cold_reattach_off_lock(ws)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        pid = workspace_project_id(ws, create=True)
    store = CheckpointStore(pid)
    rec = store.get_record(checkpoint_id)
    if rec is None:
        raise KeyError(checkpoint_id)
    thumb = store.load_thumbnail(checkpoint_id)
    if thumb is None:
        return None
    raw, mime = thumb
    return raw, mime, rec.get("thumbnail_ref")


def compare_checkpoints(
    state: Any,
    left_id: str,
    right_id: str,
    *,
    expected_project_id: Optional[str] = None,
    request: Any = None,
) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    _resolve_cold_reattach_off_lock(ws)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        pid = workspace_project_id(ws, create=True)
    store = CheckpointStore(pid)
    left_rec = store.get_record(left_id)
    if left_rec is None:
        raise KeyError(left_id)
    right_rec = store.get_record(right_id)
    if right_rec is None:
        raise KeyError(right_id)
    comparison = build_checkpoint_comparison(left_rec, right_rec)
    return {
        "success": True,
        "comparison": comparison,
    }


def get_checkpoint_settings(state: Any, *, request: Any = None) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    _resolve_cold_reattach_off_lock(ws)
    for _attempt in range(5):
        with state_lock(ws):
            pid = workspace_project_id(ws, create=True)
            epoch = workspace_project_epoch(ws)
            rev_before = checkpoint_revision(ws)
        store = CheckpointStore(pid)
        records = store.list_records(prune_expired=True)
        limits, settings_rev = store.get_limits_and_revision()
        phys = store.physical_bytes()
        with state_lock(ws):
            if (
                workspace_project_id(ws, create=False) == pid
                and workspace_project_epoch(ws) == epoch
                and checkpoint_revision(ws) == rev_before
            ):
                active_id = active_checkpoint_id(ws)
                if active_id is not None and active_id not in {str(r.get("id")) for r in records}:
                    set_active_checkpoint_id(ws, None)
                    bump_checkpoint_revision(ws)
                return {
                    "success": True,
                    "project_id": pid,
                    "limits": limits,
                    "settings_revision": settings_rev,
                    "physical_bytes": phys,
                    "manual_count": sum(1 for r in records if r.get("kind", "manual") == "manual"),
                    "auto_count": sum(1 for r in records if r.get("kind") == "automatic"),
                }
    raise CheckpointRefusalError(
        "project_switched",
        "Workspace project or checkpoint revision changed repeatedly while reading checkpoint settings.",
        remediation="Retry once concurrent updates settle.",
        status_code=409,
        category="conflict",
    )


def update_checkpoint_settings(
    state: Any,
    *,
    max_manual_checkpoints: Optional[int] = None,
    max_auto_checkpoints: Optional[int] = None,
    auto_retention_days: Optional[int] = None,
    max_project_bytes: Optional[int] = None,
    expected_project_id: Optional[str] = None,
    request: Any = None,
) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    store = _store_for(ws)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        pid = workspace_project_id(ws, create=False)
        epoch = workspace_project_epoch(ws)
    if pid != store.project_id:
        store = CheckpointStore(pid)
    # Persist settings & evictions strictly OUTSIDE state_lock(ws) (M01).
    res = store.update_limits(
        max_manual_checkpoints=max_manual_checkpoints,
        max_auto_checkpoints=max_auto_checkpoints,
        auto_retention_days=auto_retention_days,
        max_project_bytes=max_project_bytes,
        record_as_last=_is_main_workspace(),
    )
    with state_lock(ws):
        if workspace_project_id(ws, create=False) == pid and workspace_project_epoch(ws) == epoch:
            if res["evicted_ids"] and active_checkpoint_id(ws) in set(res["evicted_ids"]):
                set_active_checkpoint_id(ws, None)
        cp_rev = checkpoint_revision(ws)
    return {
        "success": True,
        "project_id": store.project_id,
        "checkpoint_revision": cp_rev,
        **res,
    }


def get_checkpoint(state: Any, checkpoint_id: str, *, expected_project_id: Optional[str] = None, request: Any = None) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    _resolve_cold_reattach_off_lock(ws)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        pid = workspace_project_id(ws, create=True)
    store = CheckpointStore(pid)
    record, payload = store.load_payload(checkpoint_id)
    from services.session_files import session_file_refs, session_remote_refs
    session = payload.get("session") or {}
    scopes = payload.get("panel_read_scopes") or {}
    scope_summaries = {
        key: {
            "panel_id": sc.get("panel_id"),
            "dataset_id": sc.get("dataset_id"),
            "source_digest": sc.get("source_digest"),
            "chrom": sc.get("chrom"),
            "start": sc.get("start"),
            "end": sc.get("end"),
            "displayed_count": sc.get("displayed_count"),
            "displayed_digest": sc.get("displayed_digest"),
            "working_set_digest": sc.get("working_set_digest"),
            "display_mode": sc.get("display_mode"),
        }
        for key, sc in scopes.items()
        if isinstance(sc, dict)
    }
    return {
        "success": True,
        "checkpoint": record,
        "dependencies": {
            "files": session_file_refs(session),
            "remote": session_remote_refs(session),
        },
        "read_settings": payload.get("read_settings"),
        "panel_read_scopes": scope_summaries,
        "capture_mode": payload.get("capture_mode"),
    }


def get_checkpoint_read_scope(
    state: Any,
    checkpoint_id: str,
    *,
    panel_id: Optional[str] = None,
    expected_project_id: Optional[str] = None,
    request: Any = None,
) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    _resolve_cold_reattach_off_lock(ws)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        pid = workspace_project_id(ws, create=True)
    store = CheckpointStore(pid)
    record, payload = store.load_payload(checkpoint_id)
    scopes = payload.get("panel_read_scopes") or {}
    # R17-H09: Enforce panel/scope ownership invariants on lookup too so orphan scopes can never impersonate a declared panel!
    from services.checkpoint_schema import validate_panel_scope_identities
    p_session = payload.get("session") if isinstance(payload.get("session"), dict) else {}
    validate_panel_scope_identities(
        scopes,
        p_session,
        p_session.get("frontend") if isinstance(p_session.get("frontend"), dict) else None,
        code="corrupt_checkpoint",
        status_code=409,
    )
    if panel_id is not None:
        # R16-H10: Resolve by explicit embedded panel_id FIRST, and refuse cross-namespace ambiguity
        # when panel_id matches one scope's embedded panel_id AND a DIFFERENT scope's stateKey!
        by_panel_id = [
            (skey, sc)
            for skey, sc in scopes.items()
            if isinstance(sc, dict) and sc.get("panel_id") == panel_id
        ]
        by_state_key = scopes.get(panel_id) if isinstance(scopes.get(panel_id), dict) else None
        if len(by_panel_id) > 1:
            raise CheckpointRefusalError(
                "ambiguous_panel_scope",
                f"Multiple saved scopes declare panel_id {panel_id!r}.",
                status_code=409,
                category="validation",
            )
        if by_panel_id:
            owner_sk, selected = by_panel_id[0]
            if by_state_key is not None and owner_sk != panel_id:
                raise CheckpointRefusalError(
                    "ambiguous_panel_scope",
                    f"Identifier {panel_id!r} ambiguously matches panel_id of {owner_sk!r} and stateKey {panel_id!r}.",
                    status_code=409,
                    category="validation",
                )
        elif by_state_key is not None:
            selected = by_state_key
        else:
            selected = None
        if selected is None:
            raise KeyError(panel_id)
        return {
            "success": True,
            "checkpoint_id": record["id"],
            "panel_id": panel_id,
            "scope": selected,
        }
    return {
        "success": True,
        "checkpoint_id": record["id"],
        "scopes": scopes,
    }


def check_checkpoint_files(
    state: Any,
    checkpoint_id: str,
    *,
    mapping: Optional[dict[str, str]] = None,
    anchor: Optional[dict[str, str]] = None,
    search_root: Optional[str] = None,
    expected_project_id: Optional[str] = None,
    request: Any = None,
) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    _resolve_cold_reattach_off_lock(ws)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        pid = workspace_project_id(ws, create=True)
    store = CheckpointStore(pid)
    _record, payload = store.load_payload(checkpoint_id)
    from services.session_files import check_session_files, verify_strong_fingerprints
    session = payload.get("session") or {}
    checked = check_session_files(session, mapping=mapping, anchor=anchor, search_root=search_root)
    strong_mismatches = verify_strong_fingerprints(
        session,
        payload.get("strong_fingerprints") or {},
        mapping=checked.get("mapping") or mapping,
    )
    checked["strong_mismatches"] = strong_mismatches
    if strong_mismatches:
        checked["changed"] = max(int(checked.get("changed", 0)), len(strong_mismatches))
    return checked


def delete_checkpoint(
    state: Any,
    checkpoint_id: str,
    *,
    expected_project_id: Optional[str] = None,
    request: Any = None,
) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    store = _store_for(ws)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        pid = workspace_project_id(ws, create=False)
        epoch = workspace_project_epoch(ws)
    if pid != store.project_id:
        store = CheckpointStore(pid)
    # Persist deletion strictly OUTSIDE state_lock(ws) (M01).
    res = store.delete_checkpoint(checkpoint_id, record_as_last=_is_main_workspace())
    with state_lock(ws):
        if workspace_project_id(ws, create=False) == pid and workspace_project_epoch(ws) == epoch:
            if active_checkpoint_id(ws) == checkpoint_id:
                set_active_checkpoint_id(ws, None)
        cp_rev = checkpoint_revision(ws)
    return {
        "success": True,
        **res,
        "checkpoint_revision": cp_rev,
    }


# ---------------------------------------------------------------------------
# Staged All-or-Nothing Restore (Phase A Preflight -> Phase B Stage -> Phase C Commit)
# ---------------------------------------------------------------------------

def _build_candidate_state(base_state: Any):
    from state.browser_state import BrowserState
    if isinstance(base_state, BrowserState):
        candidate = BrowserState.fork_for_session(base_state, copy_shared=True, include_data=False)
        candidate._is_staged_candidate = True
        # Ensure fresh isolated registries on candidate (never aliased to base_state)
        candidate.__dict__.pop("consensus_workflow_jobs", None)
        candidate.__dict__.pop("consensus_workflow_lock", None)
        candidate.__dict__.pop("consensus_workflow_active", None)
        candidate.__dict__.pop("scan_registry", None)
        candidate.__dict__.pop("scan_registry_lock", None)
        candidate.__dict__.pop("scan_generation", None)
        candidate.__dict__.pop("scan_jobs", None)
        candidate.__dict__.pop("scan_jobs_lock", None)
        candidate.__dict__.pop("_hub_session_scan_roots", None)
        candidate.__dict__.pop("nuc_jobs", None)
        candidate.__dict__.pop("nuc_jobs_lock", None)
        candidate.__dict__.pop("nuc_active", None)
        candidate.__dict__.pop("nuc_session_generation", None)
        candidate.__dict__.pop("accessibility_jobs", None)
        candidate.__dict__.pop("accessibility_lock", None)
        candidate.__dict__.pop("_read_pools", None)
        candidate.__dict__.pop("_popout_tree", None)
        candidate.__dict__.pop("read_settings_set_by_client", None)
        candidate.__dict__.pop("read_settings_counter", None)
        candidate.genome_contexts = {}
        candidate.dataset_genomes = {}
        candidate.panel_genome_loci = {}
        # Copy catalog member provenance so rebuild_catalog_membership() preserves loaded groups (py311-1).
        prev_cat_members = getattr(base_state, "__dict__", {}).get("_catalog_members")
        if isinstance(prev_cat_members, dict):
            candidate._catalog_members = {g: dict(m) for g, m in prev_cat_members.items()}
        candidate._catalog_loaded = {}
        candidate._catalog_loaded_tracks = set()
        return candidate
    raise CheckpointRefusalError(
        "unsupported_state_container",
        "Staged checkpoint restoration requires a full BrowserState workspace.",
    )


def _dispose_candidate_state(candidate: Any, base_state: Any) -> None:
    if candidate is None:
        return
    try:
        from services.consensus_workflow import dispose_session as dispose_consensus
        if "consensus_workflow_jobs" in candidate.__dict__:
            base_cw = base_state.__dict__.get("consensus_workflow_jobs") if hasattr(base_state, "__dict__") else {}
            cand_cw = candidate.__dict__.get("consensus_workflow_jobs") or {}
            shared_cw = tuple(jid for jid, j in cand_cw.items() if (base_cw or {}).get(jid) is j)
            dispose_consensus(candidate, keep_job_ids=shared_cw)
    except Exception:
        pass
    try:
        from services.scan.jobs import dispose_session as dispose_scans
        dispose_scans(candidate)
    except Exception:
        pass
    try:
        from services.nuc.jobs import dispose_session as dispose_nuc
        if "nuc_jobs" in candidate.__dict__:
            dispose_nuc(candidate)
    except Exception:
        pass
    try:
        from plugins.packs import run_hooks
        run_hooks("session_dispose", candidate)
    except Exception:
        pass
    try:
        from services.read_pools import clear_all_pools
        clear_all_pools(candidate)
    except Exception:
        pass
    try:
        cand_fasta = candidate.__dict__.get("fasta")
        base_fasta = base_state.__dict__.get("fasta") if hasattr(base_state, "__dict__") else None
        tmpl_fasta = getattr(candidate.__dict__.get("_template"), "fasta", None)
        if cand_fasta is not None and cand_fasta is not base_fasta and cand_fasta is not tmpl_fasta:
            cand_fasta.close()
    except Exception:
        pass
    try:
        for ctx in (candidate.__dict__.get("genome_contexts") or {}).values():
            ctx_fasta = getattr(ctx, "fasta", None)
            if ctx_fasta is not None:
                try:
                    ctx_fasta.close()
                except Exception:
                    pass
    except Exception:
        pass
    try:
        for root in candidate.__dict__.get("_hub_session_scan_roots") or []:
            try:
                root.cleanup()
            except Exception:
                pass
    except Exception:
        pass


def _stage_contact_map(contact_map: Optional[dict[str, Any]], dafc_state: Any) -> dict[str, Any]:
    """Stage contact map transition off the active workspace (Phase B) so failures abort cleanly."""
    if isinstance(contact_map, dict) and contact_map and not contact_map.get("cool_file"):
        raise CheckpointRefusalError(
            "incomplete_contact_map",
            "Session declares contact_map fields without a valid cool_file path.",
            remediation="Provide a valid cool_file path or remove the incomplete contact_map declaration.",
            status_code=400,
            category="validation",
            details={"contact_map": contact_map},
        )
    if not isinstance(contact_map, dict) or not contact_map.get("cool_file"):
        if dafc_state is not None and getattr(dafc_state, "cool_file", None):
            return {"action": "clear"}
        return {
            "action": "keep",
            "expected_cool_file": None,
            "expected_bigbed_file": None,
            "expected_resolution": None,
        }

    if dafc_state is None:
        raise CheckpointRefusalError(
            "unsupported_contact_map_transition",
            "Checkpoint includes a contact map, but no contact-map state container is attached to this restore request.",
            remediation="Restore this checkpoint through the running browser server with DAF-C state available.",
            details={"contact_map": contact_map},
        )

    cool_file = str(contact_map["cool_file"])
    bigbed_file = str(contact_map["bigbed_file"]) if contact_map.get("bigbed_file") else None
    target_res = contact_map.get("current_resolution")
    loaded_cool = getattr(dafc_state, "cool_file", None)
    loaded_bb = getattr(dafc_state, "bigbed_file", None)
    loaded_res = getattr(dafc_state, "current_resolution", None)
    has_clr_attr = hasattr(dafc_state, "clr")
    loaded_clr = getattr(dafc_state, "clr", None)
    loaded_bb_handle = getattr(dafc_state, "bb", None)
    # Reuse the already-loaded contact map ONLY when file, bigbed, resolution, AND live handles all
    # match and are open (R9-H09, R11-H13, R12-H12). Record expected handle identities for commit-time recheck!
    if (
        loaded_cool
        and (not has_clr_attr or loaded_clr is not None)
        and _same_contact_map(contact_map, loaded_cool)
        and (bigbed_file or None) == (loaded_bb or None)
        and (not bigbed_file or loaded_bb_handle is not None)
        and (target_res is None or (loaded_res is not None and int(target_res) == int(loaded_res)))
    ):
        return {
            "action": "keep",
            "expected_cool_file": loaded_cool,
            "expected_bigbed_file": loaded_bb,
            "expected_resolution": loaded_res,
            "expected_clr_id": id(loaded_clr) if has_clr_attr else None,
            "expected_bb_id": id(loaded_bb_handle) if loaded_bb_handle is not None else None,
            "expected_has_bigbed": bool(bigbed_file),
        }

    try:
        import cooler as cooler_module
        import h5py as h5py_module
    except ImportError as exc:
        raise CheckpointRefusalError(
            "stage_restore_failed",
            f"Checkpoint requires cooler/h5py to restore its contact map: {exc}",
            remediation="Install cooler and h5py before restoring this checkpoint.",
        ) from exc

    from models.domain import ChromInfo
    from routers.dafc import _get_bigbed_handle
    from services.cooler_open import mcool_resolutions, open_cooler

    new_bb = None
    try:
        is_mcool = cool_file.endswith(".mcool")
        if is_mcool:
            new_resolutions = mcool_resolutions(cool_file, h5py_module)
            if target_res is not None:
                if isinstance(target_res, bool) or not isinstance(target_res, int) or int(target_res) not in new_resolutions:
                    raise CheckpointRefusalError(
                        "contact_map_resolution_unavailable",
                        f"Saved contact map resolution {target_res!r} is not available in {cool_file!r} (available: {new_resolutions}).",
                        remediation="Restore with the original contact map file matching the saved resolution.",
                        details={"requested_resolution": target_res, "available_resolutions": new_resolutions},
                    )
                new_res = int(target_res)
            else:
                new_res = new_resolutions[0]
            new_clr = open_cooler(cooler_module, cool_file, new_res, h5py_module)
        else:
            new_clr = open_cooler(cooler_module, cool_file, None, h5py_module)
            new_resolutions = [int(new_clr.binsize)]
            if target_res is not None and (isinstance(target_res, bool) or not isinstance(target_res, int) or int(target_res) != new_resolutions[0]):
                raise CheckpointRefusalError(
                    "contact_map_resolution_unavailable",
                    f"Saved contact map resolution {target_res!r} does not match {cool_file!r} binsize {new_resolutions[0]}.",
                    remediation="Restore with the original contact map file matching the saved resolution.",
                    details={"requested_resolution": target_res, "available_resolutions": new_resolutions},
                )
            new_res = new_resolutions[0]
        new_chroms = [ChromInfo(name=name, size=int(size)) for name, size in new_clr.chromsizes.items()]
        if bigbed_file:
            new_bb = _get_bigbed_handle(bigbed_file)
            if new_bb is None:
                raise RuntimeError(f"Failed to open BigBed file: {bigbed_file}")
    except CheckpointRefusalError:
        if new_bb is not None:
            try:
                new_bb.close()
            except Exception:
                pass
        raise
    except Exception as exc:
        if new_bb is not None:
            try:
                new_bb.close()
            except Exception:
                pass
        raise CheckpointRefusalError(
            "stage_restore_failed",
            f"Failed to stage checkpoint contact map {cool_file!r}: {exc}",
            remediation="Verify the contact map and BigBed files exist and are readable.",
        ) from exc

    return {
        "action": "install",
        "clr": new_clr,
        "resolutions": new_resolutions,
        "current_resolution": new_res,
        "cool_file": cool_file,
        "chroms": new_chroms,
        "bigbed_file": bigbed_file,
        "bb": new_bb,
    }


def _dispose_staged_contact_map(staged_cm: Optional[dict[str, Any]]) -> None:
    if isinstance(staged_cm, dict):
        bb = staged_cm.get("bb")
        if bb is not None:
            try:
                bb.close()
            except Exception:
                pass
            staged_cm["bb"] = None


def _validate_staged_candidate(
    candidate: Any,
    payload: dict[str, Any],
    restore_result: dict[str, Any],
    *,
    require_strict_reference_identity: bool = True,
) -> dict[str, Any]:
    """Verify staged candidate strictly; raise CheckpointRefusalError on ANY mismatch or partial load."""
    if not restore_result.get("success"):
        raise CheckpointRefusalError(
            "stage_restore_failed",
            f"Staged checkpoint restore failed: {restore_result.get('error') or 'unknown error'}",
            details={"restore_result": restore_result},
        )

    res = restore_result.get("results") or {}
    failure_buckets = {}
    for key, val in res.items():
        if val and (
            key.endswith("_failed")
            or key.endswith("_error")
            or key in ("datasets_skipped", "missing_packs", "pack_errors")
        ):
            failure_buckets[key] = val
    if failure_buckets:
        raise CheckpointRefusalError(
            "stage_restore_failed",
            "Staged checkpoint restoration encountered errors and was aborted without changing the active workspace.",
            remediation="Inspect the reported dependency errors and resolve them before restoring.",
            details={"failures": failure_buckets},
        )

    # Use effective post-path_mapping session for companion-layer & resource verification (R11-M03).
    effective_session = restore_result.get("effective_session")
    session = effective_session if isinstance(effective_session, dict) else (payload.get("session") or {})
    raw_datasets = session.get("datasets") or []
    if not isinstance(raw_datasets, list):
        raise CheckpointRefusalError("stage_restore_failed", "Session datasets field must be a list.")
    expected_ids: list[str] = []
    for idx, d in enumerate(raw_datasets):
        if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not d["id"].strip():
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Session dataset entry at index {idx} is missing a valid id.",
            )
        expected_ids.append(str(d["id"]))
    if len(candidate.dataset_order) != len(raw_datasets) or list(candidate.dataset_order) != expected_ids:
        raise CheckpointRefusalError(
            "stage_restore_failed",
            "Restored dataset order does not match checkpoint definition.",
            details={"expected": expected_ids, "actual": list(candidate.dataset_order)},
        )

    # Verify exact companion layer inventory AND available_layers flags on staged dataset (R9-H11, R10-H12).
    for d in raw_datasets:
        if "companion_layers" in d and isinstance(d.get("companion_layers"), dict):
            decl_comp = d["companion_layers"]
            did = str(d["id"])
            cand_ds = candidate.datasets.get(did)
            actual_comp = getattr(cand_ds, "companion_layers", None) if cand_ds is not None else None
            avail = getattr(cand_ds, "available_layers", None) if cand_ds is not None else None
            if not isinstance(actual_comp, dict):
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Declared companion layers for dataset {did!r} were not restored.",
                    details={"dataset_id": did, "expected": decl_comp, "actual": actual_comp},
                )
            if set(actual_comp.keys()) != set(decl_comp.keys()):
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Restored companion layer keys for dataset {did!r} do not match checkpoint declaration.",
                    details={"dataset_id": did, "expected": sorted(decl_comp.keys()), "actual": sorted(actual_comp.keys())},
                )
            for ck, cv in decl_comp.items():
                exp_list = [cv] if isinstance(cv, str) else list(cv or [])
                act_val = actual_comp.get(ck)
                act_list = [act_val] if isinstance(act_val, str) else list(act_val or [])
                if not act_list or [os.path.abspath(str(p)) for p in act_list] != [os.path.abspath(str(p)) for p in exp_list]:
                    raise CheckpointRefusalError(
                        "stage_restore_failed",
                        f"Declared companion layer {ck!r} for dataset {did!r} was not restored exactly.",
                        details={"dataset_id": did, "layer": ck, "expected": cv, "actual": act_val},
                    )
                if isinstance(avail, dict) and avail.get(ck) is not True:
                    raise CheckpointRefusalError(
                        "stage_restore_failed",
                        f"Restored companion layer {ck!r} for dataset {did!r} is not marked available.",
                        details={"dataset_id": did, "layer": ck, "available": avail.get(ck)},
                    )
                elif isinstance(avail, list) and ck not in avail:
                    raise CheckpointRefusalError(
                        "stage_restore_failed",
                        f"Restored companion layer {ck!r} for dataset {did!r} is missing from available_layers.",
                        details={"dataset_id": did, "layer": ck},
                    )

    # Verify every declared overlay, orthogonal track, annotation file, GTF, and reference was reconstructed.
    raw_overlays = session.get("overlays") or []
    if isinstance(raw_overlays, list):
        seen_ov_ids: set[str] = set()
        for idx, ov in enumerate(raw_overlays):
            if not isinstance(ov, dict) or not isinstance(ov.get("id"), str) or not ov["id"].strip():
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Session overlay entry at index {idx} is missing a valid id.",
                )
            if ov["id"] in seen_ov_ids:
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Duplicate overlay id {ov['id']!r} in session.",
                )
            seen_ov_ids.add(ov["id"])
            if ov["id"] not in candidate.modification_overlays:
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Declared overlay {ov['id']!r} failed to restore.",
                )
    raw_tracks = session.get("orthogonal_tracks") or []
    if isinstance(raw_tracks, list) and len(candidate.orthogonal_tracks) < len(raw_tracks):
        raise CheckpointRefusalError(
            "stage_restore_failed",
            f"Only {len(candidate.orthogonal_tracks)} of {len(raw_tracks)} declared tracks were restored.",
        )
    raw_ann_files = (session.get("annotations") or {}).get("files") if isinstance(session.get("annotations"), dict) else None
    if isinstance(raw_ann_files, list) and hasattr(candidate, "annotation_state"):
        seen_ann_ids: set[str] = set()
        for idx, af in enumerate(raw_ann_files):
            aid = af.get("id", "annotation") if isinstance(af, dict) else None
            if not isinstance(aid, str) or not aid.strip():
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Annotation file entry at index {idx} has an invalid id.",
                )
            if aid in seen_ann_ids:
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Duplicate annotation file id {aid!r} in session.",
                )
            seen_ann_ids.add(aid)
            if aid not in candidate.annotation_state.files:
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Declared annotation file {aid!r} failed to restore.",
                )
    gtf_info = session.get("gtf") if isinstance(session.get("gtf"), dict) else {}
    if gtf_info.get("path") and not getattr(candidate, "gtf_path", None):
        raise CheckpointRefusalError(
            "stage_restore_failed",
            f"Declared GTF {gtf_info.get('path')!r} failed to restore.",
        )
    ref_info = session.get("reference") if isinstance(session.get("reference"), dict) else {}
    is_plasmid_only_ref = (
        ref_info.get("genome") == "plasmids"
        and not ref_info.get("fasta_path")
        and not ref_info.get("pairs")
        and bool(ref_info.get("plasmids"))
    )
    if is_plasmid_only_ref:
        if not (getattr(candidate, "plasmid_sequences", None) or {}) or getattr(candidate, "current_genome", None) != "plasmids":
            raise CheckpointRefusalError(
                "stage_restore_failed",
                "Declared supplemental plasmid-only reference failed to restore.",
            )
    else:
        if (ref_info.get("fasta_path") or ref_info.get("pairs") or ref_info.get("genome")) and getattr(candidate, "fasta", None) is None:
            raise CheckpointRefusalError(
                "stage_restore_failed",
                "Declared reference FASTA or genome sequence failed to restore.",
            )
        if ref_info.get("genome") and getattr(candidate, "current_genome", None) != ref_info.get("genome"):
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Restored genome identity ({getattr(candidate, 'current_genome', None)!r}) does not match declared genome {ref_info.get('genome')!r}.",
            )
    # R20-H08: Verify explicit main-reference circular and linear topology overrides reconstructed accurately!
    cand_circ = getattr(candidate, "circular_chroms", None) or {}
    cand_chroms = getattr(candidate, "chroms", None) or ()
    for ch in ref_info.get("circular_overrides") or []:
        t_ch = candidate.translate_chrom(ch) if hasattr(candidate, "translate_chrom") else ch
        if ch not in cand_circ and t_ch not in cand_circ:
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Declared circular chromosome override {ch!r} failed to restore on candidate.",
            )
    for ch in ref_info.get("linear_overrides") or []:
        t_ch = candidate.translate_chrom(ch) if hasattr(candidate, "translate_chrom") else ch
        if ch in cand_circ or t_ch in cand_circ:
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Declared linear chromosome override {ch!r} remained circular on candidate.",
            )
        cinfo = next((c for c in cand_chroms if getattr(c, "name", None) in {ch, t_ch}), None)
        if cinfo is not None and getattr(cinfo, "circular", False):
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Declared linear chromosome override {ch!r} kept circular flag on candidate ChromInfo.",
            )

    # Verify pop-out read pools exact digest & count
    from services.read_pools import get_pool_record
    pool_checks = {}
    for ds_entry in session.get("datasets") or []:
        if not isinstance(ds_entry, dict) or not isinstance(ds_entry.get("read_pool"), dict):
            continue
        ds_id = str(ds_entry["id"])
        expected_pool = ds_entry["read_pool"]
        ds = candidate.datasets.get(ds_id)
        actual_pool = getattr(ds, "read_pool", None) if ds is not None else None
        rec = get_pool_record(candidate, ds_id)
        if not isinstance(actual_pool, dict) or rec is None:
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Pop-out dataset {ds_id!r} failed to restore its read pool.",
            )
        if expected_pool.get("membership_digest") and actual_pool.get("membership_digest") != expected_pool.get("membership_digest"):
            raise CheckpointRefusalError(
                "read_identity_mismatch",
                f"Pop-out dataset {ds_id!r} membership digest mismatch after restore.",
                details={
                    "dataset_id": ds_id,
                    "expected_digest": expected_pool.get("membership_digest"),
                    "actual_digest": actual_pool.get("membership_digest"),
                },
            )
        if expected_pool.get("count") is not None and int(actual_pool.get("count", -1)) != int(expected_pool["count"]):
            raise CheckpointRefusalError(
                "read_identity_mismatch",
                f"Pop-out dataset {ds_id!r} read count mismatch after restore.",
                details={
                    "dataset_id": ds_id,
                    "expected_count": expected_pool.get("count"),
                    "actual_count": actual_pool.get("count"),
                },
            )
        pool_checks[ds_id] = {
            "count": actual_pool.get("count"),
            "membership_digest": actual_pool.get("membership_digest"),
        }

    # Verify backend clustering + refill + cluster_element_info
    from services.clustering_endpoint import fit_assignments, refill_snapshot
    cluster_checks = {}
    raw_clustering = session.get("clustering")
    if raw_clustering is not None and not isinstance(raw_clustering, dict):
        raise CheckpointRefusalError("stage_restore_failed", "Session clustering field must be an object.")
    for ds_id, saved_c in (raw_clustering or {}).items():
        if not isinstance(saved_c, dict):
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Clustering entry for {ds_id!r} must be an object.",
            )
        ds = candidate.datasets.get(ds_id)
        if ds is None:
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Clustering entry references undeclared or unrestored dataset {ds_id!r}.",
            )
        expected_fit = {str(k): int(v) for k, v in (saved_c.get("assignments") or {}).items()}
        actual_fit = fit_assignments(ds)
        if actual_fit != expected_fit:
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Cluster fit assignments for {ds_id!r} did not restore identically.",
            )
        if isinstance(saved_c.get("refill"), dict):
            saved_refill = saved_c["refill"]
            actual_refill = refill_snapshot(ds)
            if actual_refill is None:
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Cluster refill state for {ds_id!r} did not restore.",
                )
            # R15-H06: Verify exact staged refill membership, added assignments, and counts against saved representation!
            exp_added = {
                str(k): int(v)
                for k, v in (saved_refill.get("added_assignments") or {}).items()
                if str(k) not in expected_fit
            }
            act_added = {str(k): int(v) for k, v in (actual_refill.get("added_assignments") or {}).items()}
            if act_added != exp_added:
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Cluster refill added_assignments for {ds_id!r} did not restore identically.",
                )
            expected_live = {**exp_added, **expected_fit}
            actual_live = {str(k): int(v) for k, v in (getattr(ds, "cluster_assignments", None) or {}).items()}
            if actual_live != expected_live:
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Cluster refill live assignments for {ds_id!r} did not restore identically.",
                )
            if isinstance(saved_refill.get("working_read_ids"), list):
                exp_wids = [str(r) for r in saved_refill["working_read_ids"]]
                act_wids = [str(r) for r in (actual_refill.get("working_read_ids") or [])]
                if act_wids != exp_wids:
                    raise CheckpointRefusalError(
                        "stage_restore_failed",
                        f"Cluster refill working_read_ids for {ds_id!r} did not restore identically.",
                    )
            if saved_refill.get("working_count") is not None:
                if int(actual_refill.get("working_count", -1)) != int(saved_refill["working_count"]):
                    raise CheckpointRefusalError(
                        "stage_restore_failed",
                        f"Cluster refill working_count for {ds_id!r} did not restore identically.",
                    )
        if saved_c.get("element_info") is not None and getattr(ds, "cluster_element_info", None) is None:
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Combinatorial cluster element info for {ds_id!r} did not restore.",
            )
        cluster_checks[ds_id] = {
            "fit_count": len(actual_fit),
            "live_count": len(getattr(ds, "cluster_assignments", None) or {}),
            "has_refill": isinstance(saved_c.get("refill"), dict),
            "has_element_info": getattr(ds, "cluster_element_info", None) is not None,
        }

    # Verify declared panel_genomes contexts, sequence & annotation identity, & dataset assignments reconstructed on candidate (R19-H09, R20-H09)
    raw_pg = session.get("panel_genomes")
    if raw_pg is not None and not isinstance(raw_pg, dict):
        raise CheckpointRefusalError("stage_restore_failed", "Session panel_genomes field must be an object.")
    if isinstance(raw_pg, dict) and raw_pg:
        from plugins.packs import pack_rebuilds_reference
        from services.genome_registry import GENOME_REGISTRY as _PG_REG
        from services.session_files import _is_sha256_hex, annotation_file_digest, fasta_sequence_digest
        cand_ctxs = getattr(candidate, "genome_contexts", None) or {}
        cand_ds_genomes = getattr(candidate, "dataset_genomes", None) or {}
        for gkey, gspec in (raw_pg.get("contexts") or {}).items():
            if gkey not in cand_ctxs:
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Declared panel genome context {gkey!r} failed to restore.",
                )
            cctx = cand_ctxs[gkey]
            if isinstance(gspec, dict):
                is_pack_rebuilt = pack_rebuilds_reference("panel_genome", str(gkey), gspec)
                needs_seq = bool(
                    gspec.get("fasta_path")
                    or (gspec.get("genome_id") and gspec.get("has_fasta", True))
                    or gspec.get("has_fasta") is True
                )
                if needs_seq and getattr(cctx, "fasta", None) is None:
                    raise CheckpointRefusalError(
                        "stage_restore_failed",
                        f"Declared panel genome context {gkey!r} failed to reconstruct its reference sequence (fasta=None).",
                    )
                if gspec.get("genome_id") and getattr(cctx, "current_genome", None) != gspec.get("genome_id"):
                    raise CheckpointRefusalError(
                        "stage_restore_failed",
                        f"Restored panel genome {gkey!r} identity ({getattr(cctx, 'current_genome', None)!r}) does not match declared {gspec.get('genome_id')!r}.",
                    )
                pfa = gspec.get("fasta_path")
                is_local_panel_fa = (
                    not is_pack_rebuilt
                    and isinstance(pfa, str)
                    and bool(pfa)
                    and "://" not in pfa
                    and gspec.get("has_fasta", True)
                )
                if is_local_panel_fa and require_strict_reference_identity:
                    exp_pdig = gspec.get("sequence_digest")
                    if not _is_sha256_hex(exp_pdig):
                        raise CheckpointRefusalError(
                            "stage_restore_failed",
                            f"Local panel genome {gkey!r} is missing a required valid sequence_digest.",
                        )
                    actual_pdig = fasta_sequence_digest(getattr(cctx, "fasta_path", None))
                    if not actual_pdig or actual_pdig != exp_pdig:
                        raise CheckpointRefusalError(
                            "stage_restore_failed",
                            f"Restored panel genome {gkey!r} FASTA sequence digest did not match declared identity.",
                        )
                elif isinstance(gspec.get("sequence_digest"), str) and gspec["sequence_digest"]:
                    actual_pdig = fasta_sequence_digest(getattr(cctx, "fasta_path", None))
                    if not actual_pdig or actual_pdig != gspec["sequence_digest"]:
                        raise CheckpointRefusalError(
                            "stage_restore_failed",
                            f"Restored panel genome {gkey!r} FASTA sequence digest did not match declared identity.",
                        )
                # R20-H09: Verify expected panel gene annotation presence & identity!
                reg_gid = gspec.get("genome_id")
                reg_expects_gtf = bool(
                    reg_gid
                    and gspec.get("has_gtf") is not False
                    and ((_PG_REG.get(reg_gid) or {}).get("gtf_url") or (_PG_REG.get(reg_gid) or {}).get("gtf_urls"))
                )
                expects_gtf = bool(gspec.get("gtf_path") or gspec.get("has_gtf") is True or reg_expects_gtf)
                if expects_gtf and getattr(cctx, "gtf_data", None) is None:
                    raise CheckpointRefusalError(
                        "stage_restore_failed",
                        f"Declared panel genome {gkey!r} failed to restore its expected gene annotation (gtf_data=None).",
                    )
                if isinstance(gspec.get("annotation_digest"), str) and gspec["annotation_digest"]:
                    actual_gdig = annotation_file_digest(getattr(cctx, "gtf_path", None))
                    if not actual_gdig or actual_gdig != gspec["annotation_digest"]:
                        raise CheckpointRefusalError(
                            "stage_restore_failed",
                            f"Restored panel genome {gkey!r} gene annotation digest did not match declared identity.",
                        )
        for mapping_key in ("datasets", "assignments"):
            for did, gkey in (raw_pg.get(mapping_key) or {}).items():
                if did not in candidate.datasets or cand_ds_genomes.get(did) != gkey:
                    raise CheckpointRefusalError(
                        "stage_restore_failed",
                        f"Declared panel genome assignment {did!r} -> {gkey!r} failed to restore.",
                    )

    # Verify declared consensus_runs and active_job reconstructed on candidate
    raw_cr = session.get("consensus_runs")
    if isinstance(raw_cr, dict) and (raw_cr.get("runs") or raw_cr.get("active_job") is not None):
        cand_jobs = getattr(candidate, "consensus_workflow_jobs", None) or {}
        for r in (raw_cr.get("runs") or []):
            jid = r.get("job_id") if isinstance(r, dict) else None
            if not isinstance(jid, str) or jid not in cand_jobs:
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Declared consensus run {jid!r} failed to restore.",
                )
        active_job = raw_cr.get("active_job")
        if active_job is not None and getattr(candidate, "consensus_workflow_active", None) != active_job:
            raise CheckpointRefusalError(
                "stage_restore_failed",
                f"Declared active consensus run {active_job!r} was not activated on candidate.",
            )

    # R19-H05: Verify complete declared accessibility_runs inventory reconstructed on candidate!
    if "accessibility_runs" in session and session["accessibility_runs"] is not None:
        raw_acc = session["accessibility_runs"]
        if not isinstance(raw_acc, dict) or raw_acc.get("schema") != "fiberbrowser.accessibility_runs.v1" or not isinstance(raw_acc.get("runs"), list):
            raise CheckpointRefusalError(
                "stage_restore_failed",
                "Declared accessibility_runs block is malformed or has an unsupported schema.",
            )
        cand_acc = getattr(candidate, "accessibility_jobs", None) or {}
        for idx, r in enumerate(raw_acc["runs"]):
            jid = r.get("job_id") if isinstance(r, dict) else None
            if not isinstance(jid, str) or not jid.strip():
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Declared Accessibility run at index {idx} is missing a valid job_id.",
                )
            cjob = cand_acc.get(jid)
            if not isinstance(cjob, dict) or cjob.get("status") != "complete" or not isinstance(cjob.get("result"), dict):
                raise CheckpointRefusalError(
                    "stage_restore_failed",
                    f"Declared Accessibility run {jid!r} failed to restore on candidate.",
                )

    # Verify displayed-read identity constraints against restored datasets & pools
    scope_checks = {}
    for key, scope in (payload.get("panel_read_scopes") or {}).items():
        if not isinstance(scope, dict):
            continue
        ds_id = str(scope.get("dataset_id") or key)
        ds = candidate.datasets.get(ds_id)
        if ds is None:
            raise CheckpointRefusalError(
                "read_identity_mismatch",
                f"Saved panel read scope {key!r} references missing dataset {ds_id!r}.",
            )
        displayed = scope.get("displayed_ids")
        if isinstance(displayed, list):
            if scope.get("displayed_digest") and compute_displayed_digest(displayed) != scope["displayed_digest"]:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Saved displayed_ids digest mismatch for panel {key!r}.",
                )
            rec = get_pool_record(candidate, ds_id)
            if rec is not None and displayed:
                pool_members = set(rec.members)
                def _in_pool(rid: str) -> bool:
                    if rid in pool_members:
                        return True
                    base, sep, suffix = rid.rpartition("_")
                    return bool(sep and suffix.isdigit() and base in pool_members)
                leaked = [rid for rid in displayed if not _in_pool(rid)]
                if leaked:
                    raise CheckpointRefusalError(
                        "read_identity_mismatch",
                        f"Pop-out panel {key!r} displayed reads do not match its restored read pool.",
                        details={"panel": key, "leaked_count": len(leaked)},
                    )
        scope_checks[key] = {
            "dataset_id": ds_id,
            "displayed_count": len(displayed) if isinstance(displayed, list) else None,
            "displayed_digest": scope.get("displayed_digest"),
        }

    # R17-H06: Revalidate savedClusterRefills & frontend state against the REAL reconstructed candidate
    # datasets (including exact BAM signal_tags!) strictly BEFORE committing candidate into live workspace!
    from services.checkpoint_schema import validate_frontend_state_types
    cand_has_signal_tags = any(
        bool(getattr(d, "has_signal_tags", False) or getattr(d, "signal_tags", False))
        for d in (getattr(candidate, "datasets", None) or {}).values()
    )
    cand_fe_err = validate_frontend_state_types(
        session.get("frontend"),
        check_gallery_completeness=True,
        session_dataset_ids=set(candidate.datasets.keys()),
        session_viewport=session.get("viewport") if isinstance(session.get("viewport"), dict) else None,
        datasets_have_signal_tags=cand_has_signal_tags,
    )
    if cand_fe_err:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Candidate frontend/refill state failed pre-activation validation: {cand_fe_err}",
            status_code=409,
            category="validation",
        )

    return {
        "datasets": len(candidate.dataset_order),
        "pools": pool_checks,
        "clustering": cluster_checks,
        "scopes": scope_checks,
    }


def _pop_stale_prepared_locked(bucket: dict[str, Any]) -> list[dict[str, Any]]:
    """Pop expired or over-quota prepared entries while holding ``_BRIDGE_LOCK``;
    caller MUST dispose the returned items AFTER releasing ``_BRIDGE_LOCK``."""
    prepared = bucket.get("prepared") or {}
    now = time.monotonic()
    stale: list[dict[str, Any]] = []
    for pid in list(prepared):
        item = prepared[pid]
        if now - float(item.get("created_at", 0)) > PREPARED_RESTORE_TTL_S:
            popped = prepared.pop(pid, None)
            if popped is not None:
                stale.append(popped)
    while len(prepared) > MAX_PREPARED_PER_WORKSPACE:
        oldest_key = None
        oldest_ts = math.inf
        for k, v in prepared.items():
            ts = float(v.get("created_at", 0))
            if oldest_key is None or ts < oldest_ts:
                oldest_key = k
                oldest_ts = ts
        if oldest_key is None:
            break
        stale.append(prepared.pop(oldest_key))
    return stale


def _dispose_prepared_items(items: list[dict[str, Any]], base_state: Any) -> None:
    for item in items:
        _dispose_candidate_state(item.get("candidate"), base_state)
        _dispose_staged_contact_map(item.get("staged_contact_map"))
        rstore = item.get("res_store")
        rtoken = item.get("res_token")
        if rstore is not None and rtoken:
            try:
                rstore.release_reservation(rtoken)
            except Exception:
                pass
        bound_prot = item.get("bound_protection_tokens") or []
        prep_id = item.get("prepare_id")
        if bound_prot:
            _release_protection_tokens(base_state, list(bound_prot), op_id=prep_id)


def preflight_checkpoint_restore(
    state: Any,
    checkpoint_id: str,
    *,
    path_mapping: Optional[dict[str, str]] = None,
    expected_generation: Optional[int] = None,
    expected_project_id: Optional[str] = None,
    request: Any = None,
    dafc_state: Any = None,
) -> dict[str, Any]:
    """Phase A preflight check without staging or modifying workspace state."""
    ws = workspace_state(state)
    check_mode_allowed(request=request)
    _resolve_cold_reattach_off_lock(ws)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        check_expected_generation(ws, expected_generation, context="Preflight checkpoint")
        pid = workspace_project_id(ws, create=True)
    store = CheckpointStore(pid)
    record, payload = store.load_payload(checkpoint_id)
    preflight = check_restore_preflight(ws, payload, path_mapping=path_mapping, dafc_state=dafc_state, record=record)
    return {
        "success": True,
        "checkpoint": record,
        "workspace_generation": workspace_generation(ws),
        "preflight": preflight,
    }


def prepare_checkpoint_restore(
    state: Any,
    checkpoint_id: str,
    *,
    path_mapping: Optional[dict[str, str]] = None,
    expected_generation: Optional[int] = None,
    expected_project_id: Optional[str] = None,
    protection_token: Optional[str] = None,
    request: Any = None,
    dafc_state: Any = None,
) -> dict[str, Any]:
    """Phase A (Preflight) + Phase B (Stage into isolated candidate BrowserState)."""
    ws = workspace_state(state)
    check_mode_allowed(request=request)
    store = _store_for(ws)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        check_expected_generation(ws, expected_generation, context="Prepare checkpoint restore")
        base_gen = workspace_generation(ws)
        base_pid = workspace_project_id(ws, create=False)
        base_epoch = workspace_project_epoch(ws)
        base_mutation_sig = _live_mutation_signature_locked(ws)
    if base_pid != store.project_id:
        store = CheckpointStore(base_pid)

    prepare_id = "prep-" + secrets.token_urlsafe(12)
    res_token = (
        store.reserve_checkpoint(checkpoint_id, ttl_seconds=PREPARED_RESTORE_TTL_S + 300.0)
        if valid_checkpoint_id(checkpoint_id)
        else None
    )
    owner_id = _ws_owner_id(ws)
    try:
        # Atomically claim exclusive operation ownership of an explicitly supplied protection token (H02, R8-H08).
        bound_prot = _claim_protection_tokens_for_op(
            ws,
            prepare_id,
            store,
            checkpoint_id,
            owner_epoch=base_epoch,
            owner_generation=base_gen,
            expected_mutation_sig=base_mutation_sig,
            explicit_token=protection_token,
            ttl_seconds=PREPARED_RESTORE_TTL_S + 300.0,
        )
    except BaseException:
        if res_token is not None:
            store.release_reservation(res_token)
        raise
    try:
        record, payload = store.load_payload(checkpoint_id)
        preflight = check_restore_preflight(ws, payload, path_mapping=path_mapping, dafc_state=dafc_state, record=record)

        candidate = _build_candidate_state(ws)
        staged_cm: Optional[dict[str, Any]] = None
        try:
            restore_result = restore_session_into_state(
                candidate,
                copy.deepcopy(payload["session"]),
                path_mapping=path_mapping,
                dafc_state=None,
                bump_generation=False,
                min_read_settings_revision=0,
                is_staged_candidate=True,
            )
            verification = _validate_staged_candidate(candidate, payload, restore_result)
            staged_cm = _stage_contact_map(restore_result.get("contact_map"), dafc_state)
        except BaseException:
            _dispose_candidate_state(candidate, ws)
            _dispose_staged_contact_map(staged_cm)
            raise
    except BaseException:
        _release_protection_tokens(ws, bound_prot, op_id=prepare_id)
        if res_token is not None:
            store.release_reservation(res_token)
        raise

    # Fail closed if target reservation OR claimed backup protection expired during staging (H2, H02, R8-H08)!
    renew_ttl = PREPARED_RESTORE_TTL_S + 30.0
    renewal_ok = True
    if res_token is not None and not store.renew_reservation(res_token, ttl_seconds=renew_ttl):
        renewal_ok = False
    if renewal_ok:
        for pstore, ptok in bound_prot:
            if pstore.claim_protection_token(
                ptok,
                op_id=prepare_id,
                ttl_seconds=renew_ttl,
                expected_target_id=checkpoint_id,
                expected_owner_ws_id=owner_id,
                expected_owner_epoch=base_epoch,
                expected_owner_generation=base_gen,
            ) != "ok":
                renewal_ok = False
                break
    if not renewal_ok:
        _dispose_candidate_state(candidate, ws)
        _dispose_staged_contact_map(staged_cm)
        _release_protection_tokens(ws, bound_prot, op_id=prepare_id)
        if res_token is not None:
            store.release_reservation(res_token)
        raise CheckpointRefusalError(
            "reservation_expired",
            "Target checkpoint or safety-backup reservation expired during preparation; refusing to issue an unprotected prepare token.",
            remediation="Retry prepare (with a fresh safety checkpoint if needed).",
            status_code=409,
            category="conflict",
        )

    mapping_copy = copy.deepcopy(path_mapping) if path_mapping else None
    stale_items: list[dict[str, Any]] = []
    admit_error: Optional[BaseException] = None
    # Re-verify generation, project attachment & same-generation mutation signature under state_lock (R5-9, R8-H06)!
    with state_lock(ws):
        cur_gen_admit = workspace_generation(ws)
        cur_pid_admit = workspace_project_id(ws, create=False)
        cur_epoch_admit = workspace_project_epoch(ws)
        if cur_gen_admit != base_gen:
            admit_error = WorkspaceReplacedError(base_gen, cur_gen_admit)
        elif cur_pid_admit != base_pid or cur_epoch_admit != base_epoch:
            admit_error = CheckpointRefusalError(
                "project_switched",
                "Workspace project changed while this prepare was staging.",
                remediation="Run prepare again in the current project.",
                status_code=409,
                category="conflict",
            )
        elif _live_mutation_signature_locked(ws) != base_mutation_sig:
            admit_error = CheckpointRefusalError(
                "workspace_mutated",
                "Workspace state changed while this restore was being prepared.",
                remediation="Save a safety checkpoint if needed and run prepare again.",
                status_code=409,
                category="conflict",
            )
        else:
            with _BRIDGE_LOCK:
                bucket = _runtime_bucket_locked(ws)
                stale_items = _pop_stale_prepared_locked(bucket)
                bucket["prepared"][prepare_id] = {
                    "prepare_id": prepare_id,
                    "checkpoint_id": record["id"],
                    "record": record,
                    "payload": payload,
                    "path_mapping": mapping_copy,
                    "candidate": candidate,
                    "staged_contact_map": staged_cm,
                    "restore_result": restore_result,
                    "verification": verification,
                    "base_generation": base_gen,
                    "project_id": base_pid,
                    "project_epoch": base_epoch,
                    "mutation_sig": base_mutation_sig,
                    "res_store": store,
                    "res_token": res_token,
                    "bound_protection_tokens": bound_prot,
                    "created_at": time.monotonic(),
                }
                stale_items.extend(_pop_stale_prepared_locked(bucket))
    if admit_error is not None:
        _dispose_candidate_state(candidate, ws)
        _dispose_staged_contact_map(staged_cm)
        _release_protection_tokens(ws, bound_prot, op_id=prepare_id)
        if res_token is not None:
            store.release_reservation(res_token)
        raise admit_error
    _dispose_prepared_items(stale_items, ws)

    return {
        "success": True,
        "prepare_id": prepare_id,
        "checkpoint": record,
        "workspace_generation": base_gen,
        "preflight": preflight,
        "verification_backend": verification,
    }


def _sync_local_jupyter_read_scope(frontend: dict[str, Any]) -> None:
    """Sync main workspace's JupyterState read_filter / read_order to the restored experiment
    so stale notebook filters from an earlier experiment never override the restored display cohort."""
    try:
        from services.runtime import current_workspace_id, get_lab_mode, get_public_mode
        if get_public_mode() or get_lab_mode() or current_workspace_id() is not None:
            return
        from state.runtime_state import get_jupyter_runtime_state
        jstate = get_jupyter_runtime_state()
        if jstate is None:
            return
        rf = frontend.get("jupyterReadFilter")
        ro = frontend.get("jupyterReadOrder")
        jstate.read_filter = copy.deepcopy(rf) if isinstance(rf, dict) else {}
        jstate.read_order = copy.deepcopy(ro) if isinstance(ro, dict) else {}
    except Exception:
        pass


def _commit_candidate_into_workspace(
    ws: Any,
    candidate: Any,
    *,
    record: Optional[dict[str, Any]],
    payload: dict[str, Any],
    restore_result: dict[str, Any],
    verification: dict[str, Any],
    expected_base_generation: int,
    expected_project_id: Optional[str] = None,
    expected_project_epoch: Optional[int] = None,
    expected_mutation_sig: Optional[tuple[Any, ...]] = None,
    check_project_id_strict: bool = False,
    verify_reservation_store: Optional[CheckpointStore] = None,
    verify_reservation_token: Optional[str] = None,
    verify_protection_tokens: Optional[list[tuple[CheckpointStore, str, str, str, str, int]]] = None,
    register_op_checkpoint_id: Optional[str] = None,
    hydrate_timeout: float = 30.0,
    defer_hydration_publish: bool = False,
    require_empty_workspace: bool = False,
    allow_shared_contact_map: bool = False,
    dafc_state: Any = None,
    staged_contact_map: Optional[dict[str, Any]] = None,
    project_id_override: Optional[str] = None,
    active_checkpoint_override: Any = ...,
    extra_hydration_fields: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Phase C atomic swap under ``state_lock(ws)`` with ZERO disk I/O and ZERO ``store._lock`` nesting (R8-M01)."""
    from plugins.packs import run_hooks
    from services.consensus_workflow import dispose_session as dispose_consensus
    from services.dataset_generation import bump_dataset_generation
    from services.nuc.jobs import dispose_session as dispose_nuc
    from services.read_auxiliary_endpoint import (
        capture_read_settings_snapshot,
        read_settings_revision,
        _revision_counter,
    )
    from services.read_pools import release_artifact_ref
    from services.runtime import current_workspace_id
    from services.scan.jobs import dispose_session as dispose_scans
    from services.sessions_endpoint import apply_replacement_viewport, build_live_figure_state

    old_fasta = None
    old_panel_contexts: dict[str, Any] = {}
    old_pools: dict[str, Any] = {}
    old_hub_roots: list[Any] = []
    old_dafc_bb = None
    stale_prepared_to_dispose: list[dict[str, Any]] = []
    superseded_events: list[threading.Event] = []
    registered_op_id: Optional[str] = None
    tmpl_fasta = getattr(ws.__dict__.get("_template"), "fasta", None)

    # Pre-extract resolved hydration structures from restore_result (preserving path_mapping & extracted Hub scans!)
    raw_vp = restore_result.get("viewport") if isinstance(restore_result.get("viewport"), dict) else None
    sess_vp = payload["session"].get("viewport") if isinstance(payload["session"].get("viewport"), dict) else None
    resolved_viewport = copy.deepcopy(raw_vp if raw_vp else (sess_vp or {}))
    resolved_frontend = copy.deepcopy(restore_result.get("frontend") or payload["session"].get("frontend") or {})
    resolved_contact_map = copy.deepcopy(restore_result.get("contact_map"))

    # Pre-compute state_import_payload AND contact-map realpath comparison strictly OUTSIDE state_lock(ws)
    # so neither Dataset.to_dict() os.stat nor _same_contact_map os.path.realpath runs under state_lock (R8-M01, R9-M01)!
    precomputed_import_payload = state_import_payload(
        candidate,
        viewport=resolved_viewport,
        frontend=resolved_frontend,
        contact_map=resolved_contact_map,
    )
    cm_action_pre = (staged_contact_map or {}).get("action", "keep")
    loaded_cm_pre = getattr(dafc_state, "cool_file", None) if dafc_state is not None else None
    should_clear_cm_pre = bool(
        dafc_state is not None
        and cm_action_pre != "install"
        and (
            cm_action_pre == "clear"
            or (loaded_cm_pre and not _same_contact_map(resolved_contact_map, loaded_cm_pre))
        )
    )

    # Run O(1) in-memory reservation & generation-bound protection checks strictly OUTSIDE state_lock(ws)
    # (caller holds workspace_tx_lock(ws)) so state_lock NEVER acquires store._lock (R8-M01, R8-H08)!
    if verify_reservation_store is not None and verify_reservation_token is not None:
        if not verify_reservation_store.is_reservation_active(verify_reservation_token):
            raise CheckpointRefusalError(
                "reservation_expired",
                "Target checkpoint reservation expired before activation.",
                remediation="Retry the restore.",
                status_code=409,
                category="conflict",
            )
    safety_backup_id: Optional[str] = None
    safety_backup_project_id: Optional[str] = None
    for pstore, ptok, pop_id, ptarget, powner, pepoch in (verify_protection_tokens or []):
        if not pstore.is_protection_token_active(
            ptok,
            op_id=pop_id,
            expected_target_id=ptarget,
            expected_owner_ws_id=powner,
            expected_owner_epoch=pepoch,
            expected_owner_generation=expected_base_generation,
            expected_mutation_sig=expected_mutation_sig,
        ):
            raise CheckpointRefusalError(
                "reservation_expired",
                "Safety checkpoint protection expired, superseded, or workspace mutated before activation.",
                remediation="Create a fresh safety checkpoint and retry.",
                status_code=409,
                category="conflict",
            )
        if safety_backup_id is None:
            bid = pstore.get_protection_backup_id(ptok)
            if bid:
                safety_backup_id = bid
                safety_backup_project_id = pstore.project_id

    # R18-M02: Warm all activation & disposal modules strictly BEFORE entering state_lock(ws)!
    from services.sessions_endpoint import _warm_snapshot_modules
    _warm_snapshot_modules()
    from services.workspace_generation import (
        begin_workspace_publication,
        commit_workspace_metadata_atomic,
        end_workspace_publication,
    )
    begin_workspace_publication(ws)
    try:
      with state_lock(ws):
        check_expected_generation(ws, expected_base_generation, context="Checkpoint restore commit")
        if (check_project_id_strict or expected_project_id is not None) and workspace_project_id(ws, create=False) != expected_project_id:
            raise CheckpointRefusalError(
                "project_switched",
                "Workspace project changed while this restore was being prepared.",
                remediation="Refresh checkpoints and retry in the current project.",
                status_code=409,
                category="conflict",
            )
        if expected_project_epoch is not None and workspace_project_epoch(ws) != expected_project_epoch:
            raise CheckpointRefusalError(
                "project_switched",
                "Workspace project attachment changed while this restore was being prepared.",
                remediation="Refresh checkpoints and retry in the current project.",
                status_code=409,
                category="conflict",
            )
        if expected_mutation_sig is not None and _live_mutation_signature_locked(ws) != expected_mutation_sig:
            raise CheckpointRefusalError(
                "workspace_mutated",
                "Workspace state changed after restore was prepared; refusing to overwrite newer edits.",
                remediation="Save a safety checkpoint if needed and re-prepare the restore.",
                status_code=409,
                category="conflict",
            )
        if require_empty_workspace and not _workspace_is_empty_locked(ws, dafc_state):
            raise CheckpointRefusalError(
                "workspace_not_empty",
                "Automatic launch recovery aborted because work was already loaded into this workspace.",
                remediation="Use manual recovery if you want to replace the current workspace.",
                status_code=409,
                category="conflict",
            )
        # Recheck independent-workspace contact map invariant & staged 'keep' identity at commit time under lock (R11-H13).
        loaded_cool_now = getattr(dafc_state, "cool_file", None) if dafc_state is not None else None
        if not allow_shared_contact_map and current_workspace_id() is not None and (resolved_contact_map or loaded_cool_now):
            raise CheckpointRefusalError(
                "unsupported_shared_contact_map",
                "Cannot commit a checkpoint restore on an independent workspace while a shared contact map is active or saved.",
                remediation="Unload the shared contact map or restore in the main workspace.",
            )
        if dafc_state is not None and cm_action_pre == "keep" and isinstance(staged_contact_map, dict) and "expected_cool_file" in staged_contact_map:
            exp_cool = staged_contact_map.get("expected_cool_file")
            exp_bb = staged_contact_map.get("expected_bigbed_file")
            exp_res = staged_contact_map.get("expected_resolution")
            exp_clr_id = staged_contact_map.get("expected_clr_id")
            exp_bb_id = staged_contact_map.get("expected_bb_id")
            exp_has_bb = bool(staged_contact_map.get("expected_has_bigbed"))
            cur_bb = getattr(dafc_state, "bigbed_file", None)
            cur_res = getattr(dafc_state, "current_resolution", None)
            cur_clr = getattr(dafc_state, "clr", None)
            cur_bb_handle = getattr(dafc_state, "bb", None)
            cm_changed = (
                ((loaded_cool_now or None) != (exp_cool or None))
                or (
                    exp_cool is not None
                    and (
                        cur_clr is None
                        or (exp_clr_id is not None and id(cur_clr) != exp_clr_id)
                        or (cur_bb or None) != (exp_bb or None)
                        or cur_res != exp_res
                        or (exp_has_bb and cur_bb_handle is None)
                        or (exp_bb_id is not None and (cur_bb_handle is None or id(cur_bb_handle) != exp_bb_id))
                    )
                )
            )
            if cm_changed:
                raise CheckpointRefusalError(
                    "workspace_mutated",
                    "Contact map state or handles changed after restore was staged; refusing to commit with stale contact map.",
                    remediation="Retry the restore.",
                    status_code=409,
                    category="conflict",
                )

        # Snapshot rollback bundle BEFORE any live mutation when defer_hydration_publish=True
        # so a durable reveal EIO can atomically roll back ws & dafc_state without losing old handles (R16-H02).
        from services.workspace_generation import (
            restore_workspace_metadata_atomic,
            snapshot_workspace_metadata,
        )
        rb_ws_dict = dict(ws.__dict__) if defer_hydration_publish else None
        rb_ds_gens = dict(ws.__dict__.get("_dataset_generations") or {}) if defer_hydration_publish else None
        rb_meta_snap = snapshot_workspace_metadata(ws) if defer_hydration_publish else None
        rb_read_rev = _revision_counter(ws)["revision"] if defer_hydration_publish else None
        rb_dafc_dict = dict(dafc_state.__dict__) if (defer_hydration_publish and dafc_state is not None) else None
        retired_job_shim = None
        if defer_hydration_publish:
            from types import SimpleNamespace as _SimpleNS
            retired_job_shim = _SimpleNS(datasets={})
            # R17-M03: Transfer EVERY retired job registry, lock, and generation counter into
            # retired_job_shim so post-reveal disposal cancels ALL superseded jobs (scan, nuc,
            # hub assoc, consensus, accessibility) cleanly while leaving rollback intact on EIO!
            for _jk in (
                "consensus_workflow_jobs",
                "consensus_workflow_lock",
                "consensus_workflow_active",
                "accessibility_jobs",
                "accessibility_lock",
                "scan_jobs",
                "scan_jobs_lock",
                "scan_registry",
                "scan_registry_lock",
                "scan_generation",
                "assoc_jobs",
                "assoc_jobs_lock",
                "nuc_jobs",
                "nuc_jobs_lock",
                "nuc_active",
                "nuc_session_generation",
                "_nuc_cohorts",
            ):
                if _jk in ws.__dict__:
                    retired_job_shim.__dict__[_jk] = ws.__dict__[_jk]
            if "nuc_jobs" in retired_job_shim.__dict__:
                retired_job_shim.__dict__.setdefault("nuc_jobs_lock", threading.RLock())
                retired_job_shim.__dict__.setdefault("nuc_session_generation", 0)
                retired_job_shim.__dict__.setdefault("nuc_active", {})
            if "scan_jobs" in retired_job_shim.__dict__:
                retired_job_shim.__dict__.setdefault("scan_jobs_lock", threading.RLock())
                retired_job_shim.__dict__.setdefault("scan_generation", 0)
            if "assoc_jobs" in retired_job_shim.__dict__:
                retired_job_shim.__dict__.setdefault("assoc_jobs_lock", threading.RLock())
            ws_cw_pre = ws.__dict__.get("consensus_workflow_jobs") or {}
            cand_cw_pre = candidate.__dict__.get("consensus_workflow_jobs") or {}
            kept_cw_deferred = tuple(jid for jid, j in cand_cw_pre.items() if ws_cw_pre.get(jid) is j)
        else:
            kept_cw_deferred = ()
            # 1. Stop/dispose old jobs on active workspace so old jobs can never publish later (isolated from aborting swap).
            if "consensus_workflow_jobs" in ws.__dict__:
                try:
                    ws_cw = ws.__dict__.get("consensus_workflow_jobs") or {}
                    cand_cw = candidate.__dict__.get("consensus_workflow_jobs") or {}
                    kept_cw = tuple(jid for jid, j in cand_cw.items() if ws_cw.get(jid) is j)
                    dispose_consensus(ws, keep_fit_cache=True, keep_job_ids=kept_cw)
                except Exception:
                    pass
            try:
                dispose_scans(ws)
            except Exception:
                pass
            try:
                dispose_nuc(ws)
            except Exception:
                pass
            try:
                from services.hub.assoc import dispose_session as dispose_assoc
                dispose_assoc(ws)
            except Exception:
                pass
            try:
                run_hooks("session_import_begin", ws, payload["session"])
            except Exception:
                pass

        # 2. Invalidate old dataset generations on a DETACHED copy (so rb_ws_dict & any preexisting
        #    aliases NEVER observe in-place mutation on rollback, R18-H01) and remember old resources.
        ws.__dict__["_dataset_generations"] = dict(ws.__dict__.get("_dataset_generations") or {})
        for old_id in list(ws.datasets):
            bump_dataset_generation(ws, old_id)
        old_fasta = ws.__dict__.get("fasta")
        old_panel_contexts = dict(ws.__dict__.get("genome_contexts") or {})
        old_pools = dict(ws.__dict__.get("_read_pools") or {})
        old_hub_roots = list(ws.__dict__.get("_hub_session_scan_roots") or [])
        old_read_rev = read_settings_revision(ws)

        # 3. Transfer datasets & read-pool ownership from candidate.
        ws.datasets = candidate.datasets
        ws.dataset_order = candidate.dataset_order
        cand_pools = candidate.__dict__.pop("_read_pools", None)
        if isinstance(cand_pools, dict) and cand_pools:
            ws.__dict__["_read_pools"] = cand_pools
        else:
            ws.__dict__.pop("_read_pools", None)
        cand_tree = candidate.__dict__.pop("_popout_tree", None)
        if cand_tree is not None:
            ws.__dict__["_popout_tree"] = cand_tree
        else:
            ws.__dict__.pop("_popout_tree", None)
        candidate.datasets = {}
        candidate.dataset_order = []

        # 4. Transfer reference state (main FASTA, GTF, chroms, plasmids, declarations).
        ref_attrs = (
            "fasta", "fasta_path", "fasta_error", "reference_pairs",
            "gtf_data", "gtf_path", "current_genome", "chroms", "chrom_map",
            "circular_chroms", "linear_chrom_overrides", "plasmid_sequences", "plasmid_metadata",
            "_gtf_reference_lengths", "registry_fasta",
        )
        for attr in ref_attrs:
            val = candidate.__dict__.get(attr)
            setattr(ws, attr, val)
        candidate.__dict__["fasta"] = None  # ownership moved to ws
        ws.genome_declarations = dict(getattr(candidate, "genome_declarations", None) or {})
        ws.genome_declaration_rev = int(getattr(ws, "genome_declaration_rev", 0) or 0) + 1

        # 5. Transfer panel genomes (own-assembly references).
        ws.genome_contexts = dict(candidate.__dict__.get("genome_contexts") or {})
        ws.dataset_genomes = dict(candidate.__dict__.get("dataset_genomes") or {})
        ws.panel_genome_loci = dict(candidate.__dict__.get("panel_genome_loci") or {})
        candidate.genome_contexts = {}
        candidate.dataset_genomes = {}
        candidate.panel_genome_loci = {}

        # 6. Transfer overlays, orthogonal tracks, annotations, catalog, peak_regions.
        ws.modification_overlays = candidate.modification_overlays
        ws.orthogonal_tracks = candidate.orthogonal_tracks
        ws.annotation_state = candidate.annotation_state
        ws.peak_regions = list(getattr(candidate, "peak_regions", None) or [])
        ws._catalog_loaded = dict(getattr(candidate, "_catalog_loaded", None) or {})
        ws._catalog_loaded_tracks = set(getattr(candidate, "_catalog_loaded_tracks", None) or ())
        if hasattr(candidate, "_catalog_members"):
            ws._catalog_members = {g: dict(m) for g, m in (getattr(candidate, "_catalog_members", None) or {}).items()}

        # 7. Transfer consensus runs, lab accessibility runs, and embedded Hub scans.
        if "consensus_workflow_jobs" in candidate.__dict__:
            ws.consensus_workflow_jobs = candidate.__dict__.pop("consensus_workflow_jobs")
            ws.consensus_workflow_lock = candidate.__dict__.pop("consensus_workflow_lock", None) or threading.RLock()
            ws.consensus_workflow_active = candidate.__dict__.pop("consensus_workflow_active", None)
        else:
            ws.__dict__.pop("consensus_workflow_jobs", None)
            ws.__dict__.pop("consensus_workflow_active", None)

        if "accessibility_jobs" in candidate.__dict__:
            ws.accessibility_jobs = candidate.__dict__.pop("accessibility_jobs")
            ws.accessibility_lock = candidate.__dict__.pop("accessibility_lock", None) or threading.RLock()
        else:
            ws.__dict__.pop("accessibility_jobs", None)

        if "scan_registry" in candidate.__dict__:
            ws.scan_registry = candidate.__dict__.pop("scan_registry")
            ws.scan_registry_lock = candidate.__dict__.pop("scan_registry_lock", None) or threading.RLock()
            ws.scan_generation = int(ws.__dict__.get("scan_generation", 0) or 0) + 1
        else:
            # R18-H08: Install a fresh empty registry + monotonically incremented scan_generation
            # instead of popping scan_registry, so lazy init can NEVER reset scan_generation to 0!
            ws.scan_registry = {}
            ws.scan_registry_lock = threading.RLock()
            ws.scan_generation = int(ws.__dict__.get("scan_generation", 0) or 0) + 1
        cand_roots = candidate.__dict__.pop("_hub_session_scan_roots", None)
        ws._hub_session_scan_roots = list(cand_roots) if cand_roots else []

        # 8. Transfer read settings and advance revision strictly past old revision.
        ws.quality_filters = list(getattr(candidate, "quality_filters", None) or [])
        ws.infer_legacy_layers = bool(getattr(candidate, "infer_legacy_layers", True))
        ws.legacy_nuc_min_size = int(getattr(candidate, "legacy_nuc_min_size", 90))
        ws.drop_short_terminal_footprints = bool(getattr(candidate, "drop_short_terminal_footprints", True))
        ws.short_terminal_footprint_bp = int(getattr(candidate, "short_terminal_footprint_bp", 90))
        cand_set = candidate.__dict__.get("read_settings_set_by_client")
        ws.read_settings_set_by_client = set(cand_set) if isinstance(cand_set, set) else set()
        cand_rev = read_settings_revision(candidate)
        _revision_counter(ws)["revision"] = max(old_read_rev, cand_rev) + 1

        # 9. Rebind ALL state-dependent caches & detach retired job registries using FRESH containers
        #    preserving exact container type (ByteCache / OrderedDict / dict) — NEVER mutate
        #    pre-existing dicts/sets in place so defer_hydration_publish rollback preserves
        #    every preexisting container untouched (R17-H02 & R17-M03!).
        from collections import OrderedDict as _OrderedDict
        from services.byte_cache import ByteCache as _ByteCache, shared_cache as _shared_cache
        for cache_name in (
            "_broad_cache",
            "_working_set_cache",
            "_meta_profile_cache",
            "_track_data_cache",
            "_track_region_cache",
            "_methylation_cache",
            "_read_strand_calls",
            "_coverage_payload_cache",
            "_fire_payload_cache",
            "_named_rows_cache",
        ):
            cur_cache = ws.__dict__.get(cache_name)
            if isinstance(cur_cache, _ByteCache):
                grp = getattr(cur_cache, "budget_group", None)
                fresh_c = _shared_cache(grp, cur_cache.max_bytes) if grp else _ByteCache(cur_cache.max_bytes)
                setattr(ws, cache_name, fresh_c)
            elif isinstance(cur_cache, _OrderedDict):
                setattr(ws, cache_name, _OrderedDict())
            elif isinstance(cur_cache, dict):
                setattr(ws, cache_name, {})
        # R18-H08: Install fresh empty job registries & locks + monotonically advancing generation
        # counters on the replacement workspace so retired jobs stay detached AND stale work planned
        # under the old generation can NEVER pass generation checks after lazy re-init!
        ws.scan_jobs = {}
        ws.scan_jobs_lock = threading.RLock()
        ws.assoc_jobs = {}
        ws.assoc_jobs_lock = threading.RLock()
        ws.nuc_jobs = {}
        ws.nuc_jobs_lock = threading.RLock()
        ws.nuc_active = {}
        ws.__dict__.pop("_nuc_cohorts", None)
        ws.nuc_session_generation = int(ws.__dict__.get("nuc_session_generation", 0) or 0) + 1

        # 10. Atomic contact map swap (pre-staged handles installed; previous BigBed retired after lock).
        if dafc_state is not None:
            cm_action = (staged_contact_map or {}).get("action", "keep")
            if cm_action == "install":
                old_dafc_bb = getattr(dafc_state, "bb", None)
                dafc_state.clr = staged_contact_map["clr"]
                dafc_state.resolutions = staged_contact_map["resolutions"]
                dafc_state.current_resolution = staged_contact_map["current_resolution"]
                dafc_state.cool_file = staged_contact_map["cool_file"]
                dafc_state.chroms = staged_contact_map["chroms"]
                dafc_state.bigbed_file = staged_contact_map["bigbed_file"]
                dafc_state.bb = staged_contact_map["bb"]
                staged_contact_map["bb"] = None  # ownership transferred
                from services.byte_cache import shared_cache
                dafc_state.chrom_expected_cache = shared_cache("profiles")
                dafc_state.chrom_expected_computing = set()
            elif should_clear_cm_pre:
                old_dafc_bb = getattr(dafc_state, "bb", None)
                dafc_state.bb = None
                clear_contact_map(dafc_state)

        # 10b. Sync notebook read_filter / read_order on main workspace so stale notebook filters don't leak.
        if not defer_hydration_publish:
            _sync_local_jupyter_read_scope(resolved_frontend)

        # Snapshot authoritative preceding workspace identity BEFORE bumping generation (R11-H09).
        prev_ws_info = {
            "project_id": workspace_project_id(ws, create=False),
            "workspace_generation": workspace_generation(ws),
            "active_checkpoint_id": active_checkpoint_id(ws),
            "safety_checkpoint_id": safety_backup_id,
        }
        # Snapshot authoritative committed contact-map state so browser hydration can apply it
        # without issuing a redundant unpinned mutable POST /api/dafc/load (R11-H13).
        committed_cm_hydrated: Optional[dict[str, Any]] = None
        if dafc_state is not None:
            cm_loaded = bool(getattr(dafc_state, "clr", None) is not None and getattr(dafc_state, "cool_file", None))
            committed_cm_hydrated = {
                "loaded": cm_loaded,
                "cool_file": getattr(dafc_state, "cool_file", None) if cm_loaded else None,
                "bigbed_file": getattr(dafc_state, "bigbed_file", None) if cm_loaded else None,
                "has_bigbed": bool(getattr(dafc_state, "bb", None) is not None) if cm_loaded else False,
                "resolutions": list(getattr(dafc_state, "resolutions", None) or []) if cm_loaded else [],
                "current_resolution": getattr(dafc_state, "current_resolution", None) if cm_loaded else None,
            }

        # 11. Bump workspace generation & checkpoint metadata atomically under ONE _GUARD critical section (R14-M08).
        resolved_active_arg = (
            (record.get("id") if isinstance(record, dict) else None)
            if active_checkpoint_override is ...
            else active_checkpoint_override
        )
        new_gen, new_pid, new_epoch, resolved_active_cp, cp_rev = commit_workspace_metadata_atomic(
            ws,
            project_id_override=project_id_override,
            active_checkpoint_id=resolved_active_arg,
            return_safety_checkpoint_id=safety_backup_id,
            return_safety_project_id=safety_backup_project_id,
        )

        # 12. Build committed hydration payload & complete generation-scoped live_figure_state (M04, R8-M01).
        hydration = {
            **precomputed_import_payload,
            "checkpoint": record,
            "project_id": new_pid,
            "active_checkpoint_id": resolved_active_cp,
            "workspace_generation": new_gen,
            "checkpoint_revision": cp_rev,
            "previous_workspace": prev_ws_info,
            **({"contact_map_hydrated": committed_cm_hydrated} if committed_cm_hydrated is not None else {}),
            "read_settings": capture_read_settings_snapshot(ws),
            "panel_read_scopes": copy.deepcopy(payload.get("panel_read_scopes") or {}),
            "workspace_view": copy.deepcopy(payload.get("workspace_view")),
            "results": restore_result.get("results") or {},
            "verification_backend": verification,
            **(extra_hydration_fields or {}),
        }
        ws.live_figure_state = build_live_figure_state(
            resolved_viewport,
            resolved_frontend,
            new_gen,
            panel_read_scopes=payload.get("panel_read_scopes"),
            layout=None,
        )
        apply_replacement_viewport(ws, resolved_viewport)

        # Atomically supersede older hydrate ops, retire ONLY obsolete prepared tokens,
        # register the new generation's op_id (with unified absolute deadline & waiter tracking, R10-M09, R11-M08),
        # and publish committed_hydration under ONE _BRIDGE_LOCK critical section.
        # When defer_hydration_publish=True, stash pending op & hydration until pure in-memory
        # publication completes so readers NEVER observe an unpublished child/project (R10-H02, R11-H02).
        new_op: Optional[dict[str, Any]] = None
        if register_op_checkpoint_id is not None:
            registered_op_id = "op-" + secrets.token_urlsafe(12)
            hydration["op_id"] = registered_op_id
            now_m = time.monotonic()
            eff_hyd_timeout = validate_browser_timeout(hydrate_timeout)
            wait_deadline = now_m + eff_hyd_timeout
            new_op = {
                "op_id": registered_op_id,
                "type": "hydrate",
                "checkpoint_id": str(register_op_checkpoint_id),
                "workspace_generation": int(new_gen),
                "created_at": now_m,
                "wait_deadline": wait_deadline,
                "deadline": max(now_m + 120.0, wait_deadline),
                "active_waiters": 0,
                "event": threading.Event(),
                "done": False,
                "superseded": False,
                "result": None,
                "error": None,
            }
        committed_copy = copy.deepcopy(hydration)
        committed_copy["_project_epoch"] = new_epoch
        if defer_hydration_publish:
            # R19-M04: Store ONLY inert data (never a callable) for pure leaf-only _BRIDGE_LOCK!
            hydration["_deferred_hydrate_op"] = new_op
            hydration["_deferred_committed_copy"] = committed_copy
            hydration["_deferred_bridge_spec"] = {
                "new_gen": int(new_gen),
                "new_pid": new_pid,
                "new_epoch": int(new_epoch),
                "prev_ws_info": dict(prev_ws_info),
            }
        else:
            with _BRIDGE_LOCK:
                bucket = _runtime_bucket_locked(ws)
                superseded_events, stale_prepared_to_dispose = _apply_bridge_replacement_locked(
                    bucket,
                    new_gen=int(new_gen),
                    new_pid=new_pid,
                    new_epoch=int(new_epoch),
                    prev_ws_info=prev_ws_info,
                )
                if new_op is not None:
                    bucket["ops"][new_op["op_id"]] = new_op
                    cur_hyd = bucket.get("pending_hydrate")
                    if not isinstance(cur_hyd, dict) or int(cur_hyd.get("workspace_generation", -1)) <= int(new_gen):
                        bucket["pending_hydrate"] = new_op
                    _prune_ops_locked(bucket)
                _sync_pending_op_locked(bucket)
                bucket["committed_hydration"] = committed_copy
    finally:
        end_workspace_publication(ws)

    def _dispose_retired_resources() -> None:
        if retired_job_shim is not None:
            if "consensus_workflow_jobs" in retired_job_shim.__dict__:
                try:
                    dispose_consensus(retired_job_shim, keep_fit_cache=True, keep_job_ids=kept_cw_deferred)
                except Exception:
                    pass
            try:
                dispose_scans(retired_job_shim)
            except Exception:
                pass
            try:
                from services.hub.assoc import dispose_session as _dispose_assoc
                _dispose_assoc(retired_job_shim)
            except Exception:
                pass
            try:
                dispose_nuc(retired_job_shim)
            except Exception:
                pass
            try:
                run_hooks("session_import_begin", retired_job_shim, payload["session"])
            except Exception:
                pass
            _sync_local_jupyter_read_scope(resolved_frontend)
        if old_dafc_bb is not None and old_dafc_bb is not (getattr(dafc_state, "bb", None) if dafc_state is not None else None):
            try:
                old_dafc_bb.close()
            except Exception:
                pass
        for rec in old_pools.values():
            try:
                release_artifact_ref(rec.artifact_key, rec.materialized_dir)
            except Exception:
                pass
        if old_fasta is not None and old_fasta is not ws.__dict__.get("fasta") and old_fasta is not tmpl_fasta:
            try:
                old_fasta.close()
            except Exception:
                pass
        for ctx in old_panel_contexts.values():
            ctx_fasta = getattr(ctx, "fasta", None)
            if ctx_fasta is not None:
                try:
                    ctx_fasta.close()
                except Exception:
                    pass
        for root in old_hub_roots:
            try:
                root.cleanup()
            except Exception:
                pass

    if defer_hydration_publish:
        def _rollback_swap() -> None:
            with state_lock(ws):
                # Re-attach candidate's handles back onto candidate so caller's dispose cleans candidate, NOT ws!
                candidate.datasets = ws.datasets
                candidate.dataset_order = ws.dataset_order
                new_pools = ws.__dict__.get("_read_pools")
                if isinstance(new_pools, dict) and new_pools:
                    candidate.__dict__["_read_pools"] = new_pools
                new_tree = ws.__dict__.get("_popout_tree")
                if new_tree is not None:
                    candidate.__dict__["_popout_tree"] = new_tree
                candidate.__dict__["fasta"] = ws.__dict__.get("fasta")
                candidate.genome_contexts = dict(ws.__dict__.get("genome_contexts") or {})
                new_hub_roots = ws.__dict__.get("_hub_session_scan_roots")
                if new_hub_roots:
                    candidate.__dict__["_hub_session_scan_roots"] = list(new_hub_roots)
                if dafc_state is not None and isinstance(staged_contact_map, dict) and staged_contact_map.get("action") == "install":
                    staged_contact_map["bb"] = getattr(dafc_state, "bb", None)
                if rb_ws_dict is not None:
                    ws.__dict__.clear()
                    ws.__dict__.update(rb_ws_dict)
                if rb_ds_gens is not None:
                    ws.__dict__["_dataset_generations"] = rb_ds_gens
                if dafc_state is not None and rb_dafc_dict is not None:
                    dafc_state.__dict__.clear()
                    dafc_state.__dict__.update(rb_dafc_dict)
                if rb_meta_snap is not None:
                    restore_workspace_metadata_atomic(ws, rb_meta_snap)
                if rb_read_rev is not None:
                    _revision_counter(ws)["revision"] = rb_read_rev

        hydration["_deferred_finalize"] = _dispose_retired_resources
        hydration["_deferred_rollback"] = _rollback_swap
        return hydration

    # 13. Signal superseded op events & dispose obsolete prepared items/handles AFTER releasing locks (R5-8, R5-9).
    for ev in superseded_events:
        try:
            ev.set()
        except Exception:
            pass
    if stale_prepared_to_dispose:
        _dispose_prepared_items(stale_prepared_to_dispose, ws)
    if registered_op_id is not None:
        _wake_jupyter_pollers()
    _dispose_retired_resources()

    return hydration


def restore_checkpoint(
    state: Any,
    checkpoint_id: str,
    *,
    path_mapping: Optional[dict[str, str]] = None,
    expected_generation: Optional[int] = None,
    expected_project_id: Optional[str] = None,
    prepare_id: Optional[str] = None,
    protection_token: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    wait_for_browser: bool = False,
    browser_timeout: float = 30.0,
    request: Any = None,
    dafc_state: Any = None,
) -> dict[str, Any]:
    """All-or-nothing transactional checkpoint restore (Preflight -> Stage -> Commit)."""
    check_mode_allowed(request=request)
    browser_timeout = validate_browser_timeout(browser_timeout)
    ws = workspace_state(state)

    _resolve_cold_reattach_off_lock(ws, expected_project_id=expected_project_id)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        idem_pid = workspace_project_id(ws, create=True)
        idem_epoch = workspace_project_epoch(ws)

    from services.checkpoint_schema import canonical_json_bytes, sha256_hex
    req_fp = sha256_hex(canonical_json_bytes({
        "checkpoint_id": checkpoint_id,
        "path_mapping": path_mapping or {},
        "prepare_id": prepare_id,
        "wait_for_browser": bool(wait_for_browser),
        "browser_timeout": float(browser_timeout),
    }))
    cached_resp, idem_ev = _idempotency_begin(
        ws,
        "restore",
        idempotency_key,
        req_fp,
        expected_generation,
        project_id=idem_pid,
        project_epoch=idem_epoch,
    )
    if cached_resp is not None:
        with state_lock(ws):
            _require_project_binding_locked(ws, expected_project_id)
            if workspace_project_id(ws, create=False) != idem_pid or workspace_project_epoch(ws) != idem_epoch:
                raise CheckpointRefusalError(
                    "project_switched",
                    "Workspace project changed while this checkpoint request was being processed.",
                    remediation="Refresh checkpoints and retry in the current project.",
                    status_code=409,
                    category="conflict",
                )
        return cached_resp

    base_gen_recorded: Optional[int] = None
    hydration_out: Optional[dict[str, Any]] = None
    res_store: Optional[CheckpointStore] = None
    res_token: Optional[str] = None
    popped_prep_store: Optional[CheckpointStore] = None
    popped_prep_token: Optional[str] = None
    restore_op_id = f"restore:{secrets.token_urlsafe(10)}"
    owned_prot_tokens: list[tuple[CheckpointStore, str]] = []
    transferred_from_prepare = False
    prep_release_tokens: list[tuple[CheckpointStore, str]] = []
    prep_release_id: Optional[str] = None
    owner_id = _ws_owner_id(ws)
    try:
        staged: Optional[dict[str, Any]] = None
        if prepare_id:
            res_store = _store_for(ws)
            with state_lock(ws):
                _require_project_binding_locked(ws, expected_project_id)
                check_expected_generation(ws, expected_generation, context="Restore checkpoint")
                cur_gen_now = workspace_generation(ws)
                cur_pid_now = workspace_project_id(ws, create=False)
                cur_epoch_now = workspace_project_epoch(ws)
                cur_mut_sig_now = _live_mutation_signature_locked(ws)
                if cur_pid_now != idem_pid or cur_epoch_now != idem_epoch:
                    raise CheckpointRefusalError(
                        "project_switched",
                        "Workspace project changed while this restore was being initiated.",
                        remediation="Refresh checkpoints and retry in the current project.",
                        status_code=409,
                        category="conflict",
                    )
            if cur_pid_now != res_store.project_id:
                res_store = CheckpointStore(cur_pid_now)
            if valid_checkpoint_id(checkpoint_id):
                res_token = res_store.reserve_checkpoint(checkpoint_id, ttl_seconds=None)
            with _BRIDGE_LOCK:
                bucket = _runtime_bucket_locked(ws)
                stale_items = _pop_stale_prepared_locked(bucket)
                peek = bucket["prepared"].get(str(prepare_id))
                if peek is None or peek.get("checkpoint_id") != checkpoint_id:
                    item = None
                else:
                    item = bucket["prepared"].pop(str(prepare_id), None)
            _dispose_prepared_items(stale_items, ws)
            if item is None:
                raise CheckpointRefusalError(
                    "invalid_prepare_id",
                    "Prepared restore token is unknown, expired, or belongs to another checkpoint.",
                    remediation="Run prepare again or call restore without prepare_id.",
                )
            popped_prep_store = item.get("res_store")
            popped_prep_token = item.get("res_token")
            popped_prep_bound_prot = list(item.get("bound_protection_tokens") or [])
            prep_release_tokens = list(popped_prep_bound_prot)
            prep_release_id = str(prepare_id)
            bound_tok_set: set[str] = set()
            for pstore, ptok in popped_prep_bound_prot:
                t_status = pstore.transfer_protection_token(
                    ptok,
                    from_op_id=str(prepare_id),
                    to_op_id=restore_op_id,
                    ttl_seconds=None,
                    expected_target_id=checkpoint_id,
                    expected_owner_ws_id=owner_id,
                    expected_owner_epoch=cur_epoch_now,
                    expected_owner_generation=cur_gen_now,
                    expected_mutation_sig=cur_mut_sig_now,
                )
                if t_status != "ok":
                    _dispose_candidate_state(item.get("candidate"), ws)
                    _dispose_staged_contact_map(item.get("staged_contact_map"))
                    err_code = (
                        "workspace_mutated" if t_status == "mutated"
                        else ("reservation_in_use" if t_status == "in_use" else "reservation_expired")
                    )
                    raise CheckpointRefusalError(
                        err_code,
                        "Prepared safety checkpoint protection expired, workspace mutated, or was claimed by another operation before commit.",
                        remediation="Create a fresh safety checkpoint and retry restore.",
                        status_code=409,
                        category="conflict",
                    )
                owned_prot_tokens.append((pstore, ptok))
                bound_tok_set.add(str(ptok))
            transferred_from_prepare = True
            with _BRIDGE_LOCK:
                prot_map = _runtime_bucket_locked(ws).get("protection_tokens")
                if isinstance(prot_map, dict):
                    for _ps, pt in owned_prot_tokens:
                        ent = prot_map.get(str(pt))
                        if isinstance(ent, dict):
                            ent["claimed_by"] = restore_op_id
            # ALWAYS validate any explicitly supplied protection_token (even if prepare already bound one!) (H02, R8-H08).
            if protection_token and str(protection_token) not in bound_tok_set:
                try:
                    extra_owned = _claim_protection_tokens_for_op(
                        ws,
                        restore_op_id,
                        res_store,
                        checkpoint_id,
                        owner_epoch=cur_epoch_now,
                        owner_generation=cur_gen_now,
                        expected_mutation_sig=cur_mut_sig_now,
                        explicit_token=protection_token,
                        ttl_seconds=None,
                    )
                    owned_prot_tokens.extend(extra_owned)
                except BaseException:
                    _dispose_candidate_state(item.get("candidate"), ws)
                    _dispose_staged_contact_map(item.get("staged_contact_map"))
                    raise
            if time.monotonic() - float(item.get("created_at", 0)) > PREPARED_RESTORE_TTL_S:
                _dispose_candidate_state(item.get("candidate"), ws)
                _dispose_staged_contact_map(item.get("staged_contact_map"))
                raise CheckpointRefusalError(
                    "invalid_prepare_id",
                    "Prepared restore token has expired.",
                    remediation="Run prepare again or call restore without prepare_id.",
                )
            if int(item["base_generation"]) != cur_gen_now:
                _dispose_candidate_state(item.get("candidate"), ws)
                _dispose_staged_contact_map(item.get("staged_contact_map"))
                raise WorkspaceReplacedError(int(item["base_generation"]), cur_gen_now)
            if item.get("project_id") != cur_pid_now or int(item.get("project_epoch", -1)) != cur_epoch_now:
                _dispose_candidate_state(item.get("candidate"), ws)
                _dispose_staged_contact_map(item.get("staged_contact_map"))
                raise CheckpointRefusalError(
                    "project_switched",
                    "Prepared restore token belongs to a different checkpoint project.",
                    remediation="Run prepare again in the current project.",
                    status_code=409,
                    category="conflict",
                )
            try:
                check_restore_preflight(
                    ws,
                    item["payload"],
                    path_mapping=item.get("path_mapping"),
                    dafc_state=dafc_state,
                    record=item.get("record"),
                )
            except BaseException:
                _dispose_candidate_state(item.get("candidate"), ws)
                _dispose_staged_contact_map(item.get("staged_contact_map"))
                raise
            base_gen_recorded = int(item["base_generation"])
            commit_epoch = cur_epoch_now
            staged = item
        else:
            store = _store_for(ws)
            with state_lock(ws):
                _require_project_binding_locked(ws, expected_project_id)
                check_expected_generation(ws, expected_generation, context="Restore checkpoint")
                base_gen = workspace_generation(ws)
                base_pid = workspace_project_id(ws, create=False)
                base_epoch = workspace_project_epoch(ws)
                base_mutation_sig = _live_mutation_signature_locked(ws)
                if base_pid != idem_pid or base_epoch != idem_epoch:
                    raise CheckpointRefusalError(
                        "project_switched",
                        "Workspace project changed while this restore was being initiated.",
                        remediation="Refresh checkpoints and retry in the current project.",
                        status_code=409,
                        category="conflict",
                    )
            if base_pid != store.project_id:
                store = CheckpointStore(base_pid)
            base_gen_recorded = base_gen
            commit_epoch = base_epoch
            res_store = store
            if valid_checkpoint_id(checkpoint_id):
                res_token = store.reserve_checkpoint(checkpoint_id, ttl_seconds=None)
            owned_prot_tokens = _claim_protection_tokens_for_op(
                ws,
                restore_op_id,
                store,
                checkpoint_id,
                owner_epoch=base_epoch,
                owner_generation=base_gen,
                expected_mutation_sig=base_mutation_sig,
                explicit_token=protection_token,
                ttl_seconds=None,
            )
            record, payload = store.load_payload(checkpoint_id)
            check_restore_preflight(ws, payload, path_mapping=path_mapping, dafc_state=dafc_state, record=record)
            candidate = _build_candidate_state(ws)
            staged_cm: Optional[dict[str, Any]] = None
            try:
                restore_result = restore_session_into_state(
                    candidate,
                    copy.deepcopy(payload["session"]),
                    path_mapping=path_mapping,
                    dafc_state=None,
                    bump_generation=False,
                    min_read_settings_revision=0,
                    is_staged_candidate=True,
                )
                verification = _validate_staged_candidate(candidate, payload, restore_result)
                staged_cm = _stage_contact_map(restore_result.get("contact_map"), dafc_state)
            except BaseException:
                _dispose_candidate_state(candidate, ws)
                _dispose_staged_contact_map(staged_cm)
                raise
            staged = {
                "record": record,
                "payload": payload,
                "candidate": candidate,
                "staged_contact_map": staged_cm,
                "restore_result": restore_result,
                "verification": verification,
                "base_generation": base_gen,
                "project_id": base_pid,
                "project_epoch": base_epoch,
                "mutation_sig": base_mutation_sig,
            }

        prot_verify_specs = [
            (ps, pt, restore_op_id, checkpoint_id, owner_id, commit_epoch)
            for ps, pt in owned_prot_tokens
        ]
        committed = False
        try:
            with workspace_tx_lock(ws):
                from services.workspace_generation import (
                    begin_workspace_publication,
                    current_manifest_revision,
                    end_workspace_publication,
                )
                # Re-fetch authoritative record + manifest-only revision AFTER preflight right before commit
                # so renames during preflight ALWAYS publish latest metadata matching the returned revision (R8-M06, R9-M04, R11-H01)!
                latest_rec, latest_manifest_rev = res_store.get_record_with_revision(checkpoint_id)
                if latest_rec is None:
                    raise KeyError(checkpoint_id)
                # R12-H08: Refuse upfront if max_auto_checkpoints cannot simultaneously retain BOTH
                # an unpinned automatic restore target AND its distinct unpinned automatic safety backup!
                safety_bid_check: Optional[str] = None
                for ps_c, pt_c, *_rest_c in prot_verify_specs:
                    b_c = ps_c.get_protection_backup_id(pt_c)
                    if b_c:
                        safety_bid_check = b_c
                        break
                if (
                    safety_bid_check
                    and safety_bid_check != latest_rec.get("id")
                    and latest_rec.get("kind") == "automatic"
                    and not bool(latest_rec.get("pinned"))
                ):
                    safety_rec_check = res_store.get_record(safety_bid_check)
                    if (
                        safety_rec_check is not None
                        and safety_rec_check.get("kind") == "automatic"
                        and not bool(safety_rec_check.get("pinned"))
                    ):
                        eff_limits = res_store.get_effective_limits()
                        if int(eff_limits.get("max_auto_checkpoints", 0)) < 2:
                            raise CheckpointRefusalError(
                                "checkpoint_quota_exceeded",
                                "Cannot retain both the restored automatic checkpoint and its safety return backup when max_auto_checkpoints is less than 2.",
                                remediation="Pin the checkpoint or raise the automatic checkpoint limit to at least 2 in Checkpoints settings.",
                                status_code=409,
                                category="storage",
                                details={"max_auto_checkpoints": int(eff_limits.get("max_auto_checkpoints", 0))},
                            )
                staged["record"] = latest_rec
                begin_workspace_publication(ws)
                try:
                    hydration = _commit_candidate_into_workspace(
                        ws,
                        staged["candidate"],
                        record=staged["record"],
                        payload=staged["payload"],
                        restore_result=staged["restore_result"],
                        verification=staged["verification"],
                        expected_base_generation=int(staged["base_generation"]),
                        expected_project_id=staged.get("project_id"),
                        expected_project_epoch=staged.get("project_epoch"),
                        expected_mutation_sig=staged.get("mutation_sig"),
                        verify_reservation_store=res_store if res_token is not None else None,
                        verify_reservation_token=res_token,
                        verify_protection_tokens=prot_verify_specs,
                        register_op_checkpoint_id=staged["record"]["id"],
                        hydrate_timeout=browser_timeout,
                        defer_hydration_publish=True,
                        dafc_state=dafc_state,
                        staged_contact_map=staged.get("staged_contact_map"),
                        extra_hydration_fields={
                            "restore_source": {
                                "kind": "checkpoint",
                                "project_id": staged.get("project_id"),
                                "checkpoint_id": staged["record"]["id"],
                            },
                        },
                    )
                    committed = True
                    # R9-M04 / R10-M04 / R11-H01: Because latest_manifest_rev tracks ONLY store manifest
                    # mutations (not local workspace swap), ordinary restores need ZERO second store reads!
                    # If a concurrent peer rename/edit DID advance manifest_revision before publication,
                    # refresh BEFORE publishing committed_hydration. Post-commit refresh failures NEVER
                    # turn a committed restore into a refusal: mark metadata_stale=True and publish!
                    commit_pid = staged.get("project_id")
                    if commit_pid and current_manifest_revision(commit_pid) != latest_manifest_rev:
                        converged = False
                        refresh_failed = False
                        for _sync_try in range(5):
                            try:
                                fresh_rec, fresh_manifest_rev = res_store.get_record_with_revision(checkpoint_id)
                            except Exception:
                                refresh_failed = True
                                break
                            if fresh_rec is not None:
                                latest_manifest_rev = fresh_manifest_rev
                                hydration["checkpoint"] = fresh_rec
                                def_copy = hydration.get("_deferred_committed_copy")
                                if isinstance(def_copy, dict):
                                    def_copy["checkpoint"] = copy.deepcopy(fresh_rec)
                            if current_manifest_revision(commit_pid) == latest_manifest_rev:
                                converged = True
                                break
                        if refresh_failed or not converged:
                            hydration["metadata_stale"] = True
                            def_copy = hydration.get("_deferred_committed_copy")
                            if isinstance(def_copy, dict):
                                def_copy["metadata_stale"] = True
                    _publish_deferred_hydration(
                        ws,
                        hydration,
                        expected_manifest_rev=latest_manifest_rev,
                        manifest_project_id=commit_pid,
                    )
                finally:
                    end_workspace_publication(ws)
        except BaseException:
            if not committed:
                _dispose_candidate_state(staged.get("candidate"), ws)
                _dispose_staged_contact_map(staged.get("staged_contact_map"))
            raise

        op_id = hydration["op_id"]

        if wait_for_browser:
            browser_ack = wait_for_restore_ack(ws, op_id, timeout=browser_timeout)
            hydration["browser_hydration"] = browser_ack
            hydration["hydrated"] = bool(browser_ack.get("hydrated"))
        else:
            hydration["hydrated"] = False

        hydration_out = hydration
        return hydration
    finally:
        if popped_prep_store is not None and popped_prep_token is not None:
            popped_prep_store.release_reservation(popped_prep_token)
        if res_store is not None and res_token is not None:
            res_store.release_reservation(res_token)
        if owned_prot_tokens:
            _release_protection_tokens(ws, owned_prot_tokens, op_id=restore_op_id)
        if prep_release_tokens and not transferred_from_prepare and prep_release_id is not None:
            _release_protection_tokens(ws, prep_release_tokens, op_id=prep_release_id)
        _idempotency_finish(
            ws,
            "restore",
            idempotency_key,
            req_fp,
            base_gen_recorded,
            hydration_out,
            idem_ev,
            project_id=idem_pid,
            project_epoch=idem_epoch,
        )


# ---------------------------------------------------------------------------
# Branching (create named child from checkpoint and activate it)
# ---------------------------------------------------------------------------

def branch_checkpoint(
    state: Any,
    source_checkpoint_id: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    path_mapping: Optional[dict[str, str]] = None,
    expected_generation: Optional[int] = None,
    expected_project_id: Optional[str] = None,
    protection_token: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    wait_for_browser: bool = False,
    browser_timeout: float = 30.0,
    request: Any = None,
    dafc_state: Any = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Create a named manual child checkpoint initialized from ``source_checkpoint_id`` and activate it.

    Transactional & race-free (strict lock hierarchy: ``workspace_tx_lock`` [Rank 0] ->
    ``store._lock`` [Rank 1] / ``state_lock(ws)`` [Rank 2, never nested with Rank 1] ->
    ``reference_lock`` [Rank 3] -> ``_BRIDGE_LOCK`` [Rank 4, pure leaf-only]):
      1. Reserves ``source_checkpoint_id`` against eviction and stages the candidate off-state.
      2. Under ``workspace_tx_lock(ws)``, re-validates ``(generation, mutation_sig, project_id, project_epoch)``,
         persists the branch record hidden in ``_PUBLISHING_CHECKPOINTS`` BEFORE workspace swap (zero fallible
         disk I/O after destructive activation!), atomically swaps live state under ``state_lock(ws)``, and
         unhides purely in memory with combined ``checkpoint_revision(ws)`` coherence (R8-H04, R9-H02, R10-H02).
    """
    check_mode_allowed(request=request)
    browser_timeout = validate_browser_timeout(browser_timeout)
    ws = workspace_state(state)

    _resolve_cold_reattach_off_lock(ws, expected_project_id=expected_project_id)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        idem_pid = workspace_project_id(ws, create=True)
        idem_epoch = workspace_project_epoch(ws)

    from services.checkpoint_schema import canonical_json_bytes, sha256_hex
    req_fp = sha256_hex(canonical_json_bytes({
        "source_checkpoint_id": source_checkpoint_id,
        "name": name,
        "description": description,
        "path_mapping": path_mapping or {},
        "wait_for_browser": bool(wait_for_browser),
        "browser_timeout": float(browser_timeout),
    }))
    cached_resp, idem_ev = _idempotency_begin(
        ws,
        "branch",
        idempotency_key,
        req_fp,
        expected_generation,
        project_id=idem_pid,
        project_epoch=idem_epoch,
    )
    if cached_resp is not None:
        with state_lock(ws):
            _require_project_binding_locked(ws, expected_project_id)
            if workspace_project_id(ws, create=False) != idem_pid or workspace_project_epoch(ws) != idem_epoch:
                raise CheckpointRefusalError(
                    "project_switched",
                    "Workspace project changed while this checkpoint request was being processed.",
                    remediation="Refresh checkpoints and retry in the current project.",
                    status_code=409,
                    category="conflict",
                )
        return cached_resp

    base_gen_recorded: Optional[int] = None
    hydration_out: Optional[dict[str, Any]] = None
    res_store: Optional[CheckpointStore] = None
    res_token: Optional[str] = None
    branch_op_id = f"branch:{secrets.token_urlsafe(10)}"
    owned_prot_tokens: list[tuple[CheckpointStore, str]] = []
    owner_id = _ws_owner_id(ws)
    try:
        # Validate explicit name/description BEFORE claiming any protection token so invalid input
        # can NEVER touch or interfere with another concurrent operation (H02).
        from services.checkpoint_store import _validate_name_and_description
        if name is not None or description is not None:
            _validate_name_and_description(name if (name is not None and str(name).strip()) else None, description)
        store = _store_for(ws)
        with state_lock(ws):
            _require_project_binding_locked(ws, expected_project_id)
            check_expected_generation(ws, expected_generation, context="Branch checkpoint")
            base_gen = workspace_generation(ws)
            base_pid = workspace_project_id(ws, create=False)
            base_epoch = workspace_project_epoch(ws)
            base_mutation_sig = _live_mutation_signature_locked(ws)
            if base_pid != idem_pid or base_epoch != idem_epoch:
                raise CheckpointRefusalError(
                    "project_switched",
                    "Workspace project changed while this branch was being initiated.",
                    remediation="Refresh checkpoints and retry in the current project.",
                    status_code=409,
                    category="conflict",
                )
        if base_pid != store.project_id:
            store = CheckpointStore(base_pid)
        base_gen_recorded = base_gen
        res_store = store
        if valid_checkpoint_id(source_checkpoint_id):
            res_token = store.reserve_checkpoint(source_checkpoint_id, ttl_seconds=None)
        owned_prot_tokens = _claim_protection_tokens_for_op(
            ws,
            branch_op_id,
            store,
            source_checkpoint_id,
            owner_epoch=base_epoch,
            owner_generation=base_gen,
            expected_mutation_sig=base_mutation_sig,
            explicit_token=protection_token,
            ttl_seconds=None,
        )

        source_rec, payload = store.load_payload(source_checkpoint_id)
        check_restore_preflight(ws, payload, path_mapping=path_mapping, dafc_state=dafc_state, record=source_rec)

        candidate = _build_candidate_state(ws)
        staged_cm: Optional[dict[str, Any]] = None
        try:
            restore_result = restore_session_into_state(
                candidate,
                copy.deepcopy(payload["session"]),
                path_mapping=path_mapping,
                dafc_state=None,
                bump_generation=False,
                min_read_settings_revision=0,
                is_staged_candidate=True,
            )
            verification = _validate_staged_candidate(candidate, payload, restore_result)
            staged_cm = _stage_contact_map(restore_result.get("contact_map"), dafc_state)
        except BaseException:
            _dispose_candidate_state(candidate, ws)
            _dispose_staged_contact_map(staged_cm)
            raise

        timestamp = now or datetime.now(timezone.utc)
        clean_name = (str(name).strip() if name else "") or f"Branch of {source_rec.get('name') or source_checkpoint_id}"

        branch_rec: Optional[dict[str, Any]] = None
        child_res_token: Optional[str] = None
        branch_visible = False
        branch_committed = False
        prot_verify_specs = [
            (ps, pt, branch_op_id, source_checkpoint_id, owner_id, base_epoch)
            for ps, pt in owned_prot_tokens
        ]
        try:
            with workspace_tx_lock(ws):
                from services.workspace_generation import (
                    begin_workspace_publication,
                    end_workspace_publication,
                )
                # 1) Pre-check (generation, project_id, project_epoch) briefly under state_lock.
                with state_lock(ws):
                    check_expected_generation(ws, base_gen, context="Branch checkpoint commit")
                    if workspace_project_id(ws, create=False) != base_pid or workspace_project_epoch(ws) != base_epoch:
                        raise CheckpointRefusalError(
                            "project_switched",
                            "Workspace project changed while this branch was being prepared.",
                            remediation="Refresh checkpoints and retry in the current project.",
                            status_code=409,
                            category="conflict",
                        )
                # 2) WAL-stage + persist branch manifest (with durable activation marker) BEFORE live
                #    workspace swap while hidden in _PUBLISHING_CHECKPOINTS so ALL fallible disk I/O
                #    runs before destructive activation (R10-H02, R10-M07, R11-H03).
                branch_rec = store.create_branch_record(
                    source_checkpoint_id,
                    name=clean_name,
                    description=description,
                    created_at=timestamp.isoformat(),
                    fiberbrowser_version=_fiberbrowser_version(),
                    fiberhmm_version=_fiberhmm_version(),
                    record_as_last=_is_main_workspace(),
                    reserve_pinned=True,
                    hidden_until_published=True,
                )
                child_res_token = branch_rec.pop("reservation_token", None)
                store.commit_hidden_branch_manifest(branch_rec["id"])
                # 3) 3-phase transactional commit (R11-H02, R13-H03, R13-M03, R14-H05):
                #    Phase A: Enter publication gate (masks status/heartbeat AND blocks concurrent mutations)
                #             and validate ALL preconditions BEFORE irreversible disk finalization.
                #    Phase B: Durably finalize branch on disk (keep_hidden=True) OFF state_lock(ws). If BOTH
                #             manifest clear and committed-marker write fail (e.g. ENOSPC), live workspace
                #             was NEVER mutated and remains 100% accessible on base_gen!
                #    Phase C: Pure in-memory live workspace swap + unhide + deferred hydration publish.
                begin_workspace_publication(ws)
                try:
                    if child_res_token is not None and not store.is_reservation_active(child_res_token):
                        raise CheckpointRefusalError(
                            "reservation_expired",
                            "Branch checkpoint reservation expired before activation.",
                            remediation="Retry branching the checkpoint.",
                            status_code=409,
                            category="conflict",
                        )
                    for ps_v, pt_v, pop_v, ptarget_v, powner_v, pepoch_v in prot_verify_specs:
                        if not ps_v.is_protection_token_active(
                            pt_v,
                            op_id=pop_v,
                            expected_target_id=ptarget_v,
                            expected_owner_ws_id=powner_v,
                            expected_owner_epoch=pepoch_v,
                            expected_owner_generation=base_gen,
                            expected_mutation_sig=base_mutation_sig,
                        ):
                            raise CheckpointRefusalError(
                                "reservation_expired",
                                "Safety checkpoint protection expired, superseded, or workspace mutated before activation.",
                                remediation="Create a fresh safety checkpoint and retry.",
                                status_code=409,
                                category="conflict",
                            )
                    with state_lock(ws):
                        check_expected_generation(ws, base_gen, context="Branch checkpoint commit")
                        if workspace_project_id(ws, create=False) != base_pid or workspace_project_epoch(ws) != base_epoch:
                            raise CheckpointRefusalError(
                                "project_switched",
                                "Workspace project changed while this branch was being prepared.",
                                remediation="Refresh checkpoints and retry in the current project.",
                                status_code=409,
                                category="conflict",
                            )
                        if base_mutation_sig is not None and _live_mutation_signature_locked(ws) != base_mutation_sig:
                            raise CheckpointRefusalError(
                                "workspace_mutated",
                                "Workspace state changed after branch was prepared; refusing to overwrite newer edits.",
                                remediation="Save a safety checkpoint if needed and retry branching.",
                                status_code=409,
                                category="conflict",
                            )
                    store.publish_checkpoint_visible(
                        branch_rec["id"],
                        record_as_last=_is_main_workspace(),
                        keep_hidden=True,
                    )
                    fresh_br, br_manifest_rev = store.get_record_with_manifest_rev(
                        branch_rec["id"],
                        include_hidden=True,
                    )
                    effective_br = fresh_br if fresh_br is not None else branch_rec
                    hydration = _commit_candidate_into_workspace(
                        ws,
                        candidate,
                        record=effective_br,
                        payload=payload,
                        restore_result=restore_result,
                        verification=verification,
                        expected_base_generation=base_gen,
                        expected_mutation_sig=base_mutation_sig,
                        expected_project_id=base_pid,
                        expected_project_epoch=base_epoch,
                        verify_reservation_store=store,
                        verify_reservation_token=child_res_token,
                        verify_protection_tokens=prot_verify_specs,
                        register_op_checkpoint_id=branch_rec["id"],
                        hydrate_timeout=browser_timeout,
                        defer_hydration_publish=True,
                        dafc_state=dafc_state,
                        staged_contact_map=staged_cm,
                        extra_hydration_fields={
                            "source_checkpoint_id": source_checkpoint_id,
                            "branched": True,
                            "restore_source": {
                                "kind": "checkpoint",
                                "project_id": base_pid,
                                "checkpoint_id": branch_rec["id"],
                            },
                        },
                    )
                    try:
                        store.unhide_checkpoint(branch_rec["id"], record_as_last=_is_main_workspace())
                    except BaseException:
                        # R16-H02: Durable commit failed (both marker flip and manifest replace failed);
                        # roll back live ws BEFORE releasing publication gate so NO reader ever saw gen+1!
                        _rollback_deferred_commit(ws, hydration)
                        raise
                    branch_committed = True
                    branch_visible = True
                    _publish_deferred_hydration(
                        ws,
                        hydration,
                        expected_manifest_rev=br_manifest_rev,
                        manifest_project_id=base_pid,
                    )
                finally:
                    end_workspace_publication(ws)
        except BaseException:
            if not branch_committed:
                _dispose_candidate_state(candidate, ws)
                _dispose_staged_contact_map(staged_cm)
            if child_res_token is not None:
                store.release_reservation(child_res_token)
                child_res_token = None
            # NEVER abort a child whose live workspace swap already committed (R13-H03)!
            if branch_rec is not None and not branch_committed:
                try:
                    store.abort_hidden_checkpoint(branch_rec["id"])
                except Exception as rollback_exc:
                    import sys
                    print(
                        f"  Warning: failed to roll back hidden branch {branch_rec['id']}; "
                        f"durable activation marker preserved for startup recovery: {rollback_exc}",
                        file=sys.stderr,
                    )
            raise
        finally:
            if child_res_token is not None:
                store.release_reservation(child_res_token)
                child_res_token = None

        op_id = hydration["op_id"]

        if wait_for_browser:
            browser_ack = wait_for_restore_ack(ws, op_id, timeout=browser_timeout)
            hydration["browser_hydration"] = browser_ack
            hydration["hydrated"] = bool(browser_ack.get("hydrated"))
        else:
            hydration["hydrated"] = False

        hydration_out = hydration
        return hydration
    finally:
        if res_store is not None and res_token is not None:
            res_store.release_reservation(res_token)
        if owned_prot_tokens:
            _release_protection_tokens(ws, owned_prot_tokens, op_id=branch_op_id)
        _idempotency_finish(
            ws,
            "branch",
            idempotency_key,
            req_fp,
            base_gen_recorded,
            hydration_out,
            idem_ev,
            project_id=idem_pid,
            project_epoch=idem_epoch,
        )


# ---------------------------------------------------------------------------
# Durable Crash Recovery & Persisted Project Management
# ---------------------------------------------------------------------------

def save_recovery_snapshot(
    state: Any,
    *,
    chrom: Optional[str] = None,
    start: Optional[int] = None,
    end: Optional[int] = None,
    frontend_state: Optional[dict[str, Any]] = None,
    panel_read_scopes: Optional[dict[str, Any]] = None,
    thumbnail_data_url: Optional[str] = None,
    expected_generation: Optional[int] = None,
    expected_project_id: Optional[str] = None,
    expected_digest: Optional[str] = None,
    expected_updated_at: Optional[str] = None,
    expected_absent: bool = False,
    reference_claim: Optional[dict[str, Any]] = None,
    request: Any = None,
    dafc_state: Any = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Persist/update the project's replaceable durable crash-recovery snapshot on disk."""
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    check_expected_generation(ws, expected_generation, context="Save recovery snapshot")
    # Never contend with active reads/clustering/refill/export requests on the workspace.
    from services.server_activity import list_activities_for_state
    if list_activities_for_state(ws):
        return {"success": True, "skipped": True, "reason": "server_busy"}
    decoded_thumb = decode_thumbnail_data_url(thumbnail_data_url) if thumbnail_data_url else None

    sanitized_frontend = sanitize_frontend_state(frontend_state)
    timestamp = now or datetime.now(timezone.utc)
    header_ref_claim = _header_reference_claim(request)
    _resolve_cold_reattach_off_lock(ws, expected_project_id=expected_project_id)

    # Warm all lazy snapshot modules strictly BEFORE entering state_lock(ws) (R17-M04).
    from plugins.packs import prepare_pack_session_exports
    from services.consensus_workflow import snapshot_session_runs_locked as snapshot_consensus_runs_locked
    from services.reference_contract import snapshot_reference_fields_locked
    from services.panel_genomes import snapshot_panel_gtf_paths_locked
    from services.scan.session import snapshot_opened_scans
    from services.sessions_endpoint import _warm_snapshot_modules, finalize_session_core_io
    _warm_snapshot_modules()
    recovery_cwd = os.getcwd()
    with state_lock(ws):
        ref_snapshot = snapshot_reference_fields_locked(ws)
        _require_project_binding_locked(ws, expected_project_id)
        check_expected_generation(ws, expected_generation, context="Save recovery snapshot")
        active_jobs = find_active_jobs(ws)
        if active_jobs:
            return {"success": True, "skipped": True, "reason": "active_jobs_running"}
        if chrom is None:
            chrom = getattr(ws, "_current_chrom", None)
            if start is None:
                start = getattr(ws, "_current_start", None)
            if end is None:
                end = getattr(ws, "_current_end", None)
        cur_gen = workspace_generation(ws)
        captured_pid = workspace_project_id(ws, create=True)
        captured_epoch = workspace_project_epoch(ws)
        cur_active_cp = active_checkpoint_id(ws)
        with _BRIDGE_LOCK:
            bucket = _runtime_bucket_locked(ws)
            bucket["recovery_seq"] = int(bucket.get("recovery_seq", 0)) + 1
            my_seq = bucket["recovery_seq"]
            rec_write_lock = bucket["recovery_write_lock"]
        consensus_snap = snapshot_consensus_runs_locked(ws, sanitized_frontend or {})
        opened_scans = snapshot_opened_scans(ws)
        panel_gtf_paths = snapshot_panel_gtf_paths_locked(ws)
        try:
            pack_export_snap = prepare_pack_session_exports(ws, sanitized_frontend or {}, strict=True)
        except CheckpointRefusalError as exc:
            return {"success": True, "skipped": True, "reason": exc.code}
        session = build_session_core(
            ws,
            chrom=chrom,
            start=start,
            end=end,
            frontend_state=sanitized_frontend if sanitized_frontend else None,
            now=timestamp,
            dafc_state=dafc_state,
            include_read_settings=True,
            include_refill=True,
            export_hub_scans=False,
            compute_file_fingerprints=False,
            pre_exported_consensus=None,
            defer_pack_exports=True,
            cwd=recovery_cwd,
            strict_panel_metadata=True,
        )

    # Validate reference claims & complete ALL disk I/O strictly OUTSIDE state_lock(ws) (R8-M01, R16-M02, R17-H10).
    _validate_reference_claim_from_snapshot(ref_snapshot, header_ref_claim)
    _validate_reference_claim_from_snapshot(ref_snapshot, reference_claim)
    captured_store = CheckpointStore(captured_pid) if captured_pid else _store_for(ws)
    captured_pid = captured_store.project_id
    try:
        finalize_session_core_io(
            session,
            opened_scans,
            consensus_snap=consensus_snap,
            pack_export_snap=pack_export_snap,
            panel_gtf_paths=panel_gtf_paths,
            strict=True,
        )
        normalized_scopes = normalize_panel_read_scopes(panel_read_scopes, session)
        has_panel_decl = bool(
            isinstance(sanitized_frontend, dict)
            and isinstance(sanitized_frontend.get("panels"), list)
            and len(sanitized_frontend["panels"]) > 0
        )
        # Never allow a scope-less recovery submission to downgrade/replace an existing settled
        # browser recovery snapshot with empty displayed-read scopes (R12-H04)!
        existing_rec_meta = captured_store.get_recovery_record(strict=False)
        existing_had_scopes = bool(
            isinstance(existing_rec_meta, dict)
            and (
                (isinstance(existing_rec_meta.get("summary"), dict) and existing_rec_meta["summary"].get("capture_mode") == "browser")
                or bool((existing_rec_meta.get("summary") or {}).get("displayed_panel_counts"))
            )
        )
        require_rec_scope = bool(
            session.get("datasets")
            and (panel_read_scopes is not None or has_panel_decl or request is not None or existing_had_scopes)
        )
        check_capture_refusals(
            ws,
            session,
            sanitized_frontend,
            panel_read_scopes=normalized_scopes,
            require_displayed_scope=require_rec_scope,
            dafc_state=dafc_state,
        )
    except CheckpointRefusalError as exc:
        # Periodic background recovery skips cleanly rather than corrupting or throwing errors mid-work.
        return {"success": True, "skipped": True, "reason": exc.code}

    from services.launch_state import launch_info
    from services.session_files import (
        UnstableFileError,
        external_hub_scan_digests,
        fasta_collection_sequence_digest,
        fasta_sequence_digest,
        session_strong_fingerprints,
    )

    try:
        strong_fps = session_strong_fingerprints(session, strict=True)
    except UnstableFileError:
        return {"success": True, "skipped": True, "reason": "unstable_dependency_file"}
    # R18-H05: Skip cleanly if reference FASTA changed between sequence_digest and strong_fingerprints.
    ref_blk_rec = session.get("reference")
    if isinstance(ref_blk_rec, dict):
        rec_pairs = ref_blk_rec.get("pairs")
        rec_fasta = ref_blk_rec.get("fasta_path")
        if isinstance(rec_pairs, list) and rec_pairs:
            if fasta_collection_sequence_digest(rec_pairs) != ref_blk_rec.get("sequence_digest"):
                return {"success": True, "skipped": True, "reason": "unstable_dependency_file"}
        elif isinstance(rec_fasta, str) and rec_fasta and "://" not in rec_fasta:
            if fasta_sequence_digest(rec_fasta) != ref_blk_rec.get("sequence_digest"):
                return {"success": True, "skipped": True, "reason": "unstable_dependency_file"}
    external_scan_digests = external_hub_scan_digests(session)
    rec_capture_mode = (
        "browser"
        if (panel_read_scopes is not None and (bool(normalized_scopes) or not session.get("datasets")))
        else "headless"
    )
    payload: dict[str, Any] = {
        "schema": CHECKPOINT_PAYLOAD_SCHEMA,
        "session": session,
        "read_settings": copy.deepcopy(session.get("read_settings") or {}),
        "panel_read_scopes": normalized_scopes,
        "strong_fingerprints": strong_fps,
        "external_scan_digests": external_scan_digests,
        "capture_mode": rec_capture_mode,
        "workspace_view": copy.deepcopy(sanitized_frontend.get("workspaceView"))
        if isinstance(sanitized_frontend.get("workspaceView"), dict) else None,
    }
    payload["content_digest"] = compute_payload_content_digest(payload)
    summary = build_checkpoint_summary(session, normalized_scopes, capture_mode=payload["capture_mode"])

    # Serialize recovery publication across BOTH project peers (recovery_tx_lock, Rank -1)
    # and local workspace replacements (workspace_tx_lock, Rank 0) strictly OUTSIDE state_lock(ws) (R8-H05, R9-H03).
    boot_id = (launch_info() or {}).get("boot_id")
    with recovery_tx_lock(captured_pid), workspace_tx_lock(ws):
        with rec_write_lock:
            with state_lock(ws):
                if (
                    workspace_generation(ws) != cur_gen
                    or workspace_project_id(ws, create=False) != captured_pid
                    or workspace_project_epoch(ws) != captured_epoch
                ):
                    return {"success": True, "skipped": True, "reason": "workspace_or_project_changed"}
                with _BRIDGE_LOCK:
                    bucket = _runtime_bucket_locked(ws)
                    if my_seq < int(bucket.get("last_committed_recovery_seq", 0)):
                        return {"success": True, "skipped": True, "reason": "superseded_recovery"}
            rec = captured_store.save_recovery(
                payload=payload,
                summary=summary,
                updated_at=timestamp.isoformat(),
                boot_id=boot_id,
                active_checkpoint_id=cur_active_cp,
                workspace_generation=cur_gen,
                thumbnail=decoded_thumb,
                expected_digest=expected_digest,
                expected_updated_at=expected_updated_at,
                expected_absent=bool(expected_absent),
                record_as_last=_is_main_workspace(),
            )
            with _BRIDGE_LOCK:
                bucket = _runtime_bucket_locked(ws)
                if my_seq > int(bucket.get("last_committed_recovery_seq", 0)):
                    bucket["last_committed_recovery_seq"] = my_seq
    return {
        "success": True,
        "skipped": False,
        "project_id": captured_store.project_id,
        "recovery": rec,
    }


def get_recovery_status(state: Any, *, request: Any = None) -> dict[str, Any]:
    """Inspect available durable crash-recovery state and persisted projects on disk.

    Gated against mid-publication races and revalidated across disk I/O so peers never observe
    an uncommitted project binding that later rolls back (R20-H05).
    """
    check_mode_allowed(request=request)
    from services.launch_state import launch_info
    ws = workspace_state(state)
    _assert_not_mid_publication(ws)

    for _attempt in range(5):
        with state_lock(ws):
            _assert_not_mid_publication(ws)
            gen_snap = workspace_generation(ws)
            current_pid = workspace_project_id(ws, create=False)
            epoch = workspace_project_epoch(ws)
        _assert_not_mid_publication(ws, project_id=current_pid)
        if current_pid is None and epoch == 0 and _is_main_workspace():
            last_pid = get_last_project_id()
            if last_pid:
                with state_lock(ws):
                    _assert_not_mid_publication(ws)
                    if (
                        workspace_generation(ws) == gen_snap
                        and workspace_project_id(ws, create=False) is None
                        and workspace_project_epoch(ws) == 0
                    ):
                        set_workspace_project_id(ws, last_pid)
                    current_pid = workspace_project_id(ws, create=False)
                    epoch = workspace_project_epoch(ws)
        projects = list_projects()

        recovery = None
        checkpoints_count = 0
        if current_pid and valid_project_id(current_pid):
            with state_lock(ws):
                _assert_not_mid_publication(ws)
                gen_snap = workspace_generation(ws)
                pid_snap = workspace_project_id(ws, create=False)
                epoch_snap = workspace_project_epoch(ws)
                rev_snap = checkpoint_revision(ws)
            _assert_not_mid_publication(ws, project_id=pid_snap)
            if not pid_snap or not valid_project_id(pid_snap):
                current_pid = pid_snap
                epoch_snap = epoch
            else:
                current_pid = pid_snap
                store = CheckpointStore(pid_snap)
                # Strict read: an unreadable/corrupt recovery/current.json MUST fail closed so clients
                # do not misinterpret a transient read failure as "no recovery exists".
                recovery = store.get_recovery_record(strict=True)
                records, _proj_rev = store.list_records_with_revision(prune_expired=True)
                checkpoints_count = len(records)
                present_ids = {str(r.get("id")) for r in records}
                # Revalidate publication & metadata coherence after disk I/O (R20-H05, R8-M05)!
                with state_lock(ws):
                    _assert_not_mid_publication(ws, project_id=pid_snap, active_id=active_checkpoint_id(ws))
                    if (
                        workspace_generation(ws) == gen_snap
                        and workspace_project_id(ws, create=False) == pid_snap
                        and workspace_project_epoch(ws) == epoch_snap
                        and checkpoint_revision(ws) == rev_snap
                    ):
                        cur_active = active_checkpoint_id(ws)
                        if (
                            cur_active is not None
                            and cur_active not in present_ids
                            and not is_checkpoint_publishing(store.project_dir, cur_active)
                            and not is_project_publishing(store.project_id)
                        ):
                            set_active_checkpoint_id(ws, None)
                            bump_checkpoint_revision(ws)
                        return {
                            "success": True,
                            "project_id": current_pid,
                            "launch": launch_info(),
                            "recovery": recovery,
                            "checkpoints_count": checkpoints_count,
                            "projects": projects,
                        }
                continue
        with state_lock(ws):
            _assert_not_mid_publication(ws)
            if (
                workspace_generation(ws) == gen_snap
                and workspace_project_id(ws, create=False) == current_pid
                and workspace_project_epoch(ws) == epoch
            ):
                return {
                    "success": True,
                    "project_id": current_pid,
                    "launch": launch_info(),
                    "recovery": recovery,
                    "checkpoints_count": checkpoints_count,
                    "projects": projects,
                }
    raise CheckpointRefusalError(
        "publication_in_progress",
        "Workspace project or publication state changed while inspecting crash recovery; retry shortly.",
        remediation="Retry checking crash recovery once workspace updates settle.",
        status_code=409,
        category="conflict",
    )


def restore_recovery_snapshot(
    state: Any,
    *,
    project_id: Optional[str] = None,
    expected_project_id: Optional[str] = None,
    path_mapping: Optional[dict[str, str]] = None,
    expected_generation: Optional[int] = None,
    expected_digest: Optional[str] = None,
    expected_updated_at: Optional[str] = None,
    protection_token: Optional[str] = None,
    require_empty_workspace: bool = False,
    wait_for_browser: bool = False,
    browser_timeout: float = 30.0,
    request: Any = None,
    dafc_state: Any = None,
) -> dict[str, Any]:
    """Transactionally restore the durable recovery snapshot for ``project_id`` (or current project)."""
    check_mode_allowed(request=request)
    browser_timeout = validate_browser_timeout(browser_timeout)
    ws = workspace_state(state)
    # Only auto-reattach a cold workspace when no explicit project_id is specified (or expected_project_id matches) (R3-H3).
    if project_id is None or expected_project_id is not None:
        _resolve_cold_reattach_off_lock(ws, expected_project_id=expected_project_id)
    with state_lock(ws):
        _require_project_binding_locked(ws, expected_project_id)
        check_expected_generation(ws, expected_generation, context="Restore recovery snapshot")
        if require_empty_workspace and not _workspace_is_empty_locked(ws, dafc_state):
            raise CheckpointRefusalError(
                "workspace_not_empty",
                "Automatic launch recovery aborted because work was already loaded into this workspace.",
                remediation="Use manual recovery if you want to replace the current workspace.",
                status_code=409,
                category="conflict",
            )
        base_gen = workspace_generation(ws)
        base_mutation_sig = _live_mutation_signature_locked(ws)
        if project_id is None:
            target_pid = workspace_project_id(ws, create=True)
        else:
            if not valid_project_id(project_id) or is_project_publishing(project_id):
                raise KeyError(project_id)
            target_pid = str(project_id)
        # Capture initiating project attachment & epoch ALWAYS (even for explicit project_id)
        # so a concurrent open_project / project switch is never silently overwritten at commit!
        init_pid = workspace_project_id(ws, create=False)
        init_epoch = workspace_project_epoch(ws)
    store = CheckpointStore(target_pid)

    # Pin any caller-supplied safety-backup protection token across recovery restore so peers cannot
    # evict the automatic backup before manual recovery completes (R10-H05).
    rec_op_id = f"rec:{secrets.token_urlsafe(10)}"
    owner_id = _ws_owner_id(ws)
    prot_store: Optional[CheckpointStore] = None
    claimed_prot_token: Optional[str] = None
    if protection_token:
        prot_pid = init_pid or target_pid
        prot_store = CheckpointStore(prot_pid) if prot_pid else store
        p_status = prot_store.claim_protection_token(
            protection_token,
            op_id=rec_op_id,
            ttl_seconds=None,
            expected_target_id=None,
            expected_owner_ws_id=owner_id,
            expected_owner_epoch=init_epoch,
            expected_owner_generation=base_gen,
            expected_mutation_sig=base_mutation_sig,
        )
        if p_status == "in_use":
            raise CheckpointRefusalError(
                "protection_token_in_use",
                "Safety backup protection token is already in use by another operation.",
                status_code=409,
                category="conflict",
            )
        if p_status == "mutated":
            raise CheckpointRefusalError(
                "workspace_mutated",
                "Workspace state changed after the safety backup was captured; refusing to overwrite newer edits.",
                remediation="Capture a fresh safety backup and retry recovery restore.",
                status_code=409,
                category="conflict",
            )
        if p_status != "ok":
            raise CheckpointRefusalError(
                "reservation_expired",
                "Safety backup protection token expired or does not match the current workspace generation.",
                remediation="Retry saving the safety backup and restoring recovery.",
                status_code=409,
                category="conflict",
            )
        claimed_prot_token = str(protection_token)

    try:
        rec, payload = store.load_recovery_payload(
            expected_digest=expected_digest,
            expected_updated_at=expected_updated_at,
        )
        check_restore_preflight(ws, payload, path_mapping=path_mapping, dafc_state=dafc_state, record=rec)
        candidate = _build_candidate_state(ws)
        staged_cm: Optional[dict[str, Any]] = None
        try:
            restore_result = restore_session_into_state(
                candidate,
                copy.deepcopy(payload["session"]),
                path_mapping=path_mapping,
                dafc_state=None,
                bump_generation=False,
                min_read_settings_revision=0,
                is_staged_candidate=True,
            )
            verification = _validate_staged_candidate(candidate, payload, restore_result)
            staged_cm = _stage_contact_map(restore_result.get("contact_map"), dafc_state)
        except BaseException:
            _dispose_candidate_state(candidate, ws)
            _dispose_staged_contact_map(staged_cm)
            raise

        saved_active_cp = rec.get("active_checkpoint_id")
        # Atomically verify saved_active_cp exists AND pin it with a non-expiring reservation (R5-2B)
        # so a peer cannot delete it before activation!
        active_res_token = (
            store.reserve_if_exists(saved_active_cp, ttl_seconds=None)
            if saved_active_cp
            else None
        )
        valid_active = saved_active_cp if active_res_token is not None else None

        synthetic_record = {
            "id": None,
            "project_id": store.project_id,
            "name": "Recovered session",
            "kind": "recovery",
            "updated_at": rec.get("updated_at"),
            "content_digest": rec.get("content_digest"),
            "summary": rec.get("summary") or {},
        }
        restore_source = {
            "kind": "recovery",
            "project_id": store.project_id,
            "content_digest": rec.get("content_digest"),
            "updated_at": rec.get("updated_at"),
        }
        prot_specs = (
            [(prot_store, claimed_prot_token, rec_op_id, None, owner_id, init_epoch)]
            if (prot_store is not None and claimed_prot_token is not None)
            else None
        )
        try:
            # Project-scoped recovery_tx_lock (Rank -1) outside workspace_tx_lock (Rank 0) coordinates
            # recovery identity verification + workspace swap atomically against peer workspaces on the
            # same project WITHOUT ever nesting store._lock and state_lock (R8-H05, R9-H03)!
            with recovery_tx_lock(store.project_id), workspace_tx_lock(ws):
                store.verify_recovery_identity(
                    expected_digest=expected_digest or rec.get("content_digest"),
                    expected_updated_at=expected_updated_at or rec.get("updated_at"),
                )
                # R13-H06: Apply the same protected-slot quota check before recovery activation so
                # recovery restore NEVER immediately evicts its own advertised safety backup!
                if valid_active and prot_store is not None and claimed_prot_token is not None:
                    rec_safety_bid = prot_store.get_protection_backup_id(claimed_prot_token)
                    if (
                        rec_safety_bid
                        and prot_store.project_id == store.project_id
                        and rec_safety_bid != valid_active
                    ):
                        active_rec_chk = store.get_record(valid_active)
                        safety_rec_chk = store.get_record(rec_safety_bid)
                        if (
                            active_rec_chk is not None
                            and active_rec_chk.get("kind") == "automatic"
                            and not bool(active_rec_chk.get("pinned"))
                            and safety_rec_chk is not None
                            and safety_rec_chk.get("kind") == "automatic"
                            and not bool(safety_rec_chk.get("pinned"))
                        ):
                            eff_limits = store.get_effective_limits()
                            if int(eff_limits.get("max_auto_checkpoints", 0)) < 2:
                                raise CheckpointRefusalError(
                                    "checkpoint_quota_exceeded",
                                    "Cannot retain both the recovered automatic checkpoint and its safety return backup when max_auto_checkpoints is less than 2.",
                                    remediation="Pin the checkpoint or raise the automatic checkpoint limit to at least 2 in Checkpoints settings.",
                                    status_code=409,
                                    category="storage",
                                    details={"max_auto_checkpoints": int(eff_limits.get("max_auto_checkpoints", 0))},
                                )
                hydration = _commit_candidate_into_workspace(
                    ws,
                    candidate,
                    record=synthetic_record,
                    payload=payload,
                    restore_result=restore_result,
                    verification=verification,
                    expected_base_generation=base_gen,
                    expected_mutation_sig=base_mutation_sig,
                    expected_project_id=init_pid,
                    expected_project_epoch=init_epoch,
                    check_project_id_strict=True,
                    verify_reservation_store=store if active_res_token is not None else None,
                    verify_reservation_token=active_res_token,
                    verify_protection_tokens=prot_specs,
                    register_op_checkpoint_id="recovery",
                    hydrate_timeout=browser_timeout,
                    require_empty_workspace=bool(require_empty_workspace),
                    dafc_state=dafc_state,
                    staged_contact_map=staged_cm,
                    project_id_override=store.project_id,
                    active_checkpoint_override=valid_active,
                    extra_hydration_fields={
                        "recovered": True,
                        "restore_source": restore_source,
                    },
                )
        except BaseException:
            _dispose_candidate_state(candidate, ws)
            _dispose_staged_contact_map(staged_cm)
            raise
        finally:
            if active_res_token is not None:
                store.release_reservation(active_res_token)

        op_id = hydration["op_id"]
        if wait_for_browser:
            browser_ack = wait_for_restore_ack(ws, op_id, timeout=browser_timeout)
            hydration["browser_hydration"] = browser_ack
            hydration["hydrated"] = bool(browser_ack.get("hydrated"))
        else:
            hydration["hydrated"] = False
        return hydration
    finally:
        if prot_store is not None and claimed_prot_token is not None:
            prot_store.release_protection_token(
                claimed_prot_token,
                op_id=rec_op_id,
                expected_owner_ws_id=owner_id,
            )


def clear_recovery_snapshot(
    state: Any,
    *,
    project_id: Optional[str] = None,
    expected_digest: Optional[str] = None,
    expected_updated_at: Optional[str] = None,
    request: Any = None,
) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    if project_id is not None:
        if not valid_project_id(project_id) or is_project_publishing(project_id):
            raise KeyError(project_id)
        store = CheckpointStore(project_id)
    else:
        store = _store_for(ws)
    with recovery_tx_lock(store.project_id):
        res = store.clear_recovery(
        expected_digest=expected_digest,
        expected_updated_at=expected_updated_at,
        record_as_last=_is_main_workspace(),
    )
    return {"success": True, "project_id": store.project_id, **res}


def list_persisted_projects(state: Any, *, request: Any = None) -> dict[str, Any]:
    check_mode_allowed(request=request)
    ws = workspace_state(state)
    _assert_not_mid_publication(ws)
    for _attempt in range(5):
        with state_lock(ws):
            _assert_not_mid_publication(ws)
            gen_snap = workspace_generation(ws)
            pid_snap = workspace_project_id(ws, create=False)
            epoch_snap = workspace_project_epoch(ws)
        _assert_not_mid_publication(ws, project_id=pid_snap)
        projects = list_projects()
        with state_lock(ws):
            _assert_not_mid_publication(ws, project_id=pid_snap)
            if (
                workspace_generation(ws) == gen_snap
                and workspace_project_id(ws, create=False) == pid_snap
                and workspace_project_epoch(ws) == epoch_snap
            ):
                return {
                    "success": True,
                    "current_project_id": pid_snap,
                    "projects": projects,
                }
    raise CheckpointRefusalError(
        "publication_in_progress",
        "Workspace project or publication state changed while listing persisted projects; retry shortly.",
        remediation="Retry listing projects once workspace updates settle.",
        status_code=409,
        category="conflict",
    )


def open_project(state: Any, project_id: str, *, request: Any = None) -> dict[str, Any]:
    """Attach the current workspace to an existing persisted project on disk.

    Recovers and validates the target store completely OFF-LOCK BEFORE modifying live workspace
    metadata, active checkpoint, prepared restores, protections, or root index (R20-H06).
    """
    from services.workspace_generation import check_request_generation
    check_mode_allowed(request=request)
    if not valid_project_id(project_id) or is_project_publishing(project_id):
        raise KeyError(project_id)
    ws = workspace_state(state)
    with state_lock(ws):
        check_request_generation(ws, context="Open project")
        _assert_not_mid_publication(ws)
        base_gen = workspace_generation(ws)
        base_pid = workspace_project_id(ws, create=False)
        base_epoch = workspace_project_epoch(ws)
    store = CheckpointStore(project_id)
    if not os.path.isdir(store.project_dir):
        raise KeyError(project_id)
    # R20-H06: Recover & validate target project store completely BEFORE changing live workspace state!
    records = store.list_records(prune_expired=True)
    limits, settings_rev = store.get_limits_and_revision()
    phys = store.physical_bytes()
    recovery = store.get_recovery_record(strict=False)
    stale_items: list[dict[str, Any]] = []
    with workspace_tx_lock(ws):
        with state_lock(ws):
            check_request_generation(ws, context="Open project")
            _assert_not_mid_publication(ws)
            cur_gen = workspace_generation(ws)
            if cur_gen != base_gen:
                raise WorkspaceReplacedError(base_gen, cur_gen, "Open project: workspace was replaced.")
            if workspace_project_id(ws, create=False) != base_pid or workspace_project_epoch(ws) != base_epoch:
                raise CheckpointRefusalError(
                    "project_switched",
                    "Workspace project attachment changed while opening target project; retry.",
                    status_code=409,
                    category="conflict",
                )
            if is_project_publishing(project_id):
                raise CheckpointRefusalError(
                    "publication_in_progress",
                    f"Target project {project_id} is still publishing; retry shortly.",
                    status_code=409,
                    category="conflict",
                )
            old_epoch = workspace_project_epoch(ws)
            set_workspace_project_id(ws, project_id)
            set_active_checkpoint_id(ws, None)
            new_rev = bump_checkpoint_revision(ws)
            new_epoch = workspace_project_epoch(ws)
            with _BRIDGE_LOCK:
                bucket = _runtime_bucket_locked(ws)
                prepared_map = bucket.get("prepared") or {}
                for pid in list(prepared_map):
                    item = prepared_map[pid]
                    if item.get("project_id") != project_id or int(item.get("project_epoch", -1)) != int(new_epoch):
                        stale_items.append(prepared_map.pop(pid))
                committed = bucket.get("committed_hydration")
                if isinstance(committed, dict):
                    # R20-M02: Never mutate committed_hydration in place so off-lock readers can safely copy it!
                    updated_committed = dict(committed)
                    updated_committed["project_id"] = project_id
                    updated_committed["_project_epoch"] = new_epoch
                    updated_committed["active_checkpoint_id"] = None
                    updated_committed["checkpoint_revision"] = new_rev
                    # Preserve original recovery restore_source receipt independently of project attachment
                    # so retrying a failed recovery verification never targets project B without digest (R8-M09).
                    orig_src = updated_committed.get("restore_source")
                    if not (isinstance(orig_src, dict) and orig_src.get("kind") == "recovery"):
                        updated_committed["checkpoint"] = None
                        updated_committed.pop("restore_source", None)
                    bucket["committed_hydration"] = updated_committed
    _dispose_prepared_items(stale_items, ws)
    # Scope token cleanup to old_epoch so delayed A->B cleanup can NEVER release fresh tokens from a later epoch (H02).
    _release_workspace_protection_tokens(ws, exclude_project_id=project_id, max_owner_epoch=old_epoch)
    try:
        record_project_in_index(
            store.root_dir,
            project_id,
            record_as_last=_is_main_workspace(),
        )
    except Exception:
        pass
    manual_count = sum(1 for r in records if r.get("kind", "manual") == "manual")
    auto_count = sum(1 for r in records if r.get("kind") == "automatic")
    return {
        "success": True,
        "project_id": project_id,
        "active_checkpoint_id": None,
        "workspace_generation": cur_gen,
        "checkpoint_revision": new_rev,
        "settings_revision": settings_rev,
        "physical_bytes": phys,
        "limits": limits,
        "manual_count": manual_count,
        "auto_count": auto_count,
        "recovery": recovery,
        "checkpoints": records,
    }


# ---------------------------------------------------------------------------
# Workspace revision & committed hydration endpoints
# ---------------------------------------------------------------------------

def _assert_not_mid_publication(ws: Any, *, project_id: Optional[str] = None, active_id: Optional[str] = None) -> None:
    """Gate revision and hydration readers while workspace/branch/v3 publication is incomplete (R11-H02)."""
    from services.workspace_generation import is_workspace_publishing
    if is_workspace_publishing(ws):
        raise CheckpointRefusalError(
            "publication_in_progress",
            "Workspace replacement publication is still completing; retry shortly.",
            remediation="Retry polling workspace revision or hydration shortly.",
            status_code=409,
            category="conflict",
        )
    if project_id and valid_project_id(project_id):
        if is_project_publishing(project_id):
            raise CheckpointRefusalError(
                "publication_in_progress",
                "Project import publication is still completing; retry shortly.",
                remediation="Retry polling workspace revision or hydration shortly.",
                status_code=409,
                category="conflict",
            )
        if active_id:
            from services.checkpoint_store import project_dir_path
            if is_checkpoint_publishing(project_dir_path(project_id), active_id):
                raise CheckpointRefusalError(
                    "publication_in_progress",
                    "Branch checkpoint publication is still completing; retry shortly.",
                    remediation="Retry polling workspace revision or hydration shortly.",
                    status_code=409,
                    category="conflict",
                )


def _last_replacement_info(ws: Any) -> Optional[dict[str, Any]]:
    with _BRIDGE_LOCK:
        bucket = ws.__dict__.get("_checkpoint_runtime")
        lr = bucket.get("last_replacement") if isinstance(bucket, dict) else None
    # R20-M02: Perform copy.deepcopy strictly AFTER releasing _BRIDGE_LOCK!
    return copy.deepcopy(lr) if isinstance(lr, dict) else None


def get_workspace_revision(state: Any) -> dict[str, Any]:
    from routers.utility import datasets_key_from_items
    from services.read_auxiliary_endpoint import read_settings_revision
    ws = workspace_state(state)
    _assert_not_mid_publication(ws)
    # Take a coherent in-memory snapshot under state_lock(ws) (ZERO os.stat / datasets_key inside lock!),
    # compute datasets_key & reconcile dangling active_id off-lock (R8-M05, R8-M01, R9-H02, R9-M01, R11-H02).
    for _attempt in range(5):
        with state_lock(ws):
            _assert_not_mid_publication(ws)
            gen_snap = workspace_generation(ws)
            rs_rev_snap = read_settings_revision(ws)
            cp_rev_snap = checkpoint_revision(ws)
            active_snap = active_checkpoint_id(ws)
            pid_snap = workspace_project_id(ws, create=False)
            epoch_snap = workspace_project_epoch(ws)
            ds_items_snap = list((getattr(ws, "datasets", None) or {}).items())
        _assert_not_mid_publication(ws, project_id=pid_snap, active_id=active_snap)
        ds_snap = datasets_key_from_items(ds_items_snap)
        if active_snap is None or not pid_snap or not valid_project_id(pid_snap):
            return {
                "workspace_generation": gen_snap,
                "read_settings_revision": rs_rev_snap,
                "checkpoint_revision": cp_rev_snap,
                "active_checkpoint_id": active_snap,
                "project_id": pid_snap,
                "datasets": ds_snap,
                "pending_checkpoint_op": pending_checkpoint_op(ws),
                "last_replacement": _last_replacement_info(ws),
            }
        store = CheckpointStore(pid_snap)
        rec_exists = (
            store.get_record(active_snap) is not None
            or is_checkpoint_publishing(store.project_dir, active_snap)
            or is_project_publishing(store.project_id)
        )
        with state_lock(ws):
            _assert_not_mid_publication(ws, project_id=pid_snap, active_id=active_snap)
            if (
                workspace_project_id(ws, create=False) == pid_snap
                and workspace_project_epoch(ws) == epoch_snap
                and active_checkpoint_id(ws) == active_snap
                and checkpoint_revision(ws) == cp_rev_snap
            ):
                if not rec_exists:
                    set_active_checkpoint_id(ws, None)
                    cp_rev_snap = bump_checkpoint_revision(ws)
                    active_snap = None
                gen_final = workspace_generation(ws)
                rs_final = read_settings_revision(ws)
                ds_items_final = list((getattr(ws, "datasets", None) or {}).items())
            else:
                continue
        return {
            "workspace_generation": gen_final,
            "read_settings_revision": rs_final,
            "checkpoint_revision": cp_rev_snap,
            "active_checkpoint_id": active_snap,
            "project_id": pid_snap,
            "datasets": datasets_key_from_items(ds_items_final),
            "pending_checkpoint_op": pending_checkpoint_op(ws),
            "last_replacement": _last_replacement_info(ws),
        }
    with state_lock(ws):
        _assert_not_mid_publication(ws)
        gen_fb = workspace_generation(ws)
        rs_fb = read_settings_revision(ws)
        cp_fb = checkpoint_revision(ws)
        act_fb = active_checkpoint_id(ws)
        pid_fb = workspace_project_id(ws, create=False)
        ds_items_fb = list((getattr(ws, "datasets", None) or {}).items())
    _assert_not_mid_publication(ws, project_id=pid_fb, active_id=act_fb)
    return {
        "workspace_generation": gen_fb,
        "read_settings_revision": rs_fb,
        "checkpoint_revision": cp_fb,
        "active_checkpoint_id": act_fb,
        "project_id": pid_fb,
        "datasets": datasets_key_from_items(ds_items_fb),
        "pending_checkpoint_op": pending_checkpoint_op(ws),
        "last_replacement": _last_replacement_info(ws),
    }


def get_workspace_hydration(state: Any) -> dict[str, Any]:
    """Return the committed hydration payload for the current workspace generation,
    reconciled against live project attachment, revision, and active checkpoint metadata
    without holding ``state_lock(ws)`` across disk I/O or ``os.stat`` (M01, M05, H06, R5-6, R9-M01, R11-H02)."""
    from types import SimpleNamespace
    from services.read_auxiliary_endpoint import capture_read_settings_snapshot

    ws = workspace_state(state)
    _assert_not_mid_publication(ws)
    for _attempt in range(5):
        fallback_snap: Optional[dict[str, Any]] = None
        with state_lock(ws):
            _assert_not_mid_publication(ws)
            cur_gen = workspace_generation(ws)
            cur_pid = workspace_project_id(ws, create=False)
            cur_epoch = workspace_project_epoch(ws)
            cur_active = active_checkpoint_id(ws)
            cur_rev = checkpoint_revision(ws)
            with _BRIDGE_LOCK:
                bucket = _runtime_bucket_locked(ws)
                committed = bucket.get("committed_hydration")
                committed_ref = (
                    committed
                    if isinstance(committed, dict) and int(committed.get("workspace_generation", -1)) == cur_gen
                    else None
                )
            if committed_ref is None:
                raw_live = getattr(ws, "live_figure_state", None)
                live = (
                    raw_live
                    if isinstance(raw_live, dict)
                    and (raw_live.get("workspace_generation") is None or int(raw_live.get("workspace_generation")) == cur_gen)
                    else {}
                )
                viewport = live.get("viewport") or {
                    "chrom": getattr(ws, "_current_chrom", None) or (ws.chroms[0].name if getattr(ws, "chroms", None) else "chr1"),
                    "start": int(getattr(ws, "_current_start", 0) or 0),
                    "end": int(getattr(ws, "_current_end", 10000) or 10000),
                }
                # Snapshot lightweight object references under state_lock; serialize Dataset.to_dict() off-lock (R9-M01).
                fallback_snap = {
                    "state_proxy": SimpleNamespace(
                        dataset_order=list(getattr(ws, "dataset_order", None) or ()),
                        datasets=dict(getattr(ws, "datasets", None) or {}),
                        modification_overlays=dict(getattr(ws, "modification_overlays", None) or {}),
                        gtf_data=getattr(ws, "gtf_data", None),
                        fasta=getattr(ws, "fasta", None),
                        fasta_path=getattr(ws, "fasta_path", None),
                        current_genome=getattr(ws, "current_genome", None),
                        annotation_state=SimpleNamespace(
                            files=dict(getattr(getattr(ws, "annotation_state", None), "files", None) or {})
                        ),
                    ),
                    "viewport": copy.deepcopy(viewport),
                    "frontend": copy.deepcopy(live.get("frontend_state") or {}),
                    "read_settings": capture_read_settings_snapshot(ws),
                    "panel_read_scopes": copy.deepcopy(live.get("panel_read_scopes") or {}),
                }
        # R20-M02: Perform copy.deepcopy of committed_hydration strictly AFTER releasing _BRIDGE_LOCK & state_lock!
        matched_committed = copy.deepcopy(committed_ref) if committed_ref is not None else None
        _assert_not_mid_publication(ws, project_id=cur_pid, active_id=cur_active)
        if fallback_snap is not None:
            return {
                **state_import_payload(
                    fallback_snap["state_proxy"],
                    viewport=fallback_snap["viewport"],
                    frontend=fallback_snap["frontend"],
                ),
                "workspace_generation": cur_gen,
                "read_settings": fallback_snap["read_settings"],
                "project_id": cur_pid,
                "active_checkpoint_id": cur_active,
                "checkpoint_revision": cur_rev,
                "panel_read_scopes": fallback_snap["panel_read_scopes"],
            }

        # Reconcile against authoritative on-disk record strictly OUTSIDE state_lock(ws) (M01).
        saved_epoch = matched_committed.pop("_project_epoch", None)
        saved_pid = matched_committed.get("project_id")
        saved_rev = matched_committed.get("checkpoint_revision")
        nested_cp = matched_committed.get("checkpoint") if isinstance(matched_committed.get("checkpoint"), dict) else None
        restore_src = matched_committed.get("restore_source") if isinstance(matched_committed.get("restore_source"), dict) else None
        is_recovery_restore = bool(
            (restore_src and restore_src.get("kind") == "recovery")
            or (nested_cp and nested_cp.get("kind") == "recovery")
            or matched_committed.get("recovered") is True
        )
        project_changed = saved_pid != cur_pid or (saved_epoch is not None and int(saved_epoch) != int(cur_epoch))
        rev_changed = saved_rev != cur_rev
        active_changed = matched_committed.get("active_checkpoint_id") != cur_active or (
            not is_recovery_restore
            and cur_active is not None
            and (nested_cp is None or nested_cp.get("id") != cur_active)
        )

        fresh_rec: Optional[dict[str, Any]] = None
        sampled_manifest_rev: Optional[int] = None
        is_active_publishing = False
        stale_flag = bool(matched_committed.get("metadata_stale"))
        need_disk_lookup = bool(cur_active is not None and (project_changed or active_changed or rev_changed or stale_flag))
        if need_disk_lookup and cur_pid and valid_project_id(cur_pid):
            st_cur = CheckpointStore(cur_pid)
            fresh_rec, sampled_manifest_rev = st_cur.get_record_with_manifest_rev(cur_active)
            is_active_publishing = (
                is_checkpoint_publishing(st_cur.project_dir, cur_active)
                or is_project_publishing(st_cur.project_id)
            )

        from services.workspace_generation import current_manifest_revision
        with state_lock(ws):
            if (
                workspace_generation(ws) != cur_gen
                or workspace_project_id(ws, create=False) != cur_pid
                or workspace_project_epoch(ws) != cur_epoch
                or checkpoint_revision(ws) != cur_rev
                or (
                    need_disk_lookup
                    and sampled_manifest_rev is not None
                    and cur_pid
                    and current_manifest_revision(cur_pid) != sampled_manifest_rev
                )
            ):
                continue
            resolved_active = cur_active
            resolved_rev = cur_rev
            if need_disk_lookup and cur_active is not None and fresh_rec is None and not is_active_publishing:
                set_active_checkpoint_id(ws, None)
                resolved_active = None
                resolved_rev = bump_checkpoint_revision(ws)
            matched_committed["project_id"] = cur_pid
            matched_committed["active_checkpoint_id"] = resolved_active
            matched_committed["checkpoint_revision"] = resolved_rev
            if project_changed:
                if is_recovery_restore and isinstance(restore_src, dict) and restore_src.get("kind") == "recovery":
                    # Keep immutable recovery source receipt (project A + digest + timestamp) intact even
                    # after attaching project B so retry never targets project B without digest (R8-M09).
                    matched_committed["restore_source"] = restore_src
                else:
                    matched_committed.pop("restore_source", None)
                    matched_committed["checkpoint"] = fresh_rec if resolved_active is not None else None
            elif is_recovery_restore:
                # Preserve recovery restore-source identity & synthetic recovery record (H06)
                # even when active_checkpoint_id points to an earlier checkpoint T!
                if restore_src is None and isinstance(nested_cp, dict):
                    matched_committed["restore_source"] = {
                        "kind": "recovery",
                        "project_id": cur_pid,
                        "content_digest": nested_cp.get("content_digest"),
                        "updated_at": nested_cp.get("updated_at"),
                    }
            elif resolved_active is None:
                if nested_cp is not None and nested_cp.get("id") is not None:
                    matched_committed["checkpoint"] = None
            elif active_changed or rev_changed or stale_flag:
                matched_committed["checkpoint"] = fresh_rec
                matched_committed.pop("metadata_stale", None)
            return matched_committed
    raise CheckpointRefusalError(
        "project_switched",
        "Workspace state changed repeatedly while reading committed hydration.",
        remediation="Retry fetching workspace hydration.",
        status_code=409,
        category="conflict",
    )
