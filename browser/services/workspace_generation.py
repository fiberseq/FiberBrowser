"""Monotonic per-workspace generation tracking for safe experiment replacement.

Every full workspace replacement (checkpoint restore or session import) bumps
``workspace_generation`` on the workspace's base ``BrowserState``. Long-running
analyses and client mutations carry the generation they started against so stale
results or requests from a replaced experiment never publish into the new one.
"""
from __future__ import annotations

import contextvars
import secrets
import threading
import weakref
from typing import Any, Optional

WORKSPACE_GENERATION_HEADER = "X-FiberBrowser-Workspace-Generation"
_GUARD = threading.Lock()
_PROJECT_REVISIONS: dict[str, int] = {}
# Manifest-only revision counter bumped strictly by CheckpointStore manifest mutations
# (never by local workspace activation), enabling exact rename/edit detection (R11-H01).
_PROJECT_MANIFEST_REVISIONS: dict[str, int] = {}
# Live workspace registry (weak references, NO lock-taking callback to prevent self-deadlock, R11-H14)
# tracking active_checkpoint_id per project_id so retention eviction never deletes an active automatic checkpoint.
_LIVE_WORKSPACE_REFS: dict[int, weakref.ReferenceType] = {}


def _track_workspace_locked(ws: Any) -> None:
    wid = id(ws)
    existing = _LIVE_WORKSPACE_REFS.get(wid)
    if existing is not None and existing() is ws:
        return
    try:
        _LIVE_WORKSPACE_REFS[wid] = weakref.ref(ws)
    except TypeError:
        pass


def protected_workspace_checkpoint_ids_for_project(project_id: Optional[str]) -> set[str]:
    """Return checkpoint IDs currently active OR advertised as return-safety backup in any live
    workspace attached to ``project_id`` (R10-H05, R11-H14, R12-H08).

    Never attaches a lock-taking weakref callback and drops temporary strong references strictly
    OUTSIDE ``_GUARD`` so workspace GC during iteration can never self-deadlock.
    """
    if not project_id:
        return set()
    pid = str(project_id)
    out: set[str] = set()
    live_refs: list[Any] = []
    with _GUARD:
        dead: list[int] = []
        for wid, ref in list(_LIVE_WORKSPACE_REFS.items()):
            ws = ref()
            if ws is None:
                dead.append(wid)
                continue
            live_refs.append(ws)
            d = getattr(ws, "__dict__", None)
            meta = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
            if isinstance(meta, dict):
                if meta.get("project_id") == pid:
                    aid = meta.get("active_checkpoint_id")
                    if aid:
                        out.add(str(aid))
                # Protect advertised return-safety backup in its ACTUAL project (even across project switch or
                # same-project recovery restore, R12-H08, R13-H06).
                rs_pair = meta.get("return_safety_checkpoint")
                if isinstance(rs_pair, tuple) and len(rs_pair) == 2 and rs_pair[0] == pid and rs_pair[1]:
                    out.add(str(rs_pair[1]))
                elif meta.get("project_id") == pid:
                    rsid = meta.get("return_safety_checkpoint_id")
                    if rsid:
                        out.add(str(rsid))
        for wid in dead:
            _LIVE_WORKSPACE_REFS.pop(wid, None)
    del live_refs
    return out


def active_checkpoint_ids_for_project(project_id: Optional[str]) -> set[str]:
    """Return checkpoint IDs currently active in any live workspace attached to ``project_id`` (R10-H05, R11-H14).

    Never attaches a lock-taking weakref callback and drops temporary strong references strictly
    OUTSIDE ``_GUARD`` so workspace GC during iteration can never self-deadlock.
    """
    if not project_id:
        return set()
    pid = str(project_id)
    out: set[str] = set()
    live_refs: list[Any] = []
    with _GUARD:
        dead: list[int] = []
        for wid, ref in list(_LIVE_WORKSPACE_REFS.items()):
            ws = ref()
            if ws is None:
                dead.append(wid)
                continue
            # Keep ws alive in live_refs until after _GUARD is released so GC never runs under _GUARD.
            live_refs.append(ws)
            d = getattr(ws, "__dict__", None)
            meta = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
            if isinstance(meta, dict) and meta.get("project_id") == pid:
                aid = meta.get("active_checkpoint_id")
                if aid:
                    out.add(str(aid))
        for wid in dead:
            _LIVE_WORKSPACE_REFS.pop(wid, None)
    del live_refs
    return out


def _checkpoint_revision_locked(meta: dict[str, Any]) -> int:
    local_rev = int(meta.get("checkpoint_revision", 0))
    pid = meta.get("project_id")
    proj_rev = int(_PROJECT_REVISIONS.get(str(pid), 0)) if pid else 0
    combined = max(local_rev + proj_rev, int(meta.get("_max_cp_rev", 0)))
    meta["_max_cp_rev"] = combined
    return combined


def _capture_pre_publication_status_and_hb(ws: Any) -> dict[str, Any]:
    """Capture a coherent pre-publication snapshot of externally visible status and heartbeat
    fields BEFORE live workspace mutation begins (R15-M06), doing zero blocking I/O under ``state_lock``."""
    from services.genome_loading import state_lock
    from services.read_auxiliary_endpoint import read_settings_revision
    from services.reference_contract import active_reference_from_snapshot, snapshot_reference_fields_locked
    from services.session_files import fasta_collection_sequence_digest, fasta_sequence_digest

    with state_lock(ws):
        gtf_data = getattr(ws, "gtf_data", None)
        gene_count = int(len(gtf_data["transcripts"])) if (isinstance(gtf_data, dict) and "transcripts" in gtf_data) else 0
        broad_cache_entries = len(getattr(ws, "_broad_cache", {}) or {})
        broad_cache_max = getattr(ws, "_broad_cache_max", 50)
        methylation_cache_entries = len(getattr(ws, "_methylation_cache", {}) or {})
        ref_snap = snapshot_reference_fields_locked(ws)
        ref_pairs = list(getattr(ws, "reference_pairs", None) or ())
        fasta_path = getattr(ws, "fasta_path", None)
        startup_fasta = getattr(ws, "startup_fasta", None)
        dataset_items = list((getattr(ws, "datasets", None) or {}).items())
        status_fields = {
            "datasets": len(dataset_items),
            "has_gtf": gtf_data is not None and len(gtf_data) > 0,
            "gene_count": gene_count,
            "track_count": len(getattr(ws, "orthogonal_tracks", None) or ()),
            "chroms": len(getattr(ws, "chroms", None) or ()),
            "overlays": len(getattr(ws, "modification_overlays", None) or {}),
            "has_fasta": getattr(ws, "fasta", None) is not None or bool(getattr(ws, "plasmid_sequences", None)),
            "fasta_path": fasta_path,
            "fasta_error": getattr(ws, "fasta_error", None),
            "config": dict(getattr(ws, "config", None) or {"prefetch_multiplier": 10}),
            "cache": {
                "broad": f"{broad_cache_entries}/{broad_cache_max}",
                "methylation": methylation_cache_entries,
            },
            "current_genome": getattr(ws, "current_genome", None),
            "startup_reference": bool(startup_fasta) and fasta_path == startup_fasta,
            "circular_chroms": dict(getattr(ws, "circular_chroms", None) or {}),
            "plasmids": dict(getattr(ws, "plasmid_metadata", None) or {}),
            "has_fire": getattr(ws, "fire_df", None) is not None,
        }
        rs_rev = int(read_settings_revision(ws))
    # Compute reference identity, FASTA sequence digest, primer config, and datasets key strictly OFF state_lock!
    active_ref = active_reference_from_snapshot(*ref_snap)
    if ref_pairs:
        seq_digest = fasta_collection_sequence_digest(ref_pairs)
    else:
        seq_digest = fasta_sequence_digest(ref_snap[1]) if ref_snap[1] else None
    try:
        from services.primer_config import primer_config_payload
        primer_cfg = primer_config_payload(ws, validate_blast=False)
    except Exception:
        primer_cfg = {}
    try:
        from routers.utility import datasets_key_from_items
        ds_key = datasets_key_from_items(dataset_items)
    except Exception:
        ds_key = ""
    return {
        "status_fields": status_fields,
        "active_reference": active_ref,
        "reference_sequence_digest": seq_digest,
        "primer_config": primer_cfg,
        "read_settings_revision": rs_rev,
        "datasets_key": ds_key,
    }


def begin_workspace_publication(state: Any) -> None:
    """Mark a workspace as mid-publication so revision/hydration readers return retryable 409 (R11-H02)
    and heartbeat/status continue exposing the previous complete coherent published snapshot until
    finalization (R13-M08, R15-M06)."""
    ws = _base_workspace(state)
    if ws is None:
        return
    meta = _meta(ws)
    # Fast check outside state_lock: capture complete pre-publication snapshot only on outermost entry.
    with _GUARD:
        already_publishing = int(meta.get("publishing_depth", 0)) > 0
        if already_publishing:
            meta["publishing_depth"] = int(meta.get("publishing_depth", 0)) + 1
            return
    extra_snap = _capture_pre_publication_status_and_hb(ws)
    with _GUARD:
        prev_depth = int(meta.get("publishing_depth", 0))
        if prev_depth == 0:
            meta["published_snapshot"] = {
                "workspace_generation": int(meta.get("generation", 1)),
                "checkpoint_revision": _checkpoint_revision_locked(meta),
                "active_checkpoint_id": str(meta["active_checkpoint_id"]) if meta.get("active_checkpoint_id") else None,
                "project_id": str(meta["project_id"]) if meta.get("project_id") else None,
                **extra_snap,
            }
        meta["publishing_depth"] = prev_depth + 1


def end_workspace_publication(state: Any) -> None:
    """Clear workspace publication gate after atomic unhide + hydration publication completes (R11-H02, R13-M08)."""
    ws = _base_workspace(state)
    if ws is None:
        return
    meta = _meta(ws)
    with _GUARD:
        depth = max(0, int(meta.get("publishing_depth", 0)) - 1)
        meta["publishing_depth"] = depth
        if depth == 0:
            meta["published_snapshot"] = None


def published_workspace_metadata(state: Any) -> dict[str, Any]:
    """Return the latest COMPLETE published ``(workspace_generation, checkpoint_revision, active_checkpoint_id, project_id)``
    tuple (plus pre-publication status/heartbeat snapshot while ``publishing=True``), holding the pre-publication
    snapshot while ``publishing_depth > 0`` so ``/api/tabs/heartbeat`` and ``/api/status`` NEVER expose torn or
    unpublished replacement state (R13-M08, R15-M06)."""
    if state is None:
        return {
            "workspace_generation": 1,
            "checkpoint_revision": 0,
            "active_checkpoint_id": None,
            "project_id": None,
            "publishing": False,
        }
    ws = _base_workspace(state)
    d = getattr(ws, "__dict__", None)
    existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
    if not isinstance(existing, dict):
        return {
            "workspace_generation": 1,
            "checkpoint_revision": 0,
            "active_checkpoint_id": None,
            "project_id": None,
            "publishing": False,
        }
    with _GUARD:
        if int(existing.get("publishing_depth", 0)) > 0 and isinstance(existing.get("published_snapshot"), dict):
            snap = existing["published_snapshot"]
            out = {
                "workspace_generation": int(snap.get("workspace_generation", 1)),
                "checkpoint_revision": int(snap.get("checkpoint_revision", 0)),
                "active_checkpoint_id": snap.get("active_checkpoint_id"),
                "project_id": snap.get("project_id"),
                "publishing": True,
            }
            if "status_fields" in snap:
                out["status_fields"] = dict(snap["status_fields"])
                out["active_reference"] = dict(snap["active_reference"]) if isinstance(snap.get("active_reference"), dict) else None
                out["reference_sequence_digest"] = snap.get("reference_sequence_digest")
                out["primer_config"] = dict(snap["primer_config"]) if isinstance(snap.get("primer_config"), dict) else {}
                out["read_settings_revision"] = int(snap.get("read_settings_revision", 0))
                out["datasets_key"] = str(snap.get("datasets_key") or "")
            return out
        return {
            "workspace_generation": int(existing.get("generation", 1)),
            "checkpoint_revision": _checkpoint_revision_locked(existing),
            "active_checkpoint_id": str(existing["active_checkpoint_id"]) if existing.get("active_checkpoint_id") else None,
            "project_id": str(existing["project_id"]) if existing.get("project_id") else None,
            "publishing": False,
        }


def is_workspace_publishing(state: Any) -> bool:
    """True while a workspace replacement is between pre-finalization gate and complete visibility publication (R11-H02, R14-H05)."""
    if state is None:
        return False
    ws = _base_workspace(state)
    d = getattr(ws, "__dict__", None)
    existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
    if not isinstance(existing, dict):
        return False
    with _GUARD:
        return int(existing.get("publishing_depth", 0)) > 0


def assert_workspace_not_publishing(state: Any, *, context: str = "") -> None:
    """Reject concurrent mutations while a replacement is inside its final publication gate (R14-H05)."""
    if is_workspace_publishing(state):
        cur = workspace_generation(state)
        prefix = f"{context}: " if context else ""
        raise WorkspaceReplacedError(
            cur,
            cur,
            f"{prefix}workspace replacement is currently finalizing; retry shortly.",
        )


def commit_workspace_metadata_atomic(
    state: Any,
    *,
    project_id_override: Optional[str] = None,
    active_checkpoint_id: Any = ...,
    return_safety_checkpoint_id: Optional[str] = None,
    return_safety_project_id: Optional[str] = None,
) -> tuple[int, Optional[str], int, Optional[str], int]:
    """Atomically advance generation, project binding, active checkpoint, return-safety backup,
    and checkpoint revision under a SINGLE ``_GUARD`` critical section so concurrent heartbeat/status
    readers can NEVER observe mixed replacement metadata (R14-M08).

    Returns ``(new_generation, new_project_id, new_project_epoch, resolved_active_checkpoint_id, new_checkpoint_revision)``.
    """
    ws = _base_workspace(state)
    meta = _meta(ws)
    with _GUARD:
        _track_workspace_locked(ws)
        new_gen = int(meta.get("generation", 1)) + 1
        meta["generation"] = new_gen
        if project_id_override is not None:
            new_pid = str(project_id_override)
            if meta.get("project_id") != new_pid:
                meta["project_id"] = new_pid
                meta["project_epoch"] = int(meta.get("project_epoch", 0)) + 1
        resolved_pid = str(meta["project_id"]) if meta.get("project_id") else None
        resolved_epoch = int(meta.get("project_epoch", 0))
        if active_checkpoint_id is not ...:
            resolved_active = str(active_checkpoint_id) if active_checkpoint_id else None
            meta["active_checkpoint_id"] = resolved_active
        else:
            resolved_active = str(meta["active_checkpoint_id"]) if meta.get("active_checkpoint_id") else None
        rs_cid = str(return_safety_checkpoint_id) if return_safety_checkpoint_id else None
        meta["return_safety_checkpoint_id"] = rs_cid
        if rs_cid:
            eff_rs_pid = str(return_safety_project_id) if return_safety_project_id else resolved_pid
            meta["return_safety_checkpoint"] = (eff_rs_pid, rs_cid) if eff_rs_pid else None
        else:
            meta["return_safety_checkpoint"] = None
        meta["checkpoint_revision"] = int(meta.get("checkpoint_revision", 0)) + 1
        cur_ref_rev = int(getattr(ws, "_workspace_reference_rev", 0))
        object.__setattr__(ws, "_workspace_reference_rev", cur_ref_rev + 1)
        new_cp_rev = _checkpoint_revision_locked(meta)
        return new_gen, resolved_pid, resolved_epoch, resolved_active, new_cp_rev


def snapshot_workspace_metadata(state: Any) -> dict[str, Any]:
    """Capture an in-memory rollback snapshot of workspace generation/project/checkpoint metadata (R16-H02)."""
    ws = _base_workspace(state)
    meta = _meta(ws)
    with _GUARD:
        return {
            "generation": int(meta.get("generation", 1)),
            "project_id": meta.get("project_id"),
            "project_epoch": int(meta.get("project_epoch", 0)),
            "active_checkpoint_id": meta.get("active_checkpoint_id"),
            "return_safety_checkpoint_id": meta.get("return_safety_checkpoint_id"),
            "return_safety_checkpoint": meta.get("return_safety_checkpoint"),
            "checkpoint_revision": int(meta.get("checkpoint_revision", 0)),
            "_max_cp_rev": int(meta.get("_max_cp_rev", 0)),
            "reference_rev": int(getattr(ws, "_workspace_reference_rev", 0)),
        }


def restore_workspace_metadata_atomic(state: Any, snap: dict[str, Any]) -> None:
    """Atomically roll back uncommitted workspace metadata while preserving active publication gate (R16-H02)."""
    ws = _base_workspace(state)
    meta = _meta(ws)
    with _GUARD:
        for k in (
            "generation",
            "project_id",
            "project_epoch",
            "active_checkpoint_id",
            "return_safety_checkpoint_id",
            "return_safety_checkpoint",
            "checkpoint_revision",
            "_max_cp_rev",
        ):
            if k in snap:
                meta[k] = snap[k]
        if "reference_rev" in snap:
            object.__setattr__(ws, "_workspace_reference_rev", int(snap["reference_rev"]))


def _reference_owner_obj(state: Any) -> Any:
    if state is None:
        return None
    from services.genome_loading import reference_owner
    return reference_owner(state)


def workspace_reference_rev(state: Any) -> int:
    """Monotonic per-reference-owner operation revision for same-generation supersession (R16-H09)."""
    owner = _reference_owner_obj(state)
    if owner is None:
        return 0
    with _GUARD:
        d = getattr(owner, "__dict__", None)
        if isinstance(d, dict):
            return int(d.get("_workspace_reference_rev", 0))
        return int(getattr(owner, "_workspace_reference_rev", 0))


def bump_workspace_reference_rev(state: Any) -> int:
    """Advance per-reference-owner revision on every FASTA/GTF/reference commit (R16-H09)."""
    owner = _reference_owner_obj(state)
    if owner is None:
        return 0
    with _GUARD:
        d = getattr(owner, "__dict__", None)
        cur = int(d.get("_workspace_reference_rev", 0)) if isinstance(d, dict) else int(getattr(owner, "_workspace_reference_rev", 0))
        nxt = cur + 1
        object.__setattr__(owner, "_workspace_reference_rev", nxt)
        return nxt
_REQUEST_EXPECTED_GENERATION: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar(
    "_REQUEST_EXPECTED_GENERATION", default=None
)


class WorkspaceReplacedError(RuntimeError):
    """Raised when a mutation or delayed job targets a superseded workspace generation."""

    code = "workspace_replaced"
    status_code = 409

    def __init__(
        self,
        expected_generation: int,
        current_generation: int,
        message: Optional[str] = None,
    ) -> None:
        self.expected_generation = int(expected_generation)
        self.current_generation = int(current_generation)
        self.message = message or (
            f"Workspace was replaced (expected generation {self.expected_generation}, "
            f"current generation {self.current_generation})."
        )
        super().__init__(self.message)

    def to_response_body(self) -> dict[str, Any]:
        return {
            "success": False,
            "error": self.code,
            "code": self.code,
            "detail": self.message,
            "message": self.message,
            "expected_generation": self.expected_generation,
            "current_generation": self.current_generation,
        }


def _base_workspace(state: Any) -> Any:
    if state is None:
        return None
    d = getattr(state, "__dict__", None)
    if isinstance(d, dict):
        base = d.get("_genome_base")
        if base is not None:
            return base
    return state


def _meta(state: Any) -> dict[str, Any]:
    """Return (or lazily attach) the workspace-owned generation/checkpoint metadata dict.

    Stored as a shared dict on the base workspace so panel-genome views
    (shallow attribute copies) always read and bump the same counter.
    """
    ws = _base_workspace(state)
    if ws is None:
        return {
            "generation": 1,
            "mutation_rev": 0,
            "checkpoint_revision": 0,
            "active_checkpoint_id": None,
            "project_id": None,
            "project_epoch": 0,
        }
    d = getattr(ws, "__dict__", None)
    existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
    if isinstance(existing, dict):
        return existing
    with _GUARD:
        existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
        if isinstance(existing, dict):
            return existing
        meta: dict[str, Any] = {
            "generation": 1,
            "mutation_rev": 0,
            "checkpoint_revision": 0,
            "active_checkpoint_id": None,
            "project_id": None,
            "project_epoch": 0,
        }
        try:
            object.__setattr__(ws, "_workspace_gen_meta", meta)
        except Exception:
            try:
                setattr(ws, "_workspace_gen_meta", meta)
            except Exception:
                pass
        return meta


def workspace_generation(state: Any) -> int:
    """Current monotonic generation of ``state``'s workspace (starts at 1)."""
    if state is None:
        return 1
    ws = _base_workspace(state)
    d = getattr(ws, "__dict__", None)
    existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
    if isinstance(existing, dict):
        return int(existing.get("generation", 1))
    return 1


def bump_workspace_generation(state: Any) -> int:
    """Increment and return ``state``'s workspace generation (and mutation revision)."""
    meta = _meta(state)
    with _GUARD:
        meta["generation"] = int(meta.get("generation", 1)) + 1
        meta["mutation_rev"] = int(meta.get("mutation_rev", 0)) + 1
        return int(meta["generation"])


def workspace_mutation_rev(state: Any) -> int:
    """Monotonic counter of same-generation or cross-generation workspace state mutations (R8-H06)."""
    if state is None:
        return 0
    ws = _base_workspace(state)
    d = getattr(ws, "__dict__", None)
    existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
    if isinstance(existing, dict):
        return int(existing.get("mutation_rev", 0))
    return 0


def bump_workspace_mutation_rev(state: Any) -> int:
    meta = _meta(state)
    with _GUARD:
        meta["mutation_rev"] = int(meta.get("mutation_rev", 0)) + 1
        return int(meta["mutation_rev"])


def current_project_revision(project_id: Optional[str]) -> int:
    """Read the process-wide revision counter for ``project_id``."""
    if not project_id:
        return 0
    with _GUARD:
        return int(_PROJECT_REVISIONS.get(str(project_id), 0))


def bump_project_revision(project_id: Optional[str]) -> int:
    """Advance the lock-free process-wide revision for ``project_id`` across all attached workspaces."""
    if not project_id:
        return 0
    pid = str(project_id)
    with _GUARD:
        val = int(_PROJECT_REVISIONS.get(pid, 0)) + 1
        _PROJECT_REVISIONS[pid] = val
        return val


def current_manifest_revision(project_id: Optional[str]) -> int:
    """Read the manifest-only revision counter for ``project_id`` (bumped only by store writes, R11-H01)."""
    if not project_id:
        return 0
    with _GUARD:
        return int(_PROJECT_MANIFEST_REVISIONS.get(str(project_id), 0))


def bump_manifest_revision(project_id: Optional[str]) -> int:
    """Advance the manifest-only revision counter for ``project_id`` (R11-H01)."""
    if not project_id:
        return 0
    pid = str(project_id)
    with _GUARD:
        val = int(_PROJECT_MANIFEST_REVISIONS.get(pid, 0)) + 1
        _PROJECT_MANIFEST_REVISIONS[pid] = val
        return val


def checkpoint_revision(state: Any) -> int:
    """Monotonic counter of checkpoint/settings mutations across this workspace and its attached project."""
    if state is None:
        return 0
    ws = _base_workspace(state)
    d = getattr(ws, "__dict__", None)
    existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
    if not isinstance(existing, dict):
        return 0
    with _GUARD:
        local_rev = int(existing.get("checkpoint_revision", 0))
        pid = existing.get("project_id")
        proj_rev = int(_PROJECT_REVISIONS.get(str(pid), 0)) if pid else 0
        combined = max(local_rev + proj_rev, int(existing.get("_max_cp_rev", 0)))
        existing["_max_cp_rev"] = combined
        return combined


def bump_checkpoint_revision(state: Any) -> int:
    meta = _meta(state)
    with _GUARD:
        pid = meta.get("project_id")
        if pid:
            _PROJECT_REVISIONS[str(pid)] = int(_PROJECT_REVISIONS.get(str(pid), 0)) + 1
            proj_rev = _PROJECT_REVISIONS[str(pid)]
        else:
            proj_rev = 0
        prev_max = int(meta.get("_max_cp_rev", 0))
        local_rev = int(meta.get("checkpoint_revision", 0)) + 1
        if local_rev + proj_rev <= prev_max:
            local_rev = prev_max - proj_rev + 1
        meta["checkpoint_revision"] = local_rev
        combined = local_rev + proj_rev
        meta["_max_cp_rev"] = combined
        return combined


def active_checkpoint_id(state: Any) -> Optional[str]:
    if state is None:
        return None
    ws = _base_workspace(state)
    d = getattr(ws, "__dict__", None)
    existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
    if isinstance(existing, dict):
        val = existing.get("active_checkpoint_id")
        return str(val) if val else None
    return None


def set_active_checkpoint_id(state: Any, checkpoint_id: Optional[str]) -> None:
    ws = _base_workspace(state)
    meta = _meta(ws)
    with _GUARD:
        _track_workspace_locked(ws)
        meta["active_checkpoint_id"] = str(checkpoint_id) if checkpoint_id else None


def return_safety_checkpoint_id(state: Any) -> Optional[str]:
    if state is None:
        return None
    ws = _base_workspace(state)
    d = getattr(ws, "__dict__", None)
    existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
    if isinstance(existing, dict):
        val = existing.get("return_safety_checkpoint_id")
        return str(val) if val else None
    return None


def set_return_safety_checkpoint_id(
    state: Any,
    checkpoint_id: Optional[str],
    *,
    project_id: Optional[str] = None,
) -> None:
    """Record the safety checkpoint ID & its owning project advertised for returning from the latest replacement (R12-H08, R13-H06)."""
    ws = _base_workspace(state)
    meta = _meta(ws)
    with _GUARD:
        _track_workspace_locked(ws)
        cid = str(checkpoint_id) if checkpoint_id else None
        meta["return_safety_checkpoint_id"] = cid
        if cid:
            eff_pid = str(project_id) if project_id else (str(meta["project_id"]) if meta.get("project_id") else None)
            meta["return_safety_checkpoint"] = (eff_pid, cid) if eff_pid else None
        else:
            meta["return_safety_checkpoint"] = None


def workspace_project_id(state: Any, *, create: bool = True) -> Optional[str]:
    """Stable project ID bound to this workspace (auto-generated on first checkpoint)."""
    if state is None:
        return None
    ws = _base_workspace(state)
    d = getattr(ws, "__dict__", None)
    existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
    if isinstance(existing, dict) and existing.get("project_id"):
        return str(existing["project_id"])
    if not create:
        return None
    meta = _meta(state)
    with _GUARD:
        _track_workspace_locked(ws)
        if not meta.get("project_id"):
            meta["project_id"] = "proj-" + secrets.token_urlsafe(12)
        return str(meta["project_id"])


def workspace_project_epoch(state: Any) -> int:
    """Monotonic counter incremented whenever this workspace's attached project_id changes."""
    if state is None:
        return 0
    ws = _base_workspace(state)
    d = getattr(ws, "__dict__", None)
    existing = d.get("_workspace_gen_meta") if isinstance(d, dict) else getattr(ws, "_workspace_gen_meta", None)
    if isinstance(existing, dict):
        return int(existing.get("project_epoch", 0))
    return 0


def set_workspace_project_id(state: Any, project_id: str) -> int:
    """Attach workspace to ``project_id`` and advance ``project_epoch`` if the binding changed."""
    ws = _base_workspace(state)
    meta = _meta(ws)
    new_pid = str(project_id)
    with _GUARD:
        _track_workspace_locked(ws)
        if meta.get("project_id") != new_pid:
            meta["project_id"] = new_pid
            meta["return_safety_checkpoint_id"] = None
            meta["return_safety_checkpoint"] = None
            meta["project_epoch"] = int(meta.get("project_epoch", 0)) + 1
        return int(meta.get("project_epoch", 0))


def check_expected_generation(state: Any, expected: Optional[int], *, context: str = "") -> None:
    """Raise ``WorkspaceReplacedError`` if ``expected`` does not match the live generation."""
    if expected is None:
        return
    current = workspace_generation(state)
    if int(expected) != current:
        prefix = f"{context}: " if context else ""
        raise WorkspaceReplacedError(
            int(expected),
            current,
            f"{prefix}workspace was replaced (expected generation {int(expected)}, current generation {current}).",
        )


def bind_request_generation(expected: Optional[int]) -> contextvars.Token:
    return _REQUEST_EXPECTED_GENERATION.set(int(expected) if expected is not None else None)


def reset_request_generation(token: contextvars.Token) -> None:
    _REQUEST_EXPECTED_GENERATION.reset(token)


def check_request_generation(state: Any, *, context: str = "") -> None:
    """Re-verify the current HTTP request's expected workspace generation (typically inside state_lock)."""
    ws = _base_workspace(state)
    if ws is not None and getattr(ws, "_is_staged_candidate", False):
        return
    expected = _REQUEST_EXPECTED_GENERATION.get()
    if expected is not None:
        check_expected_generation(state, expected, context=context)


def parse_generation_header(raw_value: Optional[str]) -> Optional[int]:
    """Parse ``X-FiberBrowser-Workspace-Generation`` header value if present."""
    if raw_value is None:
        return None
    text = str(raw_value).strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError as exc:
        raise ValueError(f"Invalid {WORKSPACE_GENERATION_HEADER} header: {raw_value!r}") from exc
    if value < 1:
        raise ValueError(f"Invalid {WORKSPACE_GENERATION_HEADER} header: {raw_value!r}")
    return value
