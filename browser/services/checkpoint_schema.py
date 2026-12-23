"""Checkpoint Phase 1 schema, digest helpers, summary builder, and explicit refusal checks.

Anything that cannot yet be restored exactly in Phase 1 produces a structured,
tested refusal (``CheckpointRefusalError`` -> HTTP 409/403 with ``code``, ``message``,
``remediation`` and ``details``) rather than silently producing a partial restore.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import os
import re
from typing import Any, Iterable, Optional

CHECKPOINT_RECORD_SCHEMA = "fiberbrowser.checkpoint.record.v1"
CHECKPOINT_PAYLOAD_SCHEMA = "fiberbrowser.checkpoint.v1"
CHECKPOINT_SCHEMA_VERSION = 1
VALID_CHECKPOINT_KINDS = frozenset({"manual", "automatic", "recovery"})
PERSISTENT_CHECKPOINT_KINDS = frozenset({"manual", "automatic"})
MAX_THUMBNAIL_BYTES = 256 * 1024
MAX_CHECKPOINT_SUMMARY_BYTES = 32 * 1024
_SAFE_SHA256_RE = re.compile(r"[a-f0-9]{64}")

_REFUSAL_CATEGORY_BY_CODE: dict[str, str] = {
    "checkpoint_quota_exceeded": "storage",
    "project_storage_quota_exceeded": "storage",
    "checkpoint_too_large": "storage",
    "session_export_too_large": "storage",
    "checkpoints_unavailable_in_mode": "mode",
    "auto_checkpoints_disabled": "mode",
    "active_jobs_running": "active_job",
    "unsupported_state_rule_layers": "unsupported",
    "unsupported_nuc_configuration": "unsupported",
    "unsupported_temporary_tracks": "unsupported",
    "provisional_meta_locus_pool": "unsupported",
    "unsupported_meta_locus": "unsupported",
    "unsupported_live_lift": "unsupported",
    "unsupported_remote_source": "unsupported",
    "unsupported_unembedded_hub_scan": "unsupported",
    "incomplete_consensus_export": "unsupported",
    "incomplete_accessibility_export": "unsupported",
    "unsupported_accessibility_run_count": "unsupported",
    "incomplete_pack_export": "unsupported",
    "unsupported_unbacked_plasmid_reference": "unsupported",
    "unsupported_shared_contact_map": "unsupported",
    "corrupt_checkpoint": "integrity",
    "dependency_changed": "integrity",
    "missing_dependencies": "integrity",
    "idempotency_key_conflict": "conflict",
    "project_switched": "conflict",
    "project_already_exists": "conflict",
    "invalid_checkpoint_kind": "validation",
    "invalid_checkpoint_name": "validation",
    "invalid_checkpoint_settings": "validation",
    "invalid_thumbnail": "validation",
}

_THUMBNAIL_DATA_URL_RE = re.compile(
    r"^data:(image/(?:webp|png|jpeg));base64,([A-Za-z0-9+/=\s]+)$"
)
_THUMBNAIL_EXT = {
    "image/webp": "webp",
    "image/png": "png",
    "image/jpeg": "jpg",
}

_STRIP_FRONTEND_KEYS = frozenset({
    "historySnapshots",
    "historyPointer",
    "checkpoints",
    "publicMode",
})

_ACTIVE_JOB_STATUSES = frozenset({"queued", "running", "cancelling"})


class CheckpointRefusalError(RuntimeError):
    """Structured refusal when capture or restore cannot guarantee exact reproduction."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        remediation: str = "",
        details: Optional[dict[str, Any]] = None,
        status_code: int = 409,
        category: Optional[str] = None,
    ) -> None:
        self.code = str(code)
        self.message = str(message)
        self.remediation = str(remediation or "")
        self.details = dict(details or {})
        self.status_code = int(status_code)
        self.category = str(category or _REFUSAL_CATEGORY_BY_CODE.get(self.code, "conflict"))
        super().__init__(self.message)

    def to_response_body(self) -> dict[str, Any]:
        return {
            "success": False,
            "error": self.code,
            "code": self.code,
            "category": self.category,
            "detail": self.message,
            "message": self.message,
            "remediation": self.remediation,
            "details": self.details,
        }


def _normalize_json_keys(obj: Any) -> Any:
    """Convert all dict keys to their JSON string representation before canonical sorting/hashing.

    Prevents Python integer keys (e.g. ``{2: ..., 10: ...}``) from hashing in numeric order
    pre-serialization and lexicographical order (``"10"`` before ``"2"``) after JSON load.
    """
    if isinstance(obj, dict):
        return {str(k): _normalize_json_keys(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_normalize_json_keys(v) for v in obj]
    if isinstance(obj, tuple):
        return [_normalize_json_keys(v) for v in obj]
    return obj


def canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic UTF-8 JSON bytes preserving list order (important for displayed read order)."""
    normalized = _normalize_json_keys(obj)
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_displayed_digest(read_ids: Iterable[str]) -> str:
    """Order-preserving SHA-256 digest of exact displayed read IDs."""
    items = [str(rid) for rid in read_ids]
    return sha256_hex("\n".join(items).encode("utf-8"))


def compute_working_set_digest(read_ids: Iterable[str]) -> str:
    """Canonical set SHA-256 digest of unique sorted working-set read IDs."""
    items = sorted({str(rid) for rid in read_ids if rid})
    return sha256_hex("\n".join(items).encode("utf-8"))


def compute_payload_content_digest(payload: dict[str, Any]) -> str:
    """SHA-256 over immutable experiment payload, excluding top-level timestamp & self-digest.

    Preserves exact Phase 1 (68ee2f48b) byte-for-byte digest compatibility for integrity checks.
    """
    body = {k: v for k, v in payload.items() if k != "content_digest"}
    if isinstance(body.get("session"), dict):
        sess = dict(body["session"])
        sess.pop("timestamp", None)
        body["session"] = sess
    return sha256_hex(canonical_json_bytes(body))


def compute_equivalence_digest(payload: dict[str, Any]) -> str:
    """SHA-256 over experiment-equivalent state, excluding volatile generated UI metadata timestamps.

    Used strictly for automatic-checkpoint / recovery deduplication and comparison equality,
    never as a replacement for the immutable `content_digest` integrity check.
    """
    body = {k: v for k, v in payload.items() if k != "content_digest"}
    if isinstance(body.get("session"), dict):
        sess = dict(body["session"])
        sess.pop("timestamp", None)
        fe = sess.get("frontend")
        if isinstance(fe, dict) and isinstance(fe.get("sessionManifest"), dict):
            fe_copy = dict(fe)
            sm = dict(fe_copy["sessionManifest"])
            sm.pop("generatedAt", None)
            sm.pop("savedAt", None)
            fe_copy["sessionManifest"] = sm
            sess["frontend"] = fe_copy
        body["session"] = sess
    return sha256_hex(canonical_json_bytes(body))


def sanitize_frontend_state(frontend_state: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Return a detached copy of frontend state without undo history or recursive collections."""
    if not isinstance(frontend_state, dict):
        return {}
    cleaned = copy.deepcopy(frontend_state)
    for key in _STRIP_FRONTEND_KEYS:
        cleaned.pop(key, None)
    # Gallery browser states must never recursively embed Gallery or checkpoints.
    gallery = cleaned.get("plotsGallery")
    if isinstance(gallery, dict) and isinstance(gallery.get("states"), dict):
        for state_obj in gallery["states"].values():
            if isinstance(state_obj, dict):
                for bad in ("plotsGallery", "checkpoints", "historySnapshots", "historyPointer"):
                    state_obj.pop(bad, None)
    return cleaned


def dataset_source_digest(dataset_entry: dict[str, Any], read_pools: Optional[dict[str, Any]] = None) -> str:
    """Deterministic identity digest for a dataset entry (paths, pop-out pool digest, or live-lift spec)."""
    pool = dataset_entry.get("read_pool")
    if isinstance(pool, dict):
        digest = pool.get("membership_digest")
        if digest:
            return f"pool:{digest}"
        ref = pool.get("pool_ref")
        if ref and isinstance(read_pools, dict) and isinstance(read_pools.get(ref), dict):
            mems = read_pools[ref].get("members") or []
            return f"pool:{compute_working_set_digest(mems)}"
    sig = {
        "paths": list(dataset_entry.get("paths") or []),
        "data_type": dataset_entry.get("data_type"),
        "live_lift": dataset_entry.get("live_lift"),
    }
    return "src:" + sha256_hex(canonical_json_bytes(sig))[:32]


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate_panel_read_scopes(
    raw_scopes: Any,
    session: dict[str, Any],
    *,
    code: str = "invalid_panel_read_scope",
    status_code: int = 400,
) -> None:
    """Strictly validate per-panel read scopes before normalization or publication (H09, M02).

    Distinguishes invalid types from unrestricted (None) and explicitly empty ([]), validates
    coordinate integer types, and ensures every scope references a dataset declared in ``session``.
    """
    if raw_scopes is None:
        return
    if not isinstance(raw_scopes, dict):
        raise CheckpointRefusalError(
            code,
            "panel_read_scopes must be an object.",
            status_code=status_code,
            category="validation",
        )
    raw_datasets = session.get("datasets") if isinstance(session, dict) else None
    declared_ds_ids = {
        str(d.get("id"))
        for d in (raw_datasets if isinstance(raw_datasets, list) else [])
        if isinstance(d, dict) and isinstance(d.get("id"), str) and d.get("id")
    }
    vp = session.get("viewport") if isinstance(session, dict) and isinstance(session.get("viewport"), dict) else {}
    seen_canonical_state_keys: set[str] = set()
    for key, raw in raw_scopes.items():
        if not isinstance(key, str) or not key.strip():
            raise CheckpointRefusalError(
                code,
                "panel_read_scopes keys must be non-empty strings.",
                status_code=status_code,
                category="validation",
            )
        if not isinstance(raw, dict):
            raise CheckpointRefusalError(
                code,
                f"Panel read scope {key!r} must be an object.",
                status_code=status_code,
                category="validation",
            )
        raw_sk = raw.get("state_key")
        if raw_sk is not None and (not isinstance(raw_sk, str) or not raw_sk.strip()):
            raise CheckpointRefusalError(
                code,
                f"Panel read scope {key!r} has an invalid state_key.",
                status_code=status_code,
                category="validation",
            )
        state_key = str(raw_sk or key)
        if state_key in seen_canonical_state_keys:
            raise CheckpointRefusalError(
                code,
                f"Duplicate canonical panel state_key {state_key!r} in panel_read_scopes.",
                status_code=status_code,
                category="validation",
            )
        seen_canonical_state_keys.add(state_key)
        raw_did = raw.get("dataset_id")
        if raw_did is not None and (not isinstance(raw_did, str) or not raw_did.strip()):
            raise CheckpointRefusalError(
                code,
                f"Panel read scope {key!r} has an invalid dataset_id.",
                status_code=status_code,
                category="validation",
            )
        dataset_id = str(raw_did or state_key)
        if dataset_id not in declared_ds_ids:
            raise CheckpointRefusalError(
                code,
                f"Panel read scope {key!r} references undeclared dataset {dataset_id!r}.",
                status_code=status_code,
                category="validation",
            )
        for str_opt in ("panel_id", "genome", "chrom", "strand", "lift_hap", "sample_seed", "source_digest", "working_set_digest"):
            if str_opt in raw and raw[str_opt] is not None and not isinstance(raw[str_opt], str):
                raise CheckpointRefusalError(
                    code,
                    f"Panel read scope {key!r} field {str_opt!r} must be a string.",
                    status_code=status_code,
                    category="validation",
                )
        if "display_mode" in raw and raw["display_mode"] is not None:
            dm = raw["display_mode"]
            if not isinstance(dm, str) or dm not in ("all", "sample"):
                raise CheckpointRefusalError(
                    code,
                    f"Panel read scope {key!r} field 'display_mode' must be 'all' or 'sample'.",
                    status_code=status_code,
                    category="validation",
                )
        for cap_key in ("downsample_count", "all_reads_display_cap"):
            if cap_key in raw and raw[cap_key] is not None:
                if not _is_int(raw[cap_key]) or raw[cap_key] < 0:
                    raise CheckpointRefusalError(
                        code,
                        f"Panel read scope {key!r} field {cap_key!r} must be a non-negative integer.",
                        status_code=status_code,
                        category="validation",
                    )
        for coord_key in ("start", "end"):
            if coord_key in raw and raw[coord_key] is not None:
                if not _is_int(raw[coord_key]):
                    raise CheckpointRefusalError(
                        code,
                        f"Panel read scope {key!r} field {coord_key!r} must be an integer.",
                        status_code=status_code,
                        category="validation",
                    )
            else:
                vp_val = vp.get(coord_key, 0)
                if vp_val is not None and not _is_int(vp_val):
                    raise CheckpointRefusalError(
                        code,
                        f"Viewport field {coord_key!r} must be an integer.",
                        status_code=status_code,
                        category="validation",
                    )
        if "read_policy" in raw and raw["read_policy"] is not None and not isinstance(raw["read_policy"], dict):
            raise CheckpointRefusalError(
                code,
                f"Panel read scope {key!r} field 'read_policy' must be an object.",
                status_code=status_code,
                category="validation",
            )
        for list_field in ("included_ids", "excluded_ids", "split_membership", "displayed_ids"):
            if list_field in raw and raw[list_field] is not None:
                val = raw[list_field]
                if not isinstance(val, list) or any(not isinstance(r, str) for r in val):
                    raise CheckpointRefusalError(
                        code,
                        f"Panel read scope {key!r} field {list_field!r} must be null or a list of strings.",
                        status_code=status_code,
                        category="validation",
                    )


def normalize_panel_read_scopes(
    raw_scopes: Optional[dict[str, Any]],
    session: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    """Validate and normalize per-panel displayed read scopes, preserving exact read order and empty vs unrestricted."""
    if raw_scopes is None:
        return {}
    validate_panel_read_scopes(raw_scopes, session)
    datasets_by_id = {
        str(d.get("id")): d
        for d in (session.get("datasets") if isinstance(session.get("datasets"), list) else [])
        if isinstance(d, dict) and d.get("id")
    }
    read_pools = session.get("read_pools") if isinstance(session.get("read_pools"), dict) else {}
    vp = session.get("viewport") if isinstance(session.get("viewport"), dict) else {}
    decl_map = _panel_declared_identities(session.get("frontend"))
    out: dict[str, dict[str, Any]] = {}
    for key, raw in raw_scopes.items():
        state_key = str(raw.get("state_key") or key)
        dataset_id = str(raw.get("dataset_id") or state_key)
        ds_entry = datasets_by_id.get(dataset_id)
        source_digest = str(raw.get("source_digest") or (
            dataset_source_digest(ds_entry, read_pools) if ds_entry else ""
        ))

        # Preserve distinction between unrestricted (None) and explicitly empty ([]).
        raw_included = raw.get("included_ids")
        included_ids: Optional[list[str]] = (
            [str(r) for r in raw_included] if isinstance(raw_included, list) else None
        )
        raw_excluded = raw.get("excluded_ids")
        excluded_ids = sorted({str(r) for r in raw_excluded}) if isinstance(raw_excluded, list) else []

        raw_split = raw.get("split_membership")
        split_membership: Optional[list[str]] = (
            [str(r) for r in raw_split] if isinstance(raw_split, list) else None
        )

        raw_displayed = raw.get("displayed_ids")
        displayed_ids: Optional[list[str]] = (
            [str(r) for r in raw_displayed] if isinstance(raw_displayed, list) else None
        )
        displayed_digest = (
            compute_displayed_digest(displayed_ids) if displayed_ids is not None else None
        )
        displayed_set_digest = (
            compute_working_set_digest(displayed_ids) if displayed_ids is not None else None
        )

        working_digest = raw.get("working_set_digest")
        if working_digest is None and included_ids is not None:
            working_digest = compute_working_set_digest(included_ids)

        raw_start = raw.get("start")
        raw_end = raw.get("end")
        vp_start = vp.get("start", 0)
        vp_end = vp.get("end", 0)
        # Preserve explicit panel_id (so swapped/conflicting IDs are caught by validate_panel_scope_identities);
        # when omitted, default to the declared panel's id for state_key before falling back to state_key (R16-H10).
        explicit_pid = raw.get("panel_id")
        if explicit_pid is not None and str(explicit_pid).strip():
            resolved_pid = str(explicit_pid)
        elif state_key in decl_map and decl_map[state_key][0]:
            resolved_pid = str(decl_map[state_key][0])
        else:
            resolved_pid = state_key
        out[state_key] = {
            "panel_id": resolved_pid,
            "state_key": state_key,
            "dataset_id": dataset_id,
            "source_digest": source_digest,
            "genome": raw.get("genome"),
            "chrom": str(raw.get("chrom") or vp.get("chrom") or ""),
            "start": int(raw_start if raw_start is not None else (vp_start if vp_start is not None else 0)),
            "end": int(raw_end if raw_end is not None else (vp_end if vp_end is not None else 0)),
            "strand": raw.get("strand"),
            "lift_hap": raw.get("lift_hap"),
            "read_policy": dict(raw.get("read_policy") or {}),
            "included_ids": included_ids,
            "excluded_ids": excluded_ids,
            "split_membership": split_membership,
            "displayed_ids": displayed_ids,
            "displayed_count": len(displayed_ids) if displayed_ids is not None else None,
            "displayed_digest": displayed_digest,
            "displayed_set_digest": displayed_set_digest,
            "working_set_digest": str(working_digest) if working_digest else None,
            "sample_seed": str(raw.get("sample_seed") or ""),
            "display_mode": "all" if raw.get("display_mode") == "all" else "sample",
            "downsample_count": raw.get("downsample_count"),
            "all_reads_display_cap": raw.get("all_reads_display_cap"),
        }
    return out


def decode_thumbnail_data_url(data_url: Optional[str]) -> Optional[tuple[bytes, str, str]]:
    """Validate and decode a small preview data URL -> ``(raw_bytes, mime_type, ext)``.

    Only WebP, PNG, and JPEG data URLs within ``MAX_THUMBNAIL_BYTES`` with matching
    file signatures are accepted; arbitrary payloads/SVG/HTML are rejected.
    """
    if not data_url:
        return None
    if not isinstance(data_url, str):
        raise CheckpointRefusalError(
            "invalid_thumbnail",
            "Checkpoint thumbnail must be a valid image data URL.",
            status_code=400,
        )
    m = _THUMBNAIL_DATA_URL_RE.match(data_url.strip())
    if not m:
        raise CheckpointRefusalError(
            "invalid_thumbnail",
            "Checkpoint thumbnail must be a base64-encoded WebP, PNG, or JPEG data URL.",
            status_code=400,
        )
    mime = m.group(1)
    try:
        raw = base64.b64decode(m.group(2), validate=True)
    except Exception as exc:
        raise CheckpointRefusalError(
            "invalid_thumbnail",
            f"Checkpoint thumbnail base64 payload is invalid: {exc}",
            status_code=400,
        ) from exc
    if not raw or len(raw) > MAX_THUMBNAIL_BYTES:
        raise CheckpointRefusalError(
            "invalid_thumbnail",
            f"Checkpoint thumbnail exceeds the {MAX_THUMBNAIL_BYTES // 1024} KiB size limit.",
            status_code=400,
        )
    if mime == "image/webp" and not (len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"):
        raise CheckpointRefusalError("invalid_thumbnail", "Thumbnail bytes do not match WebP format.", status_code=400)
    if mime == "image/png" and not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise CheckpointRefusalError("invalid_thumbnail", "Thumbnail bytes do not match PNG format.", status_code=400)
    if mime == "image/jpeg" and not raw.startswith(b"\xff\xd8\xff"):
        raise CheckpointRefusalError("invalid_thumbnail", "Thumbnail bytes do not match JPEG format.", status_code=400)
    return raw, mime, _THUMBNAIL_EXT[mime]


def _short_digest(obj: Any) -> str:
    return sha256_hex(canonical_json_bytes(obj))[:16]


def _safe_int(value: Any, default: int = 0) -> int:
    """Safely coerce an integer-like value without raising HTTP 500 on malformed JSON (R8-M02)."""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value == value and abs(value) < 1e18 else default
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def frontend_has_protectable_work(frontend: Any) -> bool:
    """Canonical protectable-work predicate for frontend state (shared by empty-workspace check,
    checkpoint summaries, and durable crash-recovery startup offers) (R8-H07, R8-M15)."""
    if not isinstance(frontend, dict) or not frontend:
        return False
    for list_key in (
        "panels",
        "selectedFeatures",
        "selectedPeaks",
        "footprintGroups",
        "catalog",
        "savedTracks",
        "captureRegions",
        "pinnedReadIds",
    ):
        val = frontend.get(list_key)
        if isinstance(val, list) and len(val) > 0:
            return True
    hub = frontend.get("featureHub")
    if isinstance(hub, dict):
        for hk in ("scans", "anchors", "selected", "assocRuns", "pinned"):
            hv = hub.get(hk)
            if isinstance(hv, (list, dict)) and len(hv) > 0:
                return True
        for hk in ("overlay", "find"):
            hv = hub.get(hk)
            if isinstance(hv, dict) and len(hv) > 0:
                return True
    if isinstance(frontend.get("hubScans"), list) and len(frontend["hubScans"]) > 0:
        return True
    gallery = frontend.get("plotsGallery")
    if isinstance(gallery, dict):
        for gk in ("entries", "items", "states"):
            gv = gallery.get(gk)
            if isinstance(gv, (list, dict)) and len(gv) > 0:
                return True
    composites = frontend.get("compositeTracks")
    if isinstance(composites, list):
        for comp in composites:
            if isinstance(comp, dict) and comp.get("id") != "__default_metaprofile__" and not comp.get("isDefault"):
                return True
    ca = frontend.get("clusterAssignments")
    if isinstance(ca, dict) and any(isinstance(v, dict) and len(v) > 0 for v in ca.values()):
        return True
    raw_filtered = frontend.get("filteredReadIds")
    if isinstance(raw_filtered, dict) and any(isinstance(v, list) for v in raw_filtered.values()):
        return True
    raw_excluded = frontend.get("excludedReadIds")
    if isinstance(raw_excluded, dict) and any(isinstance(v, list) and len(v) > 0 for v in raw_excluded.values()):
        return True
    return False


PORTABLE_ANNOTATION_SETTING_KEYS = frozenset({
    "annotationFiles",
    "enabledAnnotationTypes",
    "annotationThresholds",
    "annotationColors",
    "annotationOpacityMin",
    "annotationOpacityMax",
})


VALID_CAPTURE_MODES = frozenset({"browser", "headless", "live_state"})


def _is_valid_capture_mode(val: Any) -> bool:
    """Safe string-guarded capture_mode check (never raises TypeError on unhashable list/dict, R16-L01)."""
    return isinstance(val, str) and val in VALID_CAPTURE_MODES


def capture_mode_requires_displayed_scope(
    cap_mode: Any,
    session: dict[str, Any],
    panel_read_scopes: Any = None,
) -> bool:
    """Canonical displayed-read scope requirement shared across capture, recovery, preflight, and v3 import (R15-H01)."""
    if not isinstance(cap_mode, str) or not session.get("datasets"):
        return False
    if cap_mode == "browser":
        return True
    if cap_mode == "live_state":
        fe = session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
        has_panels = isinstance(fe.get("panels"), list) and len(fe["panels"]) > 0
        has_scopes = isinstance(panel_read_scopes, dict) and len(panel_read_scopes) > 0
        return has_panels or has_scopes
    return False


def _compute_refill_model_space_py(frontend: dict[str, Any]) -> Optional[str]:
    """Exact Python mirror of ``FE/features/clusterRefill/useClusterRefill.ts::refillModelSpace`` (R18-H04)."""
    label_space = frontend.get("clusterModelLabelSpace")
    if label_space is not None:
        return str(label_space)
    ca_map = frontend.get("clusterAssignments") if isinstance(frontend.get("clusterAssignments"), dict) else {}
    ls_map = frontend.get("clusterLabelSpace") if isinstance(frontend.get("clusterLabelSpace"), dict) else {}
    panels = frontend.get("panels") if isinstance(frontend.get("panels"), list) else []
    keys = [
        str(p.get("stateKey") or p.get("datasetId"))
        for p in panels
        if isinstance(p, dict) and p.get("contentType", "dataset") == "dataset" and p.get("datasetId")
    ]
    if not keys:
        keys = list(ca_map.keys())
    counts: dict[str, int] = {}
    order_seen: list[str] = []
    for k in keys:
        am = ca_map.get(k)
        if not isinstance(am, dict) or not am:
            continue
        raw_sp = ls_map.get(k)
        sp = str(raw_sp) if raw_sp is not None else "default"
        if sp not in counts:
            order_seen.append(sp)
        counts[sp] = counts.get(sp, 0) + 1
    best_sp: Optional[str] = None
    for sp in order_seen:
        if best_sp is None or counts[sp] > counts[best_sp]:
            best_sp = sp
    return best_sp


def _ecmascript_number_str(val: Any) -> str:
    """Exact mirror of ECMAScript ``Number::toString(x, 10)`` / ``JSON.stringify(x)`` (ECMA-262 §6.1.6.1.20, R20-M04)."""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int) and abs(val) < (1 << 53):
        return str(val)
    f = float(val)
    if not math.isfinite(f):
        return "null"
    if f == 0.0:
        return "0"
    if f < 0.0:
        return "-" + _ecmascript_number_str(-f)
    r = repr(f)
    if "e" in r or "E" in r:
        mant, exp_s = r.lower().split("e", 1)
        e = int(exp_s)
        digits = mant.replace(".", "").rstrip("0")
        n = e + 1
    elif "." in r:
        ip, fp = r.split(".", 1)
        if ip != "0":
            digits = (ip + fp).rstrip("0")
            n = len(ip)
        else:
            z = len(fp) - len(fp.lstrip("0"))
            digits = fp[z:].rstrip("0")
            n = -z
    else:
        digits = r.rstrip("0")
        n = len(r)
    k = len(digits)
    if k <= n <= 21:
        return digits + ("0" * (n - k))
    if 0 < n <= 21:
        return digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return "0." + ("0" * (-n)) + digits
    exp = n - 1
    sign = "+" if exp >= 0 else "-"
    if k == 1:
        return f"{digits}e{sign}{abs(exp)}"
    return f"{digits[0]}.{digits[1:]}e{sign}{abs(exp)}"


def _utf16_code_units(text: str) -> tuple[int, ...]:
    """Return ECMAScript UTF-16 code units matching ``text.charCodeAt(i)`` (R20-M04)."""
    import struct as _struct
    encoded = text.encode("utf-16-le")
    return _struct.unpack(f"<{len(encoded) // 2}H", encoded)


def _js_canonical_json(val: Any) -> str:
    """Exact Python mirror of ``refillPersistence.ts::canonicalJson`` with ECMAScript number formatting
    and UTF-16 code-unit key sorting (R20-M04)."""
    import json as _j
    if val is None or isinstance(val, (bool, str)):
        return _j.dumps(val, ensure_ascii=False)
    if isinstance(val, (int, float)):
        return _ecmascript_number_str(val)
    if isinstance(val, list):
        return "[" + ",".join(_js_canonical_json(v) for v in val) + "]"
    if isinstance(val, dict):
        ks = sorted((str(k) for k in val.keys()), key=lambda s: s.encode("utf-16-be"))
        return "{" + ",".join(f"{_j.dumps(k, ensure_ascii=False)}:{_js_canonical_json(val[k])}" for k in ks) + "}"
    return _j.dumps(val, ensure_ascii=False)


def _compute_cluster_model_digest_py(frontend: dict[str, Any]) -> str:
    """Exact Python mirror of ``FE/features/checkpoints/refillPersistence.ts::computeClusterModelDigest`` (R16-H06, R20-M04)."""
    def _stable_hash(text: str) -> str:
        h1 = 0x811C9DC5
        h2 = 0x9E3779B9
        for ch in _utf16_code_units(text):
            h1 = ((h1 ^ ch) * 0x01000193) & 0xFFFFFFFF
            h2 = ((h2 ^ ch) * 0x85EBCA6B) & 0xFFFFFFFF
        return f"{h1:08x}{h2:08x}"

    patterns = frontend.get("clusterPatterns") if isinstance(frontend.get("clusterPatterns"), dict) else {}
    centroids = frontend.get("clusterCentroids") if isinstance(frontend.get("clusterCentroids"), dict) else {}
    use_centroids = len(patterns) == 0 and len(centroids) > 0
    label_space = _compute_refill_model_space_py(frontend)
    payload = {
        "kind": "centroids" if use_centroids else "patterns",
        "model": centroids if use_centroids else patterns,
        "peakWidths": frontend.get("clusterPeakWidths") if use_centroids else None,
        "peakRegions": frontend.get("clusterPeakRegions") if isinstance(frontend.get("clusterPeakRegions"), list) else [],
        "signature": frontend.get("clusterModelSignature"),
        "labelSpace": label_space,
        # Mirror clusterSlice.ts / historySlice.ts default: s.clusterMetricCohort ?? {}
        "metricCohort": frontend.get("clusterMetricCohort") if frontend.get("clusterMetricCohort") is not None else {},
    }
    return _stable_hash(_js_canonical_json(payload))


def _js_round(value: float) -> int:
    """Exact mirror of JS ``Math.round(x)`` (ties round toward +infinity)."""
    return int(math.floor(value + 0.5))


def _js_number_str(value: Any) -> str:
    """Exact mirror of JS ``String(Number(value))`` for finite numbers (R20-M04)."""
    return _ecmascript_number_str(value)


def _js_number_json(value: Any) -> Any:
    """Normalize whole-number floats to int so JSON matches JS ``JSON.stringify``."""
    f = float(value)
    if f == 0.0:
        return 0
    if f.is_integer():
        return int(f)
    return f


_LAYER_ALIASES_PY = {
    "tf_layer": "tf",
    "nuc_layer": "nuc",
    "nucleosome": "nuc",
    "nucleosomes": "nuc",
    "msp": "fire",
    "msp_layer": "fire",
    "methyl_m6a": "m6a",
    "methyl_m5c": "m5c",
}
_DEFAULT_COLORMAP_QUALITY_FILTERS_PY = (
    {"layer": "fire", "qualityName": "aq", "minValue": 230, "enabled": True},
)


def _normalize_annotation_layer_py(layer: Any) -> Optional[str]:
    if layer is None:
        return None
    raw = str(layer).strip()
    if not raw:
        return None
    lookup = raw.lower().replace("-", "_")
    if lookup in ("none", "null", "default", "all"):
        return None
    return _LAYER_ALIASES_PY.get(lookup, raw)


def _effective_quality_filters_py(frontend: dict[str, Any]) -> list[dict[str, Any]]:
    """Mirror ``migrateColormap(s.activeColormap).qualityFilters`` (FE stores/utils.ts & layerAliases.ts)."""
    cm = frontend.get("activeColormap")
    if not isinstance(cm, dict) or not isinstance(cm.get("rules"), list):
        raw_filters: Any = _DEFAULT_COLORMAP_QUALITY_FILTERS_PY
    else:
        qf = cm.get("qualityFilters")
        raw_filters = qf if isinstance(qf, list) else _DEFAULT_COLORMAP_QUALITY_FILTERS_PY
    out: list[dict[str, Any]] = []
    for f in raw_filters:
        if not isinstance(f, dict):
            continue
        raw_layer = "*" if f.get("layer") is None else str(f.get("layer")).strip()
        layer = "*" if raw_layer == "*" else (_normalize_annotation_layer_py(raw_layer) or "*")
        out.append({**f, "layer": layer})
    return out


def _compute_shown_quality_key_py(frontend: dict[str, Any]) -> str:
    """Exact Python mirror of ``FE/hooks/useQualityFilterSync.ts::shownQualityKey`` (R17-H06, R20-M04)."""
    items = []
    for f in _effective_quality_filters_py(frontend):
        mv = f.get("minValue")
        if f.get("enabled") is True and isinstance(mv, (int, float)) and not isinstance(mv, bool) and math.isfinite(mv) and float(mv) > 0:
            layer_json = json.dumps(f.get("layer"), ensure_ascii=False)
            qname_json = json.dumps(f.get("qualityName"), ensure_ascii=False)
            mv_json = _ecmascript_number_str(mv)
            items.append(f'{{"layer":{layer_json},"quality_name":{qname_json},"min_value":{mv_json}}}')
    return "[" + ",".join(items) + "]"


def _compute_read_policy_key_py(frontend: dict[str, Any], *, has_signal_tags: bool) -> str:
    """Exact Python mirror of ``FE/utils/readPolicyKey.ts::readPolicyKeyOf`` (R17-H06)."""
    mf_raw = frontend.get("minFootprints")
    if isinstance(mf_raw, (int, float)) and not isinstance(mf_raw, bool) and math.isfinite(mf_raw):
        min_fp = _js_round(float(mf_raw))
    else:
        min_fp = 5

    mfq_raw = frontend.get("minFpQuality")
    if isinstance(mfq_raw, (int, float)) and not isinstance(mfq_raw, bool) and math.isfinite(mfq_raw):
        min_fpq = max(0, _js_round(float(mfq_raw)))
    else:
        min_fpq = 0

    spanning = 1 if frontend.get("spanningOnly") else 0
    show_dup = 1 if frontend.get("showDuplicateReads") else 0
    show_qcf = 1 if frontend.get("showQcFailReads") else 0

    sf = frontend.get("signalFilters")
    if has_signal_tags and isinstance(sf, dict):
        sig_str = "".join(
            "1" if sf.get(k) is True else "0"
            for k in ("hideBackground", "excludeUnscored", "requireDetectable", "requireStructure")
        )
    else:
        sig_str = "0000"

    q_parts = []
    for f in _effective_quality_filters_py(frontend):
        mv = f.get("minValue")
        qname = f.get("qualityName")
        if (
            f.get("enabled") is not False
            and isinstance(mv, (int, float))
            and not isinstance(mv, bool)
            and math.isfinite(mv)
            and float(mv) > 0
            and isinstance(qname, str)
            and qname
        ):
            layer = f.get("layer") if f.get("layer") is not None else "*"
            q_parts.append(f"{layer}:{qname}:{_js_number_str(mv)}")

    if frontend.get("hideTerminalGaps") is False:
        max_gap = 0
    else:
        t_raw = frontend.get("terminalGapThreshold")
        if isinstance(t_raw, (int, float)) and not isinstance(t_raw, bool) and math.isfinite(t_raw):
            max_gap = max(0, _js_round(float(t_raw)))
        else:
            max_gap = 500

    parts = [
        str(min_fp),
        str(min_fpq),
        str(spanning),
        str(show_dup),
        str(show_qcf),
        sig_str,
        ";".join(q_parts),
    ]
    if max_gap != 500:
        parts.append(f"gap{max_gap}")
    return "|".join(parts)


_SEGMENT_SUFFIX_RE = re.compile(r"_\d+$")
_LIFT_IDENTITY_PREFIX = "lift-cohort:v1 "
_LIFT_RECORD_PREFIX = "lift-record:v1 "


def _record_key_py(read_id: Optional[str]) -> Optional[str]:
    """Mirror ``FE/utils/recordKeys.ts::recordKey``."""
    if not read_id:
        return None
    if not read_id.startswith(_LIFT_RECORD_PREFIX) and not read_id.startswith(_LIFT_IDENTITY_PREFIX):
        return None
    if read_id.startswith(_LIFT_RECORD_PREFIX):
        try:
            parts = json.loads(read_id[len(_LIFT_RECORD_PREFIX):])
        except Exception:
            return None
        ok = (
            isinstance(parts, list)
            and len(parts) == 3
            and isinstance(parts[0], str)
            and isinstance(parts[1], str)
            and parts[1] != ""
            and (parts[2] is None or isinstance(parts[2], str))
        )
        return read_id if ok and (_LIFT_RECORD_PREFIX + json.dumps(parts, separators=(",", ":"), ensure_ascii=True)) == read_id else None
    try:
        parts = json.loads(read_id[len(_LIFT_IDENTITY_PREFIX):])
    except Exception:
        return None
    if (
        not isinstance(parts, list)
        or len(parts) != 5
        or not isinstance(parts[0], str)
        or not isinstance(parts[1], str)
        or parts[1] == ""
        or not (parts[2] is None or isinstance(parts[2], str))
        or (_LIFT_IDENTITY_PREFIX + json.dumps(parts, separators=(",", ":"), ensure_ascii=True)) != read_id
    ):
        return None
    return _LIFT_RECORD_PREFIX + json.dumps(parts[:3], separators=(",", ":"), ensure_ascii=True)


def _qname_of_id_py(read_id: str) -> str:
    """Mirror ``FE/utils/recordKeys.ts::qnameOfId``."""
    if read_id.startswith(_LIFT_IDENTITY_PREFIX):
        try:
            parts = json.loads(read_id[len(_LIFT_IDENTITY_PREFIX):])
            if isinstance(parts, list) and len(parts) == 5 and isinstance(parts[1], str) and parts[1]:
                return parts[1]
        except Exception:
            pass
    elif read_id.startswith(_LIFT_RECORD_PREFIX):
        try:
            parts = json.loads(read_id[len(_LIFT_RECORD_PREFIX):])
            if isinstance(parts, list) and len(parts) == 3 and isinstance(parts[1], str) and parts[1]:
                return parts[1]
        except Exception:
            pass
    return read_id


def _compute_refill_scope_digest_py(
    frontend: dict[str, Any],
    state_key: str,
    dataset_id: str,
) -> str:
    """Exact Python mirror of ``scopeDigestOf(refillScope(s, key, hidden))`` (R17-H06)."""
    def _strip(rid: str) -> str:
        return _SEGMENT_SUFFIX_RE.sub("", rid)

    def _keys_of(rid: str) -> list[str]:
        ks = [rid]
        q = _qname_of_id_py(rid)
        if q != rid:
            ks.append(q)
        rk = _record_key_py(rid)
        if rk and rk != rid:
            ks.append(rk)
        return ks

    def _shown_by(id_set: set[str], expanded: set[str], rkeys: set[str], rid: str) -> bool:
        if rid in id_set:
            return True
        for k in _keys_of(rid):
            if k in expanded or _strip(k) in expanded:
                return True
        return _record_key_py(rid) == rid and rid in rkeys

    restrictions: list[set[str]] = []
    fmap = frontend.get("filteredReadIds")
    if isinstance(fmap, dict):
        flist = fmap.get(state_key)
        if isinstance(flist, list):
            restrictions.append(set(flist))
    jmap = frontend.get("jupyterReadFilter")
    if isinstance(jmap, dict):
        jlist = jmap.get(dataset_id)
        if isinstance(jlist, list) and len(jlist) > 0:
            restrictions.append(set(jlist))

    read_ids: Optional[list[str]] = None
    if restrictions:
        expanded_list = []
        rkeys_list = []
        candidates: set[str] = set()
        for rset in restrictions:
            candidates.update(rset)
            exp = set()
            rks = set()
            for rid in rset:
                exp.add(rid)
                exp.add(_strip(rid))
                rk = _record_key_py(rid)
                if rk:
                    rks.add(rk)
            expanded_list.append(exp)
            rkeys_list.append(rks)
        kept = [
            rid
            for rid in candidates
            if all(_shown_by(restrictions[i], expanded_list[i], rkeys_list[i], rid) for i in range(len(restrictions)))
        ]
        placed = {
            rk
            for rid in kept
            for rk in (_record_key_py(rid),)
            if rk and rk != rid
        }
        read_ids = [rid for rid in kept if not (_record_key_py(rid) == rid and rid in placed)]

    exclude_read_ids: list[str] = []
    emap = frontend.get("excludedReadIds")
    if isinstance(emap, dict):
        elist = emap.get(state_key)
        if isinstance(elist, list) and len(elist) > 0:
            exclude_read_ids = sorted(set(elist), key=lambda s: s.encode("utf-16-be"))

    h = 2166136261
    def _add(text: str) -> None:
        nonlocal h
        for ch in _utf16_code_units(text):
            h = ((h ^ ch) * 16777619) & 0xFFFFFFFF

    for rid in sorted(read_ids if read_ids is not None else ["*"], key=lambda s: s.encode("utf-16-be")):
        _add(rid + "\n")
    _add("|")
    for rid in exclude_read_ids:
        _add(rid + "\n")
    return f"{len(read_ids) if read_ids is not None else 'all'}:{len(exclude_read_ids)}:{h:x}"


def _panel_content_type_strict(panel: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    """Apply legacy ``'dataset'`` default ONLY when ``contentType`` is omitted; reject explicit
    ``null``, ``false``, empty/whitespace string, or non-string ``contentType`` values (R20-M05)."""
    if "contentType" not in panel:
        return "dataset", None
    raw_ct = panel["contentType"]
    if not isinstance(raw_ct, str) or not raw_ct.strip():
        return None, f"Malformed panel contentType: {raw_ct!r} (expected a non-empty string)."
    return raw_ct.strip(), None


def _panel_declared_identities(
    frontend_state: Optional[dict[str, Any]],
) -> dict[str, tuple[Optional[str], str]]:
    """Map dataset panel effective ``stateKey -> (panel_id, dataset_id)`` from ``frontend_state.panels``."""
    out: dict[str, tuple[Optional[str], str]] = {}
    fe = frontend_state if isinstance(frontend_state, dict) else {}
    panels = fe.get("panels")
    if isinstance(panels, list):
        for p in panels:
            if not isinstance(p, dict):
                continue
            ct, _ct_err = _panel_content_type_strict(p)
            if ct != "dataset":
                continue
            did = p.get("datasetId")
            if not isinstance(did, str) or not did.strip():
                continue
            raw_sk = p.get("stateKey")
            skey = str(raw_sk).strip() if (isinstance(raw_sk, str) and raw_sk.strip()) else did.strip()
            pid = p.get("id").strip() if isinstance(p.get("id"), str) and p.get("id").strip() else None
            out[skey] = (pid, did.strip())
    return out


def validate_panel_scope_identities(
    scopes: Any,
    session: dict[str, Any],
    frontend_state: Optional[dict[str, Any]],
    *,
    code: str = "corrupt_checkpoint",
    status_code: int = 409,
) -> None:
    """Verify embedded ``panel_id`` and ``dataset_id`` inside ``panel_read_scopes`` match declared panels (R16-H10, R17-H09, R18-H06)."""
    if not isinstance(scopes, dict) or not scopes:
        return
    fe = frontend_state if isinstance(frontend_state, dict) else (
        session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
    )
    raw_panels = fe.get("panels") if isinstance(fe.get("panels"), list) else []
    panels_declared = len(raw_panels) > 0
    decl_map = _panel_declared_identities(fe)
    non_ds_panel_ids = {
        p["id"].strip()
        for p in raw_panels
        if isinstance(p, dict)
        and p.get("contentType", "dataset") != "dataset"
        and isinstance(p.get("id"), str)
        and p["id"].strip()
    }
    session_ds_ids = {
        str(d.get("id"))
        for d in (session.get("datasets") or [])
        if isinstance(d, dict) and d.get("id")
    }
    seen_scope_panel_ids: dict[str, str] = {}
    for skey, sc in scopes.items():
        if not isinstance(sc, dict):
            continue
        sc_pid = sc.get("panel_id")
        if sc_pid is not None:
            if not isinstance(sc_pid, str) or not sc_pid.strip():
                raise CheckpointRefusalError(
                    code,
                    f"panel_read_scopes.{skey}.panel_id must be a non-empty string.",
                    status_code=status_code,
                )
            if sc_pid.strip() in non_ds_panel_ids:
                raise CheckpointRefusalError(
                    code,
                    f"panel_read_scopes.{skey}.panel_id ({sc_pid!r}) references a non-dataset panel.",
                    status_code=status_code,
                )
            prev_sk = seen_scope_panel_ids.get(sc_pid)
            if prev_sk is not None and prev_sk != skey:
                raise CheckpointRefusalError(
                    code,
                    f"panel_read_scopes assigns duplicate panel_id {sc_pid!r} to both {prev_sk!r} and {skey!r}.",
                    status_code=status_code,
                )
            seen_scope_panel_ids[sc_pid] = str(skey)
        if panels_declared:
            # R17-H09 / R18-H06: Whenever ANY panel declarations exist (even plot-only lists with zero
            # dataset panels!), EVERY supplied scope key MUST belong to a declared dataset panel!
            if str(skey) not in decl_map:
                raise CheckpointRefusalError(
                    code,
                    f"panel_read_scopes contains undeclared panel key {skey!r} not present in declared dataset panels.",
                    status_code=status_code,
                )
            decl_pid, decl_did = decl_map[str(skey)]
            if str(sc.get("dataset_id") or "") != decl_did:
                raise CheckpointRefusalError(
                    code,
                    f"panel_read_scopes.{skey}.dataset_id ({sc.get('dataset_id')!r}) conflicts with declared dataset {decl_did!r}.",
                    status_code=status_code,
                )
            if sc_pid is not None and decl_pid is not None and sc_pid != decl_pid:
                raise CheckpointRefusalError(
                    code,
                    f"panel_read_scopes.{skey}.panel_id ({sc_pid!r}) conflicts with declared panel id {decl_pid!r}.",
                    status_code=status_code,
                )
        elif session_ds_ids and str(sc.get("dataset_id") or "") not in session_ds_ids:
            raise CheckpointRefusalError(
                code,
                f"panel_read_scopes.{skey}.dataset_id ({sc.get('dataset_id')!r}) references undeclared dataset.",
                status_code=status_code,
            )
    # Reject cross-namespace collisions where one scope's panel_id equals another scope's stateKey!
    for sc_pid, owner_sk in seen_scope_panel_ids.items():
        if sc_pid in scopes and sc_pid != owner_sk:
            raise CheckpointRefusalError(
                code,
                f"Ambiguous panel_read_scopes identifier {sc_pid!r}: matches both panel_id of {owner_sk!r} and stateKey {sc_pid!r}.",
                status_code=status_code,
            )


def required_visible_panel_targets(
    session: dict[str, Any],
    frontend_state: Optional[dict[str, Any]],
    *,
    strict: bool = False,
) -> list[tuple[str, str]]:
    """Derive the canonical list of visible dataset panel ``(stateKey, datasetId)`` targets (R11-H06, R14-H11, R15-H05).

    Shared across browser capture ACKs, capture/recovery refusals, and restore verification.
    Respects collapsed panels and ``fullViewPanelId``. When ``strict=True``, rejects dangling
    or malformed dataset panels, duplicate panel IDs, duplicate effective dataset stateKeys,
    and dangling ``fullViewPanelId`` values rather than silently dropping required panels!
    """
    session_ds_ids = {
        str(d.get("id"))
        for d in (session.get("datasets") or [])
        if isinstance(d, dict) and d.get("id")
    }
    fe = frontend_state if isinstance(frontend_state, dict) else {}
    panels = fe.get("panels")
    full_view_id = fe.get("fullViewPanelId")
    if full_view_id is not None:
        if not isinstance(full_view_id, str) or not full_view_id.strip():
            if strict:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Declared fullViewPanelId must be a non-empty string, got {full_view_id!r}.",
                    status_code=409,
                )
            full_view_id = None
    if isinstance(panels, list) and panels:
        targets: list[tuple[str, str]] = []
        seen_panel_ids: set[str] = set()
        seen_ds_keys: set[str] = set()
        for idx, p in enumerate(panels):
            if not isinstance(p, dict):
                if strict:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Declared panel at index {idx} must be an object.",
                        status_code=409,
                    )
                continue
            pid = p.get("id")
            if pid is not None:
                if not isinstance(pid, str) or not pid.strip():
                    if strict:
                        raise CheckpointRefusalError(
                            "corrupt_checkpoint",
                            f"Declared panel at index {idx} has invalid id {pid!r}.",
                            status_code=409,
                        )
                elif pid in seen_panel_ids:
                    if strict:
                        raise CheckpointRefusalError(
                            "corrupt_checkpoint",
                            f"Duplicate panel id {pid!r} at index {idx}.",
                            status_code=409,
                        )
                else:
                    seen_panel_ids.add(pid)
            ct, ct_err = _panel_content_type_strict(p)
            if ct_err is not None:
                if strict:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Declared panel at index {idx} has invalid contentType: {ct_err}",
                        status_code=409,
                    )
                continue
            if ct != "dataset":
                continue
            did = p.get("datasetId")
            if not isinstance(did, str) or not did.strip() or did not in session_ds_ids:
                if strict:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Declared dataset panel at index {idx} references dataset {did!r} not present in session datasets.",
                        status_code=409,
                    )
                continue
            raw_sk = p.get("stateKey")
            if raw_sk is not None and (not isinstance(raw_sk, str) or not raw_sk.strip()):
                if strict:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Declared dataset panel at index {idx} has invalid stateKey {raw_sk!r}.",
                        status_code=409,
                    )
                continue
            skey = str(raw_sk or did)
            if skey in seen_ds_keys:
                if strict:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Duplicate dataset panel stateKey {skey!r} across panels (panel index {idx}, dataset {did!r}).",
                        status_code=409,
                    )
                continue
            seen_ds_keys.add(skey)
            if p.get("collapsed"):
                continue
            if full_view_id and p.get("id") != full_view_id:
                continue
            targets.append((skey, str(did)))
        if full_view_id and full_view_id not in seen_panel_ids:
            if strict:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Declared fullViewPanelId {full_view_id!r} does not match any declared panel.",
                    status_code=409,
                )
        # R16-H10: Reject cross-namespace collisions where one panel's id equals a DIFFERENT panel's effective stateKey!
        if strict:
            panel_id_to_sk: dict[str, Optional[str]] = {}
            for p in panels:
                if not isinstance(p, dict):
                    continue
                pid = p.get("id")
                if isinstance(pid, str) and pid.strip():
                    sk = None
                    ct_p, _ = _panel_content_type_strict(p)
                    if ct_p == "dataset" and isinstance(p.get("datasetId"), str) and p["datasetId"].strip():
                        raw_sk = p.get("stateKey")
                        sk = str(raw_sk).strip() if (isinstance(raw_sk, str) and raw_sk.strip()) else p["datasetId"].strip()
                    panel_id_to_sk[pid.strip()] = sk
            for pid, own_sk in panel_id_to_sk.items():
                if pid in seen_ds_keys and pid != own_sk:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Ambiguous panel identifier {pid!r}: matches another panel's effective stateKey.",
                        status_code=409,
                    )
        return targets
    if full_view_id and strict:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Declared fullViewPanelId {full_view_id!r} does not match any declared panel.",
            status_code=409,
        )
    if not session_ds_ids:
        return []
    return [(did, did) for did in sorted(session_ds_ids)]


def validate_frontend_state_types(
    frontend: Any,
    *,
    check_gallery_completeness: bool = True,
    session_dataset_ids: Optional[set[str]] = None,
    session_viewport: Optional[dict[str, Any]] = None,
    datasets_have_signal_tags: Optional[bool] = None,
) -> Optional[str]:
    """Validate structured numeric/collection fields, annotationSettings allowlist, refill references,
    and Gallery integrity in untrusted frontend_state payloads (R8-M02, R9-H09, R9-M02, R10-H10, R11-H07, R11-H08, R11-M09)."""
    if frontend is None:
        return None
    if not isinstance(frontend, dict):
        return "Malformed frontend_state: expected an object"
    for list_key in (
        "panels",
        "selectedFeatures",
        "selectedPeaks",
        "footprintGroups",
        "catalog",
        "savedTracks",
        "captureRegions",
        "compositeTracks",
        "pinnedReadIds",
        "highlights",
        "cooccClusterSelections",
        "hubScans",
        "savedClusters",
    ):
        if list_key in frontend:
            # Explicit null on hydration list collections breaks store hydration (e.g. panels: null -> TypeError) (R10-H10).
            if not isinstance(frontend[list_key], list):
                return f"Malformed frontend_state.{list_key}: expected a list"
    # Validate element schemas of object-array collections consumed by history/hydration (R11-H08).
    for obj_list_key in (
        "panels",
        "footprintGroups",
        "catalog",
        "savedTracks",
        "captureRegions",
        "compositeTracks",
        "highlights",
        "cooccClusterSelections",
        "hubScans",
        "savedClusters",
    ):
        arr = frontend.get(obj_list_key)
        if isinstance(arr, list):
            for idx, item in enumerate(arr):
                if not isinstance(item, dict):
                    return f"Malformed frontend_state.{obj_list_key}[{idx}]: expected an object"
    if isinstance(frontend.get("cooccClusterSelections"), list):
        for idx, entry in enumerate(frontend["cooccClusterSelections"]):
            gids = entry.get("groupIds")
            if not isinstance(gids, list) or any(not isinstance(g, (str, int)) or isinstance(g, bool) for g in gids):
                return f"Malformed frontend_state.cooccClusterSelections[{idx}].groupIds: expected a list of group IDs"
    if isinstance(frontend.get("pinnedReadIds"), list):
        for idx, rid in enumerate(frontend["pinnedReadIds"]):
            if not isinstance(rid, str):
                return f"Malformed frontend_state.pinnedReadIds[{idx}]: expected a string"
    if isinstance(frontend.get("selectedPeaks"), list):
        for idx, pk in enumerate(frontend["selectedPeaks"]):
            if isinstance(pk, bool) or not isinstance(pk, int):
                return f"Malformed frontend_state.selectedPeaks[{idx}]: expected an integer"
    if "selectedDatasets" in frontend:
        sd = frontend["selectedDatasets"]
        if not isinstance(sd, list) or any(not isinstance(x, str) for x in sd):
            return "Malformed frontend_state.selectedDatasets: expected a list of strings"
    for dict_key in (
        "excludedReadIds",
        "filteredReadIds",
        "selectedReadIds",
        "readSortOrder",
        "readFilterSources",
        "jupyterReadFilter",
        "jupyterReadOrder",
        "clusterFocus",
        "selectedClusters",
        "clusterAssignments",
        "clusterOrder",
        "clusterNames",
        "clusterColors",
        "featureHub",
        "plotsGallery",
        "workspaceView",
        "annotationSettings",
    ):
        if dict_key in frontend and frontend[dict_key] is not None and not isinstance(frontend[dict_key], dict):
            return f"Malformed frontend_state.{dict_key}: expected an object"
    # Validate nested filter/selection/notebook record values against exact wire types (no silent lossy coercion, R12-H06, R13-H17).
    for str_list_map_key, allow_null in (
        ("filteredReadIds", True),
        ("selectedReadIds", False),
        ("excludedReadIds", False),
        ("readSortOrder", False),
        ("jupyterReadFilter", False),
        ("jupyterReadOrder", False),
    ):
        rmap = frontend.get(str_list_map_key)
        if isinstance(rmap, dict):
            for rk, rv in rmap.items():
                if rv is None and allow_null:
                    continue
                if not isinstance(rv, list) or any(not isinstance(item, str) for item in rv):
                    return (
                        f"Malformed frontend_state.{str_list_map_key}.{rk}: "
                        f"expected {'a list of strings or null' if allow_null else 'a list of strings'}"
                    )
    for int_list_map_key, allow_null in (
        ("clusterFocus", True),
        ("selectedClusters", False),
        ("clusterOrder", False),
    ):
        imap = frontend.get(int_list_map_key)
        if isinstance(imap, dict):
            for ik, iv in imap.items():
                if iv is None and allow_null:
                    continue
                if not isinstance(iv, list) or any(isinstance(item, bool) or not isinstance(item, int) for item in iv):
                    return (
                        f"Malformed frontend_state.{int_list_map_key}.{ik}: "
                        f"expected {'a list of integers or null' if allow_null else 'a list of integers'}"
                    )
    ca_map = frontend.get("clusterAssignments")
    if isinstance(ca_map, dict):
        for ck, cv in ca_map.items():
            if not isinstance(cv, dict):
                return f"Malformed frontend_state.clusterAssignments.{ck}: expected an object"
            for rid, cid in cv.items():
                if not isinstance(rid, str) or isinstance(cid, bool) or not isinstance(cid, int):
                    return f"Malformed frontend_state.clusterAssignments.{ck}[{rid!r}]: expected an integer cluster id"
    rfs_map = frontend.get("readFilterSources")
    if isinstance(rfs_map, dict):
        for fk, fv in rfs_map.items():
            if fv is not None and not isinstance(fv, (str, dict)):
                return f"Malformed frontend_state.readFilterSources.{fk}: expected a string, object, or null"
    # Restrict annotationSettings strictly to portable display fields so it can never overwrite
    # authoritative datasets, reference state, panels, or store control keys (R11-H08).
    ann_settings = frontend.get("annotationSettings")
    if isinstance(ann_settings, dict):
        disallowed = sorted(k for k in ann_settings.keys() if k not in PORTABLE_ANNOTATION_SETTING_KEYS)
        if disallowed:
            return (
                f"Malformed frontend_state.annotationSettings: unsupported field(s) {disallowed!r} "
                "cannot overwrite workspace state."
            )
    # Validate panel ID uniqueness, fullViewPanelId resolution, dataset refs, and stateKey uniqueness (R14-H11, R15-H05).
    panel_viewports_by_key: dict[str, dict[str, Any]] = {}
    if isinstance(frontend.get("panels"), list):
        seen_panel_ids: set[str] = set()
        seen_panel_skeys: set[str] = set()
        for idx, panel in enumerate(frontend["panels"]):
            if not isinstance(panel, dict):
                continue
            pid = panel.get("id")
            if pid is not None:
                if not isinstance(pid, str) or not pid.strip():
                    return f"Malformed frontend_state.panels[{idx}].id: expected a non-empty string"
                if pid in seen_panel_ids:
                    return f"Invalid frontend_state.panels[{idx}]: duplicate panel id {pid!r}."
                seen_panel_ids.add(pid)
            ct_p, ct_err = _panel_content_type_strict(panel)
            if ct_err is not None:
                return f"Malformed frontend_state.panels[{idx}].contentType: {ct_err}"
            if ct_p != "dataset":
                continue
            did = panel.get("datasetId")
            if session_dataset_ids is not None:
                if not isinstance(did, str) or not did.strip() or did not in session_dataset_ids:
                    return (
                        f"Invalid frontend_state.panels[{idx}]: dataset panel references dataset {did!r} "
                        "not present in session datasets."
                    )
            raw_sk = panel.get("stateKey")
            if raw_sk is not None and (not isinstance(raw_sk, str) or not raw_sk.strip()):
                return f"Malformed frontend_state.panels[{idx}].stateKey: expected a non-empty string"
            if isinstance(did, str) and did.strip():
                if isinstance(raw_sk, str) and raw_sk.strip():
                    eff_sk = raw_sk.strip()
                elif isinstance(panel.get("readSubset"), dict) and isinstance(pid, str) and pid.strip():
                    # Legacy 3.0.x feature-split panels share datasetId with their source and omit stateKey;
                    # their distinct panel id uniquely namespaces the split panel's read scope.
                    eff_sk = pid.strip()
                else:
                    eff_sk = did.strip()
                if eff_sk in seen_panel_skeys:
                    return (
                        f"Invalid frontend_state.panels[{idx}]: duplicate dataset panel stateKey {eff_sk!r} "
                        "cannot be unambiguously mapped to read scopes or clustering."
                    )
                seen_panel_skeys.add(eff_sk)
                if isinstance(panel.get("viewportOverride"), dict):
                    panel_viewports_by_key[eff_sk] = panel["viewportOverride"]
        fvid = frontend.get("fullViewPanelId")
        if fvid is not None:
            if not isinstance(fvid, str) or not fvid.strip() or fvid not in seen_panel_ids:
                return f"Invalid frontend_state.fullViewPanelId: {fvid!r} does not match any declared panel."
        # R16-H10: Reject cross-namespace collision where panel A's id equals panel B's effective stateKey!
        for idx, panel in enumerate(frontend["panels"]):
            if not isinstance(panel, dict):
                continue
            pid = panel.get("id")
            if isinstance(pid, str) and pid.strip():
                own_sk = None
                ct_p2, _ = _panel_content_type_strict(panel)
                if ct_p2 == "dataset" and isinstance(panel.get("datasetId"), str) and panel["datasetId"].strip():
                    raw_sk = panel.get("stateKey")
                    if isinstance(raw_sk, str) and raw_sk.strip():
                        own_sk = raw_sk.strip()
                    elif isinstance(panel.get("readSubset"), dict):
                        own_sk = pid.strip()
                    else:
                        own_sk = panel["datasetId"].strip()
                if pid.strip() in seen_panel_skeys and pid.strip() != own_sk:
                    return (
                        f"Invalid frontend_state.panels[{idx}]: panel id {pid.strip()!r} collides with "
                        "another panel's effective stateKey."
                    )
    elif frontend.get("fullViewPanelId") is not None:
        return f"Invalid frontend_state.fullViewPanelId: {frontend.get('fullViewPanelId')!r} has no declared panels."
    srefills = frontend.get("savedClusterRefills")
    if srefills is not None:
        if not isinstance(srefills, dict):
            return "Malformed frontend_state.savedClusterRefills: expected an object"
        # Map ONLY effective declared dataset panel stateKeys -> datasetId so dataset-ID aliases
        # cannot bypass validation when panels use custom stateKeys (R11-H07, R12-H05, R13-H16).
        declared_panel_map: Optional[dict[str, str]] = None
        if isinstance(frontend.get("panels"), list) and len(frontend["panels"]) > 0:
            declared_panel_map = {}
            for p in frontend["panels"]:
                if isinstance(p, dict) and _panel_content_type_strict(p)[0] == "dataset":
                    did = p.get("datasetId")
                    raw_sk = p.get("stateKey")
                    pid = p.get("id")
                    if isinstance(raw_sk, str) and raw_sk.strip():
                        sk = raw_sk.strip()
                    elif isinstance(p.get("readSubset"), dict) and isinstance(pid, str) and pid.strip():
                        sk = pid.strip()
                    else:
                        sk = did
                    if isinstance(did, str) and did and isinstance(sk, str) and sk:
                        declared_panel_map[sk] = did
        base_ca_map = frontend.get("clusterAssignments") if isinstance(frontend.get("clusterAssignments"), dict) else {}
        for fk, rf in srefills.items():
            if not isinstance(rf, dict):
                return f"Malformed frontend_state.savedClusterRefills.{fk}: expected an object"
            if "added" in rf and rf["added"] is not None:
                av = rf["added"]
                if isinstance(av, bool) or not isinstance(av, int) or av < 0:
                    return f"Malformed frontend_state.savedClusterRefills.{fk}.added: expected a non-negative integer"
            if "total" in rf and rf["total"] is not None:
                tv = rf["total"]
                if isinstance(tv, bool) or not isinstance(tv, int) or tv < 0:
                    return f"Malformed frontend_state.savedClusterRefills.{fk}.total: expected a non-negative integer"
            if "maxDistance" in rf and rf["maxDistance"] is not None:
                mv = rf["maxDistance"]
                if isinstance(mv, bool) or not isinstance(mv, (int, float)) or not math.isfinite(mv):
                    return f"Malformed frontend_state.savedClusterRefills.{fk}.maxDistance: expected a finite number"
            if "workingReadIds" in rf and rf["workingReadIds"] is not None:
                wids = rf["workingReadIds"]
                if not isinstance(wids, list) or any(not isinstance(r, str) or not r for r in wids):
                    return f"Malformed frontend_state.savedClusterRefills.{fk}.workingReadIds: expected a list of non-empty strings"
            if "addedAssignments" in rf and rf["addedAssignments"] is not None:
                aa = rf["addedAssignments"]
                if not isinstance(aa, dict):
                    return f"Malformed frontend_state.savedClusterRefills.{fk}.addedAssignments: expected an object"
                for arid, acl in aa.items():
                    if not isinstance(arid, str) or not arid or isinstance(acl, bool) or not isinstance(acl, int):
                        return f"Malformed frontend_state.savedClusterRefills.{fk}.addedAssignments[{arid!r}]: expected an integer cluster id"
            if "counts" in rf and rf["counts"] is not None:
                cnts = rf["counts"]
                if not isinstance(cnts, dict):
                    return f"Malformed frontend_state.savedClusterRefills.{fk}.counts: expected an object"
                for ck, cv in cnts.items():
                    if not isinstance(ck, str) or isinstance(cv, bool) or not isinstance(cv, int) or cv < 0:
                        return f"Malformed frontend_state.savedClusterRefills.{fk}.counts[{ck!r}]: expected a non-negative integer"
            # Reject impossible panel/dataset refs AND incomplete refill prerequisites/membership BEFORE activation (R11-H07, R12-H05, R14-H12).
            if session_dataset_ids is not None:
                ref_ds = rf.get("datasetId")
                if not isinstance(ref_ds, str) or not ref_ds.strip() or ref_ds not in session_dataset_ids:
                    return (
                        f"Invalid frontend_state.savedClusterRefills.{fk}: references dataset {ref_ds!r} "
                        "not present in session datasets."
                    )
                if declared_panel_map is not None:
                    if fk not in declared_panel_map or declared_panel_map[fk] != ref_ds:
                        return (
                            f"Invalid frontend_state.savedClusterRefills.{fk}: references panel key {fk!r} "
                            f"not matching dataset {ref_ds!r} in declared dataset panels."
                        )
                elif fk != ref_ds:
                    return (
                        f"Invalid frontend_state.savedClusterRefills.{fk}: references unknown panel key {fk!r} "
                        f"not present in session datasets (expected {ref_ds!r})."
                    )
            # Complete refill prerequisites & exact working-set membership check (R14-H12).
            if not isinstance(rf.get("chrom"), str) or not rf["chrom"].strip():
                return f"Incomplete frontend_state.savedClusterRefills.{fk}: missing required chrom."
            if (
                isinstance(rf.get("start"), bool) or not isinstance(rf.get("start"), (int, float)) or not math.isfinite(rf["start"])
                or isinstance(rf.get("end"), bool) or not isinstance(rf.get("end"), (int, float)) or not math.isfinite(rf["end"])
                or float(rf["start"]) > float(rf["end"])
            ):
                return f"Incomplete frontend_state.savedClusterRefills.{fk}: missing or invalid start/end viewport coordinates."
            wids = rf.get("workingReadIds")
            # R16-H05: Allow explicitly empty completed cohorts (workingReadIds=[], total=0, added=0, addedAssignments={})!
            if not isinstance(wids, list) or any(not isinstance(x, str) or not x for x in wids):
                return f"Incomplete frontend_state.savedClusterRefills.{fk}: missing valid workingReadIds list."
            if len(set(wids)) != len(wids):
                return f"Invalid frontend_state.savedClusterRefills.{fk}: workingReadIds contains duplicate read IDs."
            if not isinstance(rf.get("addedAssignments"), dict):
                return f"Incomplete frontend_state.savedClusterRefills.{fk}: missing required addedAssignments map."
            if not bool(frontend.get("clusterRefill")):
                return f"Incomplete frontend_state.savedClusterRefills.{fk}: clusterRefill must be enabled."
            # Frontend refill hydration requires active clusterFocus hiding at least one cluster and compatible viewport (R15-H06).
            cf_map = frontend.get("clusterFocus") if isinstance(frontend.get("clusterFocus"), dict) else {}
            cf_for_key = cf_map.get(fk)
            if not isinstance(cf_for_key, list) or len(cf_for_key) == 0:
                return (
                    f"Incomplete frontend_state.savedClusterRefills.{fk}: missing non-empty clusterFocus "
                    f"for panel {fk!r} (required for cluster refill)."
                )
            # R16-H06: Validate model prerequisites & deterministic modelDigest BEFORE activation!
            patterns = frontend.get("clusterPatterns") if isinstance(frontend.get("clusterPatterns"), dict) else {}
            centroids = frontend.get("clusterCentroids") if isinstance(frontend.get("clusterCentroids"), dict) else {}
            peak_regions = frontend.get("clusterPeakRegions") if isinstance(frontend.get("clusterPeakRegions"), list) else []
            has_model = (len(patterns) > 0 or len(centroids) > 0) and len(peak_regions) > 0
            if not has_model:
                return (
                    f"Incomplete frontend_state.savedClusterRefills.{fk}: missing cluster model "
                    "(clusterPatterns/clusterCentroids and clusterPeakRegions) required for refill reconstruction."
                )
            if rf.get("modelDigest") is not None:
                if not isinstance(rf["modelDigest"], str) or not rf["modelDigest"].strip():
                    return f"Malformed frontend_state.savedClusterRefills.{fk}: invalid modelDigest."
                expected_md = _compute_cluster_model_digest_py(frontend)
                if rf["modelDigest"] != expected_md:
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: modelDigest {rf['modelDigest']!r} "
                        f"does not match saved cluster model ({expected_md!r})."
                    )
            # R17-H05: Compare clusterFeatureRulesJson using canonical parsed JSON so key-order differences
            # introduced by canonical checkpoint persistence (sort_keys=True) NEVER break valid refills!
            if rf.get("clusterFeatureRulesJson") is not None:
                if not isinstance(rf["clusterFeatureRulesJson"], str):
                    return f"Malformed frontend_state.savedClusterRefills.{fk}: clusterFeatureRulesJson must be a JSON string."
                try:
                    parsed_rf_rules = json.loads(rf["clusterFeatureRulesJson"])
                except Exception:
                    return f"Malformed frontend_state.savedClusterRefills.{fk}: clusterFeatureRulesJson is not valid JSON."
                if not isinstance(parsed_rf_rules, list):
                    return f"Malformed frontend_state.savedClusterRefills.{fk}: clusterFeatureRulesJson must decode to a list."
                cur_rules = frontend.get("clusterFeatureRules") if "clusterFeatureRules" in frontend else []
                if cur_rules is None:
                    cur_rules = []
                if canonical_json_bytes(parsed_rf_rules) != canonical_json_bytes(cur_rules):
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: clusterFeatureRulesJson "
                        "does not match saved clusterFeatureRules."
                    )
            # R17-H06: Validate scopeDigest, readPolicyKey, qualityFiltersKey, and refill panel eligibility
            # strictly BEFORE destructive checkpoint/v3 activation!
            if isinstance(frontend.get("panels"), list):
                for _p in frontend["panels"]:
                    if isinstance(_p, dict) and _panel_content_type_strict(_p)[0] == "dataset" and (_p.get("stateKey") or _p.get("datasetId")) == fk:
                        if _p.get("viewportOverride") or _p.get("genome") or _p.get("strand") or _p.get("readSubset") or _p.get("liftHap"):
                            return (
                                f"Inconsistent frontend_state.savedClusterRefills.{fk}: panel {fk!r} has "
                                "panel-specific viewport/genome/strand/readSubset/liftHap and is not refill-eligible."
                            )
                        break
            if isinstance(frontend.get("clusterModelFitKeys"), list) and fk not in frontend["clusterModelFitKeys"]:
                return (
                    f"Inconsistent frontend_state.savedClusterRefills.{fk}: panel {fk!r} is not in clusterModelFitKeys."
                )
            # R19-H07: Require a non-empty string clusterModelSignature UNCONDITIONALLY for every
            # exact saved refill, matching useClusterRefill.ts:75 eligibility!
            model_sig = frontend.get("clusterModelSignature")
            if not isinstance(model_sig, str) or not model_sig:
                return (
                    f"Incomplete frontend_state.savedClusterRefills.{fk}: missing required clusterModelSignature (panel_not_refill_eligible)."
                )
            # R18-H04 / R19-H07: Mirror useClusterRefill.ts:86-87 label-space eligibility check exactly
            # using nullish-coalescing semantics (so "" is preserved and rejected against "default"!).
            _raw_model_space = _compute_refill_model_space_py(frontend)
            expected_model_space = "default" if _raw_model_space is None else _raw_model_space
            cls_map = frontend.get("clusterLabelSpace") if isinstance(frontend.get("clusterLabelSpace"), dict) else {}
            raw_panel_ls = cls_map.get(fk)
            if raw_panel_ls is None:
                panel_label_space = "default"
            elif isinstance(raw_panel_ls, str):
                panel_label_space = raw_panel_ls
            else:
                return (
                    f"Inconsistent frontend_state.savedClusterRefills.{fk}: malformed panel labelSpace {raw_panel_ls!r}."
                )
            if panel_label_space != expected_model_space:
                return (
                    f"Inconsistent frontend_state.savedClusterRefills.{fk}: panel labelSpace {panel_label_space!r} "
                    f"does not match model labelSpace {expected_model_space!r} (panel_not_refill_eligible)."
                )
            if rf.get("labelSpace") is not None and str(rf["labelSpace"]) != panel_label_space:
                return (
                    f"Inconsistent frontend_state.savedClusterRefills.{fk}: saved labelSpace {rf['labelSpace']!r} "
                    f"does not match panel labelSpace {panel_label_space!r}."
                )
            active_tn_id = frontend.get("activeClusterTreeNodeId")
            tn_map = frontend.get("clusterTreeNodes")
            if isinstance(active_tn_id, str) and active_tn_id and isinstance(tn_map, dict):
                tn = tn_map.get(active_tn_id)
                if isinstance(tn, dict) and tn.get("parentId") and not tn.get("refinement"):
                    tn_assigns = tn.get("assignments")
                    if isinstance(tn_assigns, dict) and fk in tn_assigns:
                        return (
                            f"Inconsistent frontend_state.savedClusterRefills.{fk}: panel {fk!r} is scoped "
                            "by a child cluster branch and is not refill-eligible."
                        )
            if any(isinstance(pk, dict) and pk.get("genome") for pk in peak_regions):
                return (
                    f"Inconsistent frontend_state.savedClusterRefills.{fk}: clusterPeakRegions targets another genome."
                )
            rf_chrom = str(rf["chrom"])
            rf_start = float(rf["start"])
            rf_end = float(rf["end"])
            if not any(
                isinstance(pk, dict)
                and (not pk.get("chrom") or str(pk.get("chrom")) == rf_chrom)
                and isinstance(pk.get("start"), (int, float))
                and isinstance(pk.get("end"), (int, float))
                and float(pk["start"]) < rf_end
                and float(pk["end"]) > rf_start
                for pk in peak_regions
            ):
                return (
                    f"Inconsistent frontend_state.savedClusterRefills.{fk}: no clusterPeakRegions overlap "
                    f"refill viewport {rf_chrom}:{rf['start']}-{rf['end']}."
                )
            if rf.get("scopeDigest") is not None:
                if not isinstance(rf["scopeDigest"], str) or not rf["scopeDigest"].strip():
                    return f"Malformed frontend_state.savedClusterRefills.{fk}: invalid scopeDigest."
                rf_ds_id = str(rf.get("datasetId") or (declared_panel_map.get(fk) if declared_panel_map else fk) or fk)
                expected_sd = _compute_refill_scope_digest_py(frontend, fk, rf_ds_id)
                if rf["scopeDigest"] != expected_sd:
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: scopeDigest {rf['scopeDigest']!r} "
                        f"does not match saved panel scope ({expected_sd!r})."
                    )
            if rf.get("qualityFiltersKey") is not None:
                if not isinstance(rf["qualityFiltersKey"], str) or not rf["qualityFiltersKey"].strip():
                    return f"Malformed frontend_state.savedClusterRefills.{fk}: invalid qualityFiltersKey."
                expected_qfk = _compute_shown_quality_key_py(frontend)
                if rf["qualityFiltersKey"] != expected_qfk:
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: qualityFiltersKey {rf['qualityFiltersKey']!r} "
                        f"does not match saved quality filters ({expected_qfk!r})."
                    )
            if rf.get("readPolicyKey") is not None:
                if not isinstance(rf["readPolicyKey"], str) or not rf["readPolicyKey"].strip():
                    return f"Malformed frontend_state.savedClusterRefills.{fk}: invalid readPolicyKey."
                if datasets_have_signal_tags is not None:
                    expected_rpk = _compute_read_policy_key_py(frontend, has_signal_tags=bool(datasets_have_signal_tags))
                    if rf["readPolicyKey"] != expected_rpk:
                        return (
                            f"Inconsistent frontend_state.savedClusterRefills.{fk}: readPolicyKey {rf['readPolicyKey']!r} "
                            f"does not match effective read policy ({expected_rpk!r})."
                        )
                else:
                    rpk_off = _compute_read_policy_key_py(frontend, has_signal_tags=False)
                    rpk_on = _compute_read_policy_key_py(frontend, has_signal_tags=True)
                    if rf["readPolicyKey"] not in (rpk_off, rpk_on):
                        return (
                            f"Inconsistent frontend_state.savedClusterRefills.{fk}: readPolicyKey {rf['readPolicyKey']!r} "
                            f"does not match saved read policy ({rpk_off!r})."
                        )
            if rf.get("spanningOnly") is not None and "spanningOnly" in frontend:
                if bool(rf["spanningOnly"]) != bool(frontend.get("spanningOnly")):
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: spanningOnly={rf['spanningOnly']!r} "
                        f"does not match frontend spanningOnly={frontend.get('spanningOnly')!r}."
                    )
            if rf.get("dynamicOverlapMode") is not None and frontend.get("dynamicOverlapMode") is not None:
                if str(rf["dynamicOverlapMode"]) != str(frontend.get("dynamicOverlapMode")):
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: dynamicOverlapMode={rf['dynamicOverlapMode']!r} "
                        f"does not match frontend dynamicOverlapMode={frontend.get('dynamicOverlapMode')!r}."
                    )
            if rf.get("subnucleosomalThreshold") is not None and frontend.get("subnucleosomalThreshold") is not None:
                if float(rf["subnucleosomalThreshold"]) != float(frontend["subnucleosomalThreshold"]):
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: subnucleosomalThreshold mismatch."
                    )
            if rf.get("accessibilityThreshold") is not None and frontend.get("accessibilityThreshold") is not None:
                if float(rf["accessibilityThreshold"]) != float(frontend["accessibilityThreshold"]):
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: accessibilityThreshold mismatch."
                    )
            if rf.get("analysisSampleSeed") is not None and "analysisSampleSeed" in frontend:
                if str(rf["analysisSampleSeed"] or "") != str(frontend.get("analysisSampleSeed") or ""):
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: analysisSampleSeed mismatch."
                    )
            eff_vp = panel_viewports_by_key.get(fk) or session_viewport
            if not isinstance(eff_vp, dict) and isinstance(frontend.get("chrom"), str):
                eff_vp = {
                    "chrom": frontend.get("chrom"),
                    "start": frontend.get("start"),
                    "end": frontend.get("end"),
                }
            if isinstance(eff_vp, dict) and eff_vp.get("chrom") is not None and eff_vp.get("start") is not None and eff_vp.get("end") is not None:
                # R18-H04: Exact numeric equality (NEVER truncate via int() so 1000.5 != 1000 is refused!).
                if (
                    str(rf["chrom"]) != str(eff_vp["chrom"])
                    or float(rf["start"]) != float(eff_vp["start"])
                    or float(rf["end"]) != float(eff_vp["end"])
                ):
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: refill viewport "
                        f"{rf['chrom']}:{rf['start']}-{rf['end']} does not match active viewport "
                        f"{eff_vp['chrom']}:{eff_vp['start']}-{eff_vp['end']}."
                    )
            if rf.get("maxDistance") is not None and frontend.get("clusterRefillMaxDistance") is not None:
                if float(rf["maxDistance"]) != float(frontend["clusterRefillMaxDistance"]):
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: maxDistance={rf['maxDistance']} "
                        f"does not match clusterRefillMaxDistance={frontend['clusterRefillMaxDistance']}."
                    )
            base_for_key = base_ca_map.get(fk)
            if not isinstance(base_for_key, dict) or len(base_for_key) == 0:
                return f"Incomplete frontend_state.savedClusterRefills.{fk}: missing base fit clusterAssignments for panel {fk!r}."
            added_map = rf["addedAssignments"]
            wids_set = set(wids)
            for arid in added_map.keys():
                if not isinstance(arid, str) or arid not in wids_set:
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: added assignment read {arid!r} "
                        "is not present in workingReadIds."
                    )
            recomputed_counts: dict[str, int] = {}
            actual_added = 0
            for rid in wids:
                if rid in base_for_key:
                    lbl = int(base_for_key[rid])
                elif rid in added_map:
                    lbl = int(added_map[rid])
                    actual_added += 1
                else:
                    return (
                        f"Incomplete frontend_state.savedClusterRefills.{fk}: working read {rid!r} "
                        "has neither a fitted base assignment nor an added assignment."
                    )
                lk = str(lbl)
                recomputed_counts[lk] = recomputed_counts.get(lk, 0) + 1
            if rf.get("total") is not None and int(rf["total"]) != len(wids):
                return (
                    f"Inconsistent frontend_state.savedClusterRefills.{fk}: total={rf['total']} "
                    f"does not match workingReadIds length ({len(wids)})."
                )
            if rf.get("added") is not None and int(rf["added"]) != actual_added:
                return (
                    f"Inconsistent frontend_state.savedClusterRefills.{fk}: added={rf['added']} "
                    f"does not match added working reads ({actual_added})."
                )
            if isinstance(rf.get("counts"), dict):
                norm_saved_counts = {str(k): int(v) for k, v in rf["counts"].items()}
                if norm_saved_counts != recomputed_counts:
                    return (
                        f"Inconsistent frontend_state.savedClusterRefills.{fk}: counts {norm_saved_counts!r} "
                        f"do not match working-set counts {recomputed_counts!r}."
                    )
    # Match FE/features/plots/gallery.ts::normalizeEntry + normalizeSupplied strictly across ALL
    # Gallery entries (kept, working, AND legacy) so malformed/incomplete cards are refused before commit
    # and valid supplied matrices/legacy entries round-trip without silent data loss (R9-H09, R10-H10, R11-M09, R12-M07).
    def _is_finite_number(val: Any) -> bool:
        return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)

    def _validate_packed_matrix(pm: Any, label: str, *, max_rows: Optional[int] = None) -> Optional[str]:
        import base64 as _b64
        if not isinstance(pm, dict):
            return f"{label} must be a packed matrix object {{r, c, lo, hi, q}}."
        r_val = pm.get("r")
        c_val = pm.get("c")
        lo_val = pm.get("lo")
        hi_val = pm.get("hi")
        q_val = pm.get("q")
        if (
            isinstance(r_val, bool) or not isinstance(r_val, int) or r_val < 0
            or isinstance(c_val, bool) or not isinstance(c_val, int) or c_val < 0
        ):
            return f"{label}: r and c must be non-negative integers."
        if max_rows is not None and r_val > max_rows:
            return f"{label}: row count {r_val} exceeds allowed maximum {max_rows}."
        if r_val * c_val > 2_000_000:
            return f"{label}: matrix dimensions ({r_val}x{c_val}) exceed safe bound."
        if not _is_finite_number(lo_val) or not _is_finite_number(hi_val) or float(lo_val) > float(hi_val):
            return f"{label}: lo and hi must be finite numbers with lo <= hi."
        if not isinstance(q_val, str):
            return f"{label}: q must be a base64 string."
        try:
            raw_bytes = _b64.b64decode(q_val, validate=True)
        except Exception:
            return f"{label}: q is not valid base64."
        expected_bytes = 2 * r_val * c_val
        if len(raw_bytes) != expected_bytes:
            return f"{label}: decoded buffer length {len(raw_bytes)} does not match expected {expected_bytes} bytes ({r_val}x{c_val} uint16)."
        return None

    if check_gallery_completeness and isinstance(frontend.get("plotsGallery"), dict):
        gal = frontend["plotsGallery"]
        raw_entries = gal.get("entries")
        if raw_entries is not None and not isinstance(raw_entries, list):
            return "Malformed frontend_state.plotsGallery.entries: expected a list"
        raw_states = gal.get("states")
        if raw_states is not None and not isinstance(raw_states, dict):
            return "Malformed frontend_state.plotsGallery.states: expected an object"
        states_map = raw_states if isinstance(raw_states, dict) else {}
        for sk, sv in states_map.items():
            if not isinstance(sv, dict):
                return f"Malformed frontend_state.plotsGallery.states[{sk!r}]: expected an object"
        if isinstance(raw_entries, list):
            seen_gids: set[str] = set()
            for idx, entry in enumerate(raw_entries):
                if not isinstance(entry, dict):
                    return f"Malformed frontend_state.plotsGallery.entries[{idx}]: expected an object"
                status = entry.get("status")
                if status not in (None, "kept", "working", "saved", "legacy"):
                    return f"Malformed Gallery entry at index {idx}: unsupported status {status!r}."
                if status == "working":
                    pid_val = entry.get("plotId")
                    if not isinstance(pid_val, str) or not pid_val.strip():
                        return f"Incomplete working Gallery entry at index {idx}: missing required plotId."
                gid = entry.get("id")
                data_obj = entry.get("data")
                loc = entry.get("computedFor")
                sid = entry.get("stateId")
                if (
                    not isinstance(gid, str) or not gid
                    or gid in seen_gids
                    or not isinstance(data_obj, dict)
                    or not isinstance(loc, dict)
                    or not isinstance(loc.get("chrom"), str) or not loc["chrom"].strip()
                    or ("start" in loc and not _is_finite_number(loc["start"]))
                    or ("end" in loc and not _is_finite_number(loc["end"]))
                    or not isinstance(sid, str) or sid not in states_map
                ):
                    return (
                        f"Incomplete Gallery entry at index {idx} ({gid!r}): missing required "
                        "id, data, computedFor (chrom/start/end), or matching states[stateId] snapshot."
                    )
                # Validate nested PackedByPanel matrices inside entry.data: EVERY group MUST have a valid matrix (R13-M06, R14-M05).
                for pkey, pgroups in data_obj.items():
                    if not isinstance(pgroups, dict):
                        return f"Malformed Gallery entry at index {idx} ({gid!r}): data[{pkey!r}] must be an object."
                    for gkey, gval in pgroups.items():
                        if not isinstance(gval, dict):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): data[{pkey!r}][{gkey!r}] must be an object."
                        m_err = _validate_packed_matrix(
                            gval.get("matrix"),
                            f"Malformed Gallery entry at index {idx} ({gid!r}): data[{pkey!r}][{gkey!r}].matrix",
                        )
                        if m_err:
                            return m_err
                # Validate optional packed result blocks strictly against gallery.ts pack/unpack contracts (R12-M07, R13-M06).
                if "profile" in entry and entry["profile"] is not None:
                    prof = entry["profile"]
                    if not isinstance(prof, dict) or not isinstance(prof.get("groups"), list):
                        return f"Malformed Gallery entry at index {idx} ({gid!r}): profile must be an object with a groups list."
                    if not _is_finite_number(prof.get("binBp")) or float(prof["binBp"]) <= 0:
                        return f"Malformed Gallery entry at index {idx} ({gid!r}): profile.binBp must be a positive finite number."
                    for g_idx, grp in enumerate(prof["groups"]):
                        if not isinstance(grp, dict):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): profile.groups[{g_idx}] must be an object."
                        if not isinstance(grp.get("id"), str) or not isinstance(grp.get("title"), str):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): profile.groups[{g_idx}] must have string id and title."
                        if not _is_finite_number(grp.get("nReads")) or float(grp["nReads"]) < 0:
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): profile.groups[{g_idx}].nReads must be a non-negative finite number."
                        for mat_field in ("coverage", "signal"):
                            m_err = _validate_packed_matrix(
                                grp.get(mat_field),
                                f"Malformed Gallery entry at index {idx} ({gid!r}): profile.groups[{g_idx}].{mat_field}",
                                max_rows=1,
                            )
                            if m_err:
                                return m_err
                if "heatmap" in entry and entry["heatmap"] is not None:
                    hm = entry["heatmap"]
                    if not isinstance(hm, dict) or not isinstance(hm.get("groups"), list):
                        return f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap must be an object with a groups list."
                    hm_mode = hm.get("mode")
                    if hm_mode not in ("reads", "features"):
                        return f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.mode must be 'reads' or 'features'."
                    if not _is_finite_number(hm.get("binBp")) or float(hm["binBp"]) <= 0:
                        return f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.binBp must be a positive finite number."
                    if not _is_finite_number(hm.get("start")):
                        return f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.start must be a finite number."
                    for g_idx, grp in enumerate(hm["groups"]):
                        if not isinstance(grp, dict) or not isinstance(grp.get("id"), str) or not isinstance(grp.get("title"), str):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.groups[{g_idx}] must have string id and title."
                    if hm_mode == "reads":
                        rows_blk = hm.get("rows")
                        if not isinstance(rows_blk, dict):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.rows is required for mode='reads'."
                        if (
                            not isinstance(rows_blk.get("group"), list)
                            or not all(isinstance(v, str) for v in rows_blk["group"])
                            or not isinstance(rows_blk.get("start"), list)
                            or not all(_is_finite_number(v) for v in rows_blk["start"])
                            or not isinstance(rows_blk.get("mean"), list)
                            or not all(_is_finite_number(v) for v in rows_blk["mean"])
                        ):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.rows metadata arrays are invalid."
                        m_err = _validate_packed_matrix(
                            rows_blk.get("values"),
                            f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.rows.values",
                        )
                        if m_err:
                            return m_err
                        n_rows = int(rows_blk["values"]["r"])
                        if len(rows_blk["group"]) != n_rows or len(rows_blk["start"]) != n_rows or len(rows_blk["mean"]) != n_rows:
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.rows array lengths do not match matrix row count."
                    else:
                        feat_blk = hm.get("features")
                        if not isinstance(feat_blk, dict):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.features is required for mode='features'."
                        if (
                            not isinstance(feat_blk.get("meta"), list)
                            or not all(isinstance(v, dict) for v in feat_blk["meta"])
                            or not isinstance(feat_blk.get("nReads"), list)
                            or not all(_is_finite_number(v) for v in feat_blk["nReads"])
                        ):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.features metadata arrays are invalid."
                        for mat_field in ("coverage", "signal"):
                            m_err = _validate_packed_matrix(
                                feat_blk.get(mat_field),
                                f"Malformed Gallery entry at index {idx} ({gid!r}): heatmap.features.{mat_field}",
                            )
                            if m_err:
                                return m_err
                if "diff" in entry and entry["diff"] is not None:
                    df = entry["diff"]
                    if (
                        not isinstance(df, dict)
                        or not isinstance(df.get("rows"), list)
                        or any(not isinstance(r, dict) for r in df["rows"])
                        or not df.get("groups")
                        or len(df["rows"]) > 2000
                    ):
                        return f"Malformed Gallery entry at index {idx} ({gid!r}): diff must include groups and a list of row objects (<=2000)."
                if "supplied" in entry and entry["supplied"] is not None:
                    sup = entry["supplied"]
                    if not isinstance(sup, dict):
                        return f"Malformed Gallery entry at index {idx} ({gid!r}): supplied must be an object."
                    has_series = "series" in sup and sup["series"] is not None
                    has_matrices = "matrices" in sup and sup["matrices"] is not None
                    if not has_series and not has_matrices:
                        return (
                            f"Malformed Gallery entry at index {idx} ({gid!r}): "
                            "supplied must include a series or matrices list."
                        )
                    if "xs" in sup and sup["xs"] is not None:
                        if not isinstance(sup["xs"], list) or any(not _is_finite_number(v) for v in sup["xs"]):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): supplied.xs must be a list of finite numbers."
                    if "quant" in sup and sup["quant"] is not None:
                        q = sup["quant"]
                        if (
                            not isinstance(q, dict)
                            or not isinstance(q.get("cells"), list)
                            or not isinstance(q.get("groups"), list)
                            or not isinstance(q.get("measures"), list)
                        ):
                            return (
                                f"Malformed Gallery entry at index {idx} ({gid!r}): "
                                "supplied.quant must be a valid QuantResult object with cells, groups, and measures lists."
                            )
                    if has_series:
                        if not isinstance(sup["series"], list):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): supplied.series must be a list."
                        for sidx, sitem in enumerate(sup["series"]):
                            if (
                                not isinstance(sitem, dict)
                                or not isinstance(sitem.get("id"), str)
                                or not isinstance(sitem.get("values"), list)
                                or ("label" in sitem and sitem["label"] is not None and not isinstance(sitem["label"], str))
                            ):
                                return f"Malformed Gallery entry at index {idx} ({gid!r}): supplied.series[{sidx}] must be an object with string id and list values."
                            for vidx, val in enumerate(sitem["values"]):
                                if val is not None and not _is_finite_number(val):
                                    return (
                                        f"Malformed Gallery entry at index {idx} ({gid!r}): "
                                        f"supplied.series[{sidx}].values[{vidx}] must be a finite number or null."
                                    )
                    if has_matrices:
                        if not isinstance(sup["matrices"], list):
                            return f"Malformed Gallery entry at index {idx} ({gid!r}): supplied.matrices must be a list."
                        for midx, mitem in enumerate(sup["matrices"]):
                            if not isinstance(mitem, dict) or not isinstance(mitem.get("id"), str):
                                return f"Malformed Gallery entry at index {idx} ({gid!r}): supplied.matrices[{midx}] must be an object with string id."
                            if "rows" not in mitem or not isinstance(mitem["rows"], list):
                                return f"Malformed Gallery entry at index {idx} ({gid!r}): supplied.matrices[{midx}].rows must be a list."
                            for ridx, row in enumerate(mitem["rows"]):
                                if (
                                    not isinstance(row, dict)
                                    or ("label" in row and row["label"] is not None and not isinstance(row["label"], str))
                                    or ("values" not in row or not isinstance(row["values"], list))
                                ):
                                    return (
                                        f"Malformed Gallery entry at index {idx} ({gid!r}): "
                                        f"supplied.matrices[{midx}].rows[{ridx}] must be an object with a values list."
                                    )
                                for vidx, val in enumerate(row["values"]):
                                    if val is not None and not _is_finite_number(val):
                                        return (
                                            f"Malformed Gallery entry at index {idx} ({gid!r}): "
                                            f"supplied.matrices[{midx}].rows[{ridx}].values[{vidx}] must be a finite number or null."
                                        )
                seen_gids.add(gid)
    return None


def build_checkpoint_summary(
    session: dict[str, Any],
    panel_read_scopes: dict[str, Any],
    *,
    capture_mode: str = "browser",
) -> dict[str, Any]:
    """Lightweight metadata summary stored in manifest.json so listing & comparison never load large payloads."""
    datasets = [d for d in (session.get("datasets") or []) if isinstance(d, dict)]
    popouts = [d for d in datasets if isinstance(d.get("read_pool"), dict)]
    popout_count = len(popouts)
    clustering = session.get("clustering") if isinstance(session.get("clustering"), dict) else {}
    frontend = session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
    panels = [p for p in (frontend.get("panels") or []) if isinstance(p, dict)] if isinstance(frontend.get("panels"), list) else []
    saved_refills = frontend.get("savedClusterRefills") if isinstance(frontend.get("savedClusterRefills"), dict) else {}
    backend_refills = [
        ds_id for ds_id, c in clustering.items()
        if isinstance(c, dict) and isinstance(c.get("refill"), dict)
    ]
    refill_active = bool(saved_refills) or bool(backend_refills)
    gallery = frontend.get("plotsGallery") if isinstance(frontend.get("plotsGallery"), dict) else {}
    gallery_entries = gallery.get("entries") if isinstance(gallery.get("entries"), list) else []
    gallery_items = gallery.get("items") if isinstance(gallery.get("items"), list) else []
    plot_count = len(gallery_entries) or len(gallery_items)
    vp = session.get("viewport") if isinstance(session.get("viewport"), dict) else {}
    chrom = vp.get("chrom")
    locus = (
        f"{chrom}:{_safe_int(vp.get('start'), 0)}-{_safe_int(vp.get('end'), 0)}"
        if isinstance(chrom, str) and chrom else None
    )
    displayed_counts = {
        k: sc.get("displayed_count")
        for k, sc in (panel_read_scopes or {}).items()
        if isinstance(sc, dict) and sc.get("displayed_count") is not None
    }

    # Dataset & pop-out lightweight summaries
    dataset_briefs = []
    popout_details = []
    for d in datasets:
        pool = d.get("read_pool") if isinstance(d.get("read_pool"), dict) else None
        is_popout = pool is not None
        dataset_briefs.append({
            "id": str(d.get("id") or ""),
            "label": str(d.get("label") or d.get("id") or ""),
            "color": d.get("color"),
            "is_popout": is_popout,
        })
        if is_popout:
            popout_details.append({
                "id": str(d.get("id") or ""),
                "label": str(d.get("label") or d.get("id") or ""),
                "count": _safe_int(pool.get("count"), 0),
                "mode": str(pool.get("mode") or "freeze"),
                "membership_digest": pool.get("membership_digest"),
            })

    # Cluster method / K / unique cluster count / visible (focused) clusters
    cluster_method = frontend.get("clusterMethod")
    if not cluster_method:
        for c in clustering.values():
            if isinstance(c, dict):
                ei = c.get("element_info")
                if isinstance(ei, dict) and ei.get("method"):
                    cluster_method = ei.get("method")
                    break
    cluster_k = frontend.get("clusterK")
    cluster_ids_seen: set[int] = set()
    for c in clustering.values():
        if isinstance(c, dict) and isinstance(c.get("assignments"), dict):
            for v in c["assignments"].values():
                if not isinstance(v, bool):
                    iv = _safe_int(v, -1)
                    if iv >= 0:
                        cluster_ids_seen.add(iv)
    fe_assigns = frontend.get("clusterAssignments") if isinstance(frontend.get("clusterAssignments"), dict) else {}
    for cmap in fe_assigns.values():
        if isinstance(cmap, dict):
            for v in cmap.values():
                if not isinstance(v, bool):
                    iv = _safe_int(v, -1)
                    if iv >= 0:
                        cluster_ids_seen.add(iv)

    raw_focus = frontend.get("clusterFocus") if isinstance(frontend.get("clusterFocus"), dict) else {}
    visible_clusters: dict[str, list[int]] = {}
    for fk, fv in raw_focus.items():
        if isinstance(fv, list) and fv:
            nums = sorted({
                int(x) for x in fv
                if isinstance(x, (int, float)) and not isinstance(x, bool)
            })
            if nums:
                visible_clusters[str(fk)] = nums

    # Refill max distance and added count
    refill_max_distance = frontend.get("clusterRefillMaxDistance")
    refill_added_total = 0
    if saved_refills:
        for rf in saved_refills.values():
            if isinstance(rf, dict):
                refill_added_total += _safe_int(rf.get("added"), 0)
                if refill_max_distance is None and rf.get("maxDistance") is not None:
                    refill_max_distance = rf.get("maxDistance")
    elif backend_refills:
        for ds_id in backend_refills:
            rf = clustering[ds_id].get("refill") or {}
            refill_added_total += len(rf.get("added_assignments") or {})
            if refill_max_distance is None and rf.get("max_distance") is not None:
                refill_max_distance = rf.get("max_distance")

    # Filters & read settings brief
    raw_filtered = frontend.get("filteredReadIds") if isinstance(frontend.get("filteredReadIds"), dict) else {}
    filtered_panel_count = sum(1 for v in raw_filtered.values() if isinstance(v, list))
    raw_excluded = frontend.get("excludedReadIds") if isinstance(frontend.get("excludedReadIds"), dict) else {}
    excluded_reads_count = sum(len(v) for v in raw_excluded.values() if isinstance(v, list))
    read_settings = session.get("read_settings") if isinstance(session.get("read_settings"), dict) else {}
    qf = read_settings.get("quality_filters")
    if isinstance(qf, dict) and isinstance(qf.get("filters"), list):
        quality_filter_count = len(qf["filters"])
    elif isinstance(qf, list):
        quality_filter_count = len(qf)
    else:
        quality_filter_count = 0
    raw_min_fp = frontend.get("minFootprints")
    min_footprints = (
        int(raw_min_fp)
        if isinstance(raw_min_fp, (int, float)) and not isinstance(raw_min_fp, bool)
        else None
    )

    ref = session.get("reference") if isinstance(session.get("reference"), dict) else {}
    raw_genome = ref.get("genome")
    genome = raw_genome.strip() if isinstance(raw_genome, str) and raw_genome.strip() else None
    raw_fasta_path = ref.get("fasta_path")
    fasta_path = raw_fasta_path.strip() if isinstance(raw_fasta_path, str) and raw_fasta_path.strip() else None
    gtf = session.get("gtf") if isinstance(session.get("gtf"), dict) else {}
    has_reference = bool(
        genome
        or fasta_path
        or (isinstance(ref.get("pairs"), list) and len(ref["pairs"]) > 0)
        or (isinstance(ref.get("plasmids"), list) and len(ref["plasmids"]) > 0)
        or gtf.get("loaded")
        or gtf.get("path")
    )

    # Detect local external file dependencies
    from services.session_files import session_file_refs
    has_external_files = bool(session_file_refs(session))

    catalog_count = len(frontend.get("catalog")) if isinstance(frontend.get("catalog"), list) else 0
    saved_tracks_count = len(frontend.get("savedTracks")) if isinstance(frontend.get("savedTracks"), list) else 0
    capture_region_count = len(frontend.get("captureRegions")) if isinstance(frontend.get("captureRegions"), list) else 0
    selected_features_count = len(frontend.get("selectedFeatures")) if isinstance(frontend.get("selectedFeatures"), list) else 0
    selected_peaks_count = len(frontend.get("selectedPeaks")) if isinstance(frontend.get("selectedPeaks"), list) else 0
    pinned_reads_count = len(frontend.get("pinnedReadIds")) if isinstance(frontend.get("pinnedReadIds"), list) else 0
    fe_hub = frontend.get("featureHub") if isinstance(frontend.get("featureHub"), dict) else {}
    hub_anchors_count = len(fe_hub.get("anchors")) if isinstance(fe_hub.get("anchors"), list) else 0
    hub_scans_count = len(fe_hub.get("scans")) if isinstance(fe_hub.get("scans"), list) else 0
    raw_hub_pinned = fe_hub.get("pinned")
    hub_pinned_count = len(raw_hub_pinned) if isinstance(raw_hub_pinned, (list, dict)) else 0
    raw_composites = frontend.get("compositeTracks") if isinstance(frontend.get("compositeTracks"), list) else []
    custom_composite_count = sum(
        1 for t in raw_composites if isinstance(t, dict) and t.get("id") != "__default_metaprofile__" and not t.get("isDefault")
    )
    has_work = bool(
        datasets
        or (isinstance(session.get("orthogonal_tracks"), list) and len(session["orthogonal_tracks"]) > 0)
        or (isinstance(session.get("overlays"), list) and len(session["overlays"]) > 0)
        or (isinstance((session.get("annotations") or {}).get("files"), list) and len(session["annotations"]["files"]) > 0)
        or (isinstance(session.get("contact_map"), dict) and bool(session["contact_map"].get("cool_file")))
        or has_reference
        or cluster_ids_seen
        or frontend_has_protectable_work(frontend)
    )

    # Category digests for fast, exact comparison without unpacking full payloads
    category_digests = {
        "datasets": _short_digest([
            {
                "id": d.get("id"),
                "label": d.get("label"),
                "paths": d.get("paths"),
                "data_type": d.get("data_type"),
                "color": d.get("color"),
                "joint_dedup": d.get("joint_dedup"),
                "pool": {
                    "mode": (d.get("read_pool") or {}).get("mode"),
                    "cluster_ids": (d.get("read_pool") or {}).get("cluster_ids"),
                    "membership_digest": (d.get("read_pool") or {}).get("membership_digest"),
                } if isinstance(d.get("read_pool"), dict) else None,
            }
            for d in datasets
        ]),
        "reference": _short_digest({"genome": genome, "fasta_path": fasta_path, "panel_genomes": session.get("panel_genomes")}),
        "viewport": _short_digest({"chrom": chrom, "start": vp.get("start"), "end": vp.get("end")}),
        "panels": _short_digest([
            {
                "id": p.get("id"),
                "datasetId": p.get("datasetId"),
                "stateKey": p.get("stateKey"),
                "contentType": p.get("contentType"),
                "collapsed": bool(p.get("collapsed")),
                "genome": p.get("genome"),
                "strand": p.get("strand"),
                "viewportOverride": p.get("viewportOverride"),
            }
            for p in panels
        ]),
        "clustering": _short_digest({
            "method": cluster_method,
            "k": cluster_k,
            "backend": {
                k: {
                    "fit_id": v.get("fit_id"),
                    "assignments_digest": _short_digest(v.get("assignments") or {}),
                    "peak_regions": v.get("peak_regions"),
                    "feature_settings": v.get("feature_settings"),
                }
                for k, v in sorted(clustering.items())
                if isinstance(v, dict)
            },
            "fe_assignments": {
                k: _short_digest(v)
                for k, v in sorted(fe_assigns.items())
                if isinstance(v, dict)
            },
            "cluster_order": frontend.get("clusterOrder"),
        }),
        "refill": _short_digest({
            "active": refill_active,
            "max_distance": refill_max_distance,
            "added_total": refill_added_total,
            "saved_refills": {
                k: {
                    "maxDistance": rf.get("maxDistance"),
                    "added": rf.get("added"),
                    "workingCount": rf.get("workingCount"),
                    "assignments_digest": _short_digest(rf.get("assignments") or rf.get("addedAssignments") or {}),
                }
                for k, rf in sorted(saved_refills.items())
                if isinstance(rf, dict)
            },
            "backend_refills": {
                ds_id: {
                    "max_distance": (clustering[ds_id].get("refill") or {}).get("max_distance"),
                    "added_digest": _short_digest((clustering[ds_id].get("refill") or {}).get("added_assignments") or {}),
                    "working_digest": _short_digest((clustering[ds_id].get("refill") or {}).get("working_read_ids") or []),
                }
                for ds_id in sorted(backend_refills)
            },
        }),
        "visible_clusters": _short_digest(visible_clusters),
        "popouts": _short_digest([
            {
                **p,
                "membership_digest": next(
                    (
                        (d.get("read_pool") or {}).get("membership_digest")
                        for d in datasets
                        if isinstance(d, dict) and d.get("id") == p.get("id")
                    ),
                    None,
                ),
            }
            for p in popout_details
        ]),
        "filters": _short_digest({
            "filtered_read_ids": {
                k: _short_digest(sorted(str(x) for x in v))
                for k, v in sorted(raw_filtered.items())
                if isinstance(v, list)
            },
            "excluded_read_ids": {
                k: _short_digest(sorted(str(x) for x in v))
                for k, v in sorted(raw_excluded.items())
                if isinstance(v, list)
            },
            "analysis_filter_rules": frontend.get("analysisFilterRules"),
            "transcription_state_filters": frontend.get("transcriptionStateFilters"),
            "signal_filters": frontend.get("signalFilters"),
            "min_footprints": min_footprints,
            "spanning_only": frontend.get("spanningOnly"),
            "hide_uncalled": frontend.get("hideUncalled"),
            "hide_short_end_footprints": frontend.get("hideShortEndFootprints"),
            "read_settings": {
                k: v for k, v in read_settings.items() if k != "revision"
            },
        }),
        "plots": _short_digest({
            "count": plot_count,
            "workspace": frontend.get("plotsWorkspace"),
            "gallery": gallery,
        }),
    }

    summary_out: dict[str, Any] = {
        "dataset_count": len(datasets),
        "panel_count": len(panels) if panels else len(datasets),
        "popout_count": popout_count,
        "cluster_fit_count": max(len(clustering), len(fe_assigns)),
        "cluster_method": cluster_method.strip()[:128] if isinstance(cluster_method, str) and cluster_method.strip() else None,
        "cluster_k": int(cluster_k) if isinstance(cluster_k, (int, float)) and not isinstance(cluster_k, bool) else None,
        "cluster_count": len(cluster_ids_seen),
        "visible_clusters": visible_clusters,
        "refill_active": refill_active,
        "refill_panel_count": max(len(saved_refills), len(backend_refills)),
        "refill_max_distance": (
            float(refill_max_distance)
            if isinstance(refill_max_distance, (int, float)) and not isinstance(refill_max_distance, bool)
            else None
        ),
        "refill_added_total": refill_added_total,
        "plot_count": plot_count,
        "genome": genome[:128] if genome else None,
        "fasta_name": os.path.basename(fasta_path)[:256] if fasta_path else None,
        "locus": str(locus)[:256] if locus else None,
        "capture_mode": capture_mode[:64] if isinstance(capture_mode, str) and capture_mode else "headless",
        "displayed_panel_counts": displayed_counts,
        "datasets": dataset_briefs,
        "popout_details": popout_details,
        "filtered_panel_count": filtered_panel_count,
        "excluded_reads_count": excluded_reads_count,
        "min_footprints": min_footprints,
        "quality_filter_count": quality_filter_count,
        "workspace_view": str((frontend.get("workspaceView") or {}).get("view") or "browser")[:64]
        if isinstance(frontend.get("workspaceView"), dict) else "browser",
        "has_external_files": has_external_files,
        "has_reference": has_reference,
        "catalog_count": catalog_count,
        "saved_tracks_count": saved_tracks_count,
        "capture_region_count": capture_region_count,
        "selected_features_count": selected_features_count,
        "selected_peaks_count": selected_peaks_count,
        "pinned_reads_count": pinned_reads_count,
        "hub_anchors_count": hub_anchors_count,
        "hub_scans_count": hub_scans_count,
        "hub_pinned_count": hub_pinned_count,
        "has_work": has_work,
        "category_digests": category_digests,
    }
    return _bound_summary(summary_out)


def _bound_summary(summary: dict[str, Any]) -> dict[str, Any]:
    """Ensure checkpoint summary JSON stays strictly bounded (<= MAX_CHECKPOINT_SUMMARY_BYTES)."""
    # Validate and bound scalar fields defensively so arbitrary caller inputs can never inflate summary size.
    for str_field, max_len in (
        ("cluster_method", 128),
        ("genome", 128),
        ("fasta_name", 256),
        ("locus", 256),
        ("capture_mode", 64),
        ("workspace_view", 64),
    ):
        val = summary.get(str_field)
        if val is not None:
            summary[str_field] = str(val)[:max_len] if isinstance(val, str) else None
    for int_field in (
        "dataset_count",
        "panel_count",
        "popout_count",
        "cluster_fit_count",
        "cluster_count",
        "refill_panel_count",
        "refill_added_total",
        "plot_count",
        "filtered_panel_count",
        "excluded_reads_count",
        "quality_filter_count",
        "catalog_count",
        "saved_tracks_count",
        "capture_region_count",
        "selected_features_count",
        "selected_peaks_count",
        "hub_anchors_count",
        "hub_scans_count",
    ):
        val = summary.get(int_field)
        summary[int_field] = int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else 0
    for opt_int_field in ("cluster_k", "min_footprints"):
        val = summary.get(opt_int_field)
        summary[opt_int_field] = int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else None
    raw_rmd = summary.get("refill_max_distance")
    summary["refill_max_distance"] = (
        float(raw_rmd)
        if isinstance(raw_rmd, (int, float)) and not isinstance(raw_rmd, bool)
        else None
    )

    # Cap per-item strings and list/dict cardinalities first.
    if isinstance(summary.get("datasets"), list):
        bounded_ds = []
        for item in summary["datasets"][:64]:
            if isinstance(item, dict):
                raw_pc = item.get("pool_count")
                bounded_ds.append({
                    "id": str(item.get("id") or "")[:128],
                    "label": str(item.get("label") or "")[:160],
                    "is_popout": bool(item.get("is_popout")),
                    "pool_count": int(raw_pc) if isinstance(raw_pc, (int, float)) and not isinstance(raw_pc, bool) else None,
                })
        summary["datasets"] = bounded_ds
    if isinstance(summary.get("popout_details"), list):
        bounded_pop = []
        for item in summary["popout_details"][:32]:
            if isinstance(item, dict):
                raw_cnt = item.get("count")
                bounded_pop.append({
                    "id": str(item.get("id") or "")[:128],
                    "label": str(item.get("label") or "")[:160],
                    "source_dataset_id": str(item.get("source_dataset_id"))[:128] if item.get("source_dataset_id") else None,
                    "cluster_ids": [
                        int(c) for c in (item.get("cluster_ids") or [])[:32]
                        if isinstance(c, (int, float)) and not isinstance(c, bool)
                    ],
                    "count": int(raw_cnt) if isinstance(raw_cnt, (int, float)) and not isinstance(raw_cnt, bool) else None,
                    "mode": str(item.get("mode"))[:64] if item.get("mode") else None,
                })
        summary["popout_details"] = bounded_pop
    if isinstance(summary.get("displayed_panel_counts"), dict):
        summary["displayed_panel_counts"] = {
            str(k)[:128]: int(v)
            for k, v in list(summary["displayed_panel_counts"].items())[:64]
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        }
    if isinstance(summary.get("visible_clusters"), dict):
        summary["visible_clusters"] = {
            str(k)[:128]: [
                int(x) for x in v[:64]
                if isinstance(x, (int, float)) and not isinstance(x, bool)
            ]
            for k, v in list(summary["visible_clusters"].items())[:64]
            if isinstance(v, list)
        }

    # Progressively shed detail collections if serialized summary still exceeds cap.
    if len(canonical_json_bytes(summary)) > MAX_CHECKPOINT_SUMMARY_BYTES:
        for list_field in ("popout_details", "datasets"):
            items = summary.get(list_field)
            while isinstance(items, list) and items and len(canonical_json_bytes(summary)) > MAX_CHECKPOINT_SUMMARY_BYTES:
                items = items[: max(0, len(items) // 2)]
                summary[list_field] = items
        for dict_field in ("visible_clusters", "displayed_panel_counts"):
            mapping = summary.get(dict_field)
            while isinstance(mapping, dict) and mapping and len(canonical_json_bytes(summary)) > MAX_CHECKPOINT_SUMMARY_BYTES:
                keys = list(mapping.keys())[: max(0, len(mapping) // 2)]
                mapping = {k: mapping[k] for k in keys}
                summary[dict_field] = mapping

    # Hard serialized-byte postcondition: fall back to a strictly bounded core summary if still over cap.
    if len(canonical_json_bytes(summary)) > MAX_CHECKPOINT_SUMMARY_BYTES:
        raw_digests = summary.get("category_digests") if isinstance(summary.get("category_digests"), dict) else {}
        bounded_digests = {
            str(k)[:32]: str(v)[:32]
            for k, v in list(raw_digests.items())[:16]
        }
        summary = {
            "dataset_count": int(summary.get("dataset_count") or 0),
            "panel_count": int(summary.get("panel_count") or 0),
            "popout_count": int(summary.get("popout_count") or 0),
            "cluster_fit_count": int(summary.get("cluster_fit_count") or 0),
            "cluster_method": str(summary["cluster_method"])[:64] if isinstance(summary.get("cluster_method"), str) else None,
            "cluster_k": summary.get("cluster_k"),
            "cluster_count": int(summary.get("cluster_count") or 0),
            "visible_clusters": {},
            "refill_active": bool(summary.get("refill_active")),
            "refill_panel_count": int(summary.get("refill_panel_count") or 0),
            "refill_max_distance": summary.get("refill_max_distance"),
            "refill_added_total": int(summary.get("refill_added_total") or 0),
            "plot_count": int(summary.get("plot_count") or 0),
            "genome": str(summary["genome"])[:64] if isinstance(summary.get("genome"), str) else None,
            "fasta_name": str(summary["fasta_name"])[:64] if isinstance(summary.get("fasta_name"), str) else None,
            "locus": str(summary["locus"])[:64] if isinstance(summary.get("locus"), str) else None,
            "capture_mode": str(summary.get("capture_mode") or "headless")[:32],
            "displayed_panel_counts": {},
            "datasets": [],
            "popout_details": [],
            "filtered_panel_count": int(summary.get("filtered_panel_count") or 0),
            "excluded_reads_count": int(summary.get("excluded_reads_count") or 0),
            "min_footprints": summary.get("min_footprints"),
            "quality_filter_count": int(summary.get("quality_filter_count") or 0),
            "workspace_view": str(summary.get("workspace_view") or "browser")[:32],
            "has_external_files": bool(summary.get("has_external_files")),
            "catalog_count": int(summary.get("catalog_count") or 0),
            "saved_tracks_count": int(summary.get("saved_tracks_count") or 0),
            "capture_region_count": int(summary.get("capture_region_count") or 0),
            "has_work": bool(summary.get("has_work")),
            "category_digests": bounded_digests,
        }
    return summary


def _fmt_datasets(summary: dict[str, Any]) -> str:
    count = int(summary.get("dataset_count") or 0)
    popouts = int(summary.get("popout_count") or 0)
    if count == 0:
        return "None"
    base = f"{count} dataset{'s' if count != 1 else ''}"
    if popouts > 0:
        base += f" ({popouts} pop-out{'s' if popouts != 1 else ''})"
    names = [str(d.get("label") or d.get("id")) for d in (summary.get("datasets") or []) if isinstance(d, dict)]
    if names:
        shown = ", ".join(names[:3])
        if len(names) > 3:
            shown += f" +{len(names) - 3}"
        base += f": {shown}"
    return base


def _fmt_reference(summary: dict[str, Any]) -> str:
    genome = summary.get("genome")
    fasta = summary.get("fasta_name")
    if genome and fasta and fasta != genome:
        return f"{genome} ({fasta})"
    return str(genome or fasta or "None")


def _fmt_clustering(summary: dict[str, Any]) -> str:
    fits = int(summary.get("cluster_fit_count") or 0)
    ccount = int(summary.get("cluster_count") or 0)
    if fits == 0 and ccount == 0:
        return "None"
    parts = []
    if summary.get("cluster_method"):
        parts.append(str(summary["cluster_method"]))
    if ccount > 0:
        parts.append(f"{ccount} cluster{'s' if ccount != 1 else ''}")
    elif summary.get("cluster_k"):
        parts.append(f"K={summary['cluster_k']}")
    if fits > 1:
        parts.append(f"{fits} fits")
    return " · ".join(parts) if parts else f"{fits} fit{'s' if fits != 1 else ''}"


def _fmt_refill(summary: dict[str, Any]) -> str:
    if not summary.get("refill_active"):
        return "Off"
    parts = ["On"]
    if summary.get("refill_max_distance") is not None:
        parts.append(f"max dist {summary['refill_max_distance']}")
    added = int(summary.get("refill_added_total") or 0)
    if added > 0:
        parts.append(f"+{added:,} reads")
    return ", ".join(parts)


def _fmt_visible_clusters(summary: dict[str, Any]) -> str:
    vc = summary.get("visible_clusters")
    if not isinstance(vc, dict) or not vc:
        return "All" if (summary.get("cluster_fit_count") or summary.get("cluster_count")) else "—"
    chunks = []
    for k, ids in sorted(vc.items()):
        if isinstance(ids, list) and ids:
            label_ids = ", ".join(str(int(i) + 1) for i in ids)
            chunks.append(label_ids if len(vc) == 1 else f"{k}: {label_ids}")
    return "; ".join(chunks) if chunks else "All"


def _fmt_popouts(summary: dict[str, Any]) -> str:
    details = [p for p in (summary.get("popout_details") or []) if isinstance(p, dict)]
    if not details:
        n = int(summary.get("popout_count") or 0)
        return "—" if n == 0 else f"{n} pop-out{'s' if n != 1 else ''}"
    return "; ".join(
        f"{p.get('label') or p.get('id')} ({int(p.get('count') or 0):,} reads, {p.get('mode') or 'freeze'})"
        for p in details[:4]
    ) + (f" +{len(details) - 4} more" if len(details) > 4 else "")


def _fmt_filters(summary: dict[str, Any]) -> str:
    parts = []
    mf = summary.get("min_footprints")
    if mf is not None:
        parts.append(f"min fp {mf}")
    qfc = int(summary.get("quality_filter_count") or 0)
    if qfc > 0:
        parts.append(f"{qfc} quality filter{'s' if qfc != 1 else ''}")
    fpc = int(summary.get("filtered_panel_count") or 0)
    if fpc > 0:
        parts.append(f"{fpc} filtered panel{'s' if fpc != 1 else ''}")
    exc = int(summary.get("excluded_reads_count") or 0)
    if exc > 0:
        parts.append(f"{exc} excluded read{'s' if exc != 1 else ''}")
    return " · ".join(parts) if parts else "Default"


def build_checkpoint_comparison(
    left_record: dict[str, Any],
    right_record: dict[str, Any],
) -> dict[str, Any]:
    """Build a lightweight structured comparison table between two checkpoint records."""
    ls = left_record.get("summary") if isinstance(left_record.get("summary"), dict) else {}
    rs = right_record.get("summary") if isinstance(right_record.get("summary"), dict) else {}
    ld = ls.get("category_digests") if isinstance(ls.get("category_digests"), dict) else {}
    rd = rs.get("category_digests") if isinstance(rs.get("category_digests"), dict) else {}

    def _diff(cat: str, lval: str, rval: str) -> bool:
        if cat in ld and cat in rd:
            return ld[cat] != rd[cat]
        return lval != rval

    specs = [
        ("datasets", "Datasets", _fmt_datasets(ls), _fmt_datasets(rs)),
        ("reference", "Reference", _fmt_reference(ls), _fmt_reference(rs)),
        ("viewport", "View", str(ls.get("locus") or "—"), str(rs.get("locus") or "—")),
        (
            "panels",
            "Panels",
            f"{int(ls.get('panel_count') or 0)} panel{'s' if int(ls.get('panel_count') or 0) != 1 else ''}",
            f"{int(rs.get('panel_count') or 0)} panel{'s' if int(rs.get('panel_count') or 0) != 1 else ''}",
        ),
        ("clustering", "Cluster fit", _fmt_clustering(ls), _fmt_clustering(rs)),
        ("refill", "Refill", _fmt_refill(ls), _fmt_refill(rs)),
        ("visible_clusters", "Visible clusters", _fmt_visible_clusters(ls), _fmt_visible_clusters(rs)),
        ("popouts", "Pop-out datasets", _fmt_popouts(ls), _fmt_popouts(rs)),
        ("filters", "Filters & read settings", _fmt_filters(ls), _fmt_filters(rs)),
        (
            "plots",
            "Plots",
            f"{int(ls.get('plot_count') or 0)} plot{'s' if int(ls.get('plot_count') or 0) != 1 else ''}",
            f"{int(rs.get('plot_count') or 0)} plot{'s' if int(rs.get('plot_count') or 0) != 1 else ''}",
        ),
    ]

    rows = []
    for key, label, left_text, right_text in specs:
        changed = _diff(key, left_text, right_text)
        rows.append({
            "key": key,
            "label": label,
            "left": left_text,
            "right": right_text,
            "changed": changed,
        })

    def _valid_sha256_digest(val: Any) -> Optional[str]:
        return val if isinstance(val, str) and bool(_SAFE_SHA256_RE.fullmatch(val)) else None

    left_eq = _valid_sha256_digest(left_record.get("equivalence_digest"))
    right_eq = _valid_sha256_digest(right_record.get("equivalence_digest"))
    left_cd = _valid_sha256_digest(left_record.get("content_digest"))
    right_cd = _valid_sha256_digest(right_record.get("content_digest"))

    if left_eq and right_eq:
        left_digest, right_digest = left_eq, right_eq
        both_digests = True
    elif left_cd and right_cd:
        left_digest, right_digest = left_cd, right_cd
        both_digests = True
    else:
        left_digest, right_digest = left_eq or left_cd, right_eq or right_cd
        both_digests = False

    same_digest = bool(both_digests and left_digest == right_digest)
    changed_count = sum(1 for row in rows if row["changed"])
    if both_digests and not same_digest and changed_count == 0:
        rows.append({
            "key": "other_state",
            "label": "Other experiment state",
            "left": f"Digest {str(left_digest)[:10]}",
            "right": f"Digest {str(right_digest)[:10]}",
            "changed": True,
        })
        changed_count = 1
    elif not both_digests:
        rows.append({
            "key": "integrity_unknown",
            "label": "Full-state comparison",
            "left": f"Digest {str(left_digest)[:10]}" if left_digest else "Digest unavailable",
            "right": f"Digest {str(right_digest)[:10]}" if right_digest else "Digest unavailable",
            "changed": True,
        })
        changed_count += 1
    # Never declare equality without two valid matching digests!
    identical = bool(both_digests and same_digest and changed_count == 0)
    return {
        "left": {
            "id": left_record.get("id"),
            "name": left_record.get("name"),
            "created_at": left_record.get("created_at"),
            "kind": left_record.get("kind"),
            "thumbnail_ref": left_record.get("thumbnail_ref"),
        },
        "right": {
            "id": right_record.get("id"),
            "name": right_record.get("name"),
            "created_at": right_record.get("created_at"),
            "kind": right_record.get("kind"),
            "thumbnail_ref": right_record.get("thumbnail_ref"),
        },
        "identical": identical,
        "equality_verified": both_digests,
        "changed_count": changed_count,
        "rows": rows,
    }


def check_lab_session_identity(request: Any = None) -> None:
    """In lab mode, reject requests from stale tabs whose page-load member no longer matches the active cookie."""
    if request is None:
        return
    from services.runtime import current_lab_user, get_lab_mode
    if not get_lab_mode():
        return
    claimed_member = request.headers.get("x-fiberbrowser-lab-user")
    if claimed_member is not None:
        active_user = current_lab_user()
        active_name = getattr(active_user, "name", None) if active_user is not None else None
        if not active_name or claimed_member.strip() != str(active_name):
            raise CheckpointRefusalError(
                "lab_session_changed",
                "Your lab sign-in changed in another tab; reload this page before modifying checkpoints.",
                remediation="Reload the browser tab so it reflects the currently signed-in lab account.",
                status_code=409,
                category="conflict",
            )


def check_mode_allowed(*, request: Any = None) -> None:
    """Refuse checkpoints in public mode, tour sandboxes, non-owner personal-server viewer/remote requests,
    or stale lab browser tabs whose page-load member no longer matches the active authenticated cookie."""
    from services.remote_access import current_request_is_remote
    from services.runtime import current_sandbox_id, get_lab_mode, get_public_mode
    if get_public_mode():
        raise CheckpointRefusalError(
            "checkpoints_unavailable_in_mode",
            "Checkpoints are not available on a public FiberBrowser server.",
            remediation="Use Export session to download your current view instead.",
            status_code=403,
            category="mode",
        )
    if current_sandbox_id() is not None:
        raise CheckpointRefusalError(
            "checkpoints_unavailable_in_mode",
            "Checkpoints are disabled in temporary tour sandboxes.",
            remediation="Open your main FiberBrowser workspace to save durable checkpoints.",
            status_code=403,
            category="mode",
        )
    if not get_lab_mode() and current_request_is_remote():
        raise CheckpointRefusalError(
            "checkpoints_unavailable_in_mode",
            "Checkpoints are only available to the owner of this personal FiberBrowser server.",
            remediation="Use Export session (without checkpoints) to download your current view instead.",
            status_code=403,
            category="mode",
        )
    check_lab_session_identity(request)


def find_active_jobs(state: Any) -> list[dict[str, Any]]:
    """Return active workspace-owned analysis jobs that would make a snapshot inconsistent."""
    running: list[dict[str, Any]] = []
    if state is None:
        return running

    # 1. Consensus jobs
    c_jobs = state.__dict__.get("consensus_workflow_jobs") if hasattr(state, "__dict__") else None
    if isinstance(c_jobs, dict):
        for jid, job in list(c_jobs.items()):
            if isinstance(job, dict) and job.get("status") in _ACTIVE_JOB_STATUSES:
                running.append({"kind": "consensus", "job_id": str(jid), "status": job.get("status")})

    # 2. Feature Hub scan jobs
    s_jobs = state.__dict__.get("scan_jobs") if hasattr(state, "__dict__") else None
    if isinstance(s_jobs, dict):
        for jid, job in list(s_jobs.items()):
            if isinstance(job, dict) and job.get("status") in _ACTIVE_JOB_STATUSES:
                running.append({"kind": "scan", "job_id": str(jid), "status": job.get("status")})

    # 2b. Feature Hub association jobs
    assoc_jobs = state.__dict__.get("assoc_jobs") if hasattr(state, "__dict__") else None
    if isinstance(assoc_jobs, dict):
        for jid, job in list(assoc_jobs.items()):
            if isinstance(job, dict) and job.get("status") in _ACTIVE_JOB_STATUSES:
                running.append({"kind": "hub_assoc", "job_id": str(jid), "status": job.get("status")})

    # 3. Nucleosome panel jobs
    n_jobs = state.__dict__.get("nuc_jobs") if hasattr(state, "__dict__") else None
    if isinstance(n_jobs, dict):
        for jid, job in list(n_jobs.items()):
            if isinstance(job, dict) and job.get("status") in _ACTIVE_JOB_STATUSES:
                running.append({"kind": "nuc", "job_id": str(jid), "status": job.get("status")})

    # 3b. Lab pack accessibility jobs
    a_jobs = state.__dict__.get("accessibility_jobs") if hasattr(state, "__dict__") else None
    if isinstance(a_jobs, dict):
        for jid, job in list(a_jobs.items()):
            if isinstance(job, dict) and job.get("status") in _ACTIVE_JOB_STATUSES:
                running.append({"kind": "accessibility", "job_id": str(jid), "status": job.get("status")})

    # 4. Foreground analysis activities tracked on this workspace (cluster fits, refills, hub/nuc/consensus/popout)
    try:
        from services.server_activity import list_activities_for_state
        acts = list_activities_for_state(state, include_background=False, include_global=False)
    except Exception:
        acts = []
    for act in acts or []:
        if not isinstance(act, dict):
            continue
        if act.get("background"):
            continue
        kind = str(act.get("kind") or "")
        if kind in (
            "cluster_fit", "refill", "consensus", "consensus_job",
            "scan", "hub_scan", "hub_assoc", "nuc", "nuc_job",
            "popout_materialize", "pipeline_job",
        ):
            running.append({"kind": kind, "activity_id": act.get("id"), "label": act.get("label")})

    return running


def _state_rule_layers(datasets: list[dict[str, Any]]) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    for ds in datasets or []:
        if not isinstance(ds, dict):
            continue
        ds_id = str(ds.get("id") or "")
        derived = ds.get("derived_layers") or {}
        if not isinstance(derived, dict):
            continue
        for layer_name, meta in derived.items():
            if isinstance(meta, dict) and meta.get("kind") == "state-rules":
                found.append({"dataset_id": ds_id, "layer": str(layer_name)})
    return found


def _provisional_meta_locus(state: Any, frontend_state: dict[str, Any]) -> Optional[dict[str, Any]]:
    meta = frontend_state.get("metaLocus") if isinstance(frontend_state, dict) else None
    if not isinstance(meta, dict):
        return None
    status = str(meta.get("status") or "").lower()
    if meta.get("provisional") is True or status in ("building", "pending", "provisional", "running"):
        return {"pool_id": meta.get("pool_id"), "status": status or "provisional"}
    pool_id = meta.get("pool_id")
    if pool_id:
        try:
            from services import meta_locus_jobs as mlj
            pool = mlj.get_pool(pool_id) if hasattr(mlj, "get_pool") else None
            if pool is not None and getattr(pool, "status", "ready") not in ("ready", "complete"):
                return {"pool_id": str(pool_id), "status": str(getattr(pool, "status", "building"))}
        except Exception:
            pass
    return None


_REMOTE_URL_PREFIXES = ("s3://", "gs://", "ssh://", "http://", "https://", "ftp://")


def _is_remote_ref_path(path: Any) -> bool:
    if not isinstance(path, str):
        return False
    low = path.strip().lower()
    return low.startswith(_REMOTE_URL_PREFIXES)


def _live_lift_datasets(session: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for ds in session.get("datasets") or []:
        if not isinstance(ds, dict):
            continue
        if (
            ds.get("data_type") == "bam_livelift"
            or bool(ds.get("live_lift"))
            or bool(ds.get("lift_source_of"))
        ):
            found.append({
                "id": ds.get("id"),
                "label": ds.get("label"),
                "data_type": ds.get("data_type"),
                "lift_source_of": ds.get("lift_source_of"),
            })
    return found


def _remote_sources_in_session(session: dict[str, Any]) -> list[dict[str, Any]]:
    from services.session_files import _session_refs, session_remote_refs
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(kind: str, ref: str, label: Optional[str] = None) -> None:
        key = f"{kind}:{ref}"
        if key in seen:
            return
        seen.add(key)
        found.append({"kind": kind, "path": ref, "label": label})

    raw_ds_list = session.get("datasets")
    for ds in (raw_ds_list if isinstance(raw_ds_list, list) else []):
        if not isinstance(ds, dict):
            continue
        raw_paths = ds.get("paths")
        paths_list = raw_paths if isinstance(raw_paths, list) else []
        if ds.get("is_remote"):
            add("dataset", str(paths_list[0] if paths_list else ds.get("id") or "remote"), ds.get("label"))
        for p in paths_list:
            if _is_remote_ref_path(p):
                add("dataset", str(p), ds.get("label"))
        pool = ds.get("read_pool")
        if isinstance(pool, dict):
            raw_sp = pool.get("source_paths")
            for p in (raw_sp if isinstance(raw_sp, list) else []):
                if _is_remote_ref_path(p):
                    add("dataset", str(p), ds.get("label"))
    raw_ov = session.get("overlays")
    for ov in (raw_ov if isinstance(raw_ov, list) else []):
        if isinstance(ov, dict) and _is_remote_ref_path(ov.get("path")):
            add("overlay", str(ov["path"]), ov.get("label"))
    raw_tr = session.get("orthogonal_tracks")
    for tr in (raw_tr if isinstance(raw_tr, list) else []):
        if isinstance(tr, dict) and _is_remote_ref_path(tr.get("path")):
            add("track", str(tr["path"]), tr.get("label"))
    gtf = session.get("gtf") if isinstance(session.get("gtf"), dict) else {}
    if _is_remote_ref_path(gtf.get("path")):
        add("gtf", str(gtf["path"]))
    ref = session.get("reference") if isinstance(session.get("reference"), dict) else {}
    if _is_remote_ref_path(ref.get("fasta_path")):
        add("reference", str(ref["fasta_path"]))
    if _is_remote_ref_path(ref.get("gtf_path")):
        add("reference_gtf", str(ref["gtf_path"]))
    raw_pairs = ref.get("pairs")
    for pair in (raw_pairs if isinstance(raw_pairs, list) else []):
        if isinstance(pair, dict):
            if _is_remote_ref_path(pair.get("fasta")):
                add("reference", str(pair["fasta"]))
            if _is_remote_ref_path(pair.get("annotation")):
                add("annotation", str(pair["annotation"]))
    raw_plasmids = ref.get("plasmids")
    for p in (raw_plasmids if isinstance(raw_plasmids, list) else []):
        if _is_remote_ref_path(p):
            add("plasmid", str(p))
    cm = session.get("contact_map")
    if isinstance(cm, dict):
        for k in ("cool_file", "bigbed_file", "path", "url", "file"):
            if _is_remote_ref_path(cm.get(k)):
                add("contact_map", str(cm[k]))
    pg_block = session.get("panel_genomes")
    pg_candidates: list[Any] = []
    if isinstance(pg_block, dict):
        if isinstance(pg_block.get("contexts"), dict):
            pg_candidates.extend(pg_block["contexts"].values())
        if isinstance(pg_block.get("genomes"), list):
            pg_candidates.extend(pg_block["genomes"])
        pg_candidates.extend(v for k, v in pg_block.items() if k not in ("contexts", "genomes"))
    elif isinstance(pg_block, list):
        pg_candidates.extend(pg_block)
    for pg in pg_candidates:
        if isinstance(pg, dict):
            for k in ("fasta_path", "gtf_path", "path", "fasta", "gtf"):
                if _is_remote_ref_path(pg.get(k)):
                    add("panel_genome", str(pg[k]))
    ann_obj = session.get("annotations") if isinstance(session.get("annotations"), dict) else {}
    raw_ann_files = ann_obj.get("files")
    for ann in (raw_ann_files if isinstance(raw_ann_files, list) else []):
        if isinstance(ann, dict) and _is_remote_ref_path(ann.get("path")):
            add("annotation", str(ann["path"]), ann.get("label"))
    for rref in _session_refs(session, _is_remote_ref_path):
        if isinstance(rref, dict) and rref.get("path"):
            add(str(rref.get("kind") or "remote"), str(rref["path"]), rref.get("label"))
    for rref in session_remote_refs(session):
        if isinstance(rref, dict) and rref.get("path"):
            add(str(rref.get("kind") or "remote"), str(rref["path"]), rref.get("label"))
    return found


def _active_meta_locus(session: dict[str, Any], frontend_state: dict[str, Any]) -> Optional[dict[str, Any]]:
    meta = frontend_state.get("metaLocus") if isinstance(frontend_state, dict) else None
    if not isinstance(meta, dict) and isinstance(session.get("frontend"), dict):
        meta = session["frontend"].get("metaLocus")
    if isinstance(meta, dict):
        if any(meta.get(k) for k in ("active", "pool_id", "bed_path", "chrom", "status", "regions")):
            return {
                "pool_id": meta.get("pool_id"),
                "bed_path": meta.get("bed_path"),
                "status": meta.get("status") or "ready",
            }
    sess_meta = session.get("meta_locus")
    if isinstance(sess_meta, dict) and any(sess_meta.get(k) for k in ("pool_id", "bed_path", "chrom", "status")):
        return {
            "pool_id": sess_meta.get("pool_id"),
            "bed_path": sess_meta.get("bed_path"),
            "status": sess_meta.get("status") or "ready",
        }
    vp = session.get("viewport") if isinstance(session.get("viewport"), dict) else {}
    chrom = str(vp.get("chrom") or "")
    if chrom.startswith("meta:") or chrom.startswith("__meta__"):
        return {"chrom": chrom, "status": "active"}
    return None


def _valid_embedded_hub_bundle(bundle: Any, *, used_bytes: int = 0) -> Optional[int]:
    """Validate an embedded Hub scan archive via the shared scan archive decoder.

    Returns the archive's validated uncompressed byte size on success, or ``None`` if invalid.
    """
    from services.scan.session import validate_scan_archive_bundle
    try:
        _raw, size, _manifest = validate_scan_archive_bundle(bundle, used_bytes=used_bytes)
        return size
    except Exception:
        return None


def _unembedded_hub_scans(session: dict[str, Any]) -> list[dict[str, Any]]:
    frontend = session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
    raw_hub = frontend.get("featureHub")
    bad: list[dict[str, Any]] = []
    if raw_hub is not None and not isinstance(raw_hub, dict):
        bad.append({
            "scan_id": None,
            "path": None,
            "embedding": "embedded",
            "reason": "Frontend featureHub must be an object.",
        })
        return bad
    hub = raw_hub if isinstance(raw_hub, dict) else {}
    scans: list[Any] = []
    if "scans" in hub and hub.get("scans") is not None:
        if not isinstance(hub.get("scans"), list):
            bad.append({
                "scan_id": None,
                "path": None,
                "embedding": "embedded",
                "reason": "Frontend featureHub.scans must be a list.",
            })
            return bad
        scans.extend(hub["scans"])
    if "hubScans" in frontend and frontend.get("hubScans") is not None:
        if not isinstance(frontend.get("hubScans"), list):
            bad.append({
                "scan_id": None,
                "path": None,
                "embedding": "embedded",
                "reason": "Frontend hubScans must be a list.",
            })
            return bad
        scans.extend(frontend["hubScans"])
    raw_bundles = session.get("hub_scans")

    # services/scan/session.py:restore_scans and check_restore_preflight ONLY support list-form
    # hub_scans ([{scanId, path, size, sha256, archive}, ...]); refuse dict/other forms consistently!
    if raw_bundles is not None and not isinstance(raw_bundles, list):
        bad.append({
            "scan_id": None,
            "path": None,
            "embedding": "embedded",
            "reason": "Session hub_scans must be a list of archive objects matching restore_scans.",
        })
        return bad

    list_bundles: dict[tuple[str, str], dict[str, Any]] = {}
    seen_archive_scan_ids: set[str] = set()
    if isinstance(raw_bundles, list):
        for b in raw_bundles:
            if not isinstance(b, dict):
                bad.append({
                    "scan_id": None,
                    "path": None,
                    "embedding": "embedded",
                    "reason": "Malformed non-object entry in session hub_scans.",
                })
                continue
            b_sid = b.get("scanId")
            b_path = b.get("path")
            if not isinstance(b_sid, str) or not b_sid.strip() or not isinstance(b_path, str) or not b_path.strip():
                bad.append({
                    "scan_id": b_sid if isinstance(b_sid, str) else None,
                    "path": b_path if isinstance(b_path, str) else None,
                    "embedding": "embedded",
                    "reason": "Embedded Hub archive must specify non-empty string scanId and path.",
                })
                continue
            key = (b_sid, b_path)
            if key in list_bundles or b_sid in seen_archive_scan_ids:
                bad.append({
                    "scan_id": b_sid,
                    "path": b_path,
                    "embedding": "embedded",
                    "reason": f"Duplicate embedded Hub archive identity for scanId {b_sid!r}.",
                })
                continue
            seen_archive_scan_ids.add(b_sid)
            list_bundles[key] = b

    used_bytes = 0
    seen_bundle_ids: set[int] = set()
    seen_ref_keys: set[tuple[str, str]] = set()
    seen_ref_scan_ids: set[str] = set()
    for ref in scans:
        if not isinstance(ref, dict):
            bad.append({
                "scan_id": None,
                "path": None,
                "embedding": "reference",
                "reason": "Malformed non-object Feature Hub scan reference.",
            })
            continue
        r_sid = ref.get("scanId")
        r_path = ref.get("path")
        emb = ref.get("embedding")
        if not isinstance(r_sid, str) or not r_sid.strip() or not isinstance(r_path, str) or not r_path.strip():
            bad.append({
                "scan_id": r_sid if isinstance(r_sid, str) else None,
                "path": r_path if isinstance(r_path, str) else None,
                "embedding": emb if isinstance(emb, str) else "reference",
                "reason": "Feature Hub scan reference is missing a valid string scanId or path.",
            })
            continue
        ref_key = (r_sid, r_path)
        if ref_key in seen_ref_keys or r_sid in seen_ref_scan_ids:
            bad.append({
                "scan_id": r_sid,
                "path": r_path,
                "embedding": emb if isinstance(emb, str) else "reference",
                "reason": f"Duplicate frontend Feature Hub scan reference for scanId {r_sid!r}.",
            })
            continue
        seen_ref_keys.add(ref_key)
        seen_ref_scan_ids.add(r_sid)
        matched_bundle = None
        if emb == "embedded":
            matched_bundle = list_bundles.get(ref_key)
        validated_size: Optional[int] = None
        if emb == "embedded" and matched_bundle is not None:
            bid = id(matched_bundle)
            if bid in seen_bundle_ids:
                bad.append({
                    "scan_id": r_sid,
                    "path": r_path,
                    "embedding": "embedded",
                    "reason": f"Embedded Feature Hub archive for scanId {r_sid!r} is referenced more than once.",
                })
                continue
            validated_size = _valid_embedded_hub_bundle(
                matched_bundle,
                used_bytes=used_bytes,
            )
            if validated_size is not None:
                seen_bundle_ids.add(bid)
                used_bytes += validated_size
        if validated_size is None:
            bad.append({
                "scan_id": r_sid,
                "path": r_path,
                "embedding": emb if isinstance(emb, str) else "reference",
                "reason": ref.get("rescanPrompt") or "Feature Hub scan is external or missing a valid embedded archive.",
            })
    # Enforce strict 1-to-1 embedded-reference/archive contract (R8-H10):
    # orphan archives in hub_scans with no matching frontend featureHub.scans reference are REJECTED!
    for b in list_bundles.values():
        bid = id(b)
        if bid in seen_bundle_ids:
            continue
        bad.append({
            "scan_id": b.get("scanId"),
            "path": b.get("path"),
            "embedding": "embedded",
            "reason": "Orphan embedded Feature Hub archive has no matching frontend scan reference.",
        })
    return bad


def validate_embedded_hub_scans_contract(session: dict[str, Any]) -> Optional[str]:
    """Validate embedded Feature Hub scan references and archives on active v3 sessions (H07).

    Unlike checkpoints (which refuse external reference-only scans), active v3 sessions may
    keep external reference scans, but any scan declaring ``embedding == 'embedded'`` or any
    archive in ``hub_scans`` MUST satisfy strict canonical/CRC/1-to-1 identity integrity.
    """
    fe = session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
    raw_hub = fe.get("featureHub")
    if raw_hub is not None and not isinstance(raw_hub, dict):
        return "Malformed frontend.featureHub: expected an object"
    hub = raw_hub if isinstance(raw_hub, dict) else {}
    scans: list[Any] = []
    if "scans" in hub and hub.get("scans") is not None:
        if not isinstance(hub.get("scans"), list):
            return "Malformed frontend.featureHub.scans: expected a list"
        scans.extend(hub["scans"])
    if "hubScans" in fe and fe.get("hubScans") is not None:
        if not isinstance(fe.get("hubScans"), list):
            return "Malformed frontend.hubScans: expected a list"
        scans.extend(fe["hubScans"])
    raw_bundles = session.get("hub_scans")
    if raw_bundles is not None and not isinstance(raw_bundles, list):
        return "Malformed session hub_scans: expected a list"
    list_bundles: dict[tuple[str, str], dict[str, Any]] = {}
    seen_archive_sids: set[str] = set()
    for b in (raw_bundles or []):
        if not isinstance(b, dict):
            return "Malformed non-object entry in session hub_scans"
        b_sid = b.get("scanId")
        b_path = b.get("path")
        if not isinstance(b_sid, str) or not b_sid.strip() or not isinstance(b_path, str) or not b_path.strip():
            return "Embedded Hub archive must specify non-empty string scanId and path"
        key = (b_sid, b_path)
        if key in list_bundles or b_sid in seen_archive_sids:
            return f"Duplicate embedded Hub archive identity for scanId '{b_sid}'"
        seen_archive_sids.add(b_sid)
        list_bundles[key] = b
    used_bytes = 0
    seen_bundle_ids: set[int] = set()
    seen_ref_sids: set[str] = set()
    for ref in scans:
        if not isinstance(ref, dict):
            return "Malformed non-object entry in frontend Feature Hub scans"
        r_sid = ref.get("scanId")
        r_path = ref.get("path")
        if not isinstance(r_sid, str) or not r_sid.strip() or not isinstance(r_path, str) or not r_path.strip():
            return "Feature Hub scan reference must specify non-empty string scanId and path"
        if r_sid in seen_ref_sids:
            return f"Duplicate frontend Feature Hub scan reference for scanId '{r_sid}'"
        seen_ref_sids.add(r_sid)
        if ref.get("embedding") == "embedded":
            matched = list_bundles.get((r_sid, r_path))
            if matched is None:
                return f"Embedded Feature Hub scan '{r_sid}' is missing its archive in hub_scans"
            sz = _valid_embedded_hub_bundle(matched, used_bytes=used_bytes)
            if sz is None:
                return f"Embedded Feature Hub archive for '{r_sid}' failed integrity validation"
            seen_bundle_ids.add(id(matched))
            used_bytes += sz
    for b in list_bundles.values():
        if id(b) in seen_bundle_ids:
            continue
        return f"Orphan embedded Feature Hub archive for '{b.get('scanId')}' has no matching frontend scan reference"
    return None


def validate_consensus_runs_block(
    session: dict[str, Any],
    frontend_state: Optional[dict[str, Any]] = None,
    *,
    state: Any = None,
    check_live_active: bool = False,
) -> Optional[tuple[str, dict[str, Any]]]:
    """Validate serialized ``consensus_runs`` with exact restore-path parity.

    Returns ``None`` when valid, or ``(message, details)`` when malformed, inconsistent,
    missing referenced/active runs, or unrestorable by ``restore_session_runs``.
    """
    from services.consensus_workflow import SESSION_RUNS_SCHEMA, _decode_session_run, _run_payload_digest
    from services.oriented_regions import source_ids, validate_result

    fe = frontend_state if isinstance(frontend_state, dict) else (
        session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
    )

    # 0. Strict frontend state structural, refill reference & Gallery completeness validation before publication (R9-H09, R9-M02, R11-H07).
    session_ds_ids = {
        str(d.get("id"))
        for d in (session.get("datasets") or [])
        if isinstance(d, dict) and d.get("id")
    }
    fe_err = validate_frontend_state_types(
        fe,
        check_gallery_completeness=True,
        session_dataset_ids=session_ds_ids,
        session_viewport=session.get("viewport") if isinstance(session.get("viewport"), dict) else None,
    )
    if fe_err:
        is_gallery = "Gallery entry" in fe_err
        raise CheckpointRefusalError(
            "incomplete_gallery_entry" if is_gallery else "corrupt_checkpoint",
            fe_err,
            remediation=(
                "Remove or recompute incomplete kept Gallery cards before saving a checkpoint."
                if is_gallery
                else "Provide valid structured frontend_state fields."
            ),
            status_code=409 if is_gallery else 400,
            category="unsupported" if is_gallery else "validation",
        )
    raw_cr = session.get("consensus_runs")
    if raw_cr is not None:
        if not isinstance(raw_cr, dict):
            return ("Frozen footprint-class runs block is malformed and cannot be restored exactly.", {})
        has_cr_content = bool(raw_cr.get("runs") or raw_cr.get("active_job") is not None or ("schema" in raw_cr))
        if has_cr_content and raw_cr.get("schema") != SESSION_RUNS_SCHEMA:
            return (
                f"Frozen footprint-class runs block has unsupported schema {raw_cr.get('schema')!r} (expected {SESSION_RUNS_SCHEMA!r}).",
                {"schema": raw_cr.get("schema"), "expected_schema": SESSION_RUNS_SCHEMA},
            )
    cr_block = raw_cr if isinstance(raw_cr, dict) else {}
    raw_runs_list = cr_block.get("runs")
    if raw_runs_list is not None and not isinstance(raw_runs_list, list):
        return ("Frozen footprint-class runs list is malformed.", {})

    exported_runs: list[dict[str, Any]] = []
    exported_ids: set[str] = set()
    for r in (raw_runs_list or []):
        if not isinstance(r, dict):
            return ("Frozen footprint-class run entry must be an object.", {})
        jid = r.get("job_id")
        if not isinstance(jid, str) or not jid.strip():
            return ("Frozen footprint-class run entry is missing a valid string job_id.", {})
        if jid in exported_ids:
            return (f"Duplicate frozen footprint-class job_id {jid!r}.", {"duplicate_job_id": jid})
        exported_ids.add(jid)
        exported_runs.append(r)

    active_job = cr_block.get("active_job")
    if active_job is not None:
        if not isinstance(active_job, str) or not active_job.strip():
            return (
                f"Frozen footprint-class active_job must be a non-empty string, got {type(active_job).__name__}.",
                {"active_job": active_job},
            )

    wanted_runs: list[str] = []
    raw_groups = (fe or {}).get("footprintGroups")
    if raw_groups is not None and not isinstance(raw_groups, list):
        return ("Saved frontend.footprintGroups must be a list.", {})
    for grp in (raw_groups or []):
        if isinstance(grp, dict) and grp.get("consensusJobId") is not None:
            cjid = grp["consensusJobId"]
            if not isinstance(cjid, str) or not cjid.strip():
                return ("Saved footprint group references a non-string consensusJobId.", {})
            wanted_runs.append(cjid)
    if isinstance(fe, dict) and fe.get("consensusJobId") is not None:
        fcjid = fe["consensusJobId"]
        if not isinstance(fcjid, str) or not fcjid.strip():
            return ("Frontend consensusJobId must be a non-empty string.", {})
        wanted_runs.append(fcjid)
    if active_job is not None:
        wanted_runs.append(active_job)
    if check_live_active and state is not None and hasattr(state, "__dict__"):
        active_cw = state.__dict__.get("consensus_workflow_active")
        if active_cw:
            wanted_runs.append(str(active_cw))

    if wanted_runs:
        missing_runs = sorted({rid for rid in wanted_runs if rid not in exported_ids})
        if missing_runs:
            return (
                "One or more referenced or active footprint-class runs could not be frozen into this checkpoint.",
                {"missing_consensus_runs": missing_runs},
            )

    session_ds_by_id: dict[str, dict[str, Any]] = {}
    for d in (session.get("datasets") or []):
        if isinstance(d, dict) and isinstance(d.get("id"), str) and d.get("id"):
            session_ds_by_id[str(d["id"])] = d

    if exported_runs:
        from services.consensus_workflow import _index as _consensus_index, _runtime as _consensus_runtime
        bad_runs: list[dict[str, str]] = []
        for run in exported_runs:
            jid = str(run["job_id"])
            try:
                decoded = _decode_session_run(run)
                saved_digest = run.get("digest")
                if saved_digest and _run_payload_digest(decoded) != saved_digest:
                    raise ValueError("frozen run payload digest mismatch")
                result = decoded.get("result")
                if not isinstance(result, dict):
                    raise ValueError("frozen run payload missing result object")
                manifest = result.get("manifest")
                if not isinstance(manifest, dict):
                    raise ValueError("frozen run result is missing required manifest object")
                if not isinstance(manifest.get("parameters"), dict):
                    raise ValueError("frozen run manifest is missing required parameters object")
                region = manifest.get("region")
                if not isinstance(region, dict):
                    raise ValueError("frozen run manifest is missing required region object")
                _RESERVED_REGION_KWARGS = {
                    "dataset_ids", "chemistry_overrides", "parameters",
                    "region_source", "region_label", "region_windows",
                }
                conflicting_keys = _RESERVED_REGION_KWARGS.intersection(region.keys())
                if conflicting_keys:
                    raise ValueError(
                        f"frozen run manifest.region contains reserved keys {sorted(conflicting_keys)!r}"
                    )
                m_datasets = manifest.get("datasets")
                if not isinstance(m_datasets, list) or not m_datasets:
                    raise ValueError("frozen run manifest is missing required datasets list")
                for mds in m_datasets:
                    if not isinstance(mds, dict) or not isinstance(mds.get("dataset_id"), str) or not mds["dataset_id"].strip() or "chemistry" not in mds:
                        raise ValueError("frozen run manifest datasets entry is missing dataset_id or chemistry")
                if not isinstance(result.get("datasets"), dict) or not result["datasets"]:
                    raise ValueError("frozen run result is missing required datasets map")
                validate_result(result)
                # Run the COMPLETE _install_result() + _summary() dry-run validation path (R8-H11):
                # parses options, checks region/region_datasets/manifest.datasets/chemistry_overrides,
                # runs _index(), restores curation history, validates scored_units, and runs _summary().
                from services.consensus_workflow import validate_frozen_run_installable
                validate_frozen_run_installable(
                    result,
                    filters=decoded.get("filters"),
                    scored_units=decoded.get("scored_units"),
                    curation=decoded.get("manual_curation"),
                    region_meta=decoded.get("region"),
                )

                req_ids = source_ids(result)
                if not req_ids:
                    raise ValueError("frozen run result has no source dataset ids")
                sources = run.get("sources")
                if not isinstance(sources, dict) or not sources:
                    raise ValueError("frozen run is missing required sources metadata")
                if set(sources.keys()) != set(req_ids):
                    raise ValueError(
                        f"frozen run sources keys {sorted(sources.keys())!r} do not match required dataset ids {sorted(req_ids)!r}"
                    )
                file_fps = session.get("file_fingerprints") if isinstance(session.get("file_fingerprints"), dict) else {}
                for sid in req_ids:
                    row = sources.get(sid)
                    if not isinstance(row, dict):
                        raise ValueError(f"frozen run sources entry for dataset {sid!r} must be an object")
                    src_paths = row.get("paths")
                    src_files = row.get("files")
                    if (
                        not isinstance(src_paths, list)
                        or not src_paths
                        or not all(isinstance(p, str) and bool(p.strip()) for p in src_paths)
                    ):
                        raise ValueError(f"frozen run sources.paths for dataset {sid!r} must be a non-empty list of paths")
                    if (
                        not isinstance(src_files, list)
                        or not src_files
                        or any(
                            not isinstance(f, (list, tuple))
                            or len(f) < 2
                            or not isinstance(f[0], str)
                            or not f[0].strip()
                            or isinstance(f[1], bool)
                            or not isinstance(f[1], int)
                            or f[1] < 0
                            for f in src_files
                        )
                    ):
                        raise ValueError(f"frozen run sources.files for dataset {sid!r} must be non-empty [path, size, ...] entries")
                    if sid not in session_ds_by_id:
                        raise ValueError(f"frozen run references dataset {sid!r} absent from session datasets")
                    ds_entry = session_ds_by_id[sid]
                    ds_paths = ds_entry.get("paths")
                    if not isinstance(ds_paths, list) or ds_paths != src_paths:
                        raise ValueError(f"frozen run sources.paths for dataset {sid!r} do not match declared session dataset paths")
                    # Reconstruct exact allowed evidence paths (dataset paths + companion layers) matching _snapshot() (H08).
                    allowed_evidence: list[str] = list(ds_paths)
                    comp = ds_entry.get("companion_layers")
                    if isinstance(comp, dict):
                        for grp in comp.values():
                            for cp in ([grp] if isinstance(grp, str) else (grp if isinstance(grp, list) else [])):
                                if isinstance(cp, str) and cp and cp not in allowed_evidence:
                                    allowed_evidence.append(cp)
                    recorded_file_paths = [str(f[0]) for f in src_files]
                    if recorded_file_paths != allowed_evidence:
                        raise ValueError(
                            f"frozen run sources.files for dataset {sid!r} do not match declared dataset evidence files"
                        )
                    for f_entry in src_files:
                        fpath, fsize = str(f_entry[0]), int(f_entry[1])
                        fp_entry = file_fps.get(fpath)
                        if isinstance(fp_entry, dict) and isinstance(fp_entry.get("size"), int) and fp_entry["size"] != fsize:
                            raise ValueError(
                                f"frozen run source file size for {fpath!r} disagrees with session file fingerprint"
                            )
                        if os.path.isfile(fpath):
                            try:
                                if os.path.getsize(fpath) != fsize:
                                    raise ValueError(
                                        f"frozen run source file size for {fpath!r} does not match file on disk"
                                    )
                            except OSError:
                                pass
            except Exception as exc:
                bad_runs.append({"job_id": jid, "error": str(exc)})
        if bad_runs:
            return (
                "One or more frozen footprint-class runs failed integrity, source, or restore decoder validation and cannot be restored exactly.",
                {"invalid_consensus_runs": bad_runs},
            )
    return None


def check_serialized_session_eligibility(
    session: dict[str, Any],
    frontend_state: Optional[dict[str, Any]] = None,
    *,
    state: Any = None,
    check_live_active: bool = False,
) -> None:
    """Shared exact-snapshot Phase 3 eligibility check enforced across capture, bundle import, and restore."""
    fe = frontend_state if isinstance(frontend_state, dict) else (
        session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
    )

    # 0. Strict frontend state structural, refill reference & Gallery completeness validation before publication (R9-H09, R9-M02, R11-H07).
    session_ds_ids = {
        str(d.get("id"))
        for d in (session.get("datasets") or [])
        if isinstance(d, dict) and d.get("id")
    }
    fe_err = validate_frontend_state_types(
        fe,
        check_gallery_completeness=True,
        session_dataset_ids=session_ds_ids,
        session_viewport=session.get("viewport") if isinstance(session.get("viewport"), dict) else None,
    )
    if fe_err:
        is_gallery = "Gallery entry" in fe_err
        raise CheckpointRefusalError(
            "incomplete_gallery_entry" if is_gallery else "corrupt_checkpoint",
            fe_err,
            remediation=(
                "Remove or recompute incomplete kept Gallery cards before saving a checkpoint."
                if is_gallery
                else "Provide valid structured frontend_state fields."
            ),
            status_code=409 if is_gallery else 400,
            category="unsupported" if is_gallery else "validation",
        )

    # 1. Active state-rule derived layers
    sr_layers = _state_rule_layers(session.get("datasets") or [])
    if sr_layers:
        raise CheckpointRefusalError(
            "unsupported_state_rule_layers",
            "Checkpoints do not yet bundle state-rule cached layers for exact restoration.",
            remediation="Export these layers to a .fiberlayers bundle or clear state-rule layers before creating a checkpoint.",
            details={"state_rule_layers": sr_layers},
            category="unsupported",
        )

    # 2. Provisional or active meta-locus pool (Phase 3)
    prov_meta = _provisional_meta_locus(state, fe)
    if prov_meta is not None:
        raise CheckpointRefusalError(
            "provisional_meta_locus_pool",
            "Cannot commit an exact checkpoint while a meta-locus pool is still building or provisional.",
            remediation="Wait for the meta-locus pool to finish building, then capture the checkpoint.",
            details={"meta_locus": prov_meta},
            category="unsupported",
        )
    active_meta = _active_meta_locus(session, fe)
    if active_meta is not None:
        raise CheckpointRefusalError(
            "unsupported_meta_locus",
            "Checkpoints do not yet support meta-locus views (arrives in Phase 3).",
            remediation="Exit meta-locus mode before creating an exact checkpoint.",
            details={"meta_locus": active_meta},
            category="unsupported",
        )

    # 3. Live-lift datasets or live-lift source views (Phase 3)
    ll_datasets = _live_lift_datasets(session)
    if ll_datasets:
        raise CheckpointRefusalError(
            "unsupported_live_lift",
            "Checkpoints do not yet support live-lift datasets or live-lift source views (arrives in Phase 3).",
            remediation="Close live-lift panels before creating an exact checkpoint.",
            details={"live_lift_datasets": ll_datasets},
            category="unsupported",
        )

    # 4. Remote sources (S3/GCS/SSH/HTTP/HTTPS/FTP across datasets, references, overlays, tracks, contact maps)
    remote_refs = _remote_sources_in_session(session)
    if remote_refs:
        raise CheckpointRefusalError(
            "unsupported_remote_source",
            "Checkpoints do not yet guarantee exact restoration of remote datasets or remote source URLs (arrives in Phase 3).",
            remediation="Use local files or Export session instead of Checkpoints for remote sources.",
            details={"remote_sources": remote_refs},
            category="unsupported",
        )

    # 5. Unembedded / invalid Feature Hub scans (Phase 3)
    unembedded = _unembedded_hub_scans(session)
    if unembedded:
        raise CheckpointRefusalError(
            "unsupported_unembedded_hub_scan",
            "One or more Feature Hub scans are external or missing a valid embedded archive and cannot be restored exactly yet.",
            remediation="Close external or oversized Hub scans before creating a checkpoint.",
            details={"scans": unembedded},
            category="unsupported",
        )

    # 6. Serialized temporary tracks (cannot be restored identically across sessions)
    serialized_temp_tracks: list[dict[str, Any]] = []
    for track_key in ("orthogonal_tracks", "tracks"):
        raw_tlist = session.get(track_key)
        if raw_tlist is not None and not isinstance(raw_tlist, list):
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Malformed session field {track_key!r}: expected a list.",
                status_code=400,
                category="validation",
            )
        for t in (raw_tlist or []):
            if isinstance(t, dict) and t.get("temporary"):
                serialized_temp_tracks.append({"label": t.get("label") or t.get("path") or "temporary"})
    if serialized_temp_tracks:
        raise CheckpointRefusalError(
            "unsupported_temporary_tracks",
            "Checkpoints cannot yet preserve temporary tracks (such as temporary sequence-search hits).",
            remediation="Remove temporary tracks before creating or restoring a checkpoint.",
            details={"temporary_tracks": serialized_temp_tracks},
            category="unsupported",
        )

    # 7. Frozen consensus runs must have valid schema, unique string IDs, complete sources, and fit decoder budgets
    cr_err = validate_consensus_runs_block(
        session,
        fe,
        state=state,
        check_live_active=check_live_active,
    )
    if cr_err is not None:
        msg, details = cr_err
        raise CheckpointRefusalError(
            "incomplete_consensus_export",
            msg,
            remediation="Remove or re-run invalid/unavailable footprint-class runs before checkpointing.",
            details=details,
            category="unsupported",
        )

    # 8. Frozen Accessibility runs must have valid schema, unique non-empty job_ids, bounded count, and decodable payloads (R19-H05)
    if "accessibility_runs" in session and session["accessibility_runs"] is not None:
        try:
            from lab.services.accessibility_workflow import validate_accessibility_runs_block
        except ImportError:
            validate_accessibility_runs_block = None
        if validate_accessibility_runs_block is not None:
            acc_err = validate_accessibility_runs_block(session)
            if acc_err is not None:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Invalid accessibility_runs block in session: {acc_err}",
                    remediation="Remove or re-run invalid Accessibility runs before saving or restoring.",
                    status_code=400,
                    category="validation",
                )


def check_live_workspace_exact_eligibility_locked(
    state: Any,
    *,
    dafc_state: Any = None,
) -> None:
    """Pure in-memory live-workspace eligibility checks shared by checkpoint capture AND exact v3 export (R19-H06, R19-H09).

    Runs BEFORE live-only fields (temporary tracks, active nucleosome configs, unbacked in-memory plasmids)
    are omitted during serialization! Performs ZERO filesystem I/O.
    """
    # 1. Running jobs
    active = find_active_jobs(state)
    if active:
        kinds = ", ".join(sorted({a["kind"] for a in active}))
        raise CheckpointRefusalError(
            "active_jobs_running",
            f"Cannot capture an exact snapshot while analysis jobs are still running ({kinds}).",
            remediation="Wait for the running analysis jobs to finish (or cancel them) and try again.",
            details={"active_jobs": active},
            category="active_job",
        )

    # 2. Active nucleosome panel configurations (disposed on session replacement in Phase 1/2)
    nuc_active = state.__dict__.get("nuc_active") if hasattr(state, "__dict__") else None
    if isinstance(nuc_active, dict) and nuc_active:
        raise CheckpointRefusalError(
            "unsupported_nuc_configuration",
            "Checkpoints do not yet persist active nucleosome panel calibrations for exact restoration.",
            remediation="Clear active nucleosome calibrations before creating an exact checkpoint or v3 export (persistence arrives in Phase 3).",
            details={"dataset_ids": sorted(str(k) for k in nuc_active.keys())},
            category="unsupported",
        )

    # 3. Live temporary tracks (sequence search hits omitted from session core)
    temp_tracks = [
        {"label": t.get("label") or t.get("path") or "temporary"}
        for t in (getattr(state, "orthogonal_tracks", None) or [])
        if isinstance(t, dict) and t.get("temporary")
    ]
    if temp_tracks:
        raise CheckpointRefusalError(
            "unsupported_temporary_tracks",
            "Checkpoints cannot yet preserve temporary tracks (such as temporary sequence-search hits).",
            remediation="Remove temporary tracks before creating an exact checkpoint or v3 export.",
            details={"temporary_tracks": temp_tracks},
            category="unsupported",
        )

    # 4. Unbacked in-memory plasmid-only references (R19-H09):
    #    Supplemental plasmids backed by real plasmid_map files ARE supported across capture & restore;
    #    synthetic in-memory plasmid sequences without backing file paths cannot be reconstructed!
    p_seqs = getattr(state, "plasmid_sequences", None) or {}
    p_meta = getattr(state, "plasmid_metadata", None) or {}
    cur_g = getattr(state, "current_genome", None)
    if cur_g == "plasmids" or (isinstance(p_seqs, dict) and p_seqs):
        unbacked = [
            str(name)
            for name in p_seqs
            if not (isinstance(p_meta.get(name), dict) and p_meta[name].get("source") == "plasmid_map" and p_meta[name].get("path"))
        ]
        if unbacked or (cur_g == "plasmids" and not p_seqs):
            raise CheckpointRefusalError(
                "unsupported_unbacked_plasmid_reference",
                "Supplemental plasmid reference has no backing map file on disk and cannot be restored exactly.",
                remediation="Load plasmid maps from files on disk before creating an exact checkpoint or v3 export.",
                details={"unbacked_plasmids": unbacked},
                category="unsupported",
            )

    # 5. Live remote contact map loaded in DAF-C
    loaded_cool = getattr(dafc_state, "cool_file", None) if dafc_state is not None else None
    if _is_remote_ref_path(loaded_cool):
        raise CheckpointRefusalError(
            "unsupported_remote_source",
            "Checkpoints do not yet support remote contact map sources (arrives in Phase 3).",
            remediation="Unload the remote contact map before creating an exact checkpoint or v3 export.",
            details={"remote_sources": [{"kind": "contact_map", "path": str(loaded_cool)}]},
            category="unsupported",
        )

    # 6. Cross-workspace contact map on an independent workspace (ws-*)
    from services.runtime import current_workspace_id
    if current_workspace_id() is not None and loaded_cool:
        raise CheckpointRefusalError(
            "unsupported_shared_contact_map",
            "Independent workspaces share the contact map (DAF-C) and cannot capture or restore it independently yet.",
            remediation="Unload the contact map or perform this action from the main workspace.",
            details={"contact_map": {"cool_file": loaded_cool}},
            category="unsupported",
        )


def check_capture_refusals(
    state: Any,
    session: dict[str, Any],
    frontend_state: dict[str, Any],
    *,
    panel_read_scopes: Optional[dict[str, Any]] = None,
    require_displayed_scope: bool = False,
    dafc_state: Any = None,
    request: Any = None,
) -> None:
    """Enforce explicit Phase 1/2/3 refusals before committing a checkpoint."""
    check_mode_allowed(request=request)

    # 1-3, 5-6. Shared live-workspace exact eligibility checks (active jobs, nuc_active, temporary tracks,
    #           unbacked plasmid-only references, remote/shared contact maps) (R19-H06, R19-H09).
    check_live_workspace_exact_eligibility_locked(state, dafc_state=dafc_state)

    # 4. Shared serialized Phase 3 eligibility checks (state-rule layers, meta-locus, live-lift,
    #    remote sources including remote contact maps, unembedded/invalid Hub scans, serialized
    #    temporary tracks, missing referenced/active consensus runs, oversized/invalid consensus runs,
    #    accessibility runs)
    check_serialized_session_eligibility(session, frontend_state, state=state, check_live_active=True)

    # 4b. Apply the EXACT same backend structural & clustering/refill validator at capture time
    #     that restore preflight enforces so capture NEVER persists or mints protection for an
    #     unrestorable checkpoint (R16-H05, R17-H06)!
    from services.sessions_endpoint import validate_session_structure
    cap_has_sig = (
        any(bool(getattr(d, "has_signal_tags", False) or getattr(d, "signal_tags", False)) for d in (getattr(state, "datasets", None) or {}).values())
        if state is not None else None
    )
    cap_struct_err = validate_session_structure(
        session,
        validate_consensus=False,
        datasets_have_signal_tags=cap_has_sig,
    )
    if cap_struct_err:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Workspace session contains invalid or inconsistent state that cannot be checkpointed: {cap_struct_err}",
            status_code=409,
            category="validation",
        )

    # 6b. Independent workspace serialized contact map check
    from services.runtime import current_workspace_id
    if current_workspace_id() is not None and session.get("contact_map"):
        raise CheckpointRefusalError(
            "unsupported_shared_contact_map",
            "Independent workspaces share the contact map (DAF-C) and cannot capture or restore it independently yet.",
            remediation="Unload the contact map or create the checkpoint from the main workspace.",
            details={"contact_map": session.get("contact_map")},
            category="unsupported",
        )

    # 8. Headless/browser/recovery exact displayed-read scope requirement: EVERY declared dataset panel
    #    must be valid and EVERY visible dataset panel must have a settled displayed_ids scope (R11-H06, R14-H11, R16-H10).
    required_targets = required_visible_panel_targets(session, frontend_state, strict=True)
    validate_panel_scope_identities(
        panel_read_scopes,
        session,
        frontend_state,
        code="corrupt_checkpoint",
        status_code=400,
    )
    if require_displayed_scope and required_targets:
        scopes_map = panel_read_scopes if isinstance(panel_read_scopes, dict) else {}
        missing_scopes: list[str] = []
        for skey, did in required_targets:
            sc = scopes_map.get(skey)
            if (
                not isinstance(sc, dict)
                or not isinstance(sc.get("displayed_ids"), list)
                or str(sc.get("dataset_id") or "") != did
            ):
                missing_scopes.append(skey)
        if missing_scopes:
            raise CheckpointRefusalError(
                "no_displayed_read_scope",
                "No displayed read scope is available for one or more visible panels in this workspace. Open the browser or provide an explicit panel scope before creating an exact checkpoint.",
                remediation="Open the browser tab for this workspace or pass explicit panel_read_scopes covering every visible panel.",
                details={"missing_panels": missing_scopes},
            )


def check_restore_preflight(
    state: Any,
    payload: dict[str, Any],
    *,
    path_mapping: Optional[dict[str, str]] = None,
    dafc_state: Any = None,
    record: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Phase A preflight validation: inspect integrity, dependencies, packs, and refusals without mutating state."""
    check_mode_allowed()

    if not isinstance(payload, dict) or payload.get("schema") != CHECKPOINT_PAYLOAD_SCHEMA:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            "Checkpoint payload has an unsupported or missing schema.",
            remediation="Delete this checkpoint or recreate it from a working state.",
        )

    expected_digest = payload.get("content_digest")
    if not expected_digest or compute_payload_content_digest(payload) != expected_digest:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            "Checkpoint payload failed integrity verification (content digest mismatch).",
            remediation="The stored checkpoint data may be corrupted; do not restore it.",
            details={"expected_digest": expected_digest},
        )

    session = payload.get("session")
    if not isinstance(session, dict):
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            "Checkpoint payload is missing its session core.",
        )

    # Cross-workspace shared contact map refusal: reject whenever an independent workspace restore
    # would touch (load OR clear) a shared contact map!
    from services.runtime import current_workspace_id
    loaded_cool = getattr(dafc_state, "cool_file", None) if dafc_state is not None else None
    if current_workspace_id() is not None and (session.get("contact_map") or loaded_cool):
        raise CheckpointRefusalError(
            "unsupported_shared_contact_map",
            "Cannot restore a checkpoint in an independent workspace while a shared contact map (DAF-C) is loaded or saved.",
            remediation="Unload the shared contact map or restore this checkpoint in the main workspace instead.",
            details={"contact_map": session.get("contact_map"), "loaded_cool_file": loaded_cool},
        )

    # 1) Top-level structural type check first so malformed fields return typed corrupt_checkpoint.
    from services.sessions_endpoint import validate_read_settings_block, validate_session_structure, validate_session_top_level_types
    type_err = validate_session_top_level_types(session)
    if type_err:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Checkpoint session structure is malformed: {type_err}",
        )
    if payload.get("read_settings") is not None:
        rs_err = validate_read_settings_block(payload.get("read_settings"))
        if rs_err:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Checkpoint payload read_settings is malformed: {rs_err}",
            )

    # 2) Enforce full serialized Phase 3 eligibility on restore too (rejects crafted/legacy
    # digest-valid payloads carrying meta-locus, live-lift, remote sources, unembedded Hub scans, etc.).
    # Do NOT consult unrelated live workspace consensus_workflow_active when preflighting a historical checkpoint!
    check_serialized_session_eligibility(session, state=None, check_live_active=False)

    # 3) Enforce cross-reference & declared-resource validation (dangling clustering / panel_genomes, etc.).
    struct_err = validate_session_structure(session, validate_consensus=False)
    if struct_err:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Checkpoint session contains invalid or dangling resource declarations: {struct_err}",
        )

    # 3b) Strictly validate panel_read_scopes (dangling dataset_id, malformed included_ids/coords, canonical collisions),
    # capture_mode consistency between record summary & payload, valid declared dataset panels, AND complete
    # visible-panel displayed-read coverage on browser-captured payloads (H09, R8-H12, R13-H15, R14-H11).
    validate_panel_read_scopes(
        payload.get("panel_read_scopes"),
        session,
        code="corrupt_checkpoint",
        status_code=409,
    )
    validate_panel_scope_identities(
        payload.get("panel_read_scopes"),
        session,
        session.get("frontend") if isinstance(session.get("frontend"), dict) else None,
        code="corrupt_checkpoint",
        status_code=409,
    )
    raw_cap_mode = payload.get("capture_mode")
    if raw_cap_mode is not None and not _is_valid_capture_mode(raw_cap_mode):
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Checkpoint payload has invalid capture_mode: {raw_cap_mode!r}.",
            status_code=409,
        )
    cap_mode = str(raw_cap_mode or "headless")
    if isinstance(record, dict) and isinstance(record.get("summary"), dict) and record["summary"].get("capture_mode") is not None:
        raw_rec_cap = record["summary"]["capture_mode"]
        if not _is_valid_capture_mode(raw_rec_cap) or raw_rec_cap != cap_mode:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Checkpoint summary capture_mode ({raw_rec_cap!r}) conflicts with payload capture_mode ({cap_mode!r}).",
                status_code=409,
            )
    req_targets = required_visible_panel_targets(
        session,
        session.get("frontend") if isinstance(session.get("frontend"), dict) else None,
        strict=True,
    )
    if capture_mode_requires_displayed_scope(cap_mode, session, payload.get("panel_read_scopes")):
        if req_targets:
            scopes_map = payload.get("panel_read_scopes") if isinstance(payload.get("panel_read_scopes"), dict) else {}
            missing_panels = [
                skey for skey, did in req_targets
                if not (
                    isinstance(scopes_map.get(skey), dict)
                    and isinstance(scopes_map[skey].get("displayed_ids"), list)
                    and str(scopes_map[skey].get("dataset_id") or "") == did
                )
            ]
            if missing_panels:
                raise CheckpointRefusalError(
                    "no_displayed_read_scope",
                    f"Checkpoint ({cap_mode}) is missing displayed read scopes for visible panels: {', '.join(missing_panels)}.",
                    remediation="Re-capture the checkpoint from an open browser tab with all panels settled.",
                    status_code=409,
                    details={"missing_panels": missing_panels},
                )

    # 3c) Validate strong_fingerprints block completeness & schema BEFORE checking files (R8-H15).
    from services.session_files import (
        apply_typed_path_mapping,
        check_session_files,
        validate_strong_fingerprints_block,
        verify_strong_fingerprints,
    )
    fp_errors = validate_strong_fingerprints_block(
        session,
        payload.get("strong_fingerprints"),
        require_complete=True,
    )
    if fp_errors:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            fp_errors[0],
            remediation="Re-capture the checkpoint with intact dependency fingerprints.",
            details={"fingerprint_errors": fp_errors},
        )

    # 3d) Validate path_mapping strictly against declared file dependencies (R8-H13).
    if path_mapping:
        try:
            apply_typed_path_mapping(session, path_mapping, strict_keys=True)
        except ValueError as exc:
            raise CheckpointRefusalError(
                "invalid_path_mapping",
                str(exc),
                remediation="Supply path_mapping entries only for declared file dependencies in the checkpoint.",
                status_code=400,
                category="validation",
            ) from exc

    # Missing plugin packs
    from services.sessions_endpoint import _missing_packs
    missing_packs = _missing_packs(session)
    if missing_packs:
        raise CheckpointRefusalError(
            "missing_packs",
            f"Checkpoint requires plugin pack(s) not available in this build: {', '.join(missing_packs)}.",
            remediation="Open this checkpoint in a FiberBrowser build that includes the required plugin packs.",
            details={"missing_packs": missing_packs},
        )

    # Check all local files + remote sources + strong fingerprints
    file_check = check_session_files(session, mapping=path_mapping)
    missing_files = [f for f in file_check["files"] if f["status"] == "missing"]
    changed_files = [f for f in file_check["files"] if f["status"] == "changed"]
    strong_mismatches = verify_strong_fingerprints(
        session,
        payload.get("strong_fingerprints"),
        mapping=path_mapping,
    )
    # Deduplicate changed files by path
    seen_changed = {f["path"] for f in changed_files}
    for m in strong_mismatches:
        if m["path"] not in seen_changed:
            changed_files.append({
                "kind": "dependency",
                "label": os.path.basename(m["path"]),
                "path": m["path"],
                "resolved_path": m["resolved_path"],
                "status": "changed",
                "reason": m["reason"],
            })
            seen_changed.add(m["path"])

    # R18-H05: Also verify session.reference.sequence_digest against live FASTA/collection on preflight
    # so cross-stage FASTA drift between sequence_digest and strong_fingerprints NEVER returns ok=True!
    ref_blk = session.get("reference")
    if isinstance(ref_blk, dict) and ref_blk.get("sequence_digest") is not None:
        from services.session_files import fasta_collection_sequence_digest, fasta_sequence_digest
        exp_seq_dig = ref_blk.get("sequence_digest")
        pairs = ref_blk.get("pairs")
        fasta_p = ref_blk.get("fasta_path")
        if isinstance(pairs, list) and pairs:
            mapped_pairs = [
                {**p, "fasta": (path_mapping or {}).get(p.get("fasta"), p.get("fasta"))}
                if isinstance(p, dict) else p
                for p in pairs
            ]
            actual_seq_dig = fasta_collection_sequence_digest(mapped_pairs)
            if not isinstance(exp_seq_dig, str) or not actual_seq_dig or actual_seq_dig != exp_seq_dig:
                first_fa = str(pairs[0].get("fasta") or "reference_pairs") if isinstance(pairs[0], dict) else "reference_pairs"
                if first_fa not in seen_changed:
                    changed_files.append({
                        "kind": "reference",
                        "label": os.path.basename(first_fa),
                        "path": first_fa,
                        "resolved_path": (path_mapping or {}).get(first_fa, first_fa),
                        "status": "changed",
                        "reason": "reference_sequence_digest_mismatch",
                    })
                    seen_changed.add(first_fa)
        elif isinstance(fasta_p, str) and fasta_p and "://" not in fasta_p:
            resolved_fa = (path_mapping or {}).get(fasta_p, fasta_p)
            if os.path.isfile(resolved_fa):
                actual_seq_dig = fasta_sequence_digest(resolved_fa)
                if not isinstance(exp_seq_dig, str) or not actual_seq_dig or actual_seq_dig != exp_seq_dig:
                    if fasta_p not in seen_changed:
                        changed_files.append({
                            "kind": "reference",
                            "label": os.path.basename(fasta_p),
                            "path": fasta_p,
                            "resolved_path": resolved_fa,
                            "status": "changed",
                            "reason": "reference_sequence_digest_mismatch",
                        })
                        seen_changed.add(fasta_p)

    # R19-H09 / R20-H09: Require & verify panel_genomes local FASTA sequence_digest and annotation_digest on preflight!
    pg_blk = session.get("panel_genomes")
    if isinstance(pg_blk, dict) and isinstance(pg_blk.get("contexts"), dict):
        from plugins.packs import pack_rebuilds_reference
        from services.session_files import _is_sha256_hex, annotation_file_digest, fasta_sequence_digest
        for _gkey, gsrc in pg_blk["contexts"].items():
            if not isinstance(gsrc, dict):
                continue
            if pack_rebuilds_reference("panel_genome", str(_gkey), gsrc):
                continue
            pfa = gsrc.get("fasta_path")
            if isinstance(pfa, str) and pfa and "://" not in pfa and gsrc.get("has_fasta", True):
                exp_pdig = gsrc.get("sequence_digest")
                resolved_pfa = (path_mapping or {}).get(pfa, pfa)
                if not _is_sha256_hex(exp_pdig):
                    if pfa not in seen_changed:
                        changed_files.append({
                            "kind": "reference",
                            "label": os.path.basename(pfa),
                            "path": pfa,
                            "resolved_path": resolved_pfa,
                            "status": "changed",
                            "reason": "missing_panel_reference_sequence_digest",
                        })
                        seen_changed.add(pfa)
                elif os.path.isfile(resolved_pfa):
                    actual_pdig = fasta_sequence_digest(resolved_pfa)
                    if not actual_pdig or actual_pdig != exp_pdig:
                        if pfa not in seen_changed:
                            changed_files.append({
                                "kind": "reference",
                                "label": os.path.basename(pfa),
                                "path": pfa,
                                "resolved_path": resolved_pfa,
                                "status": "changed",
                                "reason": "panel_reference_sequence_digest_mismatch",
                            })
                            seen_changed.add(pfa)
            pgtf = gsrc.get("gtf_path")
            exp_gdig = gsrc.get("annotation_digest")
            if isinstance(pgtf, str) and pgtf and "://" not in pgtf and isinstance(exp_gdig, str) and exp_gdig:
                resolved_pgtf = (path_mapping or {}).get(pgtf, pgtf)
                if os.path.isfile(resolved_pgtf):
                    actual_gdig = annotation_file_digest(resolved_pgtf)
                    if not actual_gdig or actual_gdig != exp_gdig:
                        if pgtf not in seen_changed:
                            changed_files.append({
                                "kind": "annotation",
                                "label": os.path.basename(pgtf),
                                "path": pgtf,
                                "resolved_path": resolved_pgtf,
                                "status": "changed",
                                "reason": "panel_annotation_digest_mismatch",
                            })
                            seen_changed.add(pgtf)

    remote = file_check.get("remote") or {}
    disconnected_remote = int(remote.get("disconnected") or 0)

    if missing_files:
        raise CheckpointRefusalError(
            "missing_input_files",
            f"Cannot restore checkpoint: {len(missing_files)} required input file(s) are missing.",
            remediation="Provide a path_mapping to relink the missing files before restoring.",
            details={"missing_files": missing_files, "file_check": file_check},
        )
    if changed_files:
        raise CheckpointRefusalError(
            "changed_input_files",
            f"Cannot restore exact checkpoint: {len(changed_files)} input file(s) changed on disk since capture.",
            remediation="Restore the original input files or relink to exact copies with matching content.",
            details={"changed_files": changed_files, "file_check": file_check},
        )
    if disconnected_remote > 0:
        raise CheckpointRefusalError(
            "disconnected_remote_sources",
            f"Cannot restore checkpoint: {disconnected_remote} remote cluster source(s) are not connected.",
            remediation="Reconnect to the required cluster host(s) before restoring.",
            details={"remote": remote},
        )

    # Check referenced external Hub scans exist and match manifest digest
    from services.session_files import verify_external_hub_scan_digests
    frontend = session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
    hub_scans = (frontend.get("featureHub") or {}).get("scans") if isinstance(frontend.get("featureHub"), dict) else []
    embedded_keys = {
        (b.get("scanId"), b.get("path"))
        for b in (session.get("hub_scans") or [])
        if isinstance(b, dict)
    }
    unavailable_scans = []
    for ref in hub_scans or []:
        if not isinstance(ref, dict):
            continue
        key = (ref.get("scanId"), ref.get("path"))
        if key in embedded_keys:
            continue
        scan_path = (path_mapping or {}).get(ref.get("path"), ref.get("path"))
        if not scan_path or not os.path.isdir(str(scan_path)) or not os.path.isfile(os.path.join(str(scan_path), "manifest.json")):
            unavailable_scans.append({"scan_id": ref.get("scanId"), "path": ref.get("path"), "reason": "missing"})
    scan_digest_mismatches = verify_external_hub_scan_digests(
        session,
        payload.get("external_scan_digests"),
        mapping=path_mapping,
    )
    if scan_digest_mismatches:
        unavailable_scans.extend(scan_digest_mismatches)
    if unavailable_scans:
        raise CheckpointRefusalError(
            "hub_scan_unavailable",
            f"Cannot restore checkpoint: {len(unavailable_scans)} referenced Feature Hub scan directory(s) are unavailable or changed.",
            remediation="Ensure the referenced scan directories exist on disk with unchanged manifests or relink them.",
            details={"scans": unavailable_scans},
        )

    active_jobs = find_active_jobs(state)
    return {
        "ok": True,
        "files": file_check["files"],
        "remote": remote,
        "missing_files": [],
        "changed_files": [],
        "missing_packs": [],
        "active_jobs": active_jobs,
    }
