"""Durable, content-addressed, deduplicated project checkpoint storage.

Layout per project:
    <store_root>/
        index.json
        <project_id>/
            manifest.json
            checkpoints/<checkpoint_id>.json
            objects/<sha256[:2]>/<sha256>.json.gz
            thumbnails/<sha256>.<ext>
            recovery/current.json

Key guarantees:
- Checkpoint names are metadata only and never appear in filesystem paths.
- Large repeatable blobs (cluster assignments, refill maps, read pools, consensus
  runs, Hub scan archives, Gallery matrices, panel read scopes) are stored once as
  gzipped SHA-256 content-addressed objects.
- Writes use temp-file + flush + fsync + atomic ``os.replace`` so a crash mid-write
  never corrupts an existing manifest or previously committed checkpoints.
- Reads verify every object's SHA-256 checksum on load, refusing corrupt artifacts.
- Deletion and automatic retention eviction are reference-safe: shared objects
  survive when another checkpoint or the durable recovery record still references them.
- Manual and pinned automatic checkpoints are never automatically evicted.
- On lab servers, storage is strictly scoped per lab member (no cross-user dedup).
"""
from __future__ import annotations

import base64
import copy
import errno
import gzip
import hashlib
import io
import json
import math
import os
import re
import secrets
import tempfile
import threading
import time
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from services.checkpoint_schema import (
    CHECKPOINT_PAYLOAD_SCHEMA,
    CHECKPOINT_RECORD_SCHEMA,
    CHECKPOINT_SCHEMA_VERSION,
    MAX_THUMBNAIL_BYTES,
    PERSISTENT_CHECKPOINT_KINDS,
    VALID_CHECKPOINT_KINDS,
    CheckpointRefusalError,
    build_checkpoint_summary,
    canonical_json_bytes,
    check_serialized_session_eligibility,
    compute_equivalence_digest,
    compute_payload_content_digest,
    sha256_hex,
)

CHECKPOINT_DIR_ENV = "FIBERBROWSER_CHECKPOINT_DIR"
PROJECT_MANIFEST_SCHEMA = "fiberbrowser.project_manifest.v1"
OBJ_REF_KEY = "$ckpt_obj"
MAX_CHECKPOINT_NAME_CHARS = 500
MAX_CHECKPOINT_DESCRIPTION_CHARS = 16_384
MAX_BUNDLE_ENTRIES = 600
MAX_BUNDLE_OBJECTS = 2000
_DEDUP_WRAPPER_ALLOWANCE_BYTES = 4 << 20

_SAFE_PROJECT_RE = re.compile(r"proj-[A-Za-z0-9_-]{6,64}")
_SAFE_CHECKPOINT_RE = re.compile(r"cp-[A-Za-z0-9_-]{6,64}")
_SAFE_SHA256_RE = re.compile(r"[a-f0-9]{64}")
_SAFE_THUMBNAIL_RE = re.compile(r"([a-f0-9]{64})\.(webp|png|jpg)")

_THUMBNAIL_MIME_BY_EXT = {
    "webp": "image/webp",
    "png": "image/png",
    "jpg": "image/jpeg",
}

DEFAULT_MAX_MANUAL_CHECKPOINTS = 50
DEFAULT_MAX_AUTO_CHECKPOINTS = 10
DEFAULT_AUTO_RETENTION_DAYS = 14
DEFAULT_MAX_PROJECT_BYTES = 1 << 30            # 1 GiB physical storage
DEFAULT_MAX_EXPANDED_BYTES = 256 << 20         # 256 MiB expanded per checkpoint
MAX_SESSION_BUNDLE_BYTES = 180 << 20           # Safe ceiling inside 200 MiB session file cap

_LIMIT_BOUNDS = {
    "max_manual_checkpoints": (1, 500),
    "max_auto_checkpoints": (0, 100),
    "auto_retention_days": (1, 365),
    "max_project_bytes": (1 << 20, 100 << 30),  # 1 MiB .. 100 GiB (allows tight quotas in tests too)
}

_STORE_LOCKS_GUARD = threading.Lock()
_STORE_LOCKS: dict[str, threading.RLock] = {}
# Projects currently inside a v3 transactional publication (invisible to peer list/open/mutations
# until live workspace commit completes or rollback removes the project directory).
_PUBLISHING_PROJECTS: set[str] = set()
# Projects/branches whose live workspace activation ALREADY COMMITTED in this process:
# recovery MUST NEVER abort or delete them even if a final manifest write hit ENOSPC/EIO (R13-H03).
_COMMITTED_PROJECTS: set[str] = set()
_COMMITTED_BRANCHES: set[tuple[str, str]] = set()
# Directories and object paths whose parent directory entries have been durably fsynced in this process (R13-H02, R14-H04).
# _SYNCED_OBJECTS maps abs_path -> (st_dev, st_ino) and is invalidated on EVERY unlink/replacement so a
# garbage-collected & recreated object can NEVER bypass directory fsync!
_SYNCED_DIRS: set[str] = set()
_SYNCED_OBJECTS: dict[str, tuple[int, int]] = {}
# In-memory fallback pins & pending-sync flags for uncertain post-replace fsync failures on recovery/manifest (R13-H01, R14-H01, R14-H03).
_UNCERTAIN_RECOVERY_REFS: dict[str, set[str]] = {}
_UNCERTAIN_RECOVERY_THUMBS: dict[str, set[str]] = {}
_UNCERTAIN_RECOVERY_SYNC: set[str] = set()
_UNCERTAIN_MANIFEST_REFS: dict[str, set[str]] = {}
_UNCERTAIN_MANIFEST_THUMBS: dict[str, set[str]] = {}
_UNCERTAIN_MANIFEST_SYNC: set[str] = set()
# Aborted branches whose immediate manifest cleanup failed (e.g. persistent ENOSPC) so future reads
# retry cleaning them up once storage recovers while keeping live workspace untouched (R14-H05).
_ABORTED_HIDDEN_BRANCHES: set[tuple[str, str]] = set()
# Individual checkpoints (e.g. newly created branches) currently inside transactional workspace activation:
# staged outside manifest.json until activation commits or abort removes the staged file (R8-H04, R9-H02).
_PUBLISHING_CHECKPOINTS: set[tuple[str, str]] = set()
_STAGED_BRANCH_RECORDS: dict[tuple[str, str], dict[str, Any]] = {}
# Per-project active OPERATION/ACTIVATION reservations (`op:<rand>`) protected by store._lock:
# project_dir -> {op_token: (checkpoint_id, expires_monotonic)}
_PROJECT_RESERVATIONS: dict[str, dict[str, tuple[str, float]]] = {}
# Strictly separate per-project SAFETY PROTECTION tokens (`prot:<rand>`) protected by store._lock:
# project_dir -> {prot_token: {"target_ids": set[str], "backup_id": str|None, "owner_ws_id": str|None, "expires": float}}
# Keeping protection tokens in a dedicated namespace makes it mathematically impossible for
# safety-protection cleanup to ever release an operation/activation reservation (R4-2).
_PROJECT_PROTECTIONS: dict[str, dict[str, dict[str, Any]]] = {}
DEFAULT_RESERVATION_TTL_SECONDS = 180.0
_CANONICAL_PROJECT_ID_BUDGET_LEN = len("proj-" + "0" * 16)
_VALID_PROT_TOKEN_RE = re.compile(r"^prot:[A-Za-z0-9_-]{8,64}$")


def is_project_publishing(project_id: str) -> bool:
    with _STORE_LOCKS_GUARD:
        return str(project_id) in _PUBLISHING_PROJECTS


def is_checkpoint_publishing(project_dir: str, checkpoint_id: str) -> bool:
    with _STORE_LOCKS_GUARD:
        return (str(project_dir), str(checkpoint_id)) in _PUBLISHING_CHECKPOINTS


def is_any_branch_publishing(project_dir: str) -> bool:
    """True while ANY branch checkpoint in ``project_dir`` is mid-publication (R16-H01)."""
    pdir = str(project_dir)
    with _STORE_LOCKS_GUARD:
        return any(pd == pdir for pd, _cid in _PUBLISHING_CHECKPOINTS)


def is_checkpoint_aborted(project_dir: str, checkpoint_id: str) -> bool:
    """True if a staged branch checkpoint was aborted in-process (R16-L02)."""
    with _STORE_LOCKS_GUARD:
        return (str(project_dir), str(checkpoint_id)) in _ABORTED_HIDDEN_BRANCHES


def _build_bundle_record_shell(
    raw_entry: dict[str, Any],
    *,
    cp_id: str,
    project_id: str,
    name: str,
    description: Optional[str],
    kind: str,
    pinned: bool,
    state_ref: str,
    sub_refs: list[str],
    thumbnail_ref: Optional[str],
    content_digest: str,
    equivalence_digest: str,
    logical_bytes: int,
) -> dict[str, Any]:
    """Build a canonical, whitelisted checkpoint metadata shell (excluding ``summary``)."""
    raw_parent = raw_entry.get("parent_id")
    raw_created = str(raw_entry.get("created_at") or "")[:64]
    raw_updated = str(raw_entry.get("updated_at") or raw_created)[:64]
    raw_reason = str(raw_entry["reason"])[:128] if raw_entry.get("reason") is not None else None
    raw_fb_ver = str(raw_entry.get("fiberbrowser_version") or "unknown")[:64]
    raw_fh_ver = str(raw_entry["fiberhmm_version"])[:64] if raw_entry.get("fiberhmm_version") is not None else None
    raw_stored_bytes = raw_entry.get("stored_bytes")
    return {
        "schema": CHECKPOINT_RECORD_SCHEMA,
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "id": cp_id,
        "project_id": project_id,
        "name": name,
        "description": description,
        "reason": raw_reason,
        "created_at": raw_created,
        "updated_at": raw_updated,
        "kind": kind,
        "parent_id": str(raw_parent) if valid_checkpoint_id(raw_parent) else None,
        "fiberbrowser_version": raw_fb_ver,
        "fiberhmm_version": raw_fh_ver,
        "state_ref": state_ref,
        "object_refs": list(sub_refs),
        "thumbnail_ref": thumbnail_ref,
        "content_digest": content_digest,
        "equivalence_digest": equivalence_digest,
        "logical_bytes": int(logical_bytes),
        "stored_bytes": int(raw_stored_bytes) if isinstance(raw_stored_bytes, int) and raw_stored_bytes >= 0 else 0,
        "pinned": bool(pinned),
    }


def _projected_bundle_physical_bytes(
    entries: list[dict[str, Any]],
    limits: dict[str, int],
    *,
    project_id: str,
    total_compressed: int,
    total_thumb_bytes: int,
) -> int:
    """Exact post-import on-disk byte total shared identically by export and import."""
    manifest = {
        "schema": "fiberbrowser.project_manifest.v1",
        "project_id": project_id,
        "limits": limits,
        "settings_revision": 0,
        "checkpoints": entries,
    }
    records_bytes = sum(len(canonical_json_bytes(e)) for e in entries)
    manifest_bytes = len(canonical_json_bytes(manifest))
    return int(total_compressed) + int(total_thumb_bytes) + records_bytes + manifest_bytes


def _bundle_expanded_cap(max_expanded_bytes: int, bytes_cap: int) -> int:
    """Symmetrical aggregate expanded-byte cap shared by export and import.

    Always allows at least ``4 * max_expanded_bytes`` (capped at 1 GiB) so highly
    compressible checkpoints under a small physical quota (e.g. 1 MiB) round-trip cleanly.
    """
    return min(1 << 30, max(int(max_expanded_bytes) * 4, int(bytes_cap) * 4))


def _project_lock(project_dir: str) -> threading.RLock:
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(project_dir)
        if lock is None:
            lock = _STORE_LOCKS[project_dir] = threading.RLock()
        return lock


def valid_project_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_SAFE_PROJECT_RE.fullmatch(value))


def valid_checkpoint_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_SAFE_CHECKPOINT_RE.fullmatch(value))


def valid_thumbnail_ref(value: Any) -> bool:
    return isinstance(value, str) and bool(_SAFE_THUMBNAIL_RE.fullmatch(value))


def _valid_thumbnail_magic(raw: bytes, ext: str) -> bool:
    """Verify binary magic header matches the declared raster extension (rejects SVG/HTML/arbitrary payloads)."""
    if not raw or len(raw) > MAX_THUMBNAIL_BYTES:
        return False
    if ext == "webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    if ext == "png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == "jpg":
        return raw.startswith(b"\xff\xd8\xff")
    return False


def new_checkpoint_id() -> str:
    return "cp-" + secrets.token_urlsafe(12)


def new_project_id() -> str:
    return "proj-" + secrets.token_urlsafe(12)


def checkpoint_store_root(*, create: bool = False) -> str:
    """Resolve the owner/member-scoped checkpoint project directory root.

    In lab mode, authenticated member partitioning is ALWAYS enforced even when
    ``FIBERBROWSER_CHECKPOINT_DIR`` is set as a parent override.
    Does NOT touch the filesystem unless ``create=True`` so read-only resolution
    and store construction perform zero disk I/O (R8-M01).
    """
    from services.runtime import current_lab_user, get_lab_mode
    override = os.environ.get(CHECKPOINT_DIR_ENV)
    if get_lab_mode():
        from services.lab import get_config
        cfg = get_config()
        user = current_lab_user()
        if user is None or (cfg is None and not override):
            raise CheckpointRefusalError(
                "checkpoints_unavailable_in_mode",
                "Sign in as a lab member to use checkpoints on this server.",
                status_code=401,
            )
        parent = (
            os.path.abspath(os.path.expanduser(override))
            if override
            else os.path.abspath(os.path.join(cfg.state_dir, "projects"))
        )
        user_tag = hashlib.sha256(str(user.name).encode("utf-8")).hexdigest()[:16]
        base = os.path.abspath(os.path.join(parent, f"member_{user_tag}"))
    elif override:
        base = os.path.abspath(os.path.expanduser(override))
    else:
        base = os.path.abspath(os.path.join(os.path.expanduser("~"), ".fiberhmm", "projects"))
    if create:
        os.makedirs(base, exist_ok=True)
    return base


def project_dir_path(project_id: str, root_dir: Optional[str] = None) -> str:
    """Pure in-memory path resolution for a project directory (zero filesystem I/O, R12-M05)."""
    base = os.path.abspath(root_dir) if root_dir else checkpoint_store_root(create=False)
    return os.path.join(base, str(project_id))


_UNSUPPORTED_FSYNC_ERRNOS = frozenset({
    errno.EINVAL,
    errno.ENOTSUP,
    errno.EOPNOTSUPP,
})


def _path_exists_strict(path: str) -> bool:
    """Return True if ``path`` exists, False ONLY on FileNotFoundError/NotADirectoryError.

    Propagates genuine stat/permission/I/O errors instead of silently treating them as absent (R15-H03).
    """
    try:
        os.lstat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def _fsync_dir(dir_path: str) -> None:
    """POSIX directory fsync after atomic rename/replace for crash durability (R10-H02, R11-H03, R15-H03).

    Never suppresses directory-open errors (e.g., EPERM, EACCES, ENOENT) or storage/descriptor
    failures (e.g., EIO, ENOSPC, EROFS, EBADF). Ignores ONLY errnos indicating the filesystem
    does not support fsync on directory descriptors (EINVAL, ENOTSUP, EOPNOTSUPP).
    """
    dfd = os.open(dir_path, os.O_RDONLY)
    try:
        try:
            os.fsync(dfd)
        except OSError as exc:
            if exc.errno not in _UNSUPPORTED_FSYNC_ERRNOS:
                raise
    finally:
        try:
            os.close(dfd)
        except OSError:
            pass


_MARKER_SLOT_BYTES = 512


def _encode_padded_marker(obj: dict[str, Any]) -> bytes:
    """Encode a fixed-size 512-byte valid JSON activation marker so in-place commit flips allocate zero blocks (R15-M03, R18-H03)."""
    raw = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    if len(raw) + 1 > _MARKER_SLOT_BYTES:
        return raw + b"\n"
    return raw.ljust(_MARKER_SLOT_BYTES - 1, b" ") + b"\n"


def _flip_marker_committed_inplace(path: str, obj: dict[str, Any]) -> bool:
    """Flip an existing pre-allocated activation marker to ``state='committed'`` in-place (zero new blocks on ENOSPC, R15-M03)."""
    data = _encode_padded_marker(obj)
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        written = 0
        while written < len(data):
            n = os.pwrite(fd, data[written:], written)
            if n <= 0:
                return False
            written += n
        os.fsync(fd)
        return True
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _validate_prev_refs_journal_obj(obj: Any, label: str) -> tuple[set[str], set[str]]:
    """Strictly validate a persisted GC-pin journal structure and digest formats (R15-H02, R16-H03).

    Requires BOTH ``objects`` and ``thumbnails`` to be present JSON lists (never missing or null).
    """
    if not isinstance(obj, dict):
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"{label} is malformed (expected JSON object); aborting to protect live data.",
            status_code=503,
            category="storage",
        )
    if "objects" not in obj or not isinstance(obj["objects"], list):
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"{label} is missing or has malformed 'objects' list; aborting to protect live data.",
            status_code=503,
            category="storage",
        )
    if "thumbnails" not in obj or not isinstance(obj["thumbnails"], list):
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"{label} is missing or has malformed 'thumbnails' list; aborting to protect live data.",
            status_code=503,
            category="storage",
        )
    objs: set[str] = set()
    thumbs: set[str] = set()
    for ref in obj["objects"]:
        if not isinstance(ref, str) or not _SAFE_SHA256_RE.fullmatch(ref):
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"{label} contains invalid object digest; aborting to protect live data.",
                status_code=503,
                category="storage",
            )
        objs.add(ref)
    for tref in obj["thumbnails"]:
        if not isinstance(tref, str) or not valid_thumbnail_ref(tref):
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"{label} contains invalid thumbnail reference; aborting to protect live data.",
                status_code=503,
                category="storage",
            )
        thumbs.add(tref)
    return objs, thumbs


_ON_REPLACE_HOOK = threading.local()


def _ensure_dir_durable(target_dir: str, *, stop_at: Optional[str] = None) -> None:
    """Create ``target_dir`` and any missing ancestors, calling ``_fsync_dir(parent)`` for every
    newly created or not-yet-synced directory entry so intermediate directories (such as ``objects/``
    and ``objects/<shard>/``) are durably published BEFORE committing records that depend on them (R13-H02).
    """
    abs_target = os.path.abspath(target_dir)
    abs_stop = os.path.abspath(stop_at) if stop_at else None
    chain: list[str] = []
    cur = abs_target
    while True:
        chain.append(cur)
        if abs_stop is not None and cur == abs_stop:
            break
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        if abs_stop is None and os.path.isdir(cur):
            with _STORE_LOCKS_GUARD:
                if cur in _SYNCED_DIRS:
                    break
            # Stop climbing once we reach an already-existing parent if no explicit stop_at was given,
            # AFTER ensuring cur itself is synced into its parent.
            break
        cur = parent
    chain.reverse()
    for d in chain:
        existed = os.path.isdir(d)
        if not existed:
            os.makedirs(d, exist_ok=True)
        parent = os.path.dirname(d)
        with _STORE_LOCKS_GUARD:
            already_synced = d in _SYNCED_DIRS
        if (not existed or not already_synced) and parent and parent != d and os.path.isdir(parent):
            _fsync_dir(parent)
            with _STORE_LOCKS_GUARD:
                _SYNCED_DIRS.add(d)


def _file_identity(path: str) -> Optional[tuple[int, int]]:
    """Return ``(st_dev, st_ino)`` for ``path`` (or None if unreachable), used to verify object sync cache entries (R14-H04)."""
    try:
        st = os.stat(path)
        return (int(st.st_dev), int(st.st_ino))
    except OSError:
        return None


def _mark_object_synced(path: str) -> None:
    abs_p = os.path.abspath(path)
    fid = _file_identity(abs_p)
    if fid is not None:
        with _STORE_LOCKS_GUARD:
            _SYNCED_OBJECTS[abs_p] = fid


def _is_object_synced(path: str) -> bool:
    abs_p = os.path.abspath(path)
    fid = _file_identity(abs_p)
    if fid is None:
        return False
    with _STORE_LOCKS_GUARD:
        return _SYNCED_OBJECTS.get(abs_p) == fid


def _invalidate_synced_object(path: str) -> None:
    abs_p = os.path.abspath(path)
    with _STORE_LOCKS_GUARD:
        _SYNCED_OBJECTS.pop(abs_p, None)


def _atomic_write_bytes(path: str, data: bytes, *, durable_stop_at: Optional[str] = None) -> None:
    """Atomically write ``data`` to ``path``.

    Ensures parent directories are durably published before replacement (R13-H02) and
    invokes any thread-local ``_ON_REPLACE_HOOK`` for ``path`` immediately after
    ``os.replace(tmp_path, path)`` succeeds and BEFORE ``_fsync_dir(parent)`` so callers
    never delete newly referenced blobs or certify stale revisions if parent directory
    synchronization fails after the authoritative record is already visible (R12-H01, R13-M03).
    """
    parent = os.path.dirname(path)
    _ensure_dir_durable(parent, stop_at=durable_stop_at)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=parent)
    replaced = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _invalidate_synced_object(path)
        os.replace(tmp_path, path)
        replaced = True
        hook_fn = getattr(_ON_REPLACE_HOOK, "fn", None)
        if hook_fn is not None and getattr(_ON_REPLACE_HOOK, "path", None) == path:
            hook_fn()
        _fsync_dir(parent)
        _mark_object_synced(path)
    except BaseException:
        if not replaced:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _exclusive_write_new_bytes(
    path: str,
    data: bytes,
    *,
    durable_stop_at: Optional[str] = None,
    on_linked: Optional[Any] = None,
) -> bool:
    """Atomically create ``path`` ONLY if it does not already exist.

    Ensures parent directories are durably published (R13-H02), writes to a temp file in the
    same directory, fsyncs it, and publishes via ``os.link(tmp_path, path)`` so an existing
    file is NEVER overwritten and ``True`` is returned ONLY when THIS call demonstrably created ``path``.
    Calls ``on_linked()`` immediately after ``os.link`` (BEFORE ``_fsync_dir``) so rollback ownership
    is recorded even if directory synchronization subsequently fails (R15-M02).
    """
    parent = os.path.dirname(path)
    _ensure_dir_durable(parent, stop_at=durable_stop_at)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-new-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            _invalidate_synced_object(path)
            os.link(tmp_path, path)
            created = True
            if on_linked is not None:
                on_linked()
            _fsync_dir(parent)
            _mark_object_synced(path)
        except FileExistsError:
            created = False
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return created
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _remove_staging_dir(stage_dir: str) -> None:
    """Remove an unpublished staging directory created by this store (never touches committed projects)."""
    if not stage_dir or not os.path.isdir(stage_dir):
        return
    abs_stage = os.path.abspath(stage_dir)
    prefix = abs_stage + os.sep
    for root, dirs, files in os.walk(stage_dir, topdown=False):
        for fname in files:
            try:
                os.unlink(os.path.join(root, fname))
            except OSError:
                pass
        for dname in dirs:
            try:
                os.rmdir(os.path.join(root, dname))
            except OSError:
                pass
    try:
        os.rmdir(stage_dir)
    except OSError:
        pass
    with _STORE_LOCKS_GUARD:
        _SYNCED_DIRS.difference_update({d for d in _SYNCED_DIRS if d == abs_stage or d.startswith(prefix)})
        for p in [k for k in _SYNCED_OBJECTS if k.startswith(prefix)]:
            _SYNCED_OBJECTS.pop(p, None)


def _validate_name_and_description(name: Optional[str], description: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    clean_name: Optional[str] = None
    if name is not None:
        clean_name = str(name).strip()
        if not clean_name:
            raise CheckpointRefusalError(
                "invalid_checkpoint_name",
                "Checkpoint name cannot be empty.",
                status_code=400,
                category="validation",
            )
        if len(clean_name) > MAX_CHECKPOINT_NAME_CHARS:
            raise CheckpointRefusalError(
                "invalid_checkpoint_name",
                f"Checkpoint name exceeds maximum length ({MAX_CHECKPOINT_NAME_CHARS} characters).",
                status_code=400,
                category="validation",
            )
    clean_desc: Optional[str] = None
    if description is not None:
        clean_desc = str(description).strip() or None
        if clean_desc is not None and len(clean_desc) > MAX_CHECKPOINT_DESCRIPTION_CHARS:
            raise CheckpointRefusalError(
                "invalid_checkpoint_name",
                f"Checkpoint description exceeds maximum length ({MAX_CHECKPOINT_DESCRIPTION_CHARS} characters).",
                status_code=400,
                category="validation",
            )
    return clean_name, clean_desc


def _atomic_write_json(path: str, obj: Any) -> int:
    raw = canonical_json_bytes(obj)
    _atomic_write_bytes(path, raw)
    return len(raw)


def _parse_iso_dt(value: Any, fallback: Optional[datetime] = None) -> datetime:
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except ValueError:
            pass
    return fallback or datetime.now(timezone.utc)


def _normalize_limits(raw: Optional[dict[str, Any]]) -> dict[str, int]:
    base = {
        "max_manual_checkpoints": DEFAULT_MAX_MANUAL_CHECKPOINTS,
        "max_auto_checkpoints": DEFAULT_MAX_AUTO_CHECKPOINTS,
        "auto_retention_days": DEFAULT_AUTO_RETENTION_DAYS,
        "max_project_bytes": DEFAULT_MAX_PROJECT_BYTES,
    }
    if not isinstance(raw, dict):
        return base
    for key, (lo, hi) in _LIMIT_BOUNDS.items():
        if key in raw and raw[key] is not None:
            try:
                val = int(raw[key])
            except (TypeError, ValueError) as exc:
                raise CheckpointRefusalError(
                    "invalid_checkpoint_settings",
                    f"Invalid value for {key}: {raw[key]!r}",
                    status_code=400,
                ) from exc
            if val < lo or val > hi:
                raise CheckpointRefusalError(
                    "invalid_checkpoint_settings",
                    f"Setting {key}={val} is out of allowed range [{lo}, {hi}].",
                    status_code=400,
                )
            base[key] = val
    return base


# ---------------------------------------------------------------------------
# Root project index (tracks projects across restarts)
# ---------------------------------------------------------------------------

def _index_path(root_dir: str) -> str:
    return os.path.join(os.path.abspath(root_dir), "index.json")


def _load_root_index(root_dir: str) -> dict[str, Any]:
    path = _index_path(root_dir)
    if not os.path.isfile(path):
        return {"schema": "fiberbrowser.projects_index.v1", "last_project_id": None, "projects": {}}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("projects"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"schema": "fiberbrowser.projects_index.v1", "last_project_id": None, "projects": {}}


def record_project_in_index(
    root_dir: str,
    project_id: str,
    *,
    record_as_last: bool = True,
    name: Optional[str] = None,
    checkpoint_count: Optional[int] = None,
    manual_count: Optional[int] = None,
    auto_count: Optional[int] = None,
    has_recovery: Optional[bool] = None,
    updated_at: Optional[str] = None,
) -> None:
    if not valid_project_id(project_id):
        return
    abs_root = os.path.abspath(root_dir)
    lock = _project_lock(abs_root)
    with lock:
        idx = _load_root_index(abs_root)
        projects = dict(idx.get("projects") or {})
        entry = dict(projects.get(project_id) or {"project_id": project_id})
        if name is not None:
            entry["name"] = str(name)
        if checkpoint_count is not None:
            entry["checkpoint_count"] = int(checkpoint_count)
        if manual_count is not None:
            entry["manual_count"] = int(manual_count)
        if auto_count is not None:
            entry["auto_count"] = int(auto_count)
        if has_recovery is not None:
            entry["has_recovery"] = bool(has_recovery)
        entry["updated_at"] = updated_at or datetime.now(timezone.utc).isoformat()
        projects[project_id] = entry
        idx["projects"] = projects
        if record_as_last:
            idx["last_project_id"] = project_id
        _atomic_write_json(_index_path(abs_root), idx)


def remove_project_from_index(root_dir: str, project_id: str) -> None:
    """Remove a rolled-back project entry from ``index.json`` (best-effort rollback helper)."""
    if not valid_project_id(project_id):
        return
    abs_root = os.path.abspath(root_dir)
    lock = _project_lock(abs_root)
    with lock:
        idx = _load_root_index(abs_root)
        projects = dict(idx.get("projects") or {})
        changed = project_id in projects
        projects.pop(project_id, None)
        idx["projects"] = projects
        if idx.get("last_project_id") == project_id:
            # Pick most recently updated remaining project, if any
            remaining = sorted(
                projects.items(),
                key=lambda kv: (str((kv[1] or {}).get("updated_at") or ""), str(kv[0])),
                reverse=True,
            )
            idx["last_project_id"] = remaining[0][0] if remaining else None
            changed = True
        if changed:
            _atomic_write_json(_index_path(abs_root), idx)


def _activating_project_marker(project_dir: str) -> str:
    return os.path.join(project_dir, ".activating_project.json")


def _read_json_file_classified(path: str) -> tuple[str, Optional[dict[str, Any]]]:
    """Read a JSON object file while strictly distinguishing absence, valid data, corruption, and I/O errors (R13-H04).

    Returns ``("missing", None)``, ``("ok", dict)``, ``("corrupt", None)``, or ``("io_error", None)``.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        return ("ok", obj) if isinstance(obj, dict) else ("corrupt", None)
    except FileNotFoundError:
        return ("missing", None)
    except ValueError:
        return ("corrupt", None)
    except OSError:
        return ("io_error", None)


def _read_json_file_best_effort(path: str) -> Optional[dict[str, Any]]:
    status, obj = _read_json_file_classified(path)
    return obj if status == "ok" else None


def _read_and_verify_object_file(
    project_dir: str,
    digest: str,
    *,
    max_expanded_bytes: int = DEFAULT_MAX_EXPANDED_BYTES,
    budget: Optional[list[int]] = None,
) -> tuple[Any, int]:
    """Read, bounded-decompress, SHA-256 verify, and JSON-parse a content-addressed object file (R20-H02)."""
    if not isinstance(digest, str) or not _SAFE_SHA256_RE.fullmatch(digest):
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Invalid object reference digest: {digest!r}",
        )
    obj_path = os.path.join(project_dir, "objects", digest[:2], f"{digest}.json.gz")
    limit = max_expanded_bytes if budget is None else max(0, int(budget[0]))
    chunks: list[bytes] = []
    total_read = 0
    try:
        with gzip.open(obj_path, "rb") as gz:
            while True:
                chunk = gz.read(65536)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > limit:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Checkpoint object {digest[:12]} exceeds expanded decompression budget ({max_expanded_bytes} bytes).",
                        details={"corrupt_object": digest, "limit": max_expanded_bytes},
                    )
                chunks.append(chunk)
        raw = b"".join(chunks)
    except FileNotFoundError as exc:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Referenced checkpoint object {digest[:12]} is missing from storage.",
            details={"missing_object": digest},
        ) from exc
    except CheckpointRefusalError:
        raise
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error, ValueError) as exc:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Checkpoint object {digest[:12]} is unreadable or truncated: {exc}",
            details={"corrupt_object": digest},
        ) from exc
    if budget is not None:
        budget[0] = max(0, budget[0] - total_read)
    if sha256_hex(raw) != digest:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Checkpoint object {digest[:12]} failed SHA-256 verification.",
            details={"corrupt_object": digest},
        )
    try:
        return json.loads(raw.decode("utf-8")), len(raw)
    except (UnicodeDecodeError, ValueError) as exc:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Checkpoint object {digest[:12]} is not valid JSON: {exc}",
            details={"corrupt_object": digest},
        ) from exc


def _validate_manifest_pending_flags_strict(obj: Any, label: str = "manifest") -> None:
    """Reject non-boolean top-level or per-entry ``activation_pending`` flags BEFORE normalization (R20-H02)."""
    if not isinstance(obj, dict):
        return
    if "activation_pending" in obj and not isinstance(obj["activation_pending"], bool):
        raise CheckpointRefusalError(
            "corrupt_activation_marker",
            f"{label} has malformed activation_pending flag ({obj['activation_pending']!r}); preserving data until repaired.",
            status_code=503,
            category="storage",
        )
    entries = obj.get("checkpoints")
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict) and "activation_pending" in entry and not isinstance(entry["activation_pending"], bool):
                raise CheckpointRefusalError(
                    "corrupt_activation_marker",
                    f"Checkpoint {entry.get('id')!r} in {label} has malformed activation_pending flag ({entry['activation_pending']!r}); preserving data until repaired.",
                    status_code=503,
                    category="storage",
                )


def _validate_staged_manifest_obj(
    obj: Any,
    *,
    project_id: str,
    project_dir: Optional[str] = None,
    required_checkpoint_id: Optional[str] = None,
    expected_manifest_sha256: Optional[str] = None,
    max_expanded_bytes: int = DEFAULT_MAX_EXPANDED_BYTES,
) -> bool:
    """Strictly validate a pre-staged final manifest BEFORE promoting it over ``manifest.json`` (R17-H03..R20-H02).

    Verifies schema, project identity, absence of pending flags, checkpoint/digest syntax,
    complete bounded gzip + SHA-256 + JSON verification of every reachable root and child object
    (both reconstructed skeleton references and manifest ``object_refs`` / ``sub_refs``),
    and cryptographic equality with ``expected_manifest_sha256`` (when supplied).
    """
    if not isinstance(obj, dict):
        return False
    if obj.get("schema") != PROJECT_MANIFEST_SCHEMA:
        return False
    if str(obj.get("project_id") or "") != str(project_id):
        return False
    if "activation_pending" in obj and obj["activation_pending"] is not False:
        return False
    entries = obj.get("checkpoints")
    if not isinstance(entries, list):
        return False
    found_required = required_checkpoint_id is None
    seen_ids: set[str] = set()
    verified_sizes: dict[str, int] = {}
    verified_skeletons: dict[str, set[str]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            return False
        eid = entry.get("id")
        if not isinstance(eid, str) or not valid_checkpoint_id(eid) or eid in seen_ids:
            return False
        seen_ids.add(eid)
        sref = entry.get("state_ref")
        if not isinstance(sref, str) or not _SAFE_SHA256_RE.fullmatch(sref):
            return False
        declared_refs: set[str] = set()
        for ref_field in ("object_refs", "sub_refs"):
            raw_refs = entry.get(ref_field)
            if raw_refs is not None:
                if not isinstance(raw_refs, list):
                    return False
                for sub in raw_refs:
                    if not isinstance(sub, str) or not _SAFE_SHA256_RE.fullmatch(sub):
                        return False
                    declared_refs.add(sub)
        if project_dir is not None:
            budget = [int(max_expanded_bytes)]
            if sref in verified_sizes:
                if verified_sizes[sref] > budget[0]:
                    return False
                budget[0] -= verified_sizes[sref]
                skel_children = verified_skeletons[sref]
            else:
                try:
                    skeleton, skel_sz = _read_and_verify_object_file(
                        project_dir,
                        sref,
                        max_expanded_bytes=max_expanded_bytes,
                        budget=budget,
                    )
                except CheckpointRefusalError:
                    return False
                skel_children = set()
                _collect_object_refs(skeleton, skel_children)
                verified_sizes[sref] = skel_sz
                verified_skeletons[sref] = skel_children
            all_child_refs = (skel_children | declared_refs) - {sref}
            for child_digest in sorted(all_child_refs):
                if child_digest in verified_sizes:
                    if verified_sizes[child_digest] > budget[0]:
                        return False
                    budget[0] -= verified_sizes[child_digest]
                    continue
                try:
                    _child_obj, child_sz = _read_and_verify_object_file(
                        project_dir,
                        child_digest,
                        max_expanded_bytes=max_expanded_bytes,
                        budget=budget,
                    )
                except CheckpointRefusalError:
                    return False
                verified_sizes[child_digest] = child_sz
        if "activation_pending" in entry and not isinstance(entry["activation_pending"], bool):
            return False
        if required_checkpoint_id is not None and eid == str(required_checkpoint_id):
            if "activation_pending" in entry and entry["activation_pending"] is not False:
                return False
            found_required = True
    if not found_required:
        return False
    if expected_manifest_sha256 is not None:
        if not isinstance(expected_manifest_sha256, str) or not _SAFE_SHA256_RE.fullmatch(expected_manifest_sha256):
            return False
        if sha256_hex(canonical_json_bytes(obj)) != expected_manifest_sha256:
            return False
    return True


def _classify_project_activation(project_id: str, pdir: str, marker: str) -> str:
    """Classify a v3 project directory's activation state into ``"committed"``, ``"pending"``,
    ``"corrupt"``, or ``"io_error"`` (R12-H02, R13-H04, R14-H06, R15-H04, R17-H03).

    ONLY an affirmative, identity-matching pending marker (``project_id == str(project_id)`` and
    ``state in ("activating", "pending")``) with no committed manifest returns ``"pending"``.
    Corrupt, foreign-ID, malformed ``activation_pending``, or missing markers on a pending/staged
    manifest NEVER authorize deletion or silent exposure of pending records!
    """
    pid_str = str(project_id)
    with _STORE_LOCKS_GUARD:
        if pid_str in _COMMITTED_PROJECTS:
            return "committed"
    m_status, marker_obj = _read_json_file_classified(marker)
    manifest_path = os.path.join(pdir, "manifest.json")
    mf_status, manifest_obj = _read_json_file_classified(manifest_path)

    manifest_has_malformed_pending = (
        mf_status == "ok"
        and isinstance(manifest_obj, dict)
        and (
            ("activation_pending" in manifest_obj and not isinstance(manifest_obj["activation_pending"], bool))
            or (
                isinstance(manifest_obj.get("checkpoints"), list)
                and any(
                    isinstance(ce, dict)
                    and "activation_pending" in ce
                    and not isinstance(ce["activation_pending"], bool)
                    for ce in manifest_obj["checkpoints"]
                )
            )
        )
    )
    if manifest_has_malformed_pending:
        return "corrupt"
    manifest_is_committed = (
        mf_status == "ok"
        and isinstance(manifest_obj, dict)
        and isinstance(manifest_obj.get("checkpoints"), list)
        and ("activation_pending" not in manifest_obj or manifest_obj["activation_pending"] is False)
    )
    manifest_is_pending = (
        mf_status == "ok"
        and isinstance(manifest_obj, dict)
        and manifest_obj.get("activation_pending") is True
    )

    if m_status == "missing":
        if manifest_is_pending:
            return "corrupt"
        if mf_status == "missing":
            for staged_name in (".staged_manifest.json", ".staged_manifest_final.json"):
                try:
                    if _path_exists_strict(os.path.join(pdir, staged_name)):
                        return "corrupt"
                except OSError:
                    return "io_error"
        if mf_status == "io_error":
            return "io_error"
        return "committed"

    if m_status == "io_error":
        if manifest_is_committed:
            return "committed"
        return "io_error"

    marker_id_ok = isinstance(marker_obj, dict) and str(marker_obj.get("project_id") or "") == pid_str
    marker_state = marker_obj.get("state") if marker_id_ok else None

    if m_status == "ok" and marker_id_ok and marker_state == "committed":
        return "committed"
    if manifest_is_committed:
        return "committed"
    if mf_status == "io_error":
        return "io_error"
    if m_status == "corrupt" or mf_status == "corrupt" or not marker_id_ok:
        return "corrupt"
    if m_status == "ok" and marker_id_ok and marker_state in ("activating", "pending"):
        return "pending"
    return "corrupt"


def _is_project_activation_committed(pdir: str, marker: str) -> bool:
    return _classify_project_activation(os.path.basename(pdir), pdir, marker) == "committed"


def _project_needs_activation_check(pdir: str) -> bool:
    """Return True if a project directory has an activation marker, staged manifest, pending/malformed
    manifest, or indeterminate stat/read status requiring strict activation verification (R15-H04..R17-H03)."""
    for candidate in (
        _activating_project_marker(pdir),
        os.path.join(pdir, ".staged_manifest.json"),
        os.path.join(pdir, ".staged_manifest_final.json"),
    ):
        try:
            if _path_exists_strict(candidate):
                return True
        except OSError:
            return True
    mpath = os.path.join(pdir, "manifest.json")
    try:
        has_manifest = _path_exists_strict(mpath)
    except OSError:
        return True
    if has_manifest:
        mf_status, mf_obj = _read_json_file_classified(mpath)
        if mf_status in ("io_error", "corrupt"):
            return True
        if mf_status == "ok" and isinstance(mf_obj, dict) and "activation_pending" in mf_obj and mf_obj["activation_pending"] is not False:
            return True
    return False


def _recover_project_marker_locked(root_dir: str, project_id: str, pdir: str) -> bool:
    """Caller MUST already hold ``_project_lock(pdir)``.

    Returns True ONLY if a confirmed uncommitted interrupted project import was rolled back and removed.
    If the project already committed (awaiting stale marker cleanup), promotes any pre-staged clean
    manifest (after strict schema validation) and unlinks the marker ONLY after manifest.json is durably clean.
    If reading the activation decision fails with a storage I/O error OR corrupt/foreign/missing marker
    on a pending project, preserves the project and raises a retriable 503 error (R12-H02..R17-H04).
    """
    marker = _activating_project_marker(pdir)
    if is_project_publishing(project_id) or not _project_needs_activation_check(pdir):
        return False
    decision = _classify_project_activation(project_id, pdir, marker)
    if decision in ("io_error", "corrupt"):
        raise CheckpointRefusalError(
            "storage_io_error" if decision == "io_error" else "corrupt_activation_marker",
            f"Could not verify activation state for project {project_id} ({decision}); preserving project data until repaired or storage recovers.",
            status_code=503,
            category="storage",
        )
    if decision == "committed":
        manifest_path = os.path.join(pdir, "manifest.json")
        staged_manifest_path = os.path.join(pdir, ".staged_manifest.json")
        staged_final_path = os.path.join(pdir, ".staged_manifest_final.json")
        _mk_st, _mk_obj = _read_json_file_classified(marker)
        if _mk_st == "io_error":
            raise CheckpointRefusalError(
                "storage_io_error",
                f"Could not read committed activation marker for project {project_id}; preserving data until storage recovers.",
                status_code=503,
                category="storage",
            )
        expected_proj_sha = (
            _mk_obj.get("manifest_sha256")
            if (_mk_st == "ok" and isinstance(_mk_obj, dict) and isinstance(_mk_obj.get("manifest_sha256"), str))
            else None
        )
        if not expected_proj_sha or not _SAFE_SHA256_RE.fullmatch(expected_proj_sha):
            raise CheckpointRefusalError(
                "corrupt_activation_marker",
                f"Committed activation marker for project {project_id} is missing a valid manifest_sha256 digest; preserving data until repaired.",
                status_code=503,
                category="storage",
            )
        mf_status, m_obj = _read_json_file_classified(manifest_path)
        if mf_status == "io_error":
            raise CheckpointRefusalError(
                "storage_io_error",
                f"Could not read manifest for committed project {project_id}; preserving data until storage recovers.",
                status_code=503,
                category="storage",
            )
        manifest_clean = False
        if (
            mf_status == "ok"
            and isinstance(m_obj, dict)
            and ("activation_pending" not in m_obj or m_obj["activation_pending"] is False)
            and _validate_staged_manifest_obj(
                m_obj,
                project_id=project_id,
                project_dir=pdir,
                expected_manifest_sha256=expected_proj_sha,
            )
        ):
            manifest_clean = True
        elif os.path.isfile(staged_final_path):
            sf_status, sf_obj = _read_json_file_classified(staged_final_path)
            if sf_status == "io_error":
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Could not read pre-staged final manifest for committed project {project_id}; preserving data.",
                    status_code=503,
                    category="storage",
                )
            if sf_status == "ok" and _validate_staged_manifest_obj(
                sf_obj,
                project_id=project_id,
                project_dir=pdir,
                expected_manifest_sha256=expected_proj_sha,
            ):
                try:
                    os.replace(staged_final_path, manifest_path)
                    _fsync_dir(pdir)
                    manifest_clean = True
                except OSError as exc:
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not promote validated final manifest for committed project {project_id}: {exc}",
                        status_code=503,
                        category="storage",
                    ) from exc
            elif sf_status in ("corrupt", "ok"):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Pre-staged final manifest for project {project_id} failed integrity validation.",
                    status_code=503,
                    category="storage",
                )
        if not manifest_clean and mf_status == "ok" and isinstance(m_obj, dict):
            _validate_manifest_pending_flags_strict(m_obj, label=f"Manifest for project {project_id}")
            if m_obj.get("activation_pending") is True:
                cand_m = copy.deepcopy(m_obj)
                cand_m.pop("activation_pending", None)
                if not _validate_staged_manifest_obj(
                    cand_m,
                    project_id=project_id,
                    project_dir=pdir,
                    expected_manifest_sha256=expected_proj_sha,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Pending manifest for project {project_id} failed integrity validation during recovery.",
                        status_code=503,
                        category="storage",
                    )
                try:
                    _atomic_write_json(manifest_path, cand_m)
                    manifest_clean = True
                except OSError as exc:
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not finalize validated pending manifest for committed project {project_id}: {exc}",
                        status_code=503,
                        category="storage",
                    ) from exc
        if not manifest_clean and mf_status == "missing" and os.path.isfile(staged_manifest_path):
            st_status, st_obj = _read_json_file_classified(staged_manifest_path)
            if st_status == "io_error":
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Could not read staged manifest for committed project {project_id}; preserving data.",
                    status_code=503,
                    category="storage",
                )
            if st_status == "ok" and isinstance(st_obj, dict):
                # R20-H02: Validate activation_pending flags BEFORE stripping/normalizing!
                _validate_manifest_pending_flags_strict(st_obj, label=f"Staged manifest for project {project_id}")
                cand_st = copy.deepcopy(st_obj)
                cand_st.pop("activation_pending", None)
                if _validate_staged_manifest_obj(
                    cand_st,
                    project_id=project_id,
                    project_dir=pdir,
                    expected_manifest_sha256=expected_proj_sha,
                ):
                    try:
                        _atomic_write_json(manifest_path, cand_st)
                        manifest_clean = True
                    except OSError as exc:
                        raise CheckpointRefusalError(
                            "storage_io_error",
                            f"Could not promote validated staged manifest for committed project {project_id}: {exc}",
                            status_code=503,
                            category="storage",
                        ) from exc
                else:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Staged manifest for project {project_id} failed integrity validation during recovery.",
                        status_code=503,
                        category="storage",
                    )
            else:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Staged manifest for project {project_id} is malformed or corrupt during recovery.",
                    status_code=503,
                    category="storage",
                )
        # R19-H01: NEVER fall through and return a clean/empty project when a committed marker's
        # bound manifest could not be validated & promoted!
        if not manifest_clean:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Committed project {project_id} has no intact manifest matching activation digest {expected_proj_sha[:12]}; preserving artifacts until repaired.",
                status_code=503,
                category="storage",
            )
        # R20-H03: Remove dependent staged artifacts and durably sync directory BEFORE unlinking the
        # marker so the bound digest remains available if any staged unlink/sync fails!
        staged_cleaned = True
        for stale_staged in (staged_manifest_path, staged_final_path):
            try:
                if _path_exists_strict(stale_staged):
                    os.unlink(stale_staged)
                    _fsync_dir(pdir)
            except OSError:
                staged_cleaned = False
        if staged_cleaned:
            try:
                if _path_exists_strict(marker):
                    os.unlink(marker)
                    _fsync_dir(pdir)
            except OSError:
                pass
        return False
    _remove_staging_dir(pdir)
    try:
        _fsync_dir(os.path.abspath(root_dir))
    except OSError:
        pass
    return True


def _recover_interrupted_project_import(root_dir: str, project_id: str) -> bool:
    """Deterministically roll back a v3 project import interrupted by crash before activation (R11-H03, R12-H02, R15-H04).

    Returns True if the project directory was an uncommitted interrupted import and was cleaned up.
    """
    if not valid_project_id(project_id) or is_project_publishing(project_id):
        return False
    pdir = os.path.join(os.path.abspath(root_dir), project_id)
    if not _project_needs_activation_check(pdir):
        return False
    plock = _project_lock(pdir)
    with plock:
        rolled_back = _recover_project_marker_locked(root_dir, project_id, pdir)
    if rolled_back:
        try:
            remove_project_from_index(root_dir, project_id)
        except Exception:
            pass
    return rolled_back


def get_last_project_id(root_dir: Optional[str] = None) -> Optional[str]:
    """Return the most recently active durable main-workspace project_id if it still exists on disk."""
    abs_root = os.path.abspath(root_dir) if root_dir else checkpoint_store_root()
    lock = _project_lock(abs_root)
    with lock:
        idx = _load_root_index(abs_root)
        cand = idx.get("last_project_id")
        if valid_project_id(cand) and not is_project_publishing(cand):
            pdir = os.path.join(abs_root, cand)
            marker = _activating_project_marker(pdir)
            if _project_needs_activation_check(pdir):
                decision = _classify_project_activation(str(cand), pdir, marker)
                if decision in ("io_error", "corrupt"):
                    raise CheckpointRefusalError(
                        "storage_io_error" if decision == "io_error" else "corrupt_activation_marker",
                        f"Could not verify activation state for project {cand} ({decision}).",
                        status_code=503,
                        category="storage",
                    )
                if decision != "committed":
                    return None
            if os.path.isfile(os.path.join(pdir, "manifest.json")) or os.path.isfile(os.path.join(pdir, "recovery", "current.json")):
                return str(cand)
        return None


def list_projects(root_dir: Optional[str] = None) -> list[dict[str, Any]]:
    """List all valid persisted projects under ``root_dir``, sorted by most recently updated."""
    abs_root = os.path.abspath(root_dir) if root_dir else checkpoint_store_root()
    if not os.path.isdir(abs_root):
        return []
    # Recover any v3 project imports interrupted by process termination BEFORE listing (R11-H03, R15-H04).
    try:
        pre_names = sorted(os.listdir(abs_root))
    except OSError:
        pre_names = []
    for name in pre_names:
        if valid_project_id(name) and not is_project_publishing(name):
            pdir = os.path.join(abs_root, name)
            if os.path.isdir(pdir) and _project_needs_activation_check(pdir):
                try:
                    _recover_interrupted_project_import(abs_root, name)
                except CheckpointRefusalError:
                    # Preserve unreadable/corrupt project until repaired; do not delete or abort listing other projects.
                    pass
    lock = _project_lock(abs_root)
    with lock:
        idx = _load_root_index(abs_root)
        indexed = idx.get("projects") or {}
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        try:
            names = sorted(os.listdir(abs_root))
        except OSError:
            names = []
        for name in names:
            if not valid_project_id(name) or is_project_publishing(name):
                continue
            pdir = os.path.join(abs_root, name)
            if not os.path.isdir(pdir):
                continue
            marker = _activating_project_marker(pdir)
            if _project_needs_activation_check(pdir):
                decision = _classify_project_activation(name, pdir, marker)
                if decision != "committed":
                    continue
            mpath = os.path.join(pdir, "manifest.json")
            rpath = os.path.join(pdir, "recovery", "current.json")
            has_manifest = os.path.isfile(mpath)
            has_recovery = os.path.isfile(rpath)
            if not has_manifest and not has_recovery:
                continue
            checkpoints = []
            proj_name = None
            updated_at = (indexed.get(name) or {}).get("updated_at")
            if has_manifest:
                try:
                    with open(mpath, "r", encoding="utf-8") as fh:
                        mdata = json.load(fh)
                    if isinstance(mdata, dict):
                        if mdata.get("activation_pending") is True:
                            continue
                        raw_entries = list(mdata.get("checkpoints") or [])
                        # R16-L02: Apply identical visibility filtering as _list_records_locked so
                        # unpublished/aborted/pending branches are never advertised in project counts.
                        checkpoints = [
                            c for c in raw_entries
                            if isinstance(c, dict)
                            and c.get("activation_pending") is not True
                            and not (
                                c.get("id")
                                and (
                                    is_checkpoint_publishing(pdir, str(c["id"]))
                                    or is_checkpoint_aborted(pdir, str(c["id"]))
                                )
                            )
                        ]
                        proj_name = mdata.get("name")
                except (OSError, ValueError):
                    continue
            recovery_summary = None
            recovery_updated_at = None
            if has_recovery:
                try:
                    with open(rpath, "r", encoding="utf-8") as fh:
                        rdata = json.load(fh)
                    if isinstance(rdata, dict):
                        recovery_summary = rdata.get("summary")
                        recovery_updated_at = rdata.get("updated_at")
                        if not updated_at or str(recovery_updated_at or "") > str(updated_at):
                            updated_at = recovery_updated_at
                except (OSError, ValueError):
                    has_recovery = False
            if checkpoints and not updated_at:
                updated_at = max((str(c.get("updated_at") or c.get("created_at") or "") for c in checkpoints), default="")
            manual_count = sum(1 for c in checkpoints if c.get("kind", "manual") == "manual")
            auto_count = sum(1 for c in checkpoints if c.get("kind") == "automatic")
            out.append({
                "project_id": name,
                "name": proj_name or (indexed.get(name) or {}).get("name"),
                "checkpoint_count": len(checkpoints),
                "manual_count": manual_count,
                "auto_count": auto_count,
                "has_recovery": has_recovery,
                "recovery_updated_at": recovery_updated_at,
                "recovery_summary": recovery_summary,
                "updated_at": updated_at or "",
                "is_last": idx.get("last_project_id") == name,
            })
            seen.add(name)
        out.sort(key=lambda item: (str(item.get("updated_at") or ""), str(item.get("project_id") or "")), reverse=True)
        return out


# ---------------------------------------------------------------------------
# Deduplication extraction / hydration helpers (strictly slot-scoped)
# ---------------------------------------------------------------------------

_DEDUP_TOP_KEYS = ("panel_read_scopes",)
_DEDUP_SESSION_KEYS = ("clustering", "read_pools", "consensus_runs", "hub_scans")
_DEDUP_FRONTEND_KEYS = ("clusterAssignments", "savedClusterRefills", "plotsGallery", "splitPanelReads")


def _iter_dedup_slots(skeleton: Any):
    """Yield ``(container, key)`` for the exact defined offload slots in a checkpoint skeleton."""
    if not isinstance(skeleton, dict):
        return
    for key in _DEDUP_TOP_KEYS:
        if key in skeleton:
            yield skeleton, key
    session = skeleton.get("session")
    if isinstance(session, dict):
        for key in _DEDUP_SESSION_KEYS:
            if key in session:
                yield session, key
        frontend = session.get("frontend")
        if isinstance(frontend, dict):
            for key in _DEDUP_FRONTEND_KEYS:
                if key in frontend:
                    yield frontend, key


def _is_obj_ref(val: Any) -> Optional[str]:
    if isinstance(val, dict) and len(val) == 1 and OBJ_REF_KEY in val and isinstance(val[OBJ_REF_KEY], str):
        return val[OBJ_REF_KEY]
    return None


def _extract_dedup_objects(
    payload: dict[str, Any],
    store_obj,
) -> tuple[dict[str, Any], set[str]]:
    """Extract large repeatable subtrees strictly at defined offload slots."""
    skeleton = copy.deepcopy(payload)
    refs: set[str] = set()

    for container, key in _iter_dedup_slots(skeleton):
        val = container.get(key)
        if val is None or (isinstance(val, (dict, list)) and not val):
            continue
        digest = store_obj(val)
        refs.add(digest)
        container[key] = {OBJ_REF_KEY: digest}

    return skeleton, refs


def _hydrate_dedup_objects(obj: Any, load_obj) -> Any:
    """Hydrate object markers strictly at defined offload slots (never recurses into user dicts)."""
    hydrated = copy.deepcopy(obj)
    for container, key in _iter_dedup_slots(hydrated):
        digest = _is_obj_ref(container.get(key))
        if digest is not None:
            container[key] = load_obj(digest)
    return hydrated


def _collect_object_refs(obj: Any, out: set[str]) -> list[str]:
    """Collect object references strictly from defined offload slots, preserving multiplicity."""
    found: list[str] = []
    for container, key in _iter_dedup_slots(obj):
        digest = _is_obj_ref(container.get(key))
        if digest is not None:
            out.add(digest)
            found.append(digest)
    return found


def _decompress_gzip_bounded(raw_gz: bytes, limit: int, digest: str) -> bytes:
    chunks: list[bytes] = []
    total_read = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw_gz), mode="rb") as gz:
            while True:
                chunk = gz.read(65536)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > limit:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Checkpoint object {digest[:12]} exceeds expanded decompression budget ({limit} bytes).",
                        details={"corrupt_object": digest, "limit": limit},
                    )
                chunks.append(chunk)
        return b"".join(chunks)
    except CheckpointRefusalError:
        raise
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error, ValueError) as exc:
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            f"Checkpoint object {digest[:12]} is unreadable or truncated: {exc}",
            details={"corrupt_object": digest},
        ) from exc


class CheckpointStore:
    """Project-scoped content-addressed checkpoint persistence."""

    def __init__(
        self,
        project_id: str,
        *,
        root_dir: Optional[str] = None,
        max_manual_checkpoints: Optional[int] = None,
        max_auto_checkpoints: Optional[int] = None,
        auto_retention_days: Optional[int] = None,
        max_project_bytes: Optional[int] = None,
        max_expanded_bytes: int = DEFAULT_MAX_EXPANDED_BYTES,
    ) -> None:
        if not valid_project_id(project_id):
            raise ValueError(f"Invalid project_id: {project_id!r}")
        self.project_id = project_id
        self.root_dir = os.path.abspath(root_dir) if root_dir else checkpoint_store_root()
        self.project_dir = os.path.join(self.root_dir, self.project_id)
        self.checkpoints_dir = os.path.join(self.project_dir, "checkpoints")
        self.objects_dir = os.path.join(self.project_dir, "objects")
        self.thumbnails_dir = os.path.join(self.project_dir, "thumbnails")
        self.recovery_dir = os.path.join(self.project_dir, "recovery")
        self.recovery_path = os.path.join(self.recovery_dir, "current.json")
        self.journal_dir = os.path.join(self.project_dir, ".journal")
        self.recovery_prev_refs_path = os.path.join(self.journal_dir, "recovery_prev_refs.json")
        self.manifest_prev_refs_path = os.path.join(self.journal_dir, "manifest_prev_refs.json")
        self.manifest_path = os.path.join(self.project_dir, "manifest.json")
        self._explicit_limits: dict[str, int] = {}
        if max_manual_checkpoints is not None:
            self._explicit_limits["max_manual_checkpoints"] = int(max_manual_checkpoints)
        if max_auto_checkpoints is not None:
            self._explicit_limits["max_auto_checkpoints"] = int(max_auto_checkpoints)
        if auto_retention_days is not None:
            self._explicit_limits["auto_retention_days"] = int(auto_retention_days)
        if max_project_bytes is not None:
            self._explicit_limits["max_project_bytes"] = int(max_project_bytes)
        self.max_manual_checkpoints = int(max_manual_checkpoints if max_manual_checkpoints is not None else DEFAULT_MAX_MANUAL_CHECKPOINTS)
        self.max_auto_checkpoints = int(max_auto_checkpoints if max_auto_checkpoints is not None else DEFAULT_MAX_AUTO_CHECKPOINTS)
        self.auto_retention_days = int(auto_retention_days if auto_retention_days is not None else DEFAULT_AUTO_RETENTION_DAYS)
        self.max_project_bytes = int(max_project_bytes if max_project_bytes is not None else DEFAULT_MAX_PROJECT_BYTES)
        self.max_expanded_bytes = int(max_expanded_bytes)
        self._lock = _project_lock(self.project_dir)

    def _collect_entries_refs_locked(
        self,
        entries: Optional[list[dict[str, Any]]],
    ) -> tuple[set[str], set[str]]:
        """Collect all object/thumbnail refs from ``entries`` plus any persisted/in-memory manifest GC pins (R14-H01)."""
        objs: set[str] = set()
        thumbs: set[str] = set()
        for pe in entries or []:
            if isinstance(pe, dict):
                sref = pe.get("state_ref")
                if isinstance(sref, str) and _SAFE_SHA256_RE.fullmatch(sref):
                    objs.add(sref)
                    try:
                        skel = self._get_object(sref)
                        _collect_object_refs(skel, objs)
                    except Exception:
                        pass
                for r in pe.get("object_refs") or []:
                    if isinstance(r, str) and _SAFE_SHA256_RE.fullmatch(r):
                        objs.add(r)
                tref = pe.get("thumbnail_ref")
                if isinstance(tref, str) and valid_thumbnail_ref(tref):
                    thumbs.add(tref)
        prev_status, prev_obj = _read_json_file_classified(self.manifest_prev_refs_path)
        if prev_status != "missing":
            if prev_status != "ok":
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    "Manifest GC-pin journal is unreadable or corrupt; aborting manifest write to protect live objects.",
                    status_code=503,
                    category="storage",
                )
            j_objs, j_thumbs = _validate_prev_refs_journal_obj(prev_obj, "Manifest GC-pin journal")
            objs.update(j_objs)
            thumbs.update(j_thumbs)
        with _STORE_LOCKS_GUARD:
            objs.update(_UNCERTAIN_MANIFEST_REFS.get(self.project_dir, ()))
            thumbs.update(_UNCERTAIN_MANIFEST_THUMBS.get(self.project_dir, ()))
        return objs, thumbs

    def _ensure_manifest_dir_synced_locked(self) -> None:
        """Resolve any outstanding manifest directory sync uncertainty before acknowledging a deduplicated save (R14-H03, R15-H03)."""
        with _STORE_LOCKS_GUARD:
            in_mem = self.project_dir in _UNCERTAIN_MANIFEST_SYNC
        try:
            has_journal = _path_exists_strict(self.manifest_prev_refs_path)
        except OSError as exc:
            raise CheckpointRefusalError(
                "storage_io_error",
                f"Cannot verify manifest sync journal state: {exc}",
                status_code=503,
                category="storage",
            ) from exc
        if not in_mem and not has_journal:
            return
        _fsync_dir(self.project_dir)
        if has_journal:
            try:
                os.unlink(self.manifest_prev_refs_path)
                if os.path.isdir(self.journal_dir):
                    _fsync_dir(self.journal_dir)
            except OSError:
                pass
        with _STORE_LOCKS_GUARD:
            _UNCERTAIN_MANIFEST_SYNC.discard(self.project_dir)
            _UNCERTAIN_MANIFEST_REFS.pop(self.project_dir, None)
            _UNCERTAIN_MANIFEST_THUMBS.pop(self.project_dir, None)

    def _ensure_recovery_dir_synced_locked(self) -> None:
        """Resolve any outstanding recovery directory sync uncertainty before acknowledging a deduplicated save (R14-H03, R15-H03)."""
        with _STORE_LOCKS_GUARD:
            in_mem = self.project_dir in _UNCERTAIN_RECOVERY_SYNC
        try:
            has_journal = _path_exists_strict(self.recovery_prev_refs_path)
        except OSError as exc:
            raise CheckpointRefusalError(
                "storage_io_error",
                f"Cannot verify recovery sync journal state: {exc}",
                status_code=503,
                category="storage",
            ) from exc
        if not in_mem and not has_journal:
            return
        _fsync_dir(self.recovery_dir)
        if has_journal:
            try:
                os.unlink(self.recovery_prev_refs_path)
                if os.path.isdir(self.journal_dir):
                    _fsync_dir(self.journal_dir)
            except OSError:
                pass
        with _STORE_LOCKS_GUARD:
            _UNCERTAIN_RECOVERY_SYNC.discard(self.project_dir)
            _UNCERTAIN_RECOVERY_REFS.pop(self.project_dir, None)
            _UNCERTAIN_RECOVERY_THUMBS.pop(self.project_dir, None)

    def _ensure_activation_cleanup_complete_locked(
        self,
        *,
        exclude_project_marker: bool = False,
        exclude_branch_ids: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        """Ensure all non-publishing activation markers and staged artifacts are durably removed BEFORE
        any subsequent manifest mutation (R20-H03).

        Removes dependent staged manifests + ``_fsync_dir`` FIRST, then unlinks the activation marker
        + ``_fsync_dir``. Any I/O error fails closed with 503 ``storage_io_error`` BEFORE mutating
        ``manifest.json`` so a surviving marker bound to an older digest can never poison the store!
        """
        if not exclude_project_marker and not is_project_publishing(self.project_id):
            staged_files = (
                os.path.join(self.project_dir, ".staged_manifest.json"),
                os.path.join(self.project_dir, ".staged_manifest_final.json"),
            )
            marker = _activating_project_marker(self.project_dir)
            try:
                for sp in staged_files:
                    if _path_exists_strict(sp):
                        os.unlink(sp)
                        _fsync_dir(self.project_dir)
                if _path_exists_strict(marker):
                    os.unlink(marker)
                    _fsync_dir(self.project_dir)
            except OSError as exc:
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Activation cleanup for project {self.project_id} has not durably completed; blocking manifest write until marker cleanup succeeds: {exc}",
                    status_code=503,
                    category="storage",
                ) from exc

        act_dir = self._activating_branch_dir()
        try:
            has_act_dir = _path_exists_strict(act_dir)
        except OSError as exc:
            raise CheckpointRefusalError(
                "storage_io_error",
                f"Cannot verify branch activation directory state for project {self.project_id}: {exc}",
                status_code=503,
                category="storage",
            ) from exc
        if has_act_dir and os.path.isdir(act_dir):
            try:
                marker_names = sorted(os.listdir(act_dir))
            except OSError as exc:
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Cannot inspect branch activation markers for project {self.project_id}: {exc}",
                    status_code=503,
                    category="storage",
                ) from exc
            for fname in marker_names:
                if not fname.endswith(".json"):
                    continue
                cid = fname[:-5]
                if not valid_checkpoint_id(cid) or cid in exclude_branch_ids or is_checkpoint_publishing(self.project_dir, cid):
                    continue
                sf = self._staged_branch_final_manifest_path(cid)
                bm = self._activating_branch_path(cid)
                try:
                    if _path_exists_strict(sf):
                        os.unlink(sf)
                        _fsync_dir(self.project_dir)
                    if _path_exists_strict(bm):
                        os.unlink(bm)
                        _fsync_dir(act_dir)
                except OSError as exc:
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Branch activation cleanup for {cid} has not durably completed; blocking manifest write until marker cleanup succeeds: {exc}",
                        status_code=503,
                        category="storage",
                    ) from exc

    def _write_manifest_locked(
        self,
        manifest: dict[str, Any],
        *,
        on_replaced: Optional[Any] = None,
        bump_rev: bool = True,
        prev_entries: Optional[list[dict[str, Any]]] = None,
        exclude_project_marker: bool = False,
        exclude_branch_ids: set[str] | frozenset[str] = frozenset(),
    ) -> Optional[int]:
        """Atomically replace ``self.manifest_path`` with durable pre-replace GC-pin journaling (R14-H01, R14-H03),
        strict activation-cleanup gate (R20-H03), immediate revision bump inside ``_ON_REPLACE_HOOK`` BEFORE
        ``_fsync_dir`` (R13-M03), and post-sync uncertainty release only after ``_fsync_dir(project_dir)`` succeeds!
        """
        from services.workspace_generation import bump_manifest_revision, bump_project_revision
        bumped_rev: list[Optional[int]] = [None]
        replaced_flag = [False]

        self._ensure_activation_cleanup_complete_locked(
            exclude_project_marker=exclude_project_marker,
            exclude_branch_ids=exclude_branch_ids,
        )

        with _STORE_LOCKS_GUARD:
            had_prior_uncertain = (
                self.project_dir in _UNCERTAIN_MANIFEST_SYNC
                or bool(_UNCERTAIN_MANIFEST_REFS.get(self.project_dir))
                or bool(_UNCERTAIN_MANIFEST_THUMBS.get(self.project_dir))
            )
        had_prior_journal = _path_exists_strict(self.manifest_prev_refs_path)

        prev_objs, prev_thumbs = self._collect_entries_refs_locked(prev_entries)
        j_stop = self.journal_dir if os.path.isdir(self.journal_dir) else self.root_dir
        _atomic_write_bytes(
            self.manifest_prev_refs_path,
            canonical_json_bytes({
                "objects": sorted(prev_objs),
                "thumbnails": sorted(prev_thumbs),
                "pending_sync": True,
            }),
            durable_stop_at=j_stop,
        )
        journal_written = True

        def _hook() -> None:
            replaced_flag[0] = True
            with _STORE_LOCKS_GUARD:
                _UNCERTAIN_MANIFEST_SYNC.add(self.project_dir)
                if prev_objs:
                    _UNCERTAIN_MANIFEST_REFS.setdefault(self.project_dir, set()).update(prev_objs)
                if prev_thumbs:
                    _UNCERTAIN_MANIFEST_THUMBS.setdefault(self.project_dir, set()).update(prev_thumbs)
            if on_replaced is not None:
                on_replaced()
            if bump_rev and bumped_rev[0] is None:
                bump_manifest_revision(self.project_id)
                bumped_rev[0] = bump_project_revision(self.project_id)

        _ON_REPLACE_HOOK.path = self.manifest_path
        _ON_REPLACE_HOOK.fn = _hook
        try:
            _atomic_write_json(self.manifest_path, manifest)
        except BaseException:
            if not replaced_flag[0] and journal_written and not had_prior_uncertain and not had_prior_journal:
                try:
                    os.unlink(self.manifest_prev_refs_path)
                except OSError:
                    pass
            raise
        finally:
            _ON_REPLACE_HOOK.path = None
            _ON_REPLACE_HOOK.fn = None

        if not os.path.isdir(self.journal_dir):
            try:
                _ensure_dir_durable(self.journal_dir, stop_at=self.project_dir)
            except OSError:
                pass

        if journal_written or os.path.isfile(self.manifest_prev_refs_path):
            try:
                os.unlink(self.manifest_prev_refs_path)
                if os.path.isdir(self.journal_dir):
                    _fsync_dir(self.journal_dir)
            except OSError:
                pass
        with _STORE_LOCKS_GUARD:
            _UNCERTAIN_MANIFEST_SYNC.discard(self.project_dir)
            _UNCERTAIN_MANIFEST_REFS.pop(self.project_dir, None)
            _UNCERTAIN_MANIFEST_THUMBS.pop(self.project_dir, None)
        if bump_rev and bumped_rev[0] is None:
            bump_manifest_revision(self.project_id)
            bumped_rev[0] = bump_project_revision(self.project_id)
        return bumped_rev[0]

    def get_record_with_manifest_rev(
        self,
        checkpoint_id: str,
        *,
        include_hidden: bool = False,
    ) -> tuple[Optional[dict[str, Any]], int]:
        """Atomically sample ``(record, manifest_revision)`` under ``self._lock`` (R13-M03, R14-M02)."""
        from services.workspace_generation import current_manifest_revision
        with self._lock:
            rec = self._get_record_locked(checkpoint_id, include_hidden=include_hidden)
            return rec, current_manifest_revision(self.project_id)

    def _ensure_project_recovered_locked(self) -> None:
        """Run interrupted v3 project recovery under ``self._lock`` (outside __init__ & state_lock, R12-M05, R15-H04)."""
        if is_project_publishing(self.project_id):
            return
        if _project_needs_activation_check(self.project_dir):
            rolled_back = _recover_project_marker_locked(self.root_dir, self.project_id, self.project_dir)
            if rolled_back:
                try:
                    remove_project_from_index(self.root_dir, self.project_id)
                except Exception:
                    pass

    def get_effective_limits(self) -> dict[str, int]:
        """Return effective project limits from manifest.json (for upfront quota checks, R12-H08)."""
        with self._lock:
            manifest = self._load_manifest()
            return self._effective_limits(manifest)

    def _effective_limits(self, manifest: dict[str, Any]) -> dict[str, int]:
        raw = dict(manifest.get("limits") or {}) if isinstance(manifest.get("limits"), dict) else {}
        for k in self._explicit_limits:
            raw.pop(k, None)
        limits = _normalize_limits(raw)
        limits.update(self._explicit_limits)
        return limits

    def _object_path(self, sha256_digest: str) -> str:
        if not isinstance(sha256_digest, str) or not _SAFE_SHA256_RE.fullmatch(sha256_digest):
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Invalid object reference digest: {sha256_digest!r}",
            )
        return os.path.join(self.objects_dir, sha256_digest[:2], f"{sha256_digest}.json.gz")

    def _thumbnail_path(self, thumbnail_ref: str) -> tuple[str, str, str]:
        if not isinstance(thumbnail_ref, str):
            raise CheckpointRefusalError("corrupt_checkpoint", "Invalid thumbnail reference.")
        m = _SAFE_THUMBNAIL_RE.fullmatch(thumbnail_ref)
        if not m:
            raise CheckpointRefusalError("corrupt_checkpoint", f"Invalid thumbnail reference: {thumbnail_ref!r}")
        digest, ext = m.group(1), m.group(2)
        return os.path.join(self.thumbnails_dir, thumbnail_ref), digest, _THUMBNAIL_MIME_BY_EXT[ext]

    def _checkpoint_path(self, checkpoint_id: str) -> str:
        if not valid_checkpoint_id(checkpoint_id):
            raise KeyError(f"Invalid checkpoint id: {checkpoint_id!r}")
        return os.path.join(self.checkpoints_dir, f"{checkpoint_id}.json")

    # -------------------------------------------------------------------
    # Per-project target reservations (protects targets across all evictions)
    # -------------------------------------------------------------------

    def _active_reserved_ids_locked(self) -> set[str]:
        now_m = time.monotonic()
        active: set[str] = set()
        bucket = _PROJECT_RESERVATIONS.get(self.project_dir)
        if bucket:
            expired = [tok for tok, (_cid, exp) in bucket.items() if exp <= now_m]
            for tok in expired:
                bucket.pop(tok, None)
            if not bucket:
                _PROJECT_RESERVATIONS.pop(self.project_dir, None)
            else:
                active.update(cid for cid, _exp in bucket.values())
        prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
        if prot_bucket:
            expired_p = [tok for tok, info in prot_bucket.items() if float(info.get("expires", 0.0)) <= now_m]
            for tok in expired_p:
                prot_bucket.pop(tok, None)
            if not prot_bucket:
                _PROJECT_PROTECTIONS.pop(self.project_dir, None)
            else:
                for info in prot_bucket.values():
                    active.update(info.get("target_ids") or ())
                    bid = info.get("backup_id")
                    if bid:
                        active.add(str(bid))
        return active

    def _register_protection_locked(
        self,
        *,
        target_ids: set[str],
        backup_id: Optional[str],
        owner_ws_id: Optional[str] = None,
        owner_epoch: Optional[int] = None,
        owner_generation: Optional[int] = None,
        owner_mutation_rev: Optional[int] = None,
        owner_mutation_sig: Optional[str] = None,
        ttl_seconds: float = DEFAULT_RESERVATION_TTL_SECONDS,
    ) -> str:
        """Create an operation-owned safety protection token bound to workspace, epoch, generation, and mutation state (R8-H08, R11-H04)."""
        prot_tok = f"prot:{secrets.token_urlsafe(12)}"
        prot_bucket = _PROJECT_PROTECTIONS.setdefault(self.project_dir, {})
        prot_bucket[prot_tok] = {
            "target_ids": {str(t) for t in target_ids if valid_checkpoint_id(str(t))},
            "backup_id": str(backup_id) if (backup_id and valid_checkpoint_id(str(backup_id))) else None,
            "owner_ws_id": str(owner_ws_id) if owner_ws_id is not None else None,
            "owner_epoch": int(owner_epoch) if owner_epoch is not None else None,
            "owner_generation": int(owner_generation) if owner_generation is not None else None,
            "owner_mutation_rev": int(owner_mutation_rev) if owner_mutation_rev is not None else None,
            "owner_mutation_sig": str(owner_mutation_sig) if owner_mutation_sig is not None else None,
            "active_op_id": None,
            "expires": time.monotonic() + max(1.0, float(ttl_seconds)),
        }
        return prot_tok

    def get_protection_backup_id(self, protection_token: Optional[str]) -> Optional[str]:
        """Return the safety-backup checkpoint_id protected by ``protection_token``, if any (R11-H09)."""
        if not isinstance(protection_token, str) or not _VALID_PROT_TOKEN_RE.fullmatch(protection_token):
            return None
        with self._lock:
            prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
            if not prot_bucket or protection_token not in prot_bucket:
                return None
            bid = prot_bucket[protection_token].get("backup_id")
            return str(bid) if bid else None

    def _clear_checkpoint_reservations_locked(
        self,
        checkpoint_id: str,
        *,
        protect_only: bool = False,
    ) -> None:
        if protect_only:
            prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
            if prot_bucket:
                for tok in list(prot_bucket):
                    info = prot_bucket[tok]
                    if checkpoint_id in (info.get("target_ids") or ()) or info.get("backup_id") == checkpoint_id:
                        prot_bucket.pop(tok, None)
                if not prot_bucket:
                    _PROJECT_PROTECTIONS.pop(self.project_dir, None)
            return
        bucket = _PROJECT_RESERVATIONS.get(self.project_dir)
        if bucket:
            drop = [tok for tok, (cid, _exp) in bucket.items() if cid == checkpoint_id]
            for tok in drop:
                bucket.pop(tok, None)
            if not bucket:
                _PROJECT_RESERVATIONS.pop(self.project_dir, None)
        prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
        if prot_bucket:
            for tok in list(prot_bucket):
                info = prot_bucket[tok]
                if checkpoint_id in (info.get("target_ids") or ()) or info.get("backup_id") == checkpoint_id:
                    prot_bucket.pop(tok, None)
            if not prot_bucket:
                _PROJECT_PROTECTIONS.pop(self.project_dir, None)

    def begin_project_publication(self) -> None:
        """Hide this fresh project from peer listings/opens/mutations until commit finishes."""
        with _STORE_LOCKS_GUARD:
            _PUBLISHING_PROJECTS.add(self.project_id)

    def end_project_publication(self) -> None:
        """Expose this project to peers after commit succeeds (or after failed rollback cleans up)."""
        with _STORE_LOCKS_GUARD:
            _PUBLISHING_PROJECTS.discard(self.project_id)

    def _assert_not_publishing(self) -> None:
        if is_project_publishing(self.project_id):
            raise CheckpointRefusalError(
                "project_publishing",
                f"Project {self.project_id} is still being imported and cannot be modified yet.",
                status_code=409,
                category="conflict",
            )
        if is_any_branch_publishing(self.project_dir):
            raise CheckpointRefusalError(
                "publication_in_progress",
                f"Project {self.project_id} is finalizing a checkpoint branch; retry shortly.",
                status_code=409,
                category="conflict",
            )

    def reserve_checkpoint(
        self,
        checkpoint_id: str,
        *,
        ttl_seconds: Optional[float] = DEFAULT_RESERVATION_TTL_SECONDS,
    ) -> str:
        """Reserve ``checkpoint_id`` against every eviction/pruning path until released or TTL expires.

        Passing ``ttl_seconds=None`` creates an operation-pinned reservation (``math.inf``) that
        cannot expire mid-commit while a live Python ``try...finally`` frame owns it.
        """
        if not valid_checkpoint_id(checkpoint_id):
            raise KeyError(f"Invalid checkpoint id: {checkpoint_id!r}")
        token = f"op:{secrets.token_urlsafe(12)}"
        exp = math.inf if ttl_seconds is None else (time.monotonic() + max(1.0, float(ttl_seconds)))
        with self._lock:
            if is_checkpoint_publishing(self.project_dir, checkpoint_id):
                raise KeyError(checkpoint_id)
            self._active_reserved_ids_locked()
            bucket = _PROJECT_RESERVATIONS.setdefault(self.project_dir, {})
            bucket[token] = (checkpoint_id, exp)
        return token

    def reserve_if_exists(
        self,
        checkpoint_id: Optional[str],
        *,
        ttl_seconds: Optional[float] = None,
    ) -> Optional[str]:
        """Atomically verify ``checkpoint_id`` exists in manifest.json and reserve it under ``self._lock``."""
        if not checkpoint_id or not valid_checkpoint_id(checkpoint_id):
            return None
        with self._lock:
            if is_checkpoint_publishing(self.project_dir, checkpoint_id):
                return None
            manifest = self._load_manifest()
            exists = any(e.get("id") == checkpoint_id for e in (manifest.get("checkpoints") or []))
            if not exists:
                return None
            self._active_reserved_ids_locked()
            token = f"op:{secrets.token_urlsafe(12)}"
            exp = math.inf if ttl_seconds is None else (time.monotonic() + max(1.0, float(ttl_seconds)))
            bucket = _PROJECT_RESERVATIONS.setdefault(self.project_dir, {})
            bucket[token] = (checkpoint_id, exp)
            return token

    def _pending_branch_path(self, checkpoint_id: str) -> str:
        return os.path.join(self.project_dir, ".pending_branches", f"{checkpoint_id}.json")

    def _activating_branch_dir(self) -> str:
        return os.path.join(self.project_dir, ".activating_branches")

    def _activating_branch_path(self, checkpoint_id: str) -> str:
        return os.path.join(self._activating_branch_dir(), f"{checkpoint_id}.json")

    def _recover_uncommitted_branches_locked(self, manifest: dict[str, Any]) -> dict[str, Any]:
        """Deterministically reconcile branch activation markers on read/restart (R11-H03, R12-H02).

        - Committed branches (manifest entry has ``activation_pending`` absent/false OR marker has
          ``state == "committed"``): PRESERVED intact; only retries cleaning up the stale marker!
        - Uncommitted branches (manifest entry still carries ``activation_pending: true`` and marker
          is not ``"committed"``, or orphan marker without manifest entry): cleanly rolled back!
        """
        act_dir = self._activating_branch_dir()
        entries = list(manifest.get("checkpoints") or [])
        by_id = {str(e.get("id") or ""): e for e in entries if e.get("id")}
        candidate_ids: set[str] = set()
        if os.path.isdir(act_dir):
            try:
                for fname in sorted(os.listdir(act_dir)):
                    if fname.endswith(".json"):
                        cid = fname[:-5]
                        if valid_checkpoint_id(cid) and not is_checkpoint_publishing(self.project_dir, cid):
                            candidate_ids.add(cid)
            except OSError:
                pass
        for cid, entry in by_id.items():
            # R17-H03: Reject malformed non-boolean activation_pending values (e.g. 1, "true", None)
            # instead of treating them as committed!
            if "activation_pending" in entry and not isinstance(entry["activation_pending"], bool):
                raise CheckpointRefusalError(
                    "corrupt_activation_marker",
                    f"Checkpoint {cid} has malformed activation_pending flag ({entry['activation_pending']!r}); preserving data until repaired.",
                    status_code=503,
                    category="storage",
                )
            if entry.get("activation_pending") is True and not is_checkpoint_publishing(self.project_dir, cid):
                candidate_ids.add(cid)
        if not candidate_ids:
            return manifest

        aborted_ids: list[str] = []
        committed_cleanup_ids: list[str] = []
        manifest_dirty = False
        for cid in sorted(candidate_ids):
            entry = by_id.get(cid)
            mpath = self._activating_branch_path(cid)
            with _STORE_LOCKS_GUARD:
                in_mem_committed = (self.project_dir, cid) in _COMMITTED_BRANCHES
                in_mem_aborted = (self.project_dir, cid) in _ABORTED_HIDDEN_BRANCHES
            m_status, m_obj = _read_json_file_classified(mpath)
            if m_status == "io_error":
                # Never abort or delete a branch when its activation marker cannot be read due to I/O error (R13-H04)!
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Could not read activation state for branch {cid}; preserving branch data until storage recovers.",
                    status_code=503,
                    category="storage",
                )
            # R16-H04: Reject explicit null or foreign project_id on branch markers.
            # Only a pre-R15 legacy committed marker lacking the 'project_id' key entirely may pass
            # legacy promotion; pending rollback ALWAYS requires an exact non-null matching project_id!
            has_valid_cid = (
                m_status == "ok"
                and isinstance(m_obj, dict)
                and isinstance(m_obj.get("checkpoint_id"), str)
                and m_obj["checkpoint_id"] == str(cid)
            )
            exact_proj_ok = (
                has_valid_cid
                and isinstance(m_obj.get("project_id"), str)
                and m_obj["project_id"] == self.project_id
            )
            marker_sha = (
                m_obj.get("manifest_sha256")
                if (isinstance(m_obj, dict) and isinstance(m_obj.get("manifest_sha256"), str))
                else None
            )
            has_valid_marker_sha = bool(marker_sha and _SAFE_SHA256_RE.fullmatch(marker_sha))
            marker_committed = exact_proj_ok and m_obj.get("state") == "committed" and has_valid_marker_sha
            marker_pending = exact_proj_ok and m_obj.get("state") in ("activating", "pending")
            entry_explicitly_committed = (
                entry is not None
                and ("activation_pending" not in entry or entry["activation_pending"] is False)
            )
            if entry is not None and (in_mem_committed or entry_explicitly_committed or marker_committed):
                # R19-H01: Validate cryptographic manifest digest & on-disk objects BEFORE clearing
                # activation_pending or promoting/unlinking a committed branch marker!
                if marker_committed or (entry.get("activation_pending") is True and not in_mem_committed):
                    if not has_valid_marker_sha:
                        raise CheckpointRefusalError(
                            "corrupt_activation_marker",
                            f"Committed activation marker for branch {cid} is missing a valid manifest_sha256 digest; preserving data until repaired.",
                            status_code=503,
                            category="storage",
                        )
                cand_manifest = copy.deepcopy(manifest)
                cand_entries = list(cand_manifest.get("checkpoints") or [])
                for ce in cand_entries:
                    if isinstance(ce, dict) and ce.get("id") == cid and ce.get("activation_pending") is True:
                        ce.pop("activation_pending", None)
                cand_manifest["checkpoints"] = cand_entries
                expected_sha_check = marker_sha if (marker_committed or (has_valid_marker_sha and entry.get("activation_pending") is True)) else None
                if not _validate_staged_manifest_obj(
                    cand_manifest,
                    project_id=self.project_id,
                    project_dir=self.project_dir,
                    required_checkpoint_id=str(cid),
                    expected_manifest_sha256=expected_sha_check,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Branch {cid} manifest failed cryptographic digest or object-existence validation during recovery; preserving artifacts.",
                        status_code=503,
                        category="storage",
                    )
                # Committed branch awaiting stale marker cleanup (R12-H02, R13-H03): NEVER delete!
                if entry.get("activation_pending") is True:
                    entry.pop("activation_pending", None)
                    manifest_dirty = True
                committed_cleanup_ids.append(cid)
            elif in_mem_committed:
                committed_cleanup_ids.append(cid)
            elif in_mem_aborted or marker_pending:
                # R20-H01: Pending branch rollback MUST cryptographically verify the pending manifest
                # against the original activating marker's manifest_sha256 BEFORE removing any entry,
                # rewriting manifest.json, or invoking garbage collection!
                if m_status != "missing" or entry is not None:
                    if not (exact_proj_ok and has_valid_marker_sha):
                        raise CheckpointRefusalError(
                            "corrupt_activation_marker",
                            f"Pending activation marker for branch {cid} is missing a valid manifest_sha256 digest; preserving all artifacts.",
                            status_code=503,
                            category="storage",
                        )
                    if entry is not None:
                        cand_rb = copy.deepcopy(manifest)
                        cand_rb_entries = list(cand_rb.get("checkpoints") or [])
                        for ce in cand_rb_entries:
                            if isinstance(ce, dict) and ce.get("id") == cid and ce.get("activation_pending") is True:
                                ce.pop("activation_pending", None)
                        cand_rb["checkpoints"] = cand_rb_entries
                        if sha256_hex(canonical_json_bytes(cand_rb)) != marker_sha:
                            raise CheckpointRefusalError(
                                "corrupt_checkpoint",
                                f"Pending branch {cid} manifest diverged from its bound activation digest; refusing destructive rollback and preserving all artifacts.",
                                status_code=503,
                                category="storage",
                            )
                    else:
                        # Orphan pending marker whose entry was not yet written to manifest.json:
                        # verify the retained manifest itself (and orphan record if written) before cleanup/GC!
                        cp_path = self._checkpoint_path(cid)
                        cp_st, cp_obj = _read_json_file_classified(cp_path)
                        if cp_st == "io_error":
                            raise CheckpointRefusalError(
                                "storage_io_error",
                                f"Could not inspect orphan branch record {cid} during rollback; preserving artifacts.",
                                status_code=503,
                                category="storage",
                            )
                        if cp_st == "corrupt":
                            raise CheckpointRefusalError(
                                "corrupt_checkpoint",
                                f"Orphan branch record {cid} is corrupt; refusing destructive rollback.",
                                status_code=503,
                                category="storage",
                            )
                        if cp_st == "ok" and isinstance(cp_obj, dict):
                            cand_orphan = copy.deepcopy(manifest)
                            cand_orphan["checkpoints"] = list(cand_orphan.get("checkpoints") or []) + [cp_obj]
                            if sha256_hex(canonical_json_bytes(cand_orphan)) != marker_sha:
                                raise CheckpointRefusalError(
                                    "corrupt_checkpoint",
                                    f"Retained manifest diverged from orphan branch {cid} activation digest; refusing destructive rollback.",
                                    status_code=503,
                                    category="storage",
                                )
                        elif not _validate_staged_manifest_obj(
                            manifest,
                            project_id=self.project_id,
                            project_dir=self.project_dir,
                        ):
                            raise CheckpointRefusalError(
                                "corrupt_checkpoint",
                                f"Retained manifest failed integrity check during orphan branch {cid} rollback; preserving artifacts.",
                                status_code=503,
                                category="storage",
                            )
                aborted_ids.append(cid)
            else:
                # Corrupt, foreign-ID, missing-digest, missing, or indeterminate activation marker on a pending branch: NEVER delete (R14-H06, R15-H04, R19-H01)!
                raise CheckpointRefusalError(
                    "corrupt_activation_marker",
                    f"Could not verify activation state for branch {cid}; preserving branch data until repaired.",
                    status_code=503,
                    category="storage",
                )

        if aborted_ids:
            aborted_set = set(aborted_ids)
            kept = [e for e in entries if str(e.get("id") or "") not in aborted_set]
            if len(kept) != len(entries):
                manifest["checkpoints"] = kept
                manifest_dirty = True
            entries = kept

        manifest_written_ok = True
        if manifest_dirty:
            try:
                self._write_manifest_locked(
                    manifest,
                    exclude_branch_ids=set(committed_cleanup_ids) | set(aborted_ids),
                )
            except OSError:
                manifest_written_ok = False
                if aborted_ids:
                    raise

        # ONLY unlink committed branch markers after manifest.json itself is confirmed clean AND
        # dependent staged final manifest is durably unlinked first (R13-H03, R20-H03)!
        if manifest_written_ok:
            for cid in committed_cleanup_ids:
                sf_p = self._staged_branch_final_manifest_path(cid)
                bm_p = self._activating_branch_path(cid)
                staged_ok = True
                try:
                    if _path_exists_strict(sf_p):
                        os.unlink(sf_p)
                        _fsync_dir(self.project_dir)
                except OSError:
                    staged_ok = False
                if staged_ok:
                    try:
                        if _path_exists_strict(bm_p):
                            os.unlink(bm_p)
                            if os.path.isdir(act_dir):
                                _fsync_dir(act_dir)
                    except OSError:
                        pass

        for cid in aborted_ids:
            try:
                os.unlink(self._checkpoint_path(cid))
            except OSError:
                pass
            try:
                os.unlink(self._pending_branch_path(cid))
            except OSError:
                pass
            sf_ab = self._staged_branch_final_manifest_path(cid)
            try:
                if _path_exists_strict(sf_ab):
                    os.unlink(sf_ab)
                    _fsync_dir(self.project_dir)
            except OSError:
                pass
            try:
                os.unlink(self._activating_branch_path(cid))
                if os.path.isdir(act_dir):
                    _fsync_dir(act_dir)
            except OSError:
                pass
            self._clear_checkpoint_reservations_locked(cid)
            with _STORE_LOCKS_GUARD:
                _ABORTED_HIDDEN_BRANCHES.discard((self.project_dir, cid))
                _PUBLISHING_CHECKPOINTS.discard((self.project_dir, cid))
        if aborted_ids:
            try:
                self._gc_unreferenced_locked(entries)
            except CheckpointRefusalError:
                pass
        return manifest

    def _staged_manual_entries_locked(self) -> list[dict[str, Any]]:
        with _STORE_LOCKS_GUARD:
            return [
                copy.deepcopy(rec)
                for (pd, _cid), rec in _STAGED_BRANCH_RECORDS.items()
                if pd == self.project_dir
            ]

    def _commit_hidden_branch_manifest_locked(self, checkpoint_id: str) -> None:
        """Locked inner helper for ``commit_hidden_branch_manifest`` (zero lock re-entry, R12-L01)."""
        with _STORE_LOCKS_GUARD:
            staged_rec = copy.deepcopy(_STAGED_BRANCH_RECORDS.get((self.project_dir, str(checkpoint_id))))
        if staged_rec is None:
            return
        manifest = self._load_manifest()
        self._ensure_activation_cleanup_complete_locked()
        limits = self._effective_limits(manifest)
        entries = list(manifest.get("checkpoints") or [])
        if not any(e.get("id") == checkpoint_id for e in entries):
            manual_count = sum(1 for e in entries if e.get("kind", "manual") == "manual")
            if manual_count >= limits["max_manual_checkpoints"]:
                raise CheckpointRefusalError(
                    "checkpoint_quota_exceeded",
                    f"Project has reached the limit of {limits['max_manual_checkpoints']} manual checkpoints.",
                    remediation="Delete an older checkpoint or raise the manual checkpoint limit in Checkpoints settings.",
                    details={"limit": limits["max_manual_checkpoints"], "count": manual_count},
                    category="storage",
                )
            pending_rec = copy.deepcopy(staged_rec)
            pending_rec["activation_pending"] = True
            candidate_entries = entries + [pending_rec]
            proj_bytes = self._projected_physical_bytes_locked(
                candidate_entries, manifest_limits=limits, base_manifest=manifest,
            )
            if proj_bytes > limits["max_project_bytes"]:
                raise CheckpointRefusalError(
                    "project_storage_quota_exceeded",
                    f"Branching checkpoint ({proj_bytes} bytes) exceeds the {limits['max_project_bytes']}-byte limit.",
                    category="storage",
                )
            # Durable pre-allocated activation marker (cryptographically bound to the expected
            # post-reveal manifest SHA-256!) & manifest pending flag written BEFORE live swap (R11-H03..R18-H03).
            clean_expected = copy.deepcopy(manifest)
            clean_expected["checkpoints"] = entries + [copy.deepcopy(staged_rec)]
            expected_branch_sha = sha256_hex(canonical_json_bytes(clean_expected))
            _atomic_write_bytes(
                self._activating_branch_path(checkpoint_id),
                _encode_padded_marker({
                    "checkpoint_id": str(checkpoint_id),
                    "manifest_sha256": expected_branch_sha,
                    "project_id": self.project_id,
                    "state": "activating",
                }),
                durable_stop_at=self.project_dir,
            )
            _atomic_write_json(self._checkpoint_path(checkpoint_id), staged_rec)
            manifest["checkpoints"] = candidate_entries
            _atomic_write_json(self.manifest_path, manifest)
        try:
            os.unlink(self._pending_branch_path(checkpoint_id))
        except OSError:
            pass
        with _STORE_LOCKS_GUARD:
            _STAGED_BRANCH_RECORDS.pop((self.project_dir, str(checkpoint_id)), None)

    def _staged_branch_final_manifest_path(self, checkpoint_id: str) -> str:
        return os.path.join(self.project_dir, f".staged_manifest_final.{checkpoint_id}.json")

    def commit_hidden_branch_manifest(self, checkpoint_id: str) -> None:
        """Persist a WAL-staged branch record into manifest.json BEFORE live workspace activation,
        writing a durable activation transaction marker first so a crash before live activation
        deterministically rolls back the unactivated child on restart (R10-H02, R10-M07, R11-H03, R12-H02).
        """
        with self._lock:
            self._commit_hidden_branch_manifest_locked(checkpoint_id)

    def unhide_checkpoint(self, checkpoint_id: str, *, record_as_last: bool = True) -> None:
        """Commit & reveal a pre-staged hidden branch after live workspace swap succeeds (R14-H05..R17-H04, R17-M02).

        Strictly validates the pre-staged clean manifest BEFORE flipping the marker or replacing
        ``manifest.json`` so a corrupt/truncated staged manifest NEVER overwrites valid history.
        Advances peer-visible project revision right when the branch becomes visible and runs any
        deferred post-release automatic retention after clearing publication state.
        """
        with self._lock:
            mpath = self._activating_branch_path(checkpoint_id)
            staged_final = self._staged_branch_final_manifest_path(checkpoint_id)

            # R18-H03 / R19-H01 / R20-H02: ALWAYS require the original identity-matching activating
            # marker with a valid manifest_sha256 (NEVER substitute a recomputed hash when missing!)
            # AND verify every reachable root + child object on disk BEFORE flipping/promoting!
            mk_st, mk_obj = _read_json_file_classified(mpath)
            if mk_st == "io_error":
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Could not read activation marker for branch {checkpoint_id}; aborting reveal.",
                    status_code=503,
                    category="storage",
                )
            marker_sha256: Optional[str] = (
                mk_obj.get("manifest_sha256")
                if (mk_st == "ok" and isinstance(mk_obj, dict) and isinstance(mk_obj.get("manifest_sha256"), str))
                else None
            )
            if (
                mk_st != "ok"
                or not isinstance(mk_obj, dict)
                or mk_obj.get("checkpoint_id") != str(checkpoint_id)
                or mk_obj.get("project_id") != self.project_id
                or not marker_sha256
                or not _SAFE_SHA256_RE.fullmatch(marker_sha256)
            ):
                raise CheckpointRefusalError(
                    "corrupt_activation_marker",
                    f"Activation marker for branch {checkpoint_id} is missing, malformed, or lacks manifest_sha256; preserving existing history.",
                    status_code=503,
                    category="storage",
                )

            live_expected_sha256: Optional[str] = None
            live_clean_candidate: Optional[dict[str, Any]] = None
            cur_mf_st, cur_mf_obj = _read_json_file_classified(self.manifest_path)
            if cur_mf_st == "ok" and isinstance(cur_mf_obj, dict):
                _validate_manifest_pending_flags_strict(cur_mf_obj, label=f"Manifest for project {self.project_id}")
            if cur_mf_st == "ok" and isinstance(cur_mf_obj, dict) and isinstance(cur_mf_obj.get("checkpoints"), list):
                if any(
                    isinstance(e, dict) and e.get("id") == checkpoint_id and e.get("activation_pending") is True
                    for e in cur_mf_obj["checkpoints"]
                ):
                    exp_mf = copy.deepcopy(cur_mf_obj)
                    for e in exp_mf["checkpoints"]:
                        if isinstance(e, dict) and e.get("id") == checkpoint_id and e.get("activation_pending") is True:
                            e.pop("activation_pending", None)
                    live_clean_candidate = exp_mf
                    live_expected_sha256 = sha256_hex(canonical_json_bytes(exp_mf))

            if live_expected_sha256 is not None and marker_sha256 != live_expected_sha256:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Activation marker digest for branch {checkpoint_id} conflicts with current manifest; preserving existing history.",
                    status_code=503,
                    category="storage",
                )
            expected_branch_sha = marker_sha256
            committed_marker_obj: dict[str, Any] = {
                "checkpoint_id": str(checkpoint_id),
                "manifest_sha256": expected_branch_sha,
                "project_id": self.project_id,
                "state": "committed",
            }

            # R17-H04 / R18-H03 / R19-H01: Validate target clean manifest & ALL referenced objects
            # on disk BEFORE flipping the marker or replacing manifest.json — NEVER flip or report
            # success when staged_final or referenced objects are absent!
            try:
                has_staged_final = _path_exists_strict(staged_final)
            except OSError:
                has_staged_final = None
            staged_valid_obj = None
            if has_staged_final is True:
                sf_st, sf_obj = _read_json_file_classified(staged_final)
                if sf_st == "io_error":
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not read pre-staged final manifest for branch {checkpoint_id}; aborting reveal.",
                        status_code=503,
                        category="storage",
                    )
                if sf_st != "ok" or not _validate_staged_manifest_obj(
                    sf_obj,
                    project_id=self.project_id,
                    project_dir=self.project_dir,
                    required_checkpoint_id=str(checkpoint_id),
                    expected_manifest_sha256=expected_branch_sha,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Pre-staged final manifest for branch {checkpoint_id} failed integrity validation; preserving existing history.",
                        status_code=503,
                        category="storage",
                    )
                staged_valid_obj = sf_obj
            elif has_staged_final is False:
                # staged_final is absent (ENOENT): ONLY valid if manifest.json is ALREADY durably
                # clean and passes full digest + object validation! Never flip marker over a missing staged_final.
                if cur_mf_st != "ok" or not _validate_staged_manifest_obj(
                    cur_mf_obj,
                    project_id=self.project_id,
                    project_dir=self.project_dir,
                    required_checkpoint_id=str(checkpoint_id),
                    expected_manifest_sha256=expected_branch_sha,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Pre-staged final manifest for branch {checkpoint_id} is missing and current manifest is not a valid clean state; preserving history.",
                        status_code=503,
                        category="storage",
                    )
            else:
                # Indeterminate lstat EIO on staged_final (e.g. transient filesystem error): STILL verify
                # the live manifest candidate & ALL referenced objects on disk before flipping the marker!
                live_check_obj = live_clean_candidate if live_clean_candidate is not None else cur_mf_obj
                if cur_mf_st != "ok" or not _validate_staged_manifest_obj(
                    live_check_obj,
                    project_id=self.project_id,
                    project_dir=self.project_dir,
                    required_checkpoint_id=str(checkpoint_id),
                    expected_manifest_sha256=expected_branch_sha,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Live manifest or objects for branch {checkpoint_id} failed validation during indeterminate reveal; preserving history.",
                        status_code=503,
                        category="storage",
                    )

            marker_committed = False
            try:
                has_marker = _path_exists_strict(mpath)
            except OSError:
                has_marker = True
            if has_marker:
                if _flip_marker_committed_inplace(mpath, committed_marker_obj):
                    marker_committed = True
                else:
                    try:
                        _atomic_write_json(mpath, committed_marker_obj)
                        marker_committed = True
                    except OSError:
                        marker_committed = False

            manifest_for_index = None
            manifest_clean = False
            if has_staged_final is True and staged_valid_obj is not None:
                try:
                    os.replace(staged_final, self.manifest_path)
                    _fsync_dir(self.project_dir)
                    manifest_clean = True
                    manifest_for_index = staged_valid_obj
                except OSError:
                    manifest_clean = False
            elif has_staged_final is False:
                manifest_clean = True
                manifest_for_index = cur_mf_obj

            if not (marker_committed or manifest_clean):
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Could not durably commit branch checkpoint {checkpoint_id} to disk; aborting activation.",
                    status_code=503,
                    category="storage",
                )

            with _STORE_LOCKS_GUARD:
                _COMMITTED_BRANCHES.add((self.project_dir, str(checkpoint_id)))
            if manifest_clean and has_marker:
                staged_gone = True
                try:
                    if _path_exists_strict(staged_final):
                        os.unlink(staged_final)
                        _fsync_dir(self.project_dir)
                except OSError:
                    staged_gone = False
                if staged_gone:
                    try:
                        os.unlink(mpath)
                        _fsync_dir(self._activating_branch_dir())
                    except OSError:
                        pass
            with _STORE_LOCKS_GUARD:
                _PUBLISHING_CHECKPOINTS.discard((self.project_dir, str(checkpoint_id)))
            # R17-M02: Advance peer-visible project revision NOW (when visibility actually changes),
            # keeping internal manifest_rev intact for caller's hydration validation!
            from services.workspace_generation import bump_project_revision
            bump_project_revision(self.project_id)
            if isinstance(manifest_for_index, dict):
                try:
                    self._sync_index_best_effort_locked(manifest_for_index, record_as_last=record_as_last)
                except Exception:
                    pass
            # R17-H01 / R16-H02: Run any deferred post-release automatic retention ONLY once
            # branch publication completed cleanly (manifest_clean=True) so indeterminate stat EIO
            # never triggers recovery/marker removal prematurely!
            if manifest_clean and not is_any_branch_publishing(self.project_dir):
                self._prune_excess_after_release_locked()

    def publish_checkpoint_visible(
        self,
        checkpoint_id: str,
        *,
        record_as_last: bool = True,
        keep_hidden: bool = False,
    ) -> int:
        """Atomically finalize or pre-stage a branch record on disk (R8-H04..R15-M03).

        - When ``keep_hidden=True`` (3-phase commit before live workspace swap):
          Pre-writes the finalized manifest (without ``activation_pending``) to
          ``.staged_manifest_final.<id>.json`` so any ENOSPC/storage error fails with 503
          BEFORE mutating live state (R14-H05), while KEEPING ``manifest.json`` pending and
          ``.activating_branches/<id>.json`` in ``state='activating'`` so an aborted live
          commit followed by ENOSPC+restart deterministically rolls back the child (R15-M03).
          Then ``unhide_checkpoint()`` performs the zero-allocation in-place marker commit +
          ``os.replace`` right after live workspace swap succeeds!
        - When ``keep_hidden=False`` (direct callers): immediately replaces ``manifest.json``,
          clears the marker, and reveals the branch.
        """
        with self._lock:
            with _STORE_LOCKS_GUARD:
                has_staged = (self.project_dir, str(checkpoint_id)) in _STAGED_BRANCH_RECORDS
            if has_staged:
                self._commit_hidden_branch_manifest_locked(checkpoint_id)
            manifest = self._load_manifest()
            entries = list(manifest.get("checkpoints") or [])
            cleared_in_manifest = False
            for entry in entries:
                if entry.get("id") == checkpoint_id and entry.get("activation_pending") is True:
                    entry.pop("activation_pending", None)
                    cleared_in_manifest = True
            if keep_hidden:
                clean_manifest = copy.deepcopy(manifest)
                clean_manifest["checkpoints"] = entries
                mpath_h = self._activating_branch_path(checkpoint_id)
                # R19-H01: NEVER recompute and overwrite the original marker digest from a possibly
                # tampered manifest! Preserve & enforce the original marker's manifest_sha256 + object checks!
                mk_st_h, mk_obj_h = _read_json_file_classified(mpath_h)
                if mk_st_h == "io_error":
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not read activation marker for branch {checkpoint_id}; aborting finalization.",
                        status_code=503,
                        category="storage",
                    )
                if mk_st_h != "ok" or not isinstance(mk_obj_h, dict) or mk_obj_h.get("checkpoint_id") != str(checkpoint_id) or mk_obj_h.get("project_id") != self.project_id:
                    raise CheckpointRefusalError(
                        "corrupt_activation_marker",
                        f"Activation marker for branch {checkpoint_id} is missing or malformed; aborting finalization.",
                        status_code=503,
                        category="storage",
                    )
                orig_marker_sha = mk_obj_h.get("manifest_sha256")
                if not isinstance(orig_marker_sha, str) or not _SAFE_SHA256_RE.fullmatch(orig_marker_sha):
                    raise CheckpointRefusalError(
                        "corrupt_activation_marker",
                        f"Activation marker for branch {checkpoint_id} lacks a valid manifest_sha256 digest; aborting finalization.",
                        status_code=503,
                        category="storage",
                    )
                if not _validate_staged_manifest_obj(
                    clean_manifest,
                    project_id=self.project_id,
                    project_dir=self.project_dir,
                    required_checkpoint_id=str(checkpoint_id),
                    expected_manifest_sha256=orig_marker_sha,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Branch {checkpoint_id} manifest diverged from its original activation digest or is missing objects; aborting finalization.",
                        status_code=503,
                        category="storage",
                    )
                try:
                    _atomic_write_json(self._staged_branch_final_manifest_path(checkpoint_id), clean_manifest)
                except OSError as exc:
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not durably finalize branch {checkpoint_id}: {exc}",
                        status_code=503,
                        category="storage",
                    ) from exc
                # R17-M02: Advance ONLY internal manifest_rev while still hidden; peer-visible
                # project_revision advances in unhide_checkpoint() when visibility actually changes!
                from services.workspace_generation import bump_manifest_revision, current_project_revision
                bump_manifest_revision(self.project_id)
                return current_project_revision(self.project_id)

            mpath = self._activating_branch_path(checkpoint_id)
            clean_direct = copy.deepcopy(manifest)
            clean_direct["checkpoints"] = entries
            expected_direct_sha: Optional[str] = None
            mk_st_d, mk_obj_d = _read_json_file_classified(mpath)
            if mk_st_d == "io_error":
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Could not read activation marker for branch {checkpoint_id} before publish.",
                    status_code=503,
                    category="storage",
                )
            if cleared_in_manifest or mk_st_d != "missing":
                if (
                    mk_st_d != "ok"
                    or not isinstance(mk_obj_d, dict)
                    or mk_obj_d.get("checkpoint_id") != str(checkpoint_id)
                    or mk_obj_d.get("project_id") != self.project_id
                    or not isinstance(mk_obj_d.get("manifest_sha256"), str)
                    or not _SAFE_SHA256_RE.fullmatch(mk_obj_d["manifest_sha256"])
                ):
                    raise CheckpointRefusalError(
                        "corrupt_activation_marker",
                        f"Activation marker for branch {checkpoint_id} is missing, malformed, or lacks manifest_sha256.",
                        status_code=503,
                        category="storage",
                    )
                expected_direct_sha = mk_obj_d["manifest_sha256"]
            if not _validate_staged_manifest_obj(
                clean_direct,
                project_id=self.project_id,
                project_dir=self.project_dir,
                required_checkpoint_id=str(checkpoint_id),
                expected_manifest_sha256=expected_direct_sha,
            ):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Branch {checkpoint_id} manifest failed integrity validation before publish.",
                    status_code=503,
                    category="storage",
                )
            direct_sha = expected_direct_sha or sha256_hex(canonical_json_bytes(clean_direct))

            manifest_committed = False
            bumped_rev: Optional[int] = None
            if cleared_in_manifest:
                try:
                    manifest["checkpoints"] = entries
                    bumped_rev = self._write_manifest_locked(
                        manifest,
                        exclude_branch_ids={str(checkpoint_id)},
                    )
                    manifest_committed = True
                except OSError:
                    manifest_committed = False
            else:
                manifest_committed = any(e.get("id") == checkpoint_id for e in entries)
            committed_marker_obj = {
                "checkpoint_id": str(checkpoint_id),
                "manifest_sha256": direct_sha,
                "project_id": self.project_id,
                "state": "committed",
            }
            if manifest_committed:
                with _STORE_LOCKS_GUARD:
                    _COMMITTED_BRANCHES.add((self.project_dir, str(checkpoint_id)))
                marker_removed = False
                sf_d = self._staged_branch_final_manifest_path(checkpoint_id)
                staged_d_gone = True
                try:
                    if _path_exists_strict(sf_d):
                        os.unlink(sf_d)
                        _fsync_dir(self.project_dir)
                except OSError:
                    staged_d_gone = False
                if staged_d_gone and os.path.isfile(mpath):
                    try:
                        os.unlink(mpath)
                        _fsync_dir(self._activating_branch_dir())
                        marker_removed = True
                    except OSError:
                        marker_removed = False
                if not marker_removed and os.path.isfile(mpath):
                    if not _flip_marker_committed_inplace(mpath, committed_marker_obj):
                        try:
                            _atomic_write_json(mpath, committed_marker_obj)
                        except OSError:
                            pass
            else:
                try:
                    _atomic_write_json(mpath, committed_marker_obj)
                except OSError as exc:
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not durably finalize branch {checkpoint_id}: {exc}",
                        status_code=503,
                        category="storage",
                    ) from exc
                with _STORE_LOCKS_GUARD:
                    _COMMITTED_BRANCHES.add((self.project_dir, str(checkpoint_id)))
            with _STORE_LOCKS_GUARD:
                _PUBLISHING_CHECKPOINTS.discard((self.project_dir, str(checkpoint_id)))
            if bumped_rev is None:
                from services.workspace_generation import bump_manifest_revision, bump_project_revision
                bump_manifest_revision(self.project_id)
                new_rev = bump_project_revision(self.project_id)
            else:
                new_rev = bumped_rev
            try:
                self._sync_index_best_effort_locked(manifest, record_as_last=record_as_last)
            except Exception:
                pass
            return new_rev

    def abort_hidden_checkpoint(self, checkpoint_id: str) -> None:
        """Cleanly discard a staged or pre-committed hidden branch when activation aborts (R8-H04..R15-M03).

        Removes any pre-staged final manifest first; if manifest rollback fails (e.g. persistent ENOSPC),
        ``manifest.json`` still carries ``activation_pending=True`` and ``.activating_branches/<id>.json``
        still carries ``state='activating'``, so restart deterministically rolls back the aborted child!
        """
        with self._lock:
            with _STORE_LOCKS_GUARD:
                _STAGED_BRANCH_RECORDS.pop((self.project_dir, str(checkpoint_id)), None)
                _COMMITTED_BRANCHES.discard((self.project_dir, str(checkpoint_id)))
            for p in (
                self._pending_branch_path(checkpoint_id),
                self._staged_branch_final_manifest_path(checkpoint_id),
            ):
                try:
                    os.unlink(p)
                except OSError:
                    pass
            manifest = self._load_manifest()
            entries = list(manifest.get("checkpoints") or [])
            kept = [e for e in entries if e.get("id") != checkpoint_id]
            if len(kept) != len(entries):
                manifest["checkpoints"] = kept
                try:
                    _atomic_write_json(self.manifest_path, manifest)
                except OSError:
                    with _STORE_LOCKS_GUARD:
                        _ABORTED_HIDDEN_BRANCHES.add((self.project_dir, str(checkpoint_id)))
                    raise
            try:
                os.unlink(self._checkpoint_path(checkpoint_id))
            except OSError:
                pass
            try:
                os.unlink(self._activating_branch_path(checkpoint_id))
                _fsync_dir(self._activating_branch_dir())
            except OSError:
                pass
            self._clear_checkpoint_reservations_locked(checkpoint_id)
            with _STORE_LOCKS_GUARD:
                _ABORTED_HIDDEN_BRANCHES.discard((self.project_dir, str(checkpoint_id)))
                _PUBLISHING_CHECKPOINTS.discard((self.project_dir, str(checkpoint_id)))
            # R17-H01: Recompute any deferred post-release automatic retention now that branch rollback finished!
            if not is_any_branch_publishing(self.project_dir):
                self._prune_excess_after_release_locked()

    def renew_reservation(
        self,
        token: Optional[str],
        *,
        ttl_seconds: Optional[float] = DEFAULT_RESERVATION_TTL_SECONDS,
    ) -> bool:
        """Extend an active reservation's expiration window from now."""
        if not token:
            return False
        exp = math.inf if ttl_seconds is None else (time.monotonic() + max(1.0, float(ttl_seconds)))
        with self._lock:
            self._active_reserved_ids_locked()
            bucket = _PROJECT_RESERVATIONS.get(self.project_dir)
            if not bucket or token not in bucket:
                return False
            cid, _old_exp = bucket[token]
            bucket[token] = (cid, exp)
            return True

    def is_reservation_active(self, token: Optional[str]) -> bool:
        """O(1) in-memory check (zero disk I/O) that an ``op:`` reservation is currently active."""
        if not isinstance(token, str) or not token.startswith("op:"):
            return False
        now_m = time.monotonic()
        with self._lock:
            bucket = _PROJECT_RESERVATIONS.get(self.project_dir)
            if not bucket or token not in bucket:
                return False
            _cid, exp = bucket[token]
            return exp > now_m

    def is_protection_token_active(
        self,
        protection_token: Optional[str],
        *,
        op_id: Optional[str] = None,
        expected_target_id: Optional[str] = None,
        expected_owner_ws_id: Optional[str] = None,
        expected_owner_epoch: Optional[int] = None,
        expected_owner_generation: Optional[int] = None,
        expected_mutation_sig: Optional[str] = None,
    ) -> bool:
        """O(1) in-memory check (zero disk I/O) that a safety protection token is active and owned."""
        if not isinstance(protection_token, str) or not _VALID_PROT_TOKEN_RE.fullmatch(protection_token):
            return False
        now_m = time.monotonic()
        with self._lock:
            prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
            if not prot_bucket or protection_token not in prot_bucket:
                return False
            info = prot_bucket[protection_token]
            if float(info.get("expires", 0.0)) <= now_m:
                return False
            if expected_target_id is not None and str(expected_target_id) not in (info.get("target_ids") or ()):
                return False
            if (
                expected_owner_ws_id is not None
                and info.get("owner_ws_id") is not None
                and str(info["owner_ws_id"]) != str(expected_owner_ws_id)
            ):
                return False
            if (
                expected_owner_epoch is not None
                and info.get("owner_epoch") is not None
                and int(info["owner_epoch"]) != int(expected_owner_epoch)
            ):
                return False
            if (
                expected_owner_generation is not None
                and info.get("owner_generation") is not None
                and int(info["owner_generation"]) != int(expected_owner_generation)
            ):
                return False
            if (
                expected_mutation_sig is not None
                and info.get("owner_mutation_sig") is not None
                and str(info["owner_mutation_sig"]) != str(expected_mutation_sig)
            ):
                return False
            if op_id is not None and info.get("active_op_id") != str(op_id):
                return False
            return True

    def claim_protection_token(
        self,
        protection_token: Optional[str],
        *,
        op_id: str,
        ttl_seconds: Optional[float] = DEFAULT_RESERVATION_TTL_SECONDS,
        expected_target_id: Optional[str] = None,
        expected_owner_ws_id: Optional[str] = None,
        expected_owner_epoch: Optional[int] = None,
        expected_owner_generation: Optional[int] = None,
        expected_mutation_sig: Optional[str] = None,
        expected_continuation_genome_id: Optional[str] = None,
        is_continuation_confirm: bool = False,
    ) -> str:
        """Atomically claim exclusive operation ownership of a ``prot:`` token (H02, R8-H08, R11-H04, R16-M04).

        Returns ``"ok"`` when claimed/renewed, ``"in_use"`` if another operation currently owns it,
        ``"mutated"`` if workspace state changed after the safety backup was captured,
        or ``"expired"`` if missing, expired, mismatched, or its backup/target vanished from disk.
        """
        if not isinstance(protection_token, str) or not _VALID_PROT_TOKEN_RE.fullmatch(protection_token):
            return "expired"
        exp = math.inf if ttl_seconds is None else (time.monotonic() + max(1.0, float(ttl_seconds)))
        with self._lock:
            self._active_reserved_ids_locked()
            prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
            if not prot_bucket or protection_token not in prot_bucket:
                return "expired"
            info = prot_bucket[protection_token]
            if expected_target_id is not None and str(expected_target_id) not in (info.get("target_ids") or ()):
                return "expired"
            if (
                expected_owner_ws_id is not None
                and info.get("owner_ws_id") is not None
                and str(info["owner_ws_id"]) != str(expected_owner_ws_id)
            ):
                return "expired"
            if (
                expected_owner_epoch is not None
                and info.get("owner_epoch") is not None
                and int(info["owner_epoch"]) != int(expected_owner_epoch)
            ):
                return "expired"
            if (
                expected_owner_generation is not None
                and info.get("owner_generation") is not None
                and int(info["owner_generation"]) != int(expected_owner_generation)
            ):
                return "expired"
            bound_cont_genome = info.get("continuation_genome_id")
            if bound_cont_genome is not None:
                if expected_continuation_genome_id is None or str(expected_continuation_genome_id) != str(bound_cont_genome):
                    return "expired"
            if info.get("continuation_confirm_only") and not is_continuation_confirm:
                return "expired"
            if (
                expected_mutation_sig is not None
                and info.get("owner_mutation_sig") is not None
                and str(info["owner_mutation_sig"]) != str(expected_mutation_sig)
            ):
                return "mutated"
            cur_owner = info.get("active_op_id")
            if cur_owner is not None and str(cur_owner) != str(op_id):
                return "in_use"
            # Verify protected backup and target still exist in manifest.json (never renew a dead protection!).
            manifest = self._load_manifest()
            present_ids = {str(e.get("id")) for e in (manifest.get("checkpoints") or [])}
            bid = info.get("backup_id")
            if bid and str(bid) not in present_ids:
                prot_bucket.pop(protection_token, None)
                if not prot_bucket:
                    _PROJECT_PROTECTIONS.pop(self.project_dir, None)
                return "expired"
            if expected_target_id is not None and str(expected_target_id) not in present_ids:
                return "expired"
            info["active_op_id"] = str(op_id)
            info["expires"] = exp
            return "ok"

    def release_protection_claim_keep_reservation(
        self,
        protection_token: Optional[str],
        *,
        op_id: str,
        ttl_seconds: float = DEFAULT_RESERVATION_TTL_SECONDS,
        expected_owner_ws_id: Optional[str] = None,
        new_mutation_sig: Optional[str] = None,
        new_owner_generation: Optional[int] = None,
        continuation_genome_id: Optional[str] = None,
        continuation_confirm_only: bool = False,
    ) -> bool:
        """Release active operation ownership on ``protection_token`` while keeping its bounded reservation alive
        for a multi-step confirmation continuation (e.g. large genome sequence or annotation confirmation,
        R14-M10, R15-M07, R16-M04)."""
        if not isinstance(protection_token, str) or not _VALID_PROT_TOKEN_RE.fullmatch(protection_token):
            return False
        exp = time.monotonic() + max(1.0, float(ttl_seconds))
        with self._lock:
            prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
            if not prot_bucket or protection_token not in prot_bucket:
                return False
            info = prot_bucket[protection_token]
            if (
                expected_owner_ws_id is not None
                and info.get("owner_ws_id") is not None
                and str(info["owner_ws_id"]) != str(expected_owner_ws_id)
            ):
                return False
            if str(info.get("active_op_id") or "") != str(op_id):
                return False
            if new_mutation_sig is not None:
                info["owner_mutation_sig"] = str(new_mutation_sig)
            if new_owner_generation is not None:
                info["owner_generation"] = int(new_owner_generation)
            if continuation_genome_id is not None:
                info["continuation_genome_id"] = str(continuation_genome_id)
            if continuation_confirm_only:
                info["continuation_confirm_only"] = True
            info["active_op_id"] = None
            info["expires"] = exp
            return True

    def transfer_protection_token(
        self,
        protection_token: Optional[str],
        *,
        from_op_id: str,
        to_op_id: str,
        ttl_seconds: Optional[float] = None,
        expected_target_id: Optional[str] = None,
        expected_owner_ws_id: Optional[str] = None,
        expected_owner_epoch: Optional[int] = None,
        expected_owner_generation: Optional[int] = None,
        expected_mutation_sig: Optional[str] = None,
    ) -> str:
        """Atomically transfer exclusive ownership of a ``prot:`` token from ``from_op_id`` to ``to_op_id`` (H02, R8-H08, R11-H04)."""
        if not isinstance(protection_token, str) or not _VALID_PROT_TOKEN_RE.fullmatch(protection_token):
            return "expired"
        exp = math.inf if ttl_seconds is None else (time.monotonic() + max(1.0, float(ttl_seconds)))
        with self._lock:
            self._active_reserved_ids_locked()
            prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
            if not prot_bucket or protection_token not in prot_bucket:
                return "expired"
            info = prot_bucket[protection_token]
            if expected_target_id is not None and str(expected_target_id) not in (info.get("target_ids") or ()):
                return "expired"
            if (
                expected_owner_ws_id is not None
                and info.get("owner_ws_id") is not None
                and str(info["owner_ws_id"]) != str(expected_owner_ws_id)
            ):
                return "expired"
            if (
                expected_owner_epoch is not None
                and info.get("owner_epoch") is not None
                and int(info["owner_epoch"]) != int(expected_owner_epoch)
            ):
                return "expired"
            if (
                expected_owner_generation is not None
                and info.get("owner_generation") is not None
                and int(info["owner_generation"]) != int(expected_owner_generation)
            ):
                return "expired"
            if info.get("continuation_genome_id") is not None or info.get("continuation_confirm_only"):
                return "expired"
            if (
                expected_mutation_sig is not None
                and info.get("owner_mutation_sig") is not None
                and str(info["owner_mutation_sig"]) != str(expected_mutation_sig)
            ):
                return "mutated"
            if info.get("active_op_id") != str(from_op_id):
                return "in_use" if info.get("active_op_id") is not None else "expired"
            manifest = self._load_manifest()
            present_ids = {str(e.get("id")) for e in (manifest.get("checkpoints") or [])}
            bid = info.get("backup_id")
            if bid and str(bid) not in present_ids:
                prot_bucket.pop(protection_token, None)
                if not prot_bucket:
                    _PROJECT_PROTECTIONS.pop(self.project_dir, None)
                return "expired"
            if expected_target_id is not None and str(expected_target_id) not in present_ids:
                return "expired"
            info["active_op_id"] = str(to_op_id)
            info["expires"] = exp
            return "ok"

    def release_stale_generation_protections(
        self,
        *,
        owner_ws_id: str,
        new_generation: int,
    ) -> None:
        """Invalidate any unclaimed/prior-generation safety protection tokens owned by ``owner_ws_id`` (R8-H08)."""
        with self._lock:
            prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
            if not prot_bucket:
                return
            for tok in list(prot_bucket):
                info = prot_bucket[tok]
                if info.get("owner_ws_id") == str(owner_ws_id):
                    tok_gen = info.get("owner_generation")
                    if tok_gen is not None and int(tok_gen) < int(new_generation):
                        prot_bucket.pop(tok, None)
            if not prot_bucket:
                _PROJECT_PROTECTIONS.pop(self.project_dir, None)

    def renew_protection_token(
        self,
        protection_token: Optional[str],
        *,
        ttl_seconds: Optional[float] = DEFAULT_RESERVATION_TTL_SECONDS,
        expected_target_id: Optional[str] = None,
        expected_owner_ws_id: Optional[str] = None,
        expected_owner_epoch: Optional[int] = None,
        op_id: Optional[str] = None,
    ) -> bool:
        """Validate ownership/target/existence and extend a safety protection token in ``_PROJECT_PROTECTIONS``."""
        if op_id is not None:
            return (
                self.claim_protection_token(
                    protection_token,
                    op_id=op_id,
                    ttl_seconds=ttl_seconds,
                    expected_target_id=expected_target_id,
                    expected_owner_ws_id=expected_owner_ws_id,
                    expected_owner_epoch=expected_owner_epoch,
                )
                == "ok"
            )
        if not isinstance(protection_token, str) or not _VALID_PROT_TOKEN_RE.fullmatch(protection_token):
            return False
        exp = math.inf if ttl_seconds is None else (time.monotonic() + max(1.0, float(ttl_seconds)))
        with self._lock:
            self._active_reserved_ids_locked()
            prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
            if not prot_bucket or protection_token not in prot_bucket:
                return False
            info = prot_bucket[protection_token]
            if expected_target_id is not None and str(expected_target_id) not in (info.get("target_ids") or ()):
                return False
            if (
                expected_owner_ws_id is not None
                and info.get("owner_ws_id") is not None
                and str(info["owner_ws_id"]) != str(expected_owner_ws_id)
            ):
                return False
            if (
                expected_owner_epoch is not None
                and info.get("owner_epoch") is not None
                and int(info["owner_epoch"]) != int(expected_owner_epoch)
            ):
                return False
            manifest = self._load_manifest()
            present_ids = {str(e.get("id")) for e in (manifest.get("checkpoints") or [])}
            bid = info.get("backup_id")
            if bid and str(bid) not in present_ids:
                prot_bucket.pop(protection_token, None)
                if not prot_bucket:
                    _PROJECT_PROTECTIONS.pop(self.project_dir, None)
                return False
            if expected_target_id is not None and str(expected_target_id) not in present_ids:
                return False
            info["expires"] = exp
            return True

    def release_reservation(self, token: Optional[str]) -> None:
        if not isinstance(token, str) or not token.startswith("op:"):
            return
        with self._lock:
            bucket = _PROJECT_RESERVATIONS.get(self.project_dir)
            if bucket:
                bucket.pop(token, None)
                if not bucket:
                    _PROJECT_RESERVATIONS.pop(self.project_dir, None)

    def release_protection_token(
        self,
        protection_token: Optional[str],
        *,
        op_id: Optional[str] = None,
        expected_owner_ws_id: Optional[str] = None,
        max_owner_epoch: Optional[int] = None,
    ) -> bool:
        """Release ONLY the exact ``prot:...`` entry in ``_PROJECT_PROTECTIONS`` owned by the caller (H02, R12-H09).

        Enforces claim ownership atomically inside ``self._lock``:
        - When ``op_id`` is supplied, releases ONLY if ``info['active_op_id'] == op_id``.
        - When ``op_id`` is None (generic release), operates EXCLUSIVELY on UNCLAIMED tokens
          (never cancels an actively claimed in-flight backend operation!).
        Returns ``True`` iff the token was actually released.
        """
        if not isinstance(protection_token, str) or not _VALID_PROT_TOKEN_RE.fullmatch(protection_token):
            return False
        with self._lock:
            prot_bucket = _PROJECT_PROTECTIONS.get(self.project_dir)
            if not prot_bucket:
                return False
            info = prot_bucket.get(protection_token)
            if info is None:
                return False
            if (
                expected_owner_ws_id is not None
                and info.get("owner_ws_id") is not None
                and str(info["owner_ws_id"]) != str(expected_owner_ws_id)
            ):
                return False
            if max_owner_epoch is not None:
                tok_ep = info.get("owner_epoch")
                if tok_ep is not None and int(tok_ep) > int(max_owner_epoch):
                    return False
            active_op = info.get("active_op_id")
            if op_id is not None:
                if active_op != str(op_id):
                    return False
            else:
                if active_op is not None:
                    return False
            prot_bucket.pop(protection_token, None)
            if not prot_bucket:
                _PROJECT_PROTECTIONS.pop(self.project_dir, None)
            # Re-run automatic retention after releasing a protection reservation so any excess
            # unpinned automatic checkpoints are evicted promptly and never block export (R11-M02).
            self._prune_excess_after_release_locked()
            return True

    def _prune_excess_after_release_locked(self) -> None:
        # R17-H01: NEVER rewrite manifest.json or GC objects while a branch or project is publishing!
        if (
            is_project_publishing(self.project_id)
            or is_any_branch_publishing(self.project_dir)
            or not os.path.isfile(self.manifest_path)
        ):
            return
        try:
            manifest = self._load_manifest()
            entries = list(manifest.get("checkpoints") or [])
            if not entries:
                return
            limits = self._effective_limits(manifest)
            publishing_ids = {
                str(e.get("id")) for e in entries
                if e.get("id") and is_checkpoint_publishing(self.project_dir, str(e["id"]))
            }
            kept, evicted = self._plan_evict_automatic_locked(
                entries, limits, datetime.now(timezone.utc), protected_ids=publishing_ids,
            )
            if evicted:
                manifest["checkpoints"] = kept
                self._write_manifest_locked(manifest, prev_entries=entries)
                self._unlink_evicted_records_locked(evicted)
                try:
                    self._gc_unreferenced_locked(kept)
                except CheckpointRefusalError:
                    pass
        except Exception:
            pass

    def release_checkpoint_protection(self, checkpoint_id: str, *, token: Optional[str] = None) -> None:
        """Release safety-backup protection reservations (token-scoped when ``token`` is supplied)."""
        if token is not None:
            self.release_protection_token(token)
            return
        if not valid_checkpoint_id(checkpoint_id):
            return
        with self._lock:
            self._clear_checkpoint_reservations_locked(checkpoint_id, protect_only=True)

    def _project_has_existing_data_without_manifest_locked(self) -> bool:
        """Detect an existing project whose authoritative ``manifest.json`` is missing (R14-H02)."""
        if os.path.isfile(self.manifest_prev_refs_path):
            return True
        if os.path.isfile(self.recovery_path) or os.path.isfile(self.recovery_prev_refs_path):
            return True
        if os.path.isfile(os.path.join(self.project_dir, ".staged_manifest.json")):
            return True
        act_dir = self._activating_branch_dir()
        if os.path.isdir(act_dir):
            try:
                if any(f.endswith(".json") for f in os.listdir(act_dir)):
                    return True
            except OSError:
                return True
        if os.path.isdir(self.checkpoints_dir):
            try:
                if any(f.endswith(".json") and not f.startswith(".tmp-") for f in os.listdir(self.checkpoints_dir)):
                    return True
            except OSError:
                return True
        if os.path.isdir(self.objects_dir):
            try:
                for _root, _dirs, files in os.walk(self.objects_dir):
                    if any(f.endswith(".json.gz") for f in files):
                        return True
            except OSError:
                return True
        if os.path.isdir(self.thumbnails_dir):
            try:
                if any(_SAFE_THUMBNAIL_RE.fullmatch(f) for f in os.listdir(self.thumbnails_dir)):
                    return True
            except OSError:
                return True
        return False

    def _load_manifest(self) -> dict[str, Any]:
        self._ensure_project_recovered_locked()
        try:
            with open(self.manifest_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            staged_mpath = os.path.join(self.project_dir, ".staged_manifest.json")
            with _STORE_LOCKS_GUARD:
                in_mem_committed = self.project_id in _COMMITTED_PROJECTS
            if in_mem_committed and os.path.isfile(staged_mpath):
                st_status, st_obj = _read_json_file_classified(staged_mpath)
                if st_status == "io_error":
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not read staged manifest for committed project {self.project_id}.",
                        status_code=503,
                        category="storage",
                    )
                if st_status != "ok" or not isinstance(st_obj, dict) or not isinstance(st_obj.get("checkpoints"), list):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Staged manifest for committed project {self.project_id} is malformed.",
                        status_code=503,
                        category="storage",
                    )
                # R19-H01: Route alternate staged-manifest fallback through the EXACT SAME
                # activation_pending & manifest/object validation as manifest.json!
                if "activation_pending" in st_obj and not isinstance(st_obj["activation_pending"], bool):
                    raise CheckpointRefusalError(
                        "corrupt_activation_marker",
                        f"Staged manifest for project {self.project_id} has malformed activation_pending ({st_obj['activation_pending']!r}).",
                        status_code=503,
                        category="storage",
                    )
                for _se in st_obj["checkpoints"]:
                    if isinstance(_se, dict) and "activation_pending" in _se and not isinstance(_se["activation_pending"], bool):
                        raise CheckpointRefusalError(
                            "corrupt_activation_marker",
                            f"Checkpoint {_se.get('id')!r} in staged manifest has malformed activation_pending ({_se['activation_pending']!r}).",
                            status_code=503,
                            category="storage",
                        )
                data = copy.deepcopy(st_obj)
                data.pop("activation_pending", None)
                act_marker = _activating_project_marker(self.project_dir)
                _mk_st, _mk_obj = _read_json_file_classified(act_marker)
                if _mk_st == "io_error":
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not read activation marker for committed project {self.project_id}.",
                        status_code=503,
                        category="storage",
                    )
                expected_st_sha = (
                    _mk_obj.get("manifest_sha256")
                    if (
                        _mk_st == "ok"
                        and isinstance(_mk_obj, dict)
                        and _mk_obj.get("project_id") == self.project_id
                        and isinstance(_mk_obj.get("manifest_sha256"), str)
                    )
                    else None
                )
                if not expected_st_sha or not _SAFE_SHA256_RE.fullmatch(expected_st_sha):
                    raise CheckpointRefusalError(
                        "corrupt_activation_marker",
                        f"Committed project {self.project_id} is missing a valid activation marker digest for staged manifest fallback.",
                        status_code=503,
                        category="storage",
                    )
                if not _validate_staged_manifest_obj(
                    data,
                    project_id=self.project_id,
                    project_dir=self.project_dir,
                    expected_manifest_sha256=expected_st_sha,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Staged manifest for committed project {self.project_id} failed integrity validation.",
                        status_code=503,
                        category="storage",
                    )
                if not isinstance(data.get("limits"), dict):
                    data["limits"] = _normalize_limits(None)
                if not isinstance(data.get("settings_revision"), int):
                    data["settings_revision"] = 0
                return data
            if self._project_has_existing_data_without_manifest_locked():
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Project checkpoint manifest is missing for existing project {self.project_id} with persisted data; refusing reads, writes, and GC until repaired.",
                    status_code=503,
                    category="storage",
                )
            return {
                "schema": "fiberbrowser.project_manifest.v1",
                "project_id": self.project_id,
                "limits": _normalize_limits(None),
                "settings_revision": 0,
                "checkpoints": [],
            }
        except (OSError, ValueError) as exc:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Project checkpoint manifest could not be read: {exc}",
            ) from exc
        if not isinstance(data, dict) or not isinstance(data.get("checkpoints"), list):
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                "Project checkpoint manifest is malformed.",
            )
        # R16-H04 / R17-H03: Defense-in-depth — NEVER expose a pending or malformed activation_pending manifest!
        if "activation_pending" in data and not isinstance(data["activation_pending"], bool):
            raise CheckpointRefusalError(
                "corrupt_activation_marker",
                f"Project {self.project_id} manifest has malformed activation_pending value ({data['activation_pending']!r}).",
                status_code=503,
                category="storage",
            )
        if data.get("activation_pending") is True and not is_project_publishing(self.project_id):
            with _STORE_LOCKS_GUARD:
                in_mem_committed_proj = self.project_id in _COMMITTED_PROJECTS
            if not in_mem_committed_proj:
                raise CheckpointRefusalError(
                    "corrupt_activation_marker",
                    f"Project {self.project_id} manifest has unresolved activation_pending state; refusing access until recovered.",
                    status_code=503,
                    category="storage",
                )
        if not isinstance(data.get("limits"), dict):
            data["limits"] = _normalize_limits(None)
        if not isinstance(data.get("settings_revision"), int):
            data["settings_revision"] = 0
        with _STORE_LOCKS_GUARD:
            aborted_here = [cid for pd, cid in _ABORTED_HIDDEN_BRANCHES if pd == self.project_dir]
        if aborted_here:
            aborted_set = set(aborted_here)
            cur_entries = list(data.get("checkpoints") or [])
            kept = [e for e in cur_entries if str(e.get("id") or "") not in aborted_set]
            try:
                if len(kept) != len(cur_entries):
                    cleaned = copy.deepcopy(data)
                    cleaned["checkpoints"] = kept
                    _atomic_write_json(self.manifest_path, cleaned)
                    data = cleaned
                for cid in aborted_here:
                    for p in (self._checkpoint_path(cid), self._pending_branch_path(cid), self._activating_branch_path(cid)):
                        try:
                            os.unlink(p)
                        except OSError:
                            pass
                    self._clear_checkpoint_reservations_locked(cid)
                    with _STORE_LOCKS_GUARD:
                        _ABORTED_HIDDEN_BRANCHES.discard((self.project_dir, cid))
                        _PUBLISHING_CHECKPOINTS.discard((self.project_dir, cid))
            except OSError:
                pass
        # R18-H02: Validate activation_pending UNCONDITIONALLY on every entry BEFORE exposing
        # manifest contents — even if .activating_branches/ was removed!
        for entry in data["checkpoints"]:
            if isinstance(entry, dict) and "activation_pending" in entry and not isinstance(entry["activation_pending"], bool):
                raise CheckpointRefusalError(
                    "corrupt_activation_marker",
                    f"Checkpoint {entry.get('id')!r} has malformed activation_pending flag ({entry['activation_pending']!r}); preserving data until repaired.",
                    status_code=503,
                    category="storage",
                )
        if os.path.isdir(self._activating_branch_dir()) or any(
            isinstance(e, dict) and e.get("activation_pending") is True for e in data["checkpoints"]
        ):
            data = self._recover_uncommitted_branches_locked(data)
        return data

    def _load_recovery_raw(self, *, strict: bool = False) -> Optional[dict[str, Any]]:
        self._ensure_project_recovered_locked()
        try:
            with open(self.recovery_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            if strict:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Recovery snapshot metadata could not be read ({exc}); aborting to protect live data.",
                ) from exc
            return None
        if isinstance(data, dict) and isinstance(data.get("state_ref"), str) and _SAFE_SHA256_RE.fullmatch(data["state_ref"]):
            return data
        if strict:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                "Recovery snapshot metadata is malformed; aborting to protect live data.",
            )
        return None

    def _verify_existing_object_file(self, obj_path: str, digest: str) -> Optional[int]:
        """Return stored size if ``obj_path`` decompresses cleanly and matches ``digest``, else None."""
        try:
            with open(obj_path, "rb") as fh:
                gz_bytes = fh.read()
            raw = _decompress_gzip_bounded(gz_bytes, self.max_expanded_bytes + _DEDUP_WRAPPER_ALLOWANCE_BYTES, digest)
            if sha256_hex(raw) != digest:
                return None
            json.loads(raw.decode("utf-8"))
            return len(gz_bytes)
        except Exception:
            return None

    def _verify_record_restorable_locked(
        self,
        record: dict[str, Any],
        *,
        is_recovery: bool = False,
        expected_equivalence_digest: Optional[str] = None,
    ) -> bool:
        """Fully verify that ``record`` hydrates cleanly, matches its content & equivalence digests, and has intact assets."""
        sref = record.get("state_ref")
        if not isinstance(sref, str) or not _SAFE_SHA256_RE.fullmatch(sref):
            return False
        # For checkpoint records, if the secondary cache file exists on disk, require it to be intact
        # so deduplication never reuses a record whose on-disk record file was damaged.
        if not is_recovery:
            cp_id = record.get("id")
            if not valid_checkpoint_id(cp_id):
                return False
            cpath = self._checkpoint_path(cp_id)
            try:
                with open(cpath, "r", encoding="utf-8") as fh:
                    cached_rec = json.load(fh)
                if not isinstance(cached_rec, dict) or cached_rec.get("id") != cp_id or cached_rec.get("state_ref") != sref:
                    return False
            except FileNotFoundError:
                pass
            except (OSError, ValueError):
                return False
        try:
            payload = self._hydrate_state_ref_locked(sref)
        except Exception:
            return False
        rec_digest = record.get("content_digest")
        payload_digest = payload.get("content_digest")
        if not isinstance(rec_digest, str) or not rec_digest or payload_digest != rec_digest:
            return False
        if compute_payload_content_digest(payload) != rec_digest:
            return False
        actual_eq = compute_equivalence_digest(payload)
        stored_eq = record.get("equivalence_digest")
        if stored_eq is not None and stored_eq != actual_eq:
            return False
        if expected_equivalence_digest is not None and actual_eq != expected_equivalence_digest:
            return False
        tref = record.get("thumbnail_ref")
        if tref:
            if not valid_thumbnail_ref(tref):
                return False
            tpath, tdigest, _mime = self._thumbnail_path(tref)
            ext = tref.rsplit(".", 1)[-1]
            try:
                with open(tpath, "rb") as fh:
                    raw = fh.read(MAX_THUMBNAIL_BYTES + 1)
                if not _valid_thumbnail_magic(raw, ext) or sha256_hex(raw) != tdigest:
                    return False
            except OSError:
                return False
        return True

    def _verify_record_objects_locked(self, record: dict[str, Any]) -> bool:
        """Backwards-compatible alias for full restorability verification."""
        return self._verify_record_restorable_locked(record, is_recovery=False)

    def _put_object(
        self,
        value: Any,
        *,
        newly_written: Optional[list[str]] = None,
    ) -> tuple[str, int, int]:
        """Store a JSON-serializable object as gzipped SHA-256 object.

        Distinguishes confirmed absence (``FileNotFoundError``) from I/O or permission
        errors, and uses exclusive creation so rollback can NEVER unlink a pre-existing
        committed object.
        """
        raw = canonical_json_bytes(value)
        digest = sha256_hex(raw)
        obj_path = self._object_path(digest)
        abs_obj_path = os.path.abspath(obj_path)
        shard_dir = os.path.dirname(abs_obj_path)
        try:
            with open(obj_path, "rb") as fh:
                gz_bytes = fh.read()
        except FileNotFoundError:
            compressed = gzip.compress(raw, compresslevel=6)
            created = _exclusive_write_new_bytes(
                obj_path,
                compressed,
                durable_stop_at=self.root_dir,
                on_linked=(lambda: newly_written.append(obj_path)) if newly_written is not None else None,
            )
            if created:
                return digest, len(raw), len(compressed)
            # Concurrent/existing object appeared before exclusive link: verify or self-heal without claiming ownership.
            verified_size = self._verify_existing_object_file(obj_path, digest)
            if verified_size is not None:
                _ensure_dir_durable(shard_dir, stop_at=self.root_dir)
                if not _is_object_synced(abs_obj_path):
                    _fsync_dir(shard_dir)
                    _mark_object_synced(abs_obj_path)
                return digest, len(raw), verified_size
            _atomic_write_bytes(obj_path, compressed, durable_stop_at=self.root_dir)
            return digest, len(raw), len(compressed)
        except OSError as exc:
            raise CheckpointRefusalError(
                "storage_io_error",
                f"Could not inspect existing checkpoint object {digest[:12]}: {exc}",
                status_code=500,
                category="storage",
            ) from exc

        # Object already existed on disk: verify integrity AND ensure durability if an earlier
        # attempt created it without completing directory sync (R13-H02, R14-H04; never append to newly_written).
        try:
            decompressed = _decompress_gzip_bounded(
                gz_bytes,
                self.max_expanded_bytes + _DEDUP_WRAPPER_ALLOWANCE_BYTES,
                digest,
            )
            if sha256_hex(decompressed) == digest:
                json.loads(decompressed.decode("utf-8"))
                _ensure_dir_durable(shard_dir, stop_at=self.root_dir)
                if not _is_object_synced(abs_obj_path):
                    _fsync_dir(shard_dir)
                    _mark_object_synced(abs_obj_path)
                return digest, len(raw), len(gz_bytes)
        except OSError:
            raise
        except Exception:
            pass
        # Existing object is damaged: self-heal atomically without claiming rollback ownership.
        compressed = gzip.compress(raw, compresslevel=6)
        _atomic_write_bytes(obj_path, compressed, durable_stop_at=self.root_dir)
        return digest, len(raw), len(compressed)

    def _put_thumbnail(
        self,
        raw_bytes: bytes,
        ext: str,
        *,
        newly_written: Optional[list[str]] = None,
    ) -> tuple[str, int]:
        digest = sha256_hex(raw_bytes)
        ref = f"{digest}.{ext}"
        tpath, _, _ = self._thumbnail_path(ref)
        abs_tpath = os.path.abspath(tpath)
        tdir = os.path.dirname(abs_tpath)
        try:
            with open(tpath, "rb") as fh:
                existing = fh.read(MAX_THUMBNAIL_BYTES + 1)
        except FileNotFoundError:
            created = _exclusive_write_new_bytes(
                tpath,
                raw_bytes,
                durable_stop_at=self.root_dir,
                on_linked=(lambda: newly_written.append(tpath)) if newly_written is not None else None,
            )
            if created:
                return ref, len(raw_bytes)
            try:
                with open(tpath, "rb") as fh:
                    existing = fh.read(MAX_THUMBNAIL_BYTES + 1)
                if _valid_thumbnail_magic(existing, ext) and sha256_hex(existing) == digest:
                    _ensure_dir_durable(tdir, stop_at=self.root_dir)
                    if not _is_object_synced(abs_tpath):
                        _fsync_dir(tdir)
                        _mark_object_synced(abs_tpath)
                    return ref, len(existing)
            except OSError as exc:
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Could not inspect existing checkpoint thumbnail {ref}: {exc}",
                    status_code=500,
                    category="storage",
                ) from exc
            _atomic_write_bytes(tpath, raw_bytes, durable_stop_at=self.root_dir)
            return ref, len(raw_bytes)
        except OSError as exc:
            raise CheckpointRefusalError(
                "storage_io_error",
                f"Could not inspect existing checkpoint thumbnail {ref}: {exc}",
                status_code=500,
                category="storage",
            ) from exc

        if _valid_thumbnail_magic(existing, ext) and sha256_hex(existing) == digest:
            _ensure_dir_durable(tdir, stop_at=self.root_dir)
            if not _is_object_synced(abs_tpath):
                _fsync_dir(tdir)
                _mark_object_synced(abs_tpath)
            return ref, len(existing)
        _atomic_write_bytes(tpath, raw_bytes, durable_stop_at=self.root_dir)
        return ref, len(raw_bytes)

    def _get_object_with_size(self, digest: str, *, budget: Optional[list[int]] = None) -> tuple[Any, int]:
        obj_path = self._object_path(digest)
        limit = self.max_expanded_bytes if budget is None else max(0, int(budget[0]))
        chunks: list[bytes] = []
        total_read = 0
        try:
            with gzip.open(obj_path, "rb") as gz:
                while True:
                    chunk = gz.read(65536)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > limit:
                        raise CheckpointRefusalError(
                            "corrupt_checkpoint",
                            f"Checkpoint object {digest[:12]} exceeds expanded decompression budget ({self.max_expanded_bytes} bytes).",
                            details={"corrupt_object": digest, "limit": self.max_expanded_bytes},
                        )
                    chunks.append(chunk)
            raw = b"".join(chunks)
        except FileNotFoundError as exc:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Referenced checkpoint object {digest[:12]} is missing from storage.",
                details={"missing_object": digest},
            ) from exc
        except CheckpointRefusalError:
            raise
        except (OSError, EOFError, gzip.BadGzipFile, zlib.error, ValueError) as exc:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Checkpoint object {digest[:12]} is unreadable or truncated: {exc}",
                details={"corrupt_object": digest},
            ) from exc
        if budget is not None:
            budget[0] = max(0, budget[0] - total_read)
        if sha256_hex(raw) != digest:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Checkpoint object {digest[:12]} failed SHA-256 verification.",
                details={"corrupt_object": digest},
            )
        try:
            return json.loads(raw.decode("utf-8")), len(raw)
        except (UnicodeDecodeError, ValueError) as exc:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Checkpoint object {digest[:12]} is not valid JSON: {exc}",
                details={"corrupt_object": digest},
            ) from exc

    def _get_object(self, digest: str, *, budget: Optional[list[int]] = None) -> Any:
        obj, _size = self._get_object_with_size(digest, budget=budget)
        return obj

    def _stat_size_or_fail(self, path: str, *, allow_missing: bool = False) -> int:
        try:
            return os.path.getsize(path)
        except FileNotFoundError:
            if allow_missing:
                return 0
            raise CheckpointRefusalError(
                "storage_stat_failed",
                f"Checkpoint storage file is missing during size measurement: {os.path.basename(path)}",
                status_code=500,
                category="storage",
            )
        except OSError as exc:
            raise CheckpointRefusalError(
                "storage_stat_failed",
                f"Failed to measure checkpoint storage size for {os.path.basename(path)}: {exc}",
                status_code=500,
                category="storage",
            ) from exc

    def physical_bytes(self) -> int:
        """Total project-owned persisted bytes on disk; fails closed on stat/read errors."""
        total = 0
        if os.path.isdir(self.objects_dir):
            for root, _dirs, files in os.walk(self.objects_dir):
                for name in files:
                    if name.endswith(".json.gz"):
                        total += self._stat_size_or_fail(os.path.join(root, name), allow_missing=True)
        if os.path.isdir(self.thumbnails_dir):
            try:
                thumb_names = os.listdir(self.thumbnails_dir)
            except OSError as exc:
                raise CheckpointRefusalError(
                    "storage_stat_failed",
                    f"Failed to scan checkpoint thumbnails directory: {exc}",
                    status_code=500,
                    category="storage",
                ) from exc
            for name in thumb_names:
                if _SAFE_THUMBNAIL_RE.fullmatch(name):
                    total += self._stat_size_or_fail(os.path.join(self.thumbnails_dir, name), allow_missing=True)
        if os.path.isdir(self.checkpoints_dir):
            try:
                cp_names = os.listdir(self.checkpoints_dir)
            except OSError as exc:
                raise CheckpointRefusalError(
                    "storage_stat_failed",
                    f"Failed to scan checkpoint records directory: {exc}",
                    status_code=500,
                    category="storage",
                ) from exc
            for name in cp_names:
                if name.endswith(".json") and not name.startswith(".tmp-"):
                    total += self._stat_size_or_fail(os.path.join(self.checkpoints_dir, name), allow_missing=True)
        for meta_path in (self.manifest_path, self.recovery_path):
            total += self._stat_size_or_fail(meta_path, allow_missing=True)
        return total

    def _projected_physical_bytes_locked(
        self,
        entries: list[dict[str, Any]],
        *,
        recovery_rec: Optional[dict[str, Any]] = ...,
        manifest_limits: Optional[dict[str, int]] = None,
        base_manifest: Optional[dict[str, Any]] = None,
        settings_revision: Optional[int] = None,
    ) -> int:
        """Compute exact post-commit physical bytes for ``entries`` + ``recovery_rec``; fails closed on stat errors."""
        live_objects: set[str] = set()
        live_thumbs: set[str] = set()
        record_meta_bytes = 0
        for entry in entries:
            sref = entry.get("state_ref")
            if isinstance(sref, str):
                live_objects.add(sref)
            for ref in entry.get("object_refs") or []:
                if isinstance(ref, str):
                    live_objects.add(ref)
            tref = entry.get("thumbnail_ref")
            if isinstance(tref, str):
                live_thumbs.add(tref)
            record_meta_bytes += len(canonical_json_bytes(entry))

        rec = self._load_recovery_raw(strict=True) if recovery_rec is ... else recovery_rec
        recovery_meta_bytes = 0
        if isinstance(rec, dict):
            if isinstance(rec.get("state_ref"), str):
                live_objects.add(rec["state_ref"])
            for ref in rec.get("object_refs") or []:
                if isinstance(ref, str):
                    live_objects.add(ref)
            if isinstance(rec.get("thumbnail_ref"), str):
                live_thumbs.add(rec["thumbnail_ref"])
            recovery_meta_bytes = len(canonical_json_bytes(rec))

        obj_bytes = 0
        for digest in live_objects:
            obj_bytes += self._stat_size_or_fail(self._object_path(digest), allow_missing=False)
        thumb_bytes = 0
        for tref in live_thumbs:
            tpath, _, _ = self._thumbnail_path(tref)
            thumb_bytes += self._stat_size_or_fail(tpath, allow_missing=False)
        if isinstance(base_manifest, dict):
            prospective_manifest = {
                **base_manifest,
                "limits": manifest_limits if manifest_limits is not None else base_manifest.get("limits", _normalize_limits(None)),
                "settings_revision": (
                    int(settings_revision)
                    if settings_revision is not None
                    else int(base_manifest.get("settings_revision") or 0)
                ),
                "checkpoints": entries,
            }
        else:
            prospective_manifest = {
                "schema": "fiberbrowser.project_manifest.v1",
                "project_id": self.project_id,
                "limits": manifest_limits or _normalize_limits(None),
                "settings_revision": int(settings_revision or 0),
                "checkpoints": entries,
            }
        manifest_bytes = len(canonical_json_bytes(prospective_manifest))
        return obj_bytes + thumb_bytes + record_meta_bytes + recovery_meta_bytes + manifest_bytes

    def _live_refs_locked(self, entries: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
        """Derive full live object/thumbnail graph from verified skeletons + declared refs; aborts on uncertainty."""
        live_objects: set[str] = set()
        live_thumbs: set[str] = set()
        skeleton_cache: dict[str, Any] = {}

        def _collect_from_record(rec: dict[str, Any], label: str) -> None:
            sref = rec.get("state_ref")
            if not isinstance(sref, str) or not _SAFE_SHA256_RE.fullmatch(sref):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"{label} is missing a valid state_ref; aborting garbage collection to protect live data.",
                )
            live_objects.add(sref)
            for ref in rec.get("object_refs") or []:
                if isinstance(ref, str) and _SAFE_SHA256_RE.fullmatch(ref):
                    live_objects.add(ref)
            # Reconstruct reachable slot references directly from the verified skeleton so
            # incomplete or stripped object_refs can NEVER cause live subtrees to be collected.
            if sref not in skeleton_cache:
                skeleton_cache[sref] = self._get_object(sref)
            _collect_object_refs(skeleton_cache[sref], live_objects)
            tref = rec.get("thumbnail_ref")
            if isinstance(tref, str) and valid_thumbnail_ref(tref):
                live_thumbs.add(tref)

        for entry in entries:
            if not isinstance(entry, dict):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    "Malformed checkpoint entry in manifest; aborting garbage collection.",
                )
            _collect_from_record(entry, f"Checkpoint {entry.get('id') or '<unknown>'}")

        # Strict mode: if recovery/current.json exists on disk but cannot be read, abort GC rather than deleting live objects!
        rec = self._load_recovery_raw(strict=True)
        if isinstance(rec, dict):
            _collect_from_record(rec, "Recovery snapshot")

        # Also preserve any previously authoritative recovery/manifest objects whose replacement/deletion
        # did not complete directory synchronization (R13-H01, R14-H01, R15-H02). Fail closed if either journal is unreadable or malformed!
        for jpath, jlabel in (
            (self.recovery_prev_refs_path, "Recovery GC-pin journal"),
            (self.manifest_prev_refs_path, "Manifest GC-pin journal"),
        ):
            prev_status, prev_obj = _read_json_file_classified(jpath)
            if prev_status != "missing":
                if prev_status != "ok":
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"{jlabel} could not be read; aborting garbage collection to protect live data.",
                        status_code=503,
                        category="storage",
                    )
                j_objs, j_thumbs = _validate_prev_refs_journal_obj(prev_obj, jlabel)
                live_objects.update(j_objs)
                live_thumbs.update(j_thumbs)
        with _STORE_LOCKS_GUARD:
            live_objects.update(_UNCERTAIN_RECOVERY_REFS.get(self.project_dir, ()))
            live_thumbs.update(_UNCERTAIN_RECOVERY_THUMBS.get(self.project_dir, ()))
            live_objects.update(_UNCERTAIN_MANIFEST_REFS.get(self.project_dir, ()))
            live_thumbs.update(_UNCERTAIN_MANIFEST_THUMBS.get(self.project_dir, ()))
        return live_objects, live_thumbs

    def _collect_recovery_record_refs_locked(self, rec: Optional[dict[str, Any]]) -> tuple[set[str], set[str]]:
        """Collect all object and thumbnail references needed to hydrate ``rec`` (plus any existing prev_refs journal).

        Fails closed if the existing recovery GC-pin journal cannot be read or is malformed so a subsequent
        save/clear can NEVER overwrite and lose previously pinned recovery objects (R15-H02).
        """
        objs: set[str] = set()
        thumbs: set[str] = set()
        if isinstance(rec, dict):
            sref = rec.get("state_ref")
            if isinstance(sref, str) and _SAFE_SHA256_RE.fullmatch(sref):
                objs.add(sref)
                try:
                    skel = self._get_object(sref)
                    _collect_object_refs(skel, objs)
                except Exception:
                    pass
            for ref in rec.get("object_refs") or []:
                if isinstance(ref, str) and _SAFE_SHA256_RE.fullmatch(ref):
                    objs.add(ref)
            tref = rec.get("thumbnail_ref")
            if isinstance(tref, str) and valid_thumbnail_ref(tref):
                thumbs.add(tref)
        prev_status, prev_obj = _read_json_file_classified(self.recovery_prev_refs_path)
        if prev_status != "missing":
            if prev_status != "ok":
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    "Recovery GC-pin journal is unreadable or corrupt; aborting recovery update to protect live objects.",
                    status_code=503,
                    category="storage",
                )
            j_objs, j_thumbs = _validate_prev_refs_journal_obj(prev_obj, "Recovery GC-pin journal")
            objs.update(j_objs)
            thumbs.update(j_thumbs)
        with _STORE_LOCKS_GUARD:
            objs.update(_UNCERTAIN_RECOVERY_REFS.get(self.project_dir, ()))
            thumbs.update(_UNCERTAIN_RECOVERY_THUMBS.get(self.project_dir, ()))
        return objs, thumbs

    def _gc_unreferenced_locked(self, entries: list[dict[str, Any]]) -> tuple[int, int]:
        live_objects, live_thumbs = self._live_refs_locked(entries)
        reclaimed_objects = 0
        reclaimed_bytes = 0
        if os.path.isdir(self.objects_dir):
            for root, _dirs, files in os.walk(self.objects_dir):
                for name in files:
                    if not name.endswith(".json.gz"):
                        continue
                    digest = name[: -len(".json.gz")]
                    if digest not in live_objects:
                        full = os.path.join(root, name)
                        try:
                            size = os.path.getsize(full)
                            os.unlink(full)
                            _invalidate_synced_object(full)
                            reclaimed_objects += 1
                            reclaimed_bytes += size
                        except OSError:
                            pass
        if os.path.isdir(self.thumbnails_dir):
            for name in os.listdir(self.thumbnails_dir):
                if not _SAFE_THUMBNAIL_RE.fullmatch(name):
                    continue
                if name not in live_thumbs:
                    full = os.path.join(self.thumbnails_dir, name)
                    try:
                        size = os.path.getsize(full)
                        os.unlink(full)
                        _invalidate_synced_object(full)
                        reclaimed_objects += 1
                        reclaimed_bytes += size
                    except OSError:
                        pass
        return reclaimed_objects, reclaimed_bytes

    def _plan_evict_automatic_locked(
        self,
        entries: list[dict[str, Any]],
        limits: dict[str, int],
        now_dt: datetime,
        *,
        reserve_slot: bool = False,
        protected_ids: Optional[set[str]] = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Plan expired/over-quota UNPINNED automatic evictions in memory (never mutates disk).

        Applies one unified protected-ID set (explicit protected + operation reservations +
        live-workspace active checkpoints) across BOTH age expiry AND count cap sweeps (R11-H10).
        """
        from services.workspace_generation import protected_workspace_checkpoint_ids_for_project
        active_ids = protected_workspace_checkpoint_ids_for_project(self.project_id)
        protected = set(protected_ids or ()) | self._active_reserved_ids_locked() | active_ids
        cutoff = now_dt - timedelta(days=int(limits["auto_retention_days"]))
        evicted_ids: list[str] = []

        # 1. Retention age sweep for unpinned automatic checkpoints
        kept: list[dict[str, Any]] = []
        for entry in entries:
            is_unpinned_auto = (
                entry.get("kind") == "automatic"
                and not bool(entry.get("pinned"))
                and entry.get("id") not in protected
            )
            if is_unpinned_auto and _parse_iso_dt(entry.get("created_at"), now_dt) < cutoff:
                evicted_ids.append(str(entry["id"]))
            else:
                kept.append(entry)

        # 2. Max unpinned automatic count sweep (using the identical unified protected set)
        max_auto = int(limits["max_auto_checkpoints"])
        protected_autos = sum(
            1 for e in kept
            if e.get("kind") == "automatic" and not bool(e.get("pinned")) and e.get("id") in protected
        )
        target_cap = max(0, max_auto - protected_autos - (1 if reserve_slot else 0))
        unpinned_autos = [
            e for e in kept
            if e.get("kind") == "automatic" and not bool(e.get("pinned")) and e.get("id") not in protected
        ]
        if len(unpinned_autos) > target_cap:
            unpinned_autos.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")))
            overflow = len(unpinned_autos) - target_cap
            to_drop = {str(e["id"]) for e in unpinned_autos[:overflow]}
            evicted_ids.extend(sorted(to_drop))
            kept = [e for e in kept if str(e.get("id")) not in to_drop]

        return kept, evicted_ids

    def _unlink_evicted_records_locked(self, evicted_ids: list[str]) -> None:
        for cid in evicted_ids:
            try:
                cpath = self._checkpoint_path(cid)
                if os.path.isfile(cpath):
                    os.unlink(cpath)
            except (KeyError, OSError):
                pass

    def _evict_automatic_locked(
        self,
        entries: list[dict[str, Any]],
        limits: dict[str, int],
        now_dt: datetime,
        *,
        reserve_slot: bool = False,
        protected_ids: Optional[set[str]] = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        kept, evicted_ids = self._plan_evict_automatic_locked(
            entries, limits, now_dt, reserve_slot=reserve_slot, protected_ids=protected_ids,
        )
        self._unlink_evicted_records_locked(evicted_ids)
        return kept, evicted_ids

    def _sync_index_locked(self, manifest: dict[str, Any], *, record_as_last: bool = True) -> None:
        entries = manifest.get("checkpoints") or []
        manual_count = sum(1 for e in entries if e.get("kind", "manual") == "manual")
        auto_count = sum(1 for e in entries if e.get("kind") == "automatic")
        record_project_in_index(
            self.root_dir,
            self.project_id,
            record_as_last=record_as_last,
            name=manifest.get("name"),
            checkpoint_count=len(entries),
            manual_count=manual_count,
            auto_count=auto_count,
            has_recovery=os.path.isfile(self.recovery_path),
        )

    def _sync_index_best_effort_locked(self, manifest: dict[str, Any], *, record_as_last: bool = True) -> None:
        """Update repairable root index.json after a durable project commit; never corrupts committed data."""
        try:
            self._sync_index_locked(manifest, record_as_last=record_as_last)
        except Exception as exc:
            import sys
            print(f"  Warning: failed to update checkpoint index.json for {self.project_id}: {exc}", file=sys.stderr)

    def get_limits(self) -> dict[str, int]:
        with self._lock:
            manifest = self._load_manifest()
            return self._effective_limits(manifest)

    def get_settings_revision(self) -> int:
        with self._lock:
            manifest = self._load_manifest()
            return int(manifest.get("settings_revision") or 0)

    def get_limits_and_revision(self) -> tuple[dict[str, int], int]:
        with self._lock:
            manifest = self._load_manifest()
            return self._effective_limits(manifest), int(manifest.get("settings_revision") or 0)

    def update_limits(
        self,
        *,
        max_manual_checkpoints: Optional[int] = None,
        max_auto_checkpoints: Optional[int] = None,
        auto_retention_days: Optional[int] = None,
        max_project_bytes: Optional[int] = None,
        now: Optional[datetime] = None,
        record_as_last: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            self._assert_not_publishing()
            manifest = self._load_manifest()
            merged = dict(self._effective_limits(manifest))
            updates = {
                "max_manual_checkpoints": max_manual_checkpoints,
                "max_auto_checkpoints": max_auto_checkpoints,
                "auto_retention_days": auto_retention_days,
                "max_project_bytes": max_project_bytes,
            }
            for k, v in updates.items():
                if v is not None:
                    merged[k] = v
            validated = _normalize_limits(merged)
            entries = list(manifest.get("checkpoints") or [])

            # Never allow unsatisfiable manual checkpoint limit (including in-flight staged branches, R10-M07).
            entry_ids = {str(e.get("id")) for e in entries}
            staged_manuals = [r for r in self._staged_manual_entries_locked() if str(r.get("id")) not in entry_ids]
            manual_count = sum(1 for e in entries if e.get("kind", "manual") == "manual") + len(staged_manuals)
            if manual_count > validated["max_manual_checkpoints"]:
                raise CheckpointRefusalError(
                    "manual_limit_below_current_count",
                    f"Cannot lower manual checkpoint limit to {validated['max_manual_checkpoints']} while {manual_count} manual checkpoints exist.",
                    remediation="Delete older manual checkpoints first or choose a limit at least equal to the current manual count.",
                    status_code=409,
                    category="storage",
                    details={"current_manual_count": manual_count, "requested_limit": validated["max_manual_checkpoints"]},
                )

            now_dt = now or datetime.now(timezone.utc)
            from services.workspace_generation import protected_workspace_checkpoint_ids_for_project
            reserved = self._active_reserved_ids_locked() | protected_workspace_checkpoint_ids_for_project(self.project_id)
            kept, evicted_ids = self._plan_evict_automatic_locked(entries, validated, now_dt)
            remaining_unpinned_autos = sum(
                1 for e in kept if e.get("kind") == "automatic" and not bool(e.get("pinned"))
            )
            if remaining_unpinned_autos > validated["max_auto_checkpoints"]:
                raise CheckpointRefusalError(
                    "checkpoint_target_reserved",
                    "Cannot lower automatic checkpoint limit while an automatic checkpoint is reserved by an active restore or branch.",
                    status_code=409,
                    category="conflict",
                )

            # Evict oldest unpinned, unreserved automatic checkpoints if lowering max_project_bytes puts project over quota.
            next_settings_rev = int(manifest.get("settings_revision") or 0) + 1
            proj_bytes = self._projected_physical_bytes_locked(
                kept + staged_manuals,
                manifest_limits=validated,
                base_manifest=manifest,
                settings_revision=next_settings_rev,
            )
            while proj_bytes > validated["max_project_bytes"]:
                evictable = [
                    e for e in kept
                    if e.get("kind") == "automatic"
                    and not bool(e.get("pinned"))
                    and e.get("id") not in reserved
                ]
                if not evictable:
                    break
                evictable.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")))
                victim_id = str(evictable[0]["id"])
                evicted_ids.append(victim_id)
                kept = [e for e in kept if str(e.get("id")) != victim_id]
                proj_bytes = self._projected_physical_bytes_locked(
                    kept + staged_manuals,
                    manifest_limits=validated,
                    base_manifest=manifest,
                    settings_revision=next_settings_rev,
                )

            if proj_bytes > validated["max_project_bytes"]:
                raise CheckpointRefusalError(
                    "project_storage_quota_exceeded",
                    f"Cannot lower project storage limit to {validated['max_project_bytes']} bytes while retained checkpoints require {proj_bytes} bytes.",
                    remediation="Delete older checkpoints before lowering the project storage quota.",
                    status_code=409,
                    category="storage",
                    details={"physical_bytes": proj_bytes, "limit": validated["max_project_bytes"]},
                )

            # Clear explicit overrides only after all validations pass.
            for k, v in updates.items():
                if v is not None:
                    self._explicit_limits.pop(k, None)
            manifest["limits"] = validated
            manifest["checkpoints"] = kept
            manifest["settings_revision"] = int(manifest.get("settings_revision") or 0) + 1
            self._write_manifest_locked(manifest, prev_entries=entries)
            if evicted_ids:
                self._unlink_evicted_records_locked(evicted_ids)
                try:
                    reclaimed_objects, reclaimed_bytes = self._gc_unreferenced_locked(kept)
                except CheckpointRefusalError:
                    reclaimed_objects, reclaimed_bytes = 0, 0
            else:
                reclaimed_objects, reclaimed_bytes = 0, 0
            self._sync_index_best_effort_locked(manifest, record_as_last=record_as_last)
            return {
                "limits": validated,
                "settings_revision": manifest["settings_revision"],
                "evicted_ids": evicted_ids,
                "reclaimed_objects": reclaimed_objects,
                "reclaimed_bytes": reclaimed_bytes,
                "physical_bytes": self.physical_bytes(),
            }

    def save_checkpoint(
        self,
        *,
        name: str,
        payload: dict[str, Any],
        summary: dict[str, Any],
        created_at: str,
        kind: str = "manual",
        reason: Optional[str] = None,
        description: Optional[str] = None,
        parent_id: Optional[str] = None,
        fiberbrowser_version: str = "",
        fiberhmm_version: Optional[str] = None,
        checkpoint_id: Optional[str] = None,
        thumbnail: Optional[tuple[bytes, str, str]] = None,
        deduplicate: bool = False,
        protected_ids: Optional[set[str]] = None,
        owner_ws_id: Optional[str] = None,
        owner_epoch: Optional[int] = None,
        reserve_pinned: bool = False,
        owner_generation: Optional[int] = None,
        owner_mutation_rev: Optional[int] = None,
        owner_mutation_sig: Optional[str] = None,
        mint_protection_token: bool = False,
        record_as_last: bool = True,
    ) -> dict[str, Any]:
        """Atomically persist immutable checkpoint objects, manifest, and secondary record cache.

        Never evicts any existing checkpoint until the new checkpoint is verified and
        fits within project limits; never touches manual, pinned, reserved, or ``protected_ids``
        entries during automatic eviction; and registers a TTL reservation for ``protected_ids``
        so subsequent refreshes/evictions cannot drop a restore target before restore commits.
        """
        if kind not in PERSISTENT_CHECKPOINT_KINDS:
            raise CheckpointRefusalError(
                "invalid_checkpoint_kind",
                f"Unsupported checkpoint kind for persistent checkpoint: {kind!r}",
                status_code=400,
                category="validation",
            )
        clean_name, clean_desc = _validate_name_and_description(name, description)
        assert clean_name is not None
        explicit_protected = {pid for pid in (protected_ids or ()) if valid_checkpoint_id(pid)}

        with self._lock:
            self._assert_not_publishing()
            manifest = self._load_manifest()
            limits = self._effective_limits(manifest)
            now_dt = _parse_iso_dt(created_at)
            orig_entries = list(manifest.get("checkpoints") or [])
            protected = explicit_protected | self._active_reserved_ids_locked()

            # Plan expiration sweep in memory ONLY (do not unlink until commit succeeds!)
            entries, planned_evicted = self._plan_evict_automatic_locked(
                orig_entries, limits, now_dt, reserve_slot=False, protected_ids=protected,
            )

            content_digest = payload.get("content_digest")
            eq_digest = compute_equivalence_digest(payload)

            # Deduplicate identical automatic checkpoints ONLY if the existing record fully hydrates
            # and passes schema + content_digest + recomputed equivalence_digest + secondary-record + thumbnail checks!
            if deduplicate and kind == "automatic" and (eq_digest or content_digest):
                for existing in reversed(entries):
                    existing_eq = existing.get("equivalence_digest")
                    matched = (
                        (existing_eq is not None and existing_eq == eq_digest)
                        or (existing_eq is None and content_digest and existing.get("content_digest") == content_digest)
                    )
                    if matched and self._verify_record_restorable_locked(
                        existing,
                        is_recovery=False,
                        expected_equivalence_digest=eq_digest,
                    ):
                        # R14-H03: Resolve any outstanding manifest directory sync uncertainty BEFORE
                        # returning deduplicated=True or minting a protection token!
                        self._ensure_manifest_dir_synced_locked()
                        existing_id = str(existing["id"])
                        prot_tok: Optional[str] = None
                        if explicit_protected or mint_protection_token:
                            prot_tok = self._register_protection_locked(
                                target_ids=explicit_protected,
                                backup_id=existing_id if existing_id not in explicit_protected else None,
                                owner_ws_id=owner_ws_id,
                                owner_epoch=owner_epoch,
                                owner_generation=owner_generation,
                                owner_mutation_rev=owner_mutation_rev,
                                owner_mutation_sig=owner_mutation_sig,
                            )
                        out = copy.deepcopy(existing)
                        out["deduplicated"] = True
                        if prot_tok is not None:
                            out["protection_token"] = prot_tok
                        return out

            if kind == "manual":
                staged_manuals = self._staged_manual_entries_locked()
                manual_count = sum(1 for e in entries if e.get("kind", "manual") == "manual") + len(staged_manuals)
                if manual_count >= limits["max_manual_checkpoints"]:
                    raise CheckpointRefusalError(
                        "checkpoint_quota_exceeded",
                        f"Project has reached the limit of {limits['max_manual_checkpoints']} manual checkpoints.",
                        remediation="Delete an older checkpoint or raise the manual checkpoint limit in Checkpoints settings.",
                        details={"limit": limits["max_manual_checkpoints"], "count": manual_count},
                        category="storage",
                    )
            elif kind == "automatic":
                if limits["max_auto_checkpoints"] <= 0:
                    raise CheckpointRefusalError(
                        "auto_checkpoints_disabled",
                        "Automatic safety checkpoints are disabled (limit is 0).",
                        remediation="Increase the automatic checkpoint limit in Checkpoints settings or proceed without a safety checkpoint.",
                        details={"limit": 0},
                        category="mode",
                    )
                entries, slot_evicted = self._plan_evict_automatic_locked(
                    entries, limits, now_dt, reserve_slot=True, protected_ids=protected,
                )
                planned_evicted.extend(slot_evicted)

            expanded_raw = canonical_json_bytes(payload)
            logical_bytes = len(expanded_raw)
            if logical_bytes > self.max_expanded_bytes:
                raise CheckpointRefusalError(
                    "checkpoint_too_large",
                    f"Checkpoint payload ({logical_bytes} bytes) exceeds the {self.max_expanded_bytes}-byte limit.",
                    details={"logical_bytes": logical_bytes, "limit": self.max_expanded_bytes},
                    category="storage",
                )

            cp_id = checkpoint_id or new_checkpoint_id()
            if not valid_checkpoint_id(cp_id):
                raise ValueError(f"Invalid checkpoint_id: {cp_id!r}")

            written_stored = 0
            refs: set[str] = set()
            newly_written: list[str] = []
            committed = False
            created_initial_manifest = False
            cp_path = self._checkpoint_path(cp_id)

            def _store_sub(val: Any) -> str:
                nonlocal written_stored
                digest, _lbytes, sbytes = self._put_object(val, newly_written=newly_written)
                refs.add(digest)
                written_stored += sbytes
                return digest

            try:
                # Establish durable empty manifest BEFORE writing the first object on a fresh project so an
                # interrupted first save (e.g. shard fsync EIO or crash) never permanently bricks the project (R15-M02).
                if not os.path.isfile(self.manifest_path):
                    init_manifest = copy.deepcopy(manifest)
                    init_manifest["limits"] = limits
                    self._write_manifest_locked(init_manifest, bump_rev=False)
                    created_initial_manifest = True
                skeleton, sub_refs = _extract_dedup_objects(payload, _store_sub)
                refs |= sub_refs
                state_ref, _skel_lbytes, skel_sbytes = self._put_object(skeleton, newly_written=newly_written)
                refs.add(state_ref)
                stored_bytes = written_stored + skel_sbytes

                thumbnail_ref: Optional[str] = None
                if thumbnail is not None:
                    raw_thumb, _mime, ext = thumbnail
                    thumbnail_ref, thumb_bytes = self._put_thumbnail(raw_thumb, ext, newly_written=newly_written)
                    stored_bytes += thumb_bytes

                record: dict[str, Any] = {
                    "schema": CHECKPOINT_RECORD_SCHEMA,
                    "schema_version": CHECKPOINT_SCHEMA_VERSION,
                    "id": cp_id,
                    "project_id": self.project_id,
                    "name": clean_name,
                    "description": clean_desc,
                    "reason": str(reason) if reason else None,
                    "created_at": str(created_at),
                    "updated_at": str(created_at),
                    "kind": str(kind),
                    "parent_id": str(parent_id) if parent_id else None,
                    "fiberbrowser_version": str(fiberbrowser_version),
                    "fiberhmm_version": fiberhmm_version,
                    "state_ref": state_ref,
                    "object_refs": sorted(refs),
                    "thumbnail_ref": thumbnail_ref,
                    "content_digest": content_digest,
                    "equivalence_digest": eq_digest,
                    "summary": copy.deepcopy(summary),
                    "logical_bytes": logical_bytes,
                    "stored_bytes": stored_bytes,
                    "pinned": False,
                }

                # Plan byte-quota evictions purely in memory (never mutating disk before quota passes!).
                from services.workspace_generation import protected_workspace_checkpoint_ids_for_project
                quota_protected = protected | protected_workspace_checkpoint_ids_for_project(self.project_id)
                candidate_entries = [e for e in entries if e.get("id") != cp_id] + [record]
                proj_bytes = self._projected_physical_bytes_locked(
                    candidate_entries, manifest_limits=limits, base_manifest=manifest,
                )
                while proj_bytes > limits["max_project_bytes"]:
                    evictable = [
                        e for e in candidate_entries
                        if e.get("kind") == "automatic"
                        and not bool(e.get("pinned"))
                        and e.get("id") != cp_id
                        and e.get("id") not in quota_protected
                    ]
                    if not evictable:
                        break
                    evictable.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")))
                    victim_id = str(evictable[0]["id"])
                    planned_evicted.append(victim_id)
                    candidate_entries = [e for e in candidate_entries if str(e.get("id")) != victim_id]
                    proj_bytes = self._projected_physical_bytes_locked(
                        candidate_entries, manifest_limits=limits, base_manifest=manifest,
                    )

                if proj_bytes > limits["max_project_bytes"]:
                    raise CheckpointRefusalError(
                        "project_storage_quota_exceeded",
                        f"Project checkpoint storage ({proj_bytes} bytes) exceeds the {limits['max_project_bytes']}-byte limit.",
                        remediation="Delete unused checkpoints or raise the project storage limit in Checkpoints settings.",
                        details={"physical_bytes": proj_bytes, "limit": limits["max_project_bytes"]},
                        category="storage",
                    )

                # Single authoritative commit boundary: atomically replace manifest.json FIRST.
                # Mark committed immediately upon os.replace (BEFORE _fsync_dir) so a post-replace
                # directory fsync error NEVER unlinks objects now referenced by manifest.json (R12-H01).
                def _mark_cp_committed() -> None:
                    nonlocal committed
                    committed = True

                manifest["checkpoints"] = candidate_entries
                manifest["limits"] = limits
                # R14-H01: Pass pre-eviction orig_entries (NOT post-eviction entries!) so evicted
                # checkpoints' objects are durably pinned until _fsync_dir(project_dir) succeeds!
                self._write_manifest_locked(manifest, on_replaced=_mark_cp_committed, prev_entries=orig_entries)
                committed = True
                # Persist BOTH target AND safety-backup reservations in the dedicated _PROJECT_PROTECTIONS
                # namespace under a unique operation-owned token ONLY when requested for an in-flight
                # destructive operation (R4-2, H2, H02, R10-H05, R11-H04, R11-M02).
                prot_tok = None
                if explicit_protected or mint_protection_token:
                    prot_tok = self._register_protection_locked(
                        target_ids=explicit_protected,
                        backup_id=cp_id if (kind == "automatic" and cp_id not in explicit_protected) else None,
                        owner_ws_id=owner_ws_id,
                        owner_epoch=owner_epoch,
                        owner_generation=owner_generation,
                        owner_mutation_rev=owner_mutation_rev,
                        owner_mutation_sig=owner_mutation_sig,
                    )
                pin_res_tok: Optional[str] = None
                if reserve_pinned:
                    pin_res_tok = f"op:{secrets.token_urlsafe(12)}"
                    bucket = _PROJECT_RESERVATIONS.setdefault(self.project_dir, {})
                    bucket[pin_res_tok] = (cp_id, math.inf)
            except BaseException:
                if not committed:
                    all_unlinked = True
                    unlinked_dirs: set[str] = set()
                    for obj_path in newly_written:
                        try:
                            os.unlink(obj_path)
                            _invalidate_synced_object(obj_path)
                            unlinked_dirs.add(os.path.dirname(obj_path))
                        except OSError:
                            all_unlinked = False
                    # R16-M01: Durably sync EVERY affected shard directory BEFORE removing the empty
                    # initial manifest so a crash can never leave an orphan object without manifest.json!
                    if created_initial_manifest and all_unlinked:
                        for dpath in sorted(unlinked_dirs):
                            try:
                                _fsync_dir(dpath)
                            except OSError:
                                all_unlinked = False
                                break
                    if created_initial_manifest and all_unlinked and not self._project_has_existing_data_without_manifest_locked():
                        try:
                            os.unlink(self.manifest_path)
                            _fsync_dir(self.project_dir)
                        except OSError:
                            pass
                raise

            # Best-effort secondary record cache & post-commit maintenance (never rolls back committed manifest!).
            try:
                _atomic_write_json(cp_path, record)
            except OSError:
                pass
            if planned_evicted:
                self._unlink_evicted_records_locked(planned_evicted)
                try:
                    self._gc_unreferenced_locked(candidate_entries)
                except CheckpointRefusalError:
                    pass
            self._sync_index_best_effort_locked(manifest, record_as_last=record_as_last)
            out = copy.deepcopy(record)
            if prot_tok is not None:
                out["protection_token"] = prot_tok
            if pin_res_tok is not None:
                out["reservation_token"] = pin_res_tok
            return out

    def _list_records_locked(
        self, *, prune_expired: bool = False, now: Optional[datetime] = None,
    ) -> list[dict[str, Any]]:
        """Locked inner helper for listing checkpoint metadata (zero lock re-entry, R12-L01)."""
        manifest = self._load_manifest()
        entries = list(manifest.get("checkpoints") or [])
        # Never prune a project while v3 or branch transactional publication is in progress (R5-2, R16-H01).
        if prune_expired and entries and not is_project_publishing(self.project_id) and not is_any_branch_publishing(self.project_dir):
            limits = self._effective_limits(manifest)
            publishing_ids = {
                str(e.get("id")) for e in entries
                if e.get("id") and is_checkpoint_publishing(self.project_dir, str(e["id"]))
            }
            kept, evicted = self._plan_evict_automatic_locked(
                entries, limits, now or datetime.now(timezone.utc), protected_ids=publishing_ids,
            )
            if evicted:
                manifest["checkpoints"] = kept
                self._write_manifest_locked(manifest, prev_entries=entries)
                self._unlink_evicted_records_locked(evicted)
                try:
                    self._gc_unreferenced_locked(kept)
                except CheckpointRefusalError:
                    pass
                entries = kept
        visible = [
            e for e in entries
            if not (e.get("id") and is_checkpoint_publishing(self.project_dir, str(e["id"])))
        ]
        visible.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")))
        return copy.deepcopy(visible)

    def list_records(self, *, prune_expired: bool = False, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        """List checkpoint metadata lazily from manifest.json without reading payloads."""
        with self._lock:
            return self._list_records_locked(prune_expired=prune_expired, now=now)

    def list_records_with_revision(
        self, *, prune_expired: bool = False, now: Optional[datetime] = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Atomically return ``(records, project_revision)`` under a single ``self._lock`` acquisition (R8-M05, R12-L01)."""
        from services.workspace_generation import current_project_revision
        with self._lock:
            recs = self._list_records_locked(prune_expired=prune_expired, now=now)
            return recs, current_project_revision(self.project_id)

    def _get_record_locked(
        self,
        checkpoint_id: str,
        *,
        include_hidden: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Locked inner helper for fetching authoritative metadata from manifest.json (zero lock re-entry, R12-L01)."""
        if not valid_checkpoint_id(checkpoint_id):
            return None
        if not include_hidden and is_checkpoint_publishing(self.project_dir, checkpoint_id):
            return None
        manifest = self._load_manifest()
        for entry in manifest.get("checkpoints") or []:
            if entry.get("id") == checkpoint_id:
                rec = copy.deepcopy(entry)
                if include_hidden:
                    rec.pop("activation_pending", None)
                return rec
        return None

    def get_record(self, checkpoint_id: str) -> Optional[dict[str, Any]]:
        """Return authoritative checkpoint metadata strictly from manifest.json (never stale/orphan caches)."""
        if not valid_checkpoint_id(checkpoint_id):
            return None
        with self._lock:
            return self._get_record_locked(checkpoint_id)

    def get_record_with_revision(self, checkpoint_id: str) -> tuple[Optional[dict[str, Any]], int]:
        """Atomically fetch ``(record, manifest_revision)`` under ``self._lock`` (R8-M06, R11-H01)."""
        from services.workspace_generation import current_manifest_revision
        with self._lock:
            if is_checkpoint_publishing(self.project_dir, checkpoint_id):
                return None, current_manifest_revision(self.project_id)
            manifest = self._load_manifest()
            rev = current_manifest_revision(self.project_id)
            for entry in manifest.get("checkpoints") or []:
                if entry.get("id") == checkpoint_id:
                    return copy.deepcopy(entry), rev
            return None, rev

    def update_record(
        self,
        checkpoint_id: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        description_set: bool = False,
        pinned: Optional[bool] = None,
        updated_at: Optional[str] = None,
        record_as_last: bool = True,
    ) -> dict[str, Any]:
        """Update mutable checkpoint metadata (name, description, pinned) with manifest-first atomic commit."""
        with self._lock:
            self._assert_not_publishing()
            if not valid_checkpoint_id(checkpoint_id) or is_checkpoint_publishing(self.project_dir, checkpoint_id):
                raise KeyError(checkpoint_id)
            manifest = self._load_manifest()
            entries = list(manifest.get("checkpoints") or [])
            idx = next((i for i, e in enumerate(entries) if e.get("id") == checkpoint_id), None)
            if idx is None:
                raise KeyError(checkpoint_id)
            record = copy.deepcopy(entries[idx])
            was_pinned = bool(record.get("pinned"))
            if name is not None:
                clean, _ = _validate_name_and_description(name, None)
                record["name"] = clean
            if description_set:
                _, clean_desc = _validate_name_and_description(None, description)
                record["description"] = clean_desc
            if pinned is not None:
                record["pinned"] = bool(pinned)
            record["updated_at"] = str(updated_at or datetime.now(timezone.utc).isoformat())

            limits = self._effective_limits(manifest)
            candidate_entries = list(entries)
            candidate_entries[idx] = record
            evicted_ids: list[str] = []

            # Keep automatic retention consistent when unpinning an automatic checkpoint so projects stay re-importable.
            if was_pinned and not bool(record.get("pinned")) and record.get("kind") == "automatic":
                if limits["max_auto_checkpoints"] <= 0:
                    raise CheckpointRefusalError(
                        "auto_checkpoints_disabled",
                        "Cannot unpin an automatic checkpoint while the automatic checkpoint limit is 0.",
                        remediation="Delete this checkpoint or raise the automatic checkpoint limit in Checkpoints settings.",
                        status_code=409,
                        category="storage",
                    )
                candidate_entries, evicted_ids = self._plan_evict_automatic_locked(
                    candidate_entries,
                    limits,
                    _parse_iso_dt(record["updated_at"]),
                    reserve_slot=False,
                    protected_ids={checkpoint_id},
                )
                unpinned_autos = sum(
                    1 for e in candidate_entries if e.get("kind") == "automatic" and not bool(e.get("pinned"))
                )
                if unpinned_autos > limits["max_auto_checkpoints"]:
                    raise CheckpointRefusalError(
                        "checkpoint_target_reserved",
                        "Cannot unpin automatic checkpoint while other automatic checkpoints are reserved by an active operation.",
                        status_code=409,
                        category="conflict",
                    )

            proj_bytes = self._projected_physical_bytes_locked(
                candidate_entries, manifest_limits=limits, base_manifest=manifest,
            )
            if proj_bytes > limits["max_project_bytes"]:
                raise CheckpointRefusalError(
                    "project_storage_quota_exceeded",
                    f"Updating checkpoint metadata ({proj_bytes} bytes) exceeds the {limits['max_project_bytes']}-byte limit.",
                    category="storage",
                )

            # Manifest is the sole authoritative commit boundary; secondary record file is a repairable cache.
            manifest["checkpoints"] = candidate_entries
            self._write_manifest_locked(manifest, prev_entries=entries)
            try:
                _atomic_write_json(self._checkpoint_path(checkpoint_id), record)
            except OSError:
                pass
            if evicted_ids:
                self._unlink_evicted_records_locked(evicted_ids)
                try:
                    self._gc_unreferenced_locked(candidate_entries)
                except CheckpointRefusalError:
                    pass
            self._sync_index_best_effort_locked(manifest, record_as_last=record_as_last)
            return copy.deepcopy(record)

    def create_branch_record(
        self,
        source_checkpoint_id: str,
        *,
        name: str,
        description: Optional[str] = None,
        created_at: str,
        fiberbrowser_version: str = "",
        fiberhmm_version: Optional[str] = None,
        record_as_last: bool = True,
        reserve_ttl: Optional[float] = None,
        reserve_pinned: bool = False,
        hidden_until_published: bool = False,
    ) -> dict[str, Any]:
        """Create a new manual child checkpoint sharing the source's immutable objects."""
        with self._lock:
            self._assert_not_publishing()
            source = self._get_record_locked(source_checkpoint_id)
            if source is None:
                raise KeyError(source_checkpoint_id)
            clean_name, clean_desc = _validate_name_and_description(
                str(name).strip() or f"Branch of {source.get('name') or source_checkpoint_id}",
                description,
            )
            assert clean_name is not None
            manifest = self._load_manifest()
            limits = self._effective_limits(manifest)
            entries = list(manifest.get("checkpoints") or [])
            staged_manuals = self._staged_manual_entries_locked()
            manual_count = sum(1 for e in entries if e.get("kind", "manual") == "manual") + len(staged_manuals)
            if manual_count >= limits["max_manual_checkpoints"]:
                raise CheckpointRefusalError(
                    "checkpoint_quota_exceeded",
                    f"Project has reached the limit of {limits['max_manual_checkpoints']} manual checkpoints.",
                    remediation="Delete an older checkpoint or raise the manual checkpoint limit in Checkpoints settings.",
                    details={"limit": limits["max_manual_checkpoints"], "count": manual_count},
                    category="storage",
                )
            if not self._verify_record_restorable_locked(source, is_recovery=False):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Source checkpoint {source_checkpoint_id} failed integrity verification.",
                )
            cp_id = new_checkpoint_id()
            record: dict[str, Any] = {
                "schema": CHECKPOINT_RECORD_SCHEMA,
                "schema_version": CHECKPOINT_SCHEMA_VERSION,
                "id": cp_id,
                "project_id": self.project_id,
                "name": clean_name,
                "description": clean_desc,
                "reason": None,
                "created_at": str(created_at),
                "updated_at": str(created_at),
                "kind": "manual",
                "parent_id": str(source_checkpoint_id),
                "fiberbrowser_version": str(fiberbrowser_version or source.get("fiberbrowser_version") or ""),
                "fiberhmm_version": fiberhmm_version if fiberhmm_version is not None else source.get("fiberhmm_version"),
                "state_ref": source["state_ref"],
                "object_refs": list(source.get("object_refs") or []),
                "thumbnail_ref": source.get("thumbnail_ref"),
                "content_digest": source.get("content_digest"),
                "equivalence_digest": source.get("equivalence_digest"),
                "summary": copy.deepcopy(source.get("summary") or {}),
                "logical_bytes": int(source.get("logical_bytes") or 0),
                "stored_bytes": int(source.get("stored_bytes") or 0),
                "pinned": False,
            }
            candidate_entries = entries + staged_manuals + [record]
            proj_bytes = self._projected_physical_bytes_locked(
                candidate_entries, manifest_limits=limits, base_manifest=manifest,
            )
            if proj_bytes > limits["max_project_bytes"]:
                raise CheckpointRefusalError(
                    "project_storage_quota_exceeded",
                    f"Branching checkpoint ({proj_bytes} bytes) exceeds the {limits['max_project_bytes']}-byte limit.",
                    category="storage",
                )
            child_res_token: Optional[str] = None
            if hidden_until_published:
                # WAL-stage outside manifest.json so peers, exporters, and crash restarts NEVER see an
                # uncommitted branch before live workspace activation completes (R8-H04, R9-H02).
                _atomic_write_json(self._pending_branch_path(cp_id), record)
                with _STORE_LOCKS_GUARD:
                    _PUBLISHING_CHECKPOINTS.add((self.project_dir, cp_id))
                    _STAGED_BRANCH_RECORDS[(self.project_dir, cp_id)] = copy.deepcopy(record)
                if reserve_pinned or (reserve_ttl is not None and float(reserve_ttl) > 0):
                    child_res_token = f"op:{secrets.token_urlsafe(12)}"
                    self._active_reserved_ids_locked()
                    bucket = _PROJECT_RESERVATIONS.setdefault(self.project_dir, {})
                    exp = math.inf if reserve_pinned else (time.monotonic() + max(1.0, float(reserve_ttl)))
                    bucket[child_res_token] = (cp_id, exp)
            else:
                manifest["checkpoints"] = entries + [record]
                self._write_manifest_locked(manifest, prev_entries=entries)
                if reserve_pinned or (reserve_ttl is not None and float(reserve_ttl) > 0):
                    child_res_token = f"op:{secrets.token_urlsafe(12)}"
                    self._active_reserved_ids_locked()
                    bucket = _PROJECT_RESERVATIONS.setdefault(self.project_dir, {})
                    exp = math.inf if reserve_pinned else (time.monotonic() + max(1.0, float(reserve_ttl)))
                    bucket[child_res_token] = (cp_id, exp)
                try:
                    _atomic_write_json(self._checkpoint_path(cp_id), record)
                except OSError:
                    pass
                self._sync_index_best_effort_locked(manifest, record_as_last=record_as_last)
            out = copy.deepcopy(record)
            if child_res_token is not None:
                out["reservation_token"] = child_res_token
            return out

    def load_thumbnail(self, checkpoint_id: str) -> Optional[tuple[bytes, str]]:
        """Load and SHA-256 verify the stored thumbnail for ``checkpoint_id``."""
        with self._lock:
            record = self._get_record_locked(checkpoint_id)
            if record is None:
                raise KeyError(checkpoint_id)
            tref = record.get("thumbnail_ref")
            if not tref:
                return None
            tpath, digest, mime = self._thumbnail_path(tref)
            ext = tref.rsplit(".", 1)[-1]
            try:
                with open(tpath, "rb") as fh:
                    raw = fh.read(MAX_THUMBNAIL_BYTES + 1)
            except OSError:
                return None
            if len(raw) > MAX_THUMBNAIL_BYTES or sha256_hex(raw) != digest or not _valid_thumbnail_magic(raw, ext):
                return None
            return raw, mime

    def _hydrate_state_ref_locked(self, state_ref: str) -> dict[str, Any]:
        """Decompress unique objects once and bound multiplicity-weighted hydrated size BEFORE materializing."""
        budget = [self.max_expanded_bytes + _DEDUP_WRAPPER_ALLOWANCE_BYTES]
        cache: dict[str, tuple[Any, int]] = {}

        def _load_once(digest: str) -> tuple[Any, int]:
            if digest not in cache:
                cache[digest] = self._get_object_with_size(digest, budget=budget)
            return cache[digest]

        skeleton, skel_raw_len = _load_once(state_ref)
        unique_slot_refs: set[str] = set()
        ordered_slot_refs = _collect_object_refs(skeleton, unique_slot_refs)
        for digest in sorted(unique_slot_refs):
            _load_once(digest)

        # Pre-check multiplicity-weighted hydrated size BEFORE deep-copying subtrees.
        multiplicity_bytes = skel_raw_len + sum(cache[d][1] for d in ordered_slot_refs)
        if multiplicity_bytes > self.max_expanded_bytes + _DEDUP_WRAPPER_ALLOWANCE_BYTES:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Checkpoint payload exceeds expanded size budget ({self.max_expanded_bytes} bytes).",
                details={"limit": self.max_expanded_bytes, "estimated_bytes": multiplicity_bytes},
            )

        payload = _hydrate_dedup_objects(skeleton, lambda d: copy.deepcopy(cache[d][0]))
        if not isinstance(payload, dict) or payload.get("schema") != CHECKPOINT_PAYLOAD_SCHEMA:
            raise CheckpointRefusalError("corrupt_checkpoint", "Checkpoint payload schema is invalid.")
        if len(canonical_json_bytes(payload)) > self.max_expanded_bytes:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Checkpoint payload exceeds expanded size budget ({self.max_expanded_bytes} bytes).",
                details={"limit": self.max_expanded_bytes},
            )
        return payload

    def load_payload(self, checkpoint_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """Load and integrity-verify (record, hydrated_payload) for ``checkpoint_id``."""
        with self._lock:
            record = self._get_record_locked(checkpoint_id)
            if record is None:
                raise KeyError(checkpoint_id)
            state_ref = record.get("state_ref")
            if not isinstance(state_ref, str):
                raise CheckpointRefusalError("corrupt_checkpoint", "Checkpoint record is missing state_ref.")
            payload = self._hydrate_state_ref_locked(state_ref)
            rec_digest = record.get("content_digest")
            if rec_digest:
                if payload.get("content_digest") != rec_digest or compute_payload_content_digest(payload) != rec_digest:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        "Checkpoint payload digest does not match record metadata.",
                    )
            return copy.deepcopy(record), payload

    def delete_checkpoint(self, checkpoint_id: str, *, record_as_last: bool = True) -> dict[str, Any]:
        """Delete a checkpoint record and reclaim only unreferenced deduplicated objects/thumbnails."""
        with self._lock:
            self._assert_not_publishing()
            if not valid_checkpoint_id(checkpoint_id) or is_checkpoint_publishing(self.project_dir, checkpoint_id):
                raise KeyError(checkpoint_id)
            if checkpoint_id in self._active_reserved_ids_locked():
                raise CheckpointRefusalError(
                    "checkpoint_target_reserved",
                    f"Checkpoint {checkpoint_id} is currently reserved by an active or prepared restore/branch operation.",
                    remediation="Complete or cancel the active restore/branch before deleting this checkpoint.",
                    status_code=409,
                    category="conflict",
                )
            manifest = self._load_manifest()
            entries = list(manifest.get("checkpoints") or [])
            remaining = [e for e in entries if e.get("id") != checkpoint_id]
            if len(remaining) == len(entries):
                raise KeyError(checkpoint_id)

            manifest["checkpoints"] = remaining
            self._write_manifest_locked(manifest, prev_entries=entries)
            self._clear_checkpoint_reservations_locked(checkpoint_id, protect_only=False)

            cp_path = self._checkpoint_path(checkpoint_id)
            try:
                os.unlink(cp_path)
            except OSError:
                pass

            reclaimed_objects, reclaimed_bytes = 0, 0
            try:
                reclaimed_objects, reclaimed_bytes = self._gc_unreferenced_locked(remaining)
            except CheckpointRefusalError:
                # Preserve all objects on disk if recovery/skeleton metadata is unreadable.
                pass
            self._sync_index_best_effort_locked(manifest, record_as_last=record_as_last)
            return {
                "deleted": True,
                "id": checkpoint_id,
                "reclaimed_objects": reclaimed_objects,
                "reclaimed_bytes": reclaimed_bytes,
            }

    # -----------------------------------------------------------------------
    # Durable Crash Recovery Snapshot (recovery/current.json)
    # -----------------------------------------------------------------------

    def save_recovery(
        self,
        *,
        payload: dict[str, Any],
        summary: dict[str, Any],
        updated_at: str,
        boot_id: Optional[str] = None,
        active_checkpoint_id: Optional[str] = None,
        workspace_generation: Optional[int] = None,
        thumbnail: Optional[tuple[bytes, str, str]] = None,
        expected_digest: Optional[str] = None,
        expected_updated_at: Optional[str] = None,
        expected_absent: bool = False,
        record_as_last: bool = True,
    ) -> dict[str, Any]:
        """Atomically persist/replace the durable working-state recovery snapshot, reusing deduplicated objects."""
        with self._lock:
            self._assert_not_publishing()
            expanded_raw = canonical_json_bytes(payload)
            logical_bytes = len(expanded_raw)
            if logical_bytes > self.max_expanded_bytes:
                raise CheckpointRefusalError(
                    "checkpoint_too_large",
                    f"Recovery snapshot ({logical_bytes} bytes) exceeds expanded size budget.",
                    category="storage",
                )

            manifest = self._load_manifest()
            entries = list(manifest.get("checkpoints") or [])
            limits = self._effective_limits(manifest)
            eq_digest = compute_equivalence_digest(payload)

            # Fail closed: strictly read existing recovery metadata before replacing (unreadable/corrupt raises!).
            existing_rec = self._load_recovery_raw(strict=True)
            if expected_absent and existing_rec is not None:
                raise CheckpointRefusalError(
                    "recovery_changed",
                    "A durable recovery snapshot already exists on disk; refusing to overwrite without expected identity.",
                    status_code=409,
                    category="conflict",
                    details={
                        "actual_digest": existing_rec.get("content_digest"),
                        "actual_updated_at": existing_rec.get("updated_at"),
                    },
                )
            if expected_digest is not None:
                if existing_rec is None or (
                    existing_rec.get("content_digest") != expected_digest
                    and existing_rec.get("equivalence_digest") != expected_digest
                ):
                    raise CheckpointRefusalError(
                        "recovery_changed",
                        "The saved recovery snapshot has changed since it was last read; refusing to overwrite.",
                        status_code=409,
                        category="conflict",
                        details={
                            "expected_digest": expected_digest,
                            "actual_digest": existing_rec.get("content_digest") if isinstance(existing_rec, dict) else None,
                        },
                    )
            if expected_updated_at is not None:
                if existing_rec is None or existing_rec.get("updated_at") != expected_updated_at:
                    raise CheckpointRefusalError(
                        "recovery_changed",
                        "The saved recovery snapshot timestamp has changed since it was last read; refusing to overwrite.",
                        status_code=409,
                        category="conflict",
                        details={
                            "expected_updated_at": expected_updated_at,
                            "actual_updated_at": existing_rec.get("updated_at") if isinstance(existing_rec, dict) else None,
                        },
                    )

            # Skip disk writes ONLY if an identical recovery snapshot is persisted AND fully verifies restorable
            # including recomputed equivalence digest on the hydrated payload!
            if isinstance(existing_rec, dict):
                existing_eq = existing_rec.get("equivalence_digest")
                digest_match = (
                    (existing_eq is not None and existing_eq == eq_digest)
                    or (existing_eq is None and payload.get("content_digest") and existing_rec.get("content_digest") == payload.get("content_digest"))
                )
                if (
                    digest_match
                    and existing_rec.get("boot_id") == (str(boot_id) if boot_id else None)
                    and existing_rec.get("active_checkpoint_id") == (str(active_checkpoint_id) if active_checkpoint_id else None)
                    and existing_rec.get("workspace_generation") == (int(workspace_generation) if workspace_generation is not None else None)
                    and self._verify_record_restorable_locked(
                        existing_rec,
                        is_recovery=True,
                        expected_equivalence_digest=eq_digest,
                    )
                ):
                    # R14-H03: Resolve any outstanding recovery directory sync uncertainty BEFORE
                    # returning the deduplicated recovery snapshot!
                    self._ensure_recovery_dir_synced_locked()
                    return copy.deepcopy(existing_rec)

            refs: set[str] = set()
            newly_written: list[str] = []
            committed = False
            created_initial_manifest = False

            def _store_sub(val: Any) -> str:
                digest, _lb, _sb = self._put_object(val, newly_written=newly_written)
                refs.add(digest)
                return digest

            try:
                # Establish durable empty manifest BEFORE writing the first object on a fresh project (R8-M13, R15-M02).
                if not os.path.isfile(self.manifest_path):
                    init_manifest = copy.deepcopy(manifest)
                    init_manifest["limits"] = limits
                    self._write_manifest_locked(init_manifest, bump_rev=False)
                    created_initial_manifest = True
                skeleton, sub_refs = _extract_dedup_objects(payload, _store_sub)
                refs |= sub_refs
                state_ref, _slb, _ssb = self._put_object(skeleton, newly_written=newly_written)
                refs.add(state_ref)

                thumbnail_ref: Optional[str] = None
                if thumbnail is not None:
                    raw_thumb, _mime, ext = thumbnail
                    thumbnail_ref, _tb = self._put_thumbnail(raw_thumb, ext, newly_written=newly_written)

                rec: dict[str, Any] = {
                    "schema": "fiberbrowser.checkpoint.recovery.v1",
                    "project_id": self.project_id,
                    "updated_at": str(updated_at),
                    "boot_id": str(boot_id) if boot_id else None,
                    "active_checkpoint_id": str(active_checkpoint_id) if active_checkpoint_id else None,
                    "workspace_generation": int(workspace_generation) if workspace_generation is not None else None,
                    "state_ref": state_ref,
                    "object_refs": sorted(refs),
                    "thumbnail_ref": thumbnail_ref,
                    "content_digest": payload.get("content_digest"),
                    "equivalence_digest": eq_digest,
                    "summary": copy.deepcopy(summary),
                    "logical_bytes": logical_bytes,
                }

                # Charge post-commit live set (new recovery REPLACES old recovery instead of double-counting both!).
                proj_bytes = self._projected_physical_bytes_locked(
                    entries, recovery_rec=rec, manifest_limits=limits, base_manifest=manifest,
                )
                if proj_bytes > limits["max_project_bytes"]:
                    raise CheckpointRefusalError(
                        "project_storage_quota_exceeded",
                        f"Project checkpoint storage ({proj_bytes} bytes) exceeds the {limits['max_project_bytes']}-byte limit.",
                        details={"physical_bytes": proj_bytes, "limit": limits["max_project_bytes"]},
                        category="storage",
                    )

                # Initialize project manifest BEFORE publishing recovery/current.json so a manifest write
                # failure never leaves an orphan recovery committed on disk while reporting error (R8-M13).
                if not os.path.isfile(self.manifest_path):
                    manifest["limits"] = limits
                    self._write_manifest_locked(manifest, bump_rev=False)

                # Pin the previous recovery's objects AND record pending sync in recovery/prev_refs.json
                # BEFORE replacing recovery/current.json so that if _fsync_dir(recovery_dir) fails after
                # os.replace, subsequent GC preserves BOTH recoveries AND retries re-sync recovery_dir (R13-H01, R14-H03)!
                prev_rec = self._load_recovery_raw(strict=True)
                prev_objs, prev_thumbs = self._collect_recovery_record_refs_locked(prev_rec)
                with _STORE_LOCKS_GUARD:
                    had_prior_rec_uncertain = self.project_dir in _UNCERTAIN_RECOVERY_SYNC
                had_prior_rec_journal = _path_exists_strict(self.recovery_prev_refs_path)
                _atomic_write_json(
                    self.recovery_prev_refs_path,
                    {"objects": sorted(prev_objs), "thumbnails": sorted(prev_thumbs), "pending_sync": True},
                )
                rec_journal_written = True
                with _STORE_LOCKS_GUARD:
                    if prev_objs:
                        _UNCERTAIN_RECOVERY_REFS.setdefault(self.project_dir, set()).update(prev_objs)
                    if prev_thumbs:
                        _UNCERTAIN_RECOVERY_THUMBS.setdefault(self.project_dir, set()).update(prev_thumbs)

                def _mark_rec_committed() -> None:
                    nonlocal committed
                    committed = True
                    with _STORE_LOCKS_GUARD:
                        _UNCERTAIN_RECOVERY_SYNC.add(self.project_dir)

                _ON_REPLACE_HOOK.path = self.recovery_path
                _ON_REPLACE_HOOK.fn = _mark_rec_committed
                try:
                    _atomic_write_json(self.recovery_path, rec)
                except BaseException:
                    if not committed and rec_journal_written and not had_prior_rec_uncertain and not had_prior_rec_journal:
                        try:
                            os.unlink(self.recovery_prev_refs_path)
                        except OSError:
                            pass
                    raise
                finally:
                    _ON_REPLACE_HOOK.path = None
                    _ON_REPLACE_HOOK.fn = None
                committed = True
                # Replacement AND directory fsync succeeded durably: safe to clear previous recovery pins!
                if rec_journal_written or os.path.isfile(self.recovery_prev_refs_path):
                    try:
                        os.unlink(self.recovery_prev_refs_path)
                        if os.path.isdir(self.journal_dir):
                            _fsync_dir(self.journal_dir)
                    except OSError:
                        pass
                with _STORE_LOCKS_GUARD:
                    _UNCERTAIN_RECOVERY_SYNC.discard(self.project_dir)
                    _UNCERTAIN_RECOVERY_REFS.pop(self.project_dir, None)
                    _UNCERTAIN_RECOVERY_THUMBS.pop(self.project_dir, None)
            except BaseException:
                if not committed:
                    all_unlinked = True
                    unlinked_dirs: set[str] = set()
                    for obj_path in newly_written:
                        try:
                            os.unlink(obj_path)
                            _invalidate_synced_object(obj_path)
                            unlinked_dirs.add(os.path.dirname(obj_path))
                        except OSError:
                            all_unlinked = False
                    # R16-M01: Sync every affected shard directory BEFORE unlinking initial manifest!
                    if created_initial_manifest and all_unlinked:
                        for dpath in sorted(unlinked_dirs):
                            try:
                                _fsync_dir(dpath)
                            except OSError:
                                all_unlinked = False
                                break
                    if created_initial_manifest and all_unlinked and not self._project_has_existing_data_without_manifest_locked():
                        try:
                            os.unlink(self.manifest_path)
                            _fsync_dir(self.project_dir)
                        except OSError:
                            pass
                raise

            # Post-commit GC & repairable index update (never unlinks committed recovery objects!).
            try:
                self._gc_unreferenced_locked(entries)
            except CheckpointRefusalError:
                pass
            self._sync_index_best_effort_locked(manifest, record_as_last=record_as_last)
            return copy.deepcopy(rec)

    def get_recovery_record(self, *, strict: bool = False) -> Optional[dict[str, Any]]:
        with self._lock:
            rec = self._load_recovery_raw(strict=strict)
            return copy.deepcopy(rec) if isinstance(rec, dict) else None

    def verify_recovery_identity(
        self,
        *,
        expected_digest: Optional[str] = None,
        expected_updated_at: Optional[str] = None,
    ) -> dict[str, Any]:
        """Atomically verify the durable recovery record on disk still matches expected identity (R8-H05)."""
        with self._lock:
            rec = self._load_recovery_raw(strict=True)
            if rec is None:
                raise CheckpointRefusalError(
                    "recovery_changed",
                    "The saved recovery snapshot is no longer present on disk.",
                    status_code=409,
                    category="conflict",
                )
            if expected_digest is not None and (
                rec.get("content_digest") != expected_digest
                and rec.get("equivalence_digest") != expected_digest
            ):
                raise CheckpointRefusalError(
                    "recovery_changed",
                    "A newer recovery snapshot was saved while recovery was staging; refusing stale restore.",
                    status_code=409,
                    category="conflict",
                    details={
                        "expected_digest": expected_digest,
                        "actual_digest": rec.get("content_digest"),
                    },
                )
            if expected_updated_at is not None and rec.get("updated_at") != expected_updated_at:
                raise CheckpointRefusalError(
                    "recovery_changed",
                    "The recovery snapshot changed while recovery was staging; refusing stale restore.",
                    status_code=409,
                    category="conflict",
                    details={
                        "expected_updated_at": expected_updated_at,
                        "actual_updated_at": rec.get("updated_at"),
                    },
                )
            return copy.deepcopy(rec)

    def load_recovery_payload(
        self,
        *,
        expected_digest: Optional[str] = None,
        expected_updated_at: Optional[str] = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with self._lock:
            rec = self._load_recovery_raw(strict=True)
            if rec is None:
                raise KeyError("recovery")
            if expected_digest is not None:
                if rec.get("content_digest") != expected_digest and rec.get("equivalence_digest") != expected_digest:
                    raise CheckpointRefusalError(
                        "recovery_changed",
                        "The saved recovery snapshot has changed since it was offered. Reload recovery status to review the newer snapshot.",
                        status_code=409,
                        category="conflict",
                        details={"expected_digest": expected_digest, "actual_digest": rec.get("content_digest")},
                    )
            if expected_updated_at is not None and rec.get("updated_at") != expected_updated_at:
                raise CheckpointRefusalError(
                    "recovery_changed",
                    "The saved recovery snapshot has changed since it was offered. Reload recovery status to review the newer snapshot.",
                    status_code=409,
                    category="conflict",
                    details={"expected_updated_at": expected_updated_at, "actual_updated_at": rec.get("updated_at")},
                )
            state_ref = rec.get("state_ref")
            if not isinstance(state_ref, str):
                raise CheckpointRefusalError("corrupt_checkpoint", "Recovery record is missing state_ref.")
            payload = self._hydrate_state_ref_locked(state_ref)
            rec_digest = rec.get("content_digest")
            if rec_digest and (
                payload.get("content_digest") != rec_digest
                or compute_payload_content_digest(payload) != rec_digest
            ):
                raise CheckpointRefusalError("corrupt_checkpoint", "Recovery payload digest mismatch.")
            return copy.deepcopy(rec), payload

    def clear_recovery(
        self,
        *,
        expected_digest: Optional[str] = None,
        expected_updated_at: Optional[str] = None,
        record_as_last: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            self._assert_not_publishing()
            # R15-M01: Validate authoritative manifest BEFORE reading/journaling/unlinking recovery/current.json
            # so a missing manifest on an existing project never destroys recoverable data!
            manifest = self._load_manifest()
            # Fail closed: open and parse recovery/current.json strictly BEFORE unlinking!
            # FileNotFoundError -> None (absent); any OSError / corrupt JSON raises CheckpointRefusalError.
            current = self._load_recovery_raw(strict=True)
            if current is None:
                return {"cleared": False, "reclaimed_objects": 0, "reclaimed_bytes": 0}
            if expected_digest is not None:
                if current.get("content_digest") != expected_digest and current.get("equivalence_digest") != expected_digest:
                    return {
                        "cleared": False,
                        "stale_mismatch": True,
                        "reclaimed_objects": 0,
                        "reclaimed_bytes": 0,
                    }
            if expected_updated_at is not None and current.get("updated_at") != expected_updated_at:
                return {
                    "cleared": False,
                    "stale_mismatch": True,
                    "reclaimed_objects": 0,
                    "reclaimed_bytes": 0,
                }
            # Pin current recovery's objects in prev_refs.json BEFORE unlinking recovery/current.json
            # and require _fsync_dir(recovery_dir) to succeed BEFORE reclaiming those objects (R13-H01).
            prev_objs, prev_thumbs = self._collect_recovery_record_refs_locked(current)
            if prev_objs or prev_thumbs:
                try:
                    _atomic_write_json(
                        self.recovery_prev_refs_path,
                        {"objects": sorted(prev_objs), "thumbnails": sorted(prev_thumbs)},
                    )
                except OSError as exc:
                    raise CheckpointRefusalError(
                        "recovery_clear_failed",
                        f"Could not journal recovery deletion safely: {exc}",
                        status_code=500,
                        category="storage",
                    ) from exc
                with _STORE_LOCKS_GUARD:
                    _UNCERTAIN_RECOVERY_SYNC.add(self.project_dir)
                    if prev_objs:
                        _UNCERTAIN_RECOVERY_REFS.setdefault(self.project_dir, set()).update(prev_objs)
                    if prev_thumbs:
                        _UNCERTAIN_RECOVERY_THUMBS.setdefault(self.project_dir, set()).update(prev_thumbs)
            try:
                os.unlink(self.recovery_path)
            except FileNotFoundError:
                return {"cleared": False, "reclaimed_objects": 0, "reclaimed_bytes": 0}
            except OSError as exc:
                raise CheckpointRefusalError(
                    "recovery_clear_failed",
                    f"Could not delete recovery snapshot: {exc}",
                    status_code=500,
                    category="storage",
                ) from exc
            try:
                _fsync_dir(self.recovery_dir)
            except OSError as exc:
                # Deletion is NOT durably synced: keep prev_refs pinned so GC NEVER deletes recovery objects!
                raise CheckpointRefusalError(
                    "recovery_clear_failed",
                    f"Could not durably synchronize recovery deletion: {exc}",
                    status_code=500,
                    category="storage",
                ) from exc
            if os.path.isfile(self.recovery_prev_refs_path):
                try:
                    os.unlink(self.recovery_prev_refs_path)
                    if os.path.isdir(self.journal_dir):
                        _fsync_dir(self.journal_dir)
                except OSError:
                    pass
            with _STORE_LOCKS_GUARD:
                _UNCERTAIN_RECOVERY_SYNC.discard(self.project_dir)
                _UNCERTAIN_RECOVERY_REFS.pop(self.project_dir, None)
                _UNCERTAIN_RECOVERY_THUMBS.pop(self.project_dir, None)
            manifest = self._load_manifest()
            entries = list(manifest.get("checkpoints") or [])
            try:
                reclaimed_objects, reclaimed_bytes = self._gc_unreferenced_locked(entries)
            except CheckpointRefusalError:
                reclaimed_objects, reclaimed_bytes = 0, 0
            if os.path.isfile(self.manifest_path):
                self._sync_index_best_effort_locked(manifest, record_as_last=record_as_last)
            return {
                "cleared": True,
                "reclaimed_objects": reclaimed_objects,
                "reclaimed_bytes": reclaimed_bytes,
            }

    # -----------------------------------------------------------------------
    # Session v3.0 export / import bundles (all checkpoints + dedup objects)
    # -----------------------------------------------------------------------

    def export_project_bundle(self, *, max_bundle_bytes: int = MAX_SESSION_BUNDLE_BYTES) -> dict[str, Any]:
        """Export all retained checkpoints + integrity-verified deduplicated compressed objects & thumbnails."""
        with self._lock:
            if is_project_publishing(self.project_id):
                raise CheckpointRefusalError(
                    "project_publishing",
                    f"Project {self.project_id} is still being imported and cannot be exported yet.",
                    status_code=409,
                    category="conflict",
                )
            manifest = self._load_manifest()
            limits = self._effective_limits(manifest)
            raw_entries = [
                e for e in (manifest.get("checkpoints") or [])
                if e.get("activation_pending") is not True
                and not (e.get("id") and is_checkpoint_publishing(self.project_dir, str(e["id"])))
                and not (e.get("id") and is_checkpoint_aborted(self.project_dir, str(e["id"])))
            ]
            # Enforce exact importer retention invariants on the exported snapshot (without mutating disk):
            # drop unreserved expired/overflow autos from the exported view; refuse if active reservations
            # temporarily hold more unpinned automatic checkpoints than the project's limit allows.
            entries, _planned_drop = self._plan_evict_automatic_locked(
                raw_entries, limits, datetime.now(timezone.utc),
            )
            entries.sort(key=lambda r: (str(r.get("created_at") or ""), str(r.get("id") or "")))
            if len(entries) > MAX_BUNDLE_ENTRIES:
                raise CheckpointRefusalError(
                    "session_export_too_large",
                    f"Project contains {len(entries)} checkpoints, exceeding the session export limit ({MAX_BUNDLE_ENTRIES}).",
                    category="storage",
                )
            manual_count = sum(1 for e in entries if e.get("kind", "manual") == "manual")
            unpinned_auto_count = sum(
                1 for e in entries if e.get("kind") == "automatic" and not bool(e.get("pinned"))
            )
            if manual_count > limits["max_manual_checkpoints"]:
                raise CheckpointRefusalError(
                    "checkpoint_quota_exceeded",
                    f"Project has {manual_count} manual checkpoints exceeding its limit ({limits['max_manual_checkpoints']}).",
                    category="storage",
                )
            if unpinned_auto_count > limits["max_auto_checkpoints"]:
                if self._active_reserved_ids_locked():
                    raise CheckpointRefusalError(
                        "checkpoint_target_reserved",
                        f"Cannot export project checkpoints while {unpinned_auto_count} automatic checkpoints are temporarily retained above the limit ({limits['max_auto_checkpoints']}) during an active restore or branch.",
                        remediation="Complete or cancel the active restore/branch before exporting project checkpoints.",
                        status_code=409,
                        category="conflict",
                    )
                raise CheckpointRefusalError(
                    "checkpoint_quota_exceeded",
                    f"Project has {unpinned_auto_count} automatic checkpoints exceeding its limit ({limits['max_auto_checkpoints']}).",
                    category="storage",
                )

            export_bytes_cap = min(
                limits["max_project_bytes"],
                max(DEFAULT_MAX_PROJECT_BYTES, self.max_project_bytes),
            )
            aggregate_expanded_cap = _bundle_expanded_cap(self.max_expanded_bytes, export_bytes_cap)

            needed_objects: set[str] = set()
            needed_thumbs: set[str] = set()
            slot_refs_by_state_ref: dict[str, list[str]] = {}
            for entry in entries:
                sref = entry.get("state_ref")
                if not isinstance(sref, str) or not _SAFE_SHA256_RE.fullmatch(sref):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Cannot export project checkpoints: checkpoint {entry.get('id')} has invalid state_ref.",
                    )
                needed_objects.add(sref)
                for ref in entry.get("object_refs") or []:
                    if isinstance(ref, str):
                        needed_objects.add(ref)
                # Discover slot-reachable objects directly from skeleton too (recording multiplicity!).
                if sref not in slot_refs_by_state_ref:
                    skel = self._get_object(sref)
                    slot_refs_by_state_ref[sref] = _collect_object_refs(skel, needed_objects)
                tref = entry.get("thumbnail_ref")
                if isinstance(tref, str):
                    needed_thumbs.add(tref)

            if len(needed_objects) > MAX_BUNDLE_OBJECTS:
                raise CheckpointRefusalError(
                    "session_export_too_large",
                    f"Project references {len(needed_objects)} checkpoint objects, exceeding the export limit ({MAX_BUNDLE_OBJECTS}).",
                    category="storage",
                )

            objects_b64: dict[str, str] = {}
            thumbs_b64: dict[str, dict[str, str]] = {}
            parsed_by_digest: dict[str, Any] = {}
            raw_len_by_digest: dict[str, int] = {}
            total_encoded = 0
            total_compressed = 0
            total_expanded = 0

            for digest in sorted(needed_objects):
                obj_path = self._object_path(digest)
                try:
                    with open(obj_path, "rb") as fh:
                        gz_bytes = fh.read()
                except FileNotFoundError as exc:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Cannot export project checkpoints: referenced object {digest[:12]} is missing.",
                        details={"missing_object": digest},
                    ) from exc
                except OSError as exc:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Cannot read checkpoint object {digest[:12]} for export: {exc}",
                        details={"corrupt_object": digest},
                    ) from exc
                total_compressed += len(gz_bytes)
                if total_compressed > export_bytes_cap:
                    raise CheckpointRefusalError(
                        "session_export_too_large",
                        f"Project checkpoint objects ({total_compressed} bytes) exceed the {export_bytes_cap}-byte storage limit.",
                        remediation="Delete unused checkpoints or export the current view without checkpoints.",
                        details={"compressed_bytes": total_compressed, "limit": export_bytes_cap},
                        category="storage",
                    )
                # Verify object integrity before exporting (never export damaged objects!).
                raw = _decompress_gzip_bounded(gz_bytes, self.max_expanded_bytes + _DEDUP_WRAPPER_ALLOWANCE_BYTES, digest)
                total_expanded += len(raw)
                raw_len_by_digest[digest] = len(raw)
                if total_expanded > aggregate_expanded_cap:
                    raise CheckpointRefusalError(
                        "session_export_too_large",
                        "Including all project checkpoints exceeds the expanded checkpoint export budget.",
                        remediation="Delete unused checkpoints or export the current view without checkpoints.",
                        details={"expanded_bytes": total_expanded, "limit": aggregate_expanded_cap},
                        category="storage",
                    )
                if sha256_hex(raw) != digest:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Cannot export project checkpoints: object {digest[:12]} failed SHA-256 verification.",
                        details={"corrupt_object": digest},
                    )
                try:
                    parsed_by_digest[digest] = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Cannot export project checkpoints: object {digest[:12]} is not valid JSON.",
                        details={"corrupt_object": digest},
                    ) from exc
                b64 = base64.b64encode(gz_bytes).decode("ascii")
                total_encoded += len(b64)
                if total_encoded > max_bundle_bytes:
                    raise CheckpointRefusalError(
                        "session_export_too_large",
                        "Including all project checkpoints exceeds the session JSON export size limit.",
                        remediation="Delete unused checkpoints or export the current view without checkpoints.",
                        details={"encoded_bytes": total_encoded, "limit": max_bundle_bytes},
                        category="storage",
                    )
                objects_b64[digest] = b64

            # Apply identical multiplicity-weighted hydrated budget & canonical summary normalization
            # as stage_import_project_bundle so every exported bundle re-imports cleanly under the same limit.
            cumulative_hydrated_bytes = 0
            validated_by_state_ref: dict[str, dict[str, Any]] = {}
            for sref, ordered_slot_refs in slot_refs_by_state_ref.items():
                est_hydrated = raw_len_by_digest[sref] + sum(raw_len_by_digest[d] for d in ordered_slot_refs)
                if est_hydrated > self.max_expanded_bytes + _DEDUP_WRAPPER_ALLOWANCE_BYTES:
                    raise CheckpointRefusalError(
                        "session_export_too_large",
                        f"Checkpoint state {sref[:12]} exceeds the expanded size budget ({self.max_expanded_bytes} bytes).",
                        remediation="Delete oversized checkpoints or export the current view without checkpoints.",
                        details={"expanded_bytes": est_hydrated, "limit": self.max_expanded_bytes},
                        category="storage",
                    )
                cumulative_hydrated_bytes += est_hydrated
                if cumulative_hydrated_bytes > aggregate_expanded_cap:
                    raise CheckpointRefusalError(
                        "session_export_too_large",
                        "Including all project checkpoints exceeds the aggregate hydrated checkpoint export budget.",
                        remediation="Delete unused checkpoints or export the current view without checkpoints.",
                        details={"hydrated_bytes": cumulative_hydrated_bytes, "limit": aggregate_expanded_cap},
                        category="storage",
                    )
                sub_refs: set[str] = {sref} | set(ordered_slot_refs)
                payload = _hydrate_dedup_objects(parsed_by_digest[sref], lambda d: copy.deepcopy(parsed_by_digest[d]))
                if not isinstance(payload, dict) or payload.get("schema") != CHECKPOINT_PAYLOAD_SCHEMA:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Cannot export project checkpoints: state {sref[:12]} has invalid payload schema.",
                    )
                logical_bytes = len(canonical_json_bytes(payload))
                if logical_bytes > self.max_expanded_bytes:
                    raise CheckpointRefusalError(
                        "session_export_too_large",
                        f"Checkpoint state {sref[:12]} exceeds the expanded size budget ({self.max_expanded_bytes} bytes).",
                        category="storage",
                    )
                expected_digest = payload.get("content_digest")
                if not expected_digest or compute_payload_content_digest(payload) != expected_digest:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Cannot export project checkpoints: state {sref[:12]} failed content digest verification.",
                    )
                session = payload.get("session")
                if not isinstance(session, dict):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Cannot export project checkpoints: state {sref[:12]} is missing session object.",
                    )
                cap_mode = str(payload.get("capture_mode") or "headless")
                rebuilt_summary = build_checkpoint_summary(
                    session,
                    payload.get("panel_read_scopes"),
                    capture_mode=cap_mode,
                )
                validated_by_state_ref[sref] = {
                    "content_digest": str(expected_digest),
                    "equivalence_digest": compute_equivalence_digest(payload),
                    "summary": rebuilt_summary,
                    "sub_refs": sorted(sub_refs),
                    "logical_bytes": logical_bytes,
                }

            total_thumb_bytes = 0
            for tref in sorted(needed_thumbs):
                tpath, tdigest, mime = self._thumbnail_path(tref)
                ext = tref.rsplit(".", 1)[-1]
                try:
                    with open(tpath, "rb") as fh:
                        raw = fh.read(MAX_THUMBNAIL_BYTES + 1)
                except OSError:
                    continue
                if _valid_thumbnail_magic(raw, ext) and sha256_hex(raw) == tdigest:
                    total_thumb_bytes += len(raw)
                    b64 = base64.b64encode(raw).decode("ascii")
                    total_encoded += len(b64)
                    if total_encoded > max_bundle_bytes:
                        raise CheckpointRefusalError(
                            "session_export_too_large",
                            "Including all project checkpoints exceeds the session JSON export size limit.",
                            remediation="Delete unused checkpoints or export the current view without checkpoints.",
                            details={"encoded_bytes": total_encoded, "limit": max_bundle_bytes},
                            category="storage",
                        )
                    thumbs_b64[tref] = {"mime": mime, "data_b64": b64}

            # Normalize exported entries through the EXACT same canonical record shell & shared
            # disk-byte accounting function used by stage_import_project_bundle!
            budget_pid = (
                self.project_id
                if len(self.project_id) >= _CANONICAL_PROJECT_ID_BUDGET_LEN
                else ("proj-" + "0" * 16)
            )
            normalized_export_entries: list[dict[str, Any]] = []
            budget_entries: list[dict[str, Any]] = []
            for e in entries:
                cp_id = str(e["id"])
                sref = str(e["state_ref"])
                cached = validated_by_state_ref[sref]
                clean_name, clean_desc = _validate_name_and_description(
                    str(e.get("name") or cp_id),
                    e.get("description"),
                )
                assert clean_name is not None
                tref = e.get("thumbnail_ref")
                kept_tref = tref if isinstance(tref, str) and tref in thumbs_b64 else None
                rec_export = _build_bundle_record_shell(
                    e,
                    cp_id=cp_id,
                    project_id=self.project_id,
                    name=clean_name,
                    description=clean_desc,
                    kind=str(e.get("kind", "manual")),
                    pinned=bool(e.get("pinned", False)),
                    state_ref=sref,
                    sub_refs=cached["sub_refs"],
                    thumbnail_ref=kept_tref,
                    content_digest=cached["content_digest"],
                    equivalence_digest=cached["equivalence_digest"],
                    logical_bytes=cached["logical_bytes"],
                )
                rec_export["summary"] = copy.deepcopy(cached["summary"])
                normalized_export_entries.append(rec_export)
                if budget_pid == self.project_id:
                    budget_entries.append(rec_export)
                else:
                    budget_entries.append({**rec_export, "project_id": budget_pid})

            projected_bytes = _projected_bundle_physical_bytes(
                budget_entries,
                limits,
                project_id=budget_pid,
                total_compressed=total_compressed,
                total_thumb_bytes=total_thumb_bytes,
            )
            if projected_bytes > export_bytes_cap:
                raise CheckpointRefusalError(
                    "session_export_too_large",
                    "Including all project checkpoints exceeds the project storage budget.",
                    remediation="Delete unused checkpoints or export the current view without checkpoints.",
                    details={
                        "projected_bytes": projected_bytes,
                        "limit": export_bytes_cap,
                    },
                    category="storage",
                )

            return {
                "project_id": self.project_id,
                "limits": limits,
                "entries": normalized_export_entries,
                "objects": objects_b64,
                "thumbnails": thumbs_b64,
            }

    def stage_import_project_bundle(
        self,
        *,
        entries: list[dict[str, Any]],
        objects: dict[str, Any],
        thumbnails: Optional[dict[str, Any]] = None,
        limits: Optional[dict[str, Any]] = None,
        defer_manifest: bool = False,
        write_activating_marker: bool = False,
    ) -> dict[str, Any]:
        """Validate & stage a v3.0 checkpoint bundle in a hidden staging directory (never mutates destination)."""
        if not isinstance(entries, list) or not isinstance(objects, dict):
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                "Session file checkpoints section is malformed.",
            )
        if len(entries) > MAX_BUNDLE_ENTRIES:
            raise CheckpointRefusalError(
                "checkpoint_quota_exceeded",
                f"Session file contains too many checkpoints ({len(entries)}, maximum {MAX_BUNDLE_ENTRIES}).",
                details={"count": len(entries), "limit": MAX_BUNDLE_ENTRIES},
                category="storage",
            )
        validated_limits = _normalize_limits(limits)
        import_bytes_cap = min(
            validated_limits["max_project_bytes"],
            max(DEFAULT_MAX_PROJECT_BYTES, self.max_project_bytes),
        )
        aggregate_expanded_cap = _bundle_expanded_cap(self.max_expanded_bytes, import_bytes_cap)

        # Exclusive fresh destination check before staging.
        if (
            os.path.exists(self.manifest_path)
            or os.path.exists(self.recovery_path)
            or (os.path.isdir(self.checkpoints_dir) and any(os.scandir(self.checkpoints_dir)))
        ):
            raise CheckpointRefusalError(
                "project_already_exists",
                f"Destination checkpoint project {self.project_id} already exists.",
                category="conflict",
            )

        # 1. Validate entry structure, unique IDs, count limits, and collect referenced state/thumbnail refs.
        seen_ids: set[str] = set()
        normalized_entries_meta: list[dict[str, Any]] = []
        thumbs_needed: set[str] = set()
        manual_count = 0
        unpinned_auto_count = 0

        for raw_entry in entries:
            if not isinstance(raw_entry, dict):
                raise CheckpointRefusalError("corrupt_checkpoint", "Malformed checkpoint entry in session file.")
            cp_id = raw_entry.get("id")
            if not valid_checkpoint_id(cp_id):
                raise CheckpointRefusalError("corrupt_checkpoint", f"Invalid checkpoint id in session file: {cp_id!r}")
            if cp_id in seen_ids:
                raise CheckpointRefusalError("corrupt_checkpoint", f"Duplicate checkpoint id in session file: {cp_id!r}")
            seen_ids.add(cp_id)
            kind = raw_entry.get("kind", "manual")
            if not isinstance(kind, str) or kind not in PERSISTENT_CHECKPOINT_KINDS:
                raise CheckpointRefusalError("corrupt_checkpoint", f"Unsupported checkpoint kind in session file: {kind!r}")
            raw_name = raw_entry.get("name")
            if raw_name is not None and not isinstance(raw_name, str):
                raise CheckpointRefusalError("corrupt_checkpoint", f"Checkpoint {cp_id} name must be a string.")
            raw_desc = raw_entry.get("description")
            if raw_desc is not None and not isinstance(raw_desc, str):
                raise CheckpointRefusalError("corrupt_checkpoint", f"Checkpoint {cp_id} description must be a string.")
            clean_name, clean_desc = _validate_name_and_description(
                str(raw_name or cp_id),
                raw_desc,
            )
            pinned = bool(raw_entry.get("pinned", False))
            if kind == "manual":
                manual_count += 1
            elif not pinned:
                unpinned_auto_count += 1

            state_ref = raw_entry.get("state_ref")
            if not isinstance(state_ref, str) or not _SAFE_SHA256_RE.fullmatch(state_ref):
                raise CheckpointRefusalError("corrupt_checkpoint", f"Checkpoint {cp_id} has invalid state_ref.")
            tref = raw_entry.get("thumbnail_ref")
            if isinstance(tref, str) and valid_thumbnail_ref(tref):
                thumbs_needed.add(tref)

            normalized_entries_meta.append({
                "raw": raw_entry,
                "id": cp_id,
                "name": clean_name,
                "description": clean_desc,
                "kind": kind,
                "pinned": pinned,
                "state_ref": state_ref,
                "thumbnail_ref": tref if isinstance(tref, str) and valid_thumbnail_ref(tref) else None,
            })

        if manual_count > validated_limits["max_manual_checkpoints"]:
            raise CheckpointRefusalError(
                "checkpoint_quota_exceeded",
                f"Imported project has {manual_count} manual checkpoints (limit {validated_limits['max_manual_checkpoints']}).",
                category="storage",
            )
        if unpinned_auto_count > validated_limits["max_auto_checkpoints"]:
            raise CheckpointRefusalError(
                "checkpoint_quota_exceeded",
                f"Imported project has {unpinned_auto_count} automatic checkpoints (limit {validated_limits['max_auto_checkpoints']}).",
                category="storage",
            )

        # 2. Lazily decode ONLY referenced objects (starting from state_refs + slot-scoped $ckpt_obj refs)
        #    with strict aggregate object count, compressed-byte, and expanded-byte budgets.
        parsed_by_digest: dict[str, Any] = {}
        raw_len_by_digest: dict[str, int] = {}
        gz_by_digest: dict[str, bytes] = {}
        total_compressed = 0
        total_expanded = 0

        def _decode_bundle_object(digest: str) -> Any:
            nonlocal total_compressed, total_expanded
            if digest in parsed_by_digest:
                return parsed_by_digest[digest]
            if not isinstance(digest, str) or not _SAFE_SHA256_RE.fullmatch(digest):
                raise CheckpointRefusalError("corrupt_checkpoint", f"Invalid object digest in session bundle: {digest!r}")
            if len(parsed_by_digest) >= MAX_BUNDLE_OBJECTS:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Session bundle exceeds maximum object count ({MAX_BUNDLE_OBJECTS}).",
                )
            encoded = objects.get(digest)
            if not isinstance(encoded, str):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Referenced checkpoint object {digest[:12]} is missing or malformed in session bundle.",
                )
            try:
                gz_bytes = base64.b64decode(encoded, validate=True)
            except Exception as exc:
                raise CheckpointRefusalError("corrupt_checkpoint", f"Object {digest[:12]} base64 decode failed: {exc}") from exc
            total_compressed += len(gz_bytes)
            if total_compressed > import_bytes_cap:
                raise CheckpointRefusalError(
                    "project_storage_quota_exceeded",
                    f"Imported project objects exceed the {import_bytes_cap}-byte storage limit.",
                    category="storage",
                )
            remaining_expanded = min(
                self.max_expanded_bytes + _DEDUP_WRAPPER_ALLOWANCE_BYTES,
                max(0, aggregate_expanded_cap - total_expanded),
            )
            raw = _decompress_gzip_bounded(gz_bytes, remaining_expanded, digest)
            total_expanded += len(raw)
            if sha256_hex(raw) != digest:
                raise CheckpointRefusalError("corrupt_checkpoint", f"Object {digest[:12]} failed SHA-256 verification on import.")
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise CheckpointRefusalError("corrupt_checkpoint", f"Object {digest[:12]} is not valid JSON: {exc}") from exc
            parsed_by_digest[digest] = parsed
            raw_len_by_digest[digest] = len(raw)
            gz_by_digest[digest] = gz_bytes
            return parsed

        # 3. Verify referenced thumbnails (magic-byte + SHA-256).
        verified_thumbs: dict[str, bytes] = {}
        for tref in sorted(thumbs_needed):
            tinfo = (thumbnails or {}).get(tref)
            if not isinstance(tinfo, dict):
                continue
            b64 = tinfo.get("data_b64")
            if not isinstance(b64, str):
                continue
            _, digest, _mime = self._thumbnail_path(tref)
            ext = tref.rsplit(".", 1)[-1]
            try:
                raw = base64.b64decode(b64, validate=True)
            except Exception:
                continue
            if _valid_thumbnail_magic(raw, ext) and sha256_hex(raw) == digest:
                verified_thumbs[tref] = raw

        # 4. Hydrate, check structural validity & Phase 3 eligibility, regenerate bounded summary,
        #    memoize by state_ref, and enforce exact cumulative disk-byte caps BEFORE copying or touching disk!
        from services.sessions_endpoint import validate_session_structure, validate_session_top_level_types
        validated_by_state_ref: dict[str, dict[str, Any]] = {}
        cumulative_hydrated_bytes = 0
        cumulative_records_bytes = 0
        manifest_empty_bytes = len(canonical_json_bytes({
            "schema": "fiberbrowser.project_manifest.v1",
            "project_id": self.project_id,
            "limits": validated_limits,
            "settings_revision": 0,
            "checkpoints": [],
        }))
        total_thumb_bytes = sum(len(v) for v in verified_thumbs.values())
        imported_entries: list[dict[str, Any]] = []

        for meta in normalized_entries_meta:
            cp_id = meta["id"]
            state_ref = meta["state_ref"]
            cached = validated_by_state_ref.get(state_ref)
            if cached is None:
                skeleton = _decode_bundle_object(state_ref)
                sub_refs: set[str] = {state_ref}
                ordered_slot_refs = _collect_object_refs(skeleton, sub_refs)
                for ref_d in sorted(sub_refs):
                    _decode_bundle_object(ref_d)

                # Enforce multiplicity-weighted hydrated size BEFORE deep-copying subtrees.
                est_hydrated = raw_len_by_digest[state_ref] + sum(raw_len_by_digest[d] for d in ordered_slot_refs)
                if est_hydrated > self.max_expanded_bytes + _DEDUP_WRAPPER_ALLOWANCE_BYTES:
                    raise CheckpointRefusalError(
                        "checkpoint_too_large",
                        f"Checkpoint {cp_id} exceeds expanded size budget ({self.max_expanded_bytes} bytes).",
                        category="storage",
                    )
                cumulative_hydrated_bytes += est_hydrated
                if cumulative_hydrated_bytes > aggregate_expanded_cap:
                    raise CheckpointRefusalError(
                        "checkpoint_too_large",
                        f"Imported project hydrated checkpoints exceed the aggregate expanded budget ({aggregate_expanded_cap} bytes).",
                        category="storage",
                    )

                payload = _hydrate_dedup_objects(skeleton, lambda d: copy.deepcopy(parsed_by_digest[d]))
                if not isinstance(payload, dict) or payload.get("schema") != CHECKPOINT_PAYLOAD_SCHEMA:
                    raise CheckpointRefusalError("corrupt_checkpoint", f"Checkpoint {cp_id} has invalid payload schema.")
                logical_bytes = len(canonical_json_bytes(payload))
                if logical_bytes > self.max_expanded_bytes:
                    raise CheckpointRefusalError(
                        "checkpoint_too_large",
                        f"Checkpoint {cp_id} exceeds expanded size budget ({self.max_expanded_bytes} bytes).",
                        category="storage",
                    )
                expected_digest = payload.get("content_digest")
                if not expected_digest or compute_payload_content_digest(payload) != expected_digest:
                    raise CheckpointRefusalError("corrupt_checkpoint", f"Checkpoint {cp_id} failed content digest verification.")

                session = payload.get("session")
                if not isinstance(session, dict):
                    raise CheckpointRefusalError("corrupt_checkpoint", f"Checkpoint {cp_id} payload is missing session object.")
                # 1) Top-level structural type check first so malformed fields (e.g. list panel_genomes)
                # produce typed corrupt_checkpoint refusals instead of internal TypeErrors (H1, R8-H12).
                type_err = validate_session_top_level_types(session)
                if type_err:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Checkpoint {cp_id} contains malformed session data: {type_err}",
                    )
                if payload.get("read_settings") is not None:
                    from services.sessions_endpoint import validate_read_settings_block
                    rs_err = validate_read_settings_block(payload.get("read_settings"))
                    if rs_err:
                        raise CheckpointRefusalError(
                            "corrupt_checkpoint",
                            f"Checkpoint {cp_id} contains malformed read_settings: {rs_err}",
                        )
                # 2) Enforce exact-snapshot Phase 3 eligibility with canonical refusal codes across
                # capture, bundle import, and restore preflight (H10).
                check_serialized_session_eligibility(
                    session,
                    session.get("frontend") if isinstance(session.get("frontend"), dict) else None,
                    check_live_active=False,
                )
                # 3) Enforce cross-reference & declared-resource validation (clustering, panel_genomes, etc.) (H1).
                struct_err = validate_session_structure(session, validate_consensus=False)
                if struct_err:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Checkpoint {cp_id} contains malformed session data: {struct_err}",
                    )
                # 4) Enforce strict panel_read_scopes validation (dangling dataset_id, malformed types)
                # AND require complete visible-panel coverage on browser-captured checkpoints (H09, R8-H12, R13-H15).
                from services.checkpoint_schema import (
                    VALID_CAPTURE_MODES,
                    capture_mode_requires_displayed_scope,
                    required_visible_panel_targets,
                    validate_panel_read_scopes,
                )
                validate_panel_read_scopes(
                    payload.get("panel_read_scopes"),
                    session,
                    code="corrupt_checkpoint",
                    status_code=409,
                )
                from services.checkpoint_schema import validate_panel_scope_identities
                validate_panel_scope_identities(
                    payload.get("panel_read_scopes"),
                    session,
                    session.get("frontend") if isinstance(session.get("frontend"), dict) else None,
                    code="corrupt_checkpoint",
                    status_code=409,
                )
                raw_cap_mode = payload.get("capture_mode")
                if raw_cap_mode is not None and (not isinstance(raw_cap_mode, str) or raw_cap_mode not in VALID_CAPTURE_MODES):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Checkpoint {cp_id} has invalid payload capture_mode: {raw_cap_mode!r}.",
                        status_code=409,
                    )
                cap_mode = str(raw_cap_mode or "headless")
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
                                f"Checkpoint {cp_id} ({cap_mode}) is missing displayed read scopes for visible panels: {', '.join(missing_panels)}.",
                                status_code=409,
                                details={"missing_panels": missing_panels},
                            )
                # 5) Enforce complete strong_fingerprints dependency coverage & schema (R8-H15).
                from services.session_files import validate_strong_fingerprints_block
                fp_errors = validate_strong_fingerprints_block(
                    session,
                    payload.get("strong_fingerprints"),
                    require_complete=True,
                )
                if fp_errors:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Checkpoint {cp_id} has invalid or incomplete dependency fingerprints: {fp_errors[0]}",
                        details={"fingerprint_errors": fp_errors},
                    )

                rebuilt_summary = build_checkpoint_summary(
                    session,
                    payload.get("panel_read_scopes"),
                    capture_mode=cap_mode,
                )
                cached = {
                    "content_digest": str(expected_digest),
                    "equivalence_digest": compute_equivalence_digest(payload),
                    "capture_mode": cap_mode,
                    "summary": rebuilt_summary,
                    "summary_bytes": len(canonical_json_bytes(rebuilt_summary)),
                    "sub_refs": sorted(sub_refs),
                    "logical_bytes": logical_bytes,
                }
                validated_by_state_ref[state_ref] = cached

            # R14-H11 & R15-H01: Validate summary capture_mode against payload capture_mode for EVERY entry
            # (including deduplicated entries sharing a state_ref) using the actual meta["raw"] dict!
            from services.checkpoint_schema import VALID_CAPTURE_MODES as _VCM
            raw_meta_summary = meta["raw"].get("summary") if isinstance(meta["raw"], dict) else None
            if isinstance(raw_meta_summary, dict) and raw_meta_summary.get("capture_mode") is not None:
                raw_meta_cap = raw_meta_summary.get("capture_mode")
                if not isinstance(raw_meta_cap, str) or raw_meta_cap not in _VCM or raw_meta_cap != cached["capture_mode"]:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Checkpoint {cp_id} summary capture_mode ({raw_meta_cap!r}) conflicts with payload capture_mode ({cached['capture_mode']!r}).",
                        status_code=409,
                    )

            expected_digest = cached["content_digest"]
            declared_digest = meta["raw"].get("content_digest")
            if declared_digest is not None and (not isinstance(declared_digest, str) or str(declared_digest) != str(expected_digest)):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Checkpoint {cp_id} record digest does not match payload digest.",
                )

            # Whitelist ONLY canonical schema fields (drops arbitrary oversized attacker keys)
            # and check EXACT cumulative disk-byte total BEFORE copying summary or staging files!
            rec_shell = _build_bundle_record_shell(
                meta["raw"],
                cp_id=cp_id,
                project_id=self.project_id,
                name=meta["name"],
                description=meta["description"],
                kind=meta["kind"],
                pinned=meta["pinned"],
                state_ref=state_ref,
                sub_refs=cached["sub_refs"],
                thumbnail_ref=meta["thumbnail_ref"] if meta["thumbnail_ref"] in verified_thumbs else None,
                content_digest=expected_digest,
                equivalence_digest=cached["equivalence_digest"],
                logical_bytes=cached["logical_bytes"],
            )
            # Exact canonical byte length of rec_shell once ,"summary":<summary> is inserted.
            exact_rec_bytes = len(canonical_json_bytes(rec_shell)) + len(',"summary":') + int(cached["summary_bytes"])
            cumulative_records_bytes += exact_rec_bytes
            n_entries_so_far = len(imported_entries) + 1
            exact_manifest_bytes = manifest_empty_bytes + cumulative_records_bytes + max(0, n_entries_so_far - 1)
            projected_total = total_compressed + total_thumb_bytes + cumulative_records_bytes + exact_manifest_bytes
            if projected_total > import_bytes_cap:
                raise CheckpointRefusalError(
                    "project_storage_quota_exceeded",
                    f"Imported project checkpoints metadata and objects ({projected_total} bytes) exceed the {import_bytes_cap}-byte storage limit.",
                    category="storage",
                )
            rec_shell["summary"] = copy.deepcopy(cached["summary"])
            imported_entries.append(rec_shell)

        # Enforce retention expiry consistently during v3 bundle import so already-expired
        # unpinned automatic checkpoints are never imported and falsely activated only to vanish on first list (R5-2).
        imported_entries, _evicted_on_import = self._plan_evict_automatic_locked(
            imported_entries,
            validated_limits,
            datetime.now(timezone.utc),
            reserve_slot=False,
        )
        retained_obj_refs: set[str] = set()
        retained_thumb_refs: set[str] = set()
        for rec in imported_entries:
            if rec.get("state_ref"):
                retained_obj_refs.add(str(rec["state_ref"]))
            for r in rec.get("object_refs") or []:
                retained_obj_refs.add(str(r))
            if rec.get("thumbnail_ref"):
                retained_thumb_refs.add(str(rec["thumbnail_ref"]))
        gz_by_digest = {d: b for d, b in gz_by_digest.items() if d in retained_obj_refs}
        verified_thumbs = {t: b for t, b in verified_thumbs.items() if t in retained_thumb_refs}
        total_compressed = sum(len(b) for b in gz_by_digest.values())
        total_thumb_bytes = sum(len(b) for b in verified_thumbs.values())

        # Final sanity check using the identical shared accounting helper before writing staging files.
        exact_projected = _projected_bundle_physical_bytes(
            imported_entries,
            validated_limits,
            project_id=self.project_id,
            total_compressed=total_compressed,
            total_thumb_bytes=total_thumb_bytes,
        )
        if exact_projected > import_bytes_cap:
            raise CheckpointRefusalError(
                "project_storage_quota_exceeded",
                f"Imported project checkpoints ({exact_projected} bytes) exceed the {import_bytes_cap}-byte storage limit.",
                category="storage",
            )

        # 5. Materialize validated files into a hidden sibling staging directory (invisible to list_projects!).
        os.makedirs(self.root_dir, exist_ok=True)
        stage_dir = tempfile.mkdtemp(prefix=".import-stage-", dir=self.root_dir)
        try:
            stage_objects = os.path.join(stage_dir, "objects")
            stage_thumbs = os.path.join(stage_dir, "thumbnails")
            stage_ckpts = os.path.join(stage_dir, "checkpoints")
            os.makedirs(stage_objects, exist_ok=True)
            os.makedirs(stage_ckpts, exist_ok=True)
            if verified_thumbs:
                os.makedirs(stage_thumbs, exist_ok=True)

            phys = 0
            for digest, gz_bytes in gz_by_digest.items():
                opath = os.path.join(stage_objects, digest[:2], f"{digest}.json.gz")
                _atomic_write_bytes(opath, gz_bytes)
                phys += len(gz_bytes)
            for tref, raw in verified_thumbs.items():
                tpath = os.path.join(stage_thumbs, tref)
                _atomic_write_bytes(tpath, raw)
                phys += len(raw)
            for rec in imported_entries:
                cpath = os.path.join(stage_ckpts, f"{rec['id']}.json")
                phys += _atomic_write_json(cpath, rec)

            manifest = {
                "schema": "fiberbrowser.project_manifest.v1",
                "project_id": self.project_id,
                "limits": validated_limits,
                "settings_revision": 0,
                "checkpoints": imported_entries,
            }
            expected_proj_sha = sha256_hex(canonical_json_bytes(manifest))
            if write_activating_marker:
                manifest["activation_pending"] = True
            manifest_filename = ".staged_manifest.json" if defer_manifest else "manifest.json"
            phys += _atomic_write_json(os.path.join(stage_dir, manifest_filename), manifest)
            if write_activating_marker:
                _atomic_write_bytes(
                    _activating_project_marker(stage_dir),
                    _encode_padded_marker({
                        "manifest_sha256": expected_proj_sha,
                        "project_id": self.project_id,
                        "state": "activating",
                    }),
                    durable_stop_at=stage_dir,
                )
            if phys > import_bytes_cap:
                raise CheckpointRefusalError(
                    "project_storage_quota_exceeded",
                    f"Imported project checkpoints ({phys} bytes) exceed the {import_bytes_cap}-byte limit.",
                    category="storage",
                )
            return {
                "stage_dir": stage_dir,
                "project_id": self.project_id,
                "manifest": manifest,
                "imported_count": len(imported_entries),
                "checkpoint_ids": [e["id"] for e in imported_entries],
                "physical_bytes": phys,
                "defer_manifest": bool(defer_manifest),
            }
        except BaseException:
            _remove_staging_dir(stage_dir)
            raise

    def discard_staged_project_bundle(self, staged: Optional[dict[str, Any]]) -> None:
        if isinstance(staged, dict) and staged.get("stage_dir"):
            _remove_staging_dir(str(staged["stage_dir"]))

    def _publish_staged_project_bundle_locked(
        self,
        staged: dict[str, Any],
        *,
        record_as_last: bool = True,
    ) -> dict[str, Any]:
        stage_dir = str(staged["stage_dir"])
        defer_manifest = bool(staged.get("defer_manifest"))
        if os.path.exists(self.project_dir):
            _remove_staging_dir(stage_dir)
            raise CheckpointRefusalError(
                "project_already_exists",
                f"Destination checkpoint project {self.project_id} already exists.",
                category="conflict",
            )
        os.rename(stage_dir, self.project_dir)
        _fsync_dir(self.root_dir)
        if not defer_manifest and not is_project_publishing(self.project_id):
            self._sync_index_best_effort_locked(staged["manifest"], record_as_last=record_as_last)
        return {
            "project_id": self.project_id,
            "imported_count": int(staged["imported_count"]),
            "checkpoint_ids": list(staged["checkpoint_ids"]),
            "physical_bytes": int(staged["physical_bytes"]),
        }

    def publish_staged_project_bundle(
        self,
        staged: dict[str, Any],
        *,
        record_as_last: bool = True,
    ) -> dict[str, Any]:
        """Atomically move a staged project bundle into ``self.project_dir`` (no-replace semantics)."""
        with self._lock:
            return self._publish_staged_project_bundle_locked(staged, record_as_last=record_as_last)

    def commit_and_reveal_project(self, *, record_as_last: bool = True) -> None:
        """Commit & reveal a pre-staged v3 project after live workspace swap succeeds (R14-H05, R15-M03, R16-H02).

        Flips the pre-allocated 256-byte ``.activating_project.json`` marker IN-PLACE via ``os.pwrite``
        + ``os.fsync`` and atomically ``os.replace``s ``.staged_manifest_final.json`` over
        ``manifest.json``. NEVER reports success or marks committed in memory unless EITHER the
        committed marker OR clean manifest reached disk durably; raises 503 ``storage_io_error``
        if both fail so the caller rolls back the live workspace!
        """
        act_marker = _activating_project_marker(self.project_dir)
        staged_final = os.path.join(self.project_dir, ".staged_manifest_final.json")
        staged_manifest_path = os.path.join(self.project_dir, ".staged_manifest.json")
        with self._lock:
            # R18-H03 / R19-H01 / R20-H02: ALWAYS require the original identity-matching activating
            # marker with a valid manifest_sha256 (NEVER substitute a recomputed hash when missing!)
            # AND verify every reachable root + child object on disk BEFORE flipping/promoting!
            mk_st, mk_obj = _read_json_file_classified(act_marker)
            if mk_st == "io_error":
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Could not read activation marker for project {self.project_id}; aborting reveal.",
                    status_code=503,
                    category="storage",
                )
            marker_sha256: Optional[str] = (
                mk_obj.get("manifest_sha256")
                if (mk_st == "ok" and isinstance(mk_obj, dict) and isinstance(mk_obj.get("manifest_sha256"), str))
                else None
            )
            if (
                mk_st != "ok"
                or not isinstance(mk_obj, dict)
                or mk_obj.get("project_id") != self.project_id
                or not marker_sha256
                or not _SAFE_SHA256_RE.fullmatch(marker_sha256)
            ):
                raise CheckpointRefusalError(
                    "corrupt_activation_marker",
                    f"Activation marker for project {self.project_id} is missing, malformed, or lacks manifest_sha256.",
                    status_code=503,
                    category="storage",
                )

            live_expected_sha256: Optional[str] = None
            live_clean_candidate: Optional[dict[str, Any]] = None
            cur_mf_st, cur_mf_obj = _read_json_file_classified(self.manifest_path)
            if cur_mf_st == "ok" and isinstance(cur_mf_obj, dict):
                _validate_manifest_pending_flags_strict(cur_mf_obj, label=f"Manifest for project {self.project_id}")
            if cur_mf_st == "ok" and isinstance(cur_mf_obj, dict) and cur_mf_obj.get("activation_pending") is True:
                exp_mf = copy.deepcopy(cur_mf_obj)
                exp_mf.pop("activation_pending", None)
                live_clean_candidate = exp_mf
                live_expected_sha256 = sha256_hex(canonical_json_bytes(exp_mf))

            if live_expected_sha256 is not None and marker_sha256 != live_expected_sha256:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Activation marker digest for project {self.project_id} conflicts with pending manifest.",
                    status_code=503,
                    category="storage",
                )
            expected_proj_sha = marker_sha256
            committed_marker_obj: dict[str, Any] = {
                "manifest_sha256": expected_proj_sha,
                "project_id": self.project_id,
                "state": "committed",
            }

            # R17-H04 / R18-H03 / R19-H01: Validate target clean manifest & ALL referenced objects
            # on disk BEFORE flipping the project marker or replacing manifest.json — NEVER flip or
            # report success when staged_final or referenced objects are absent!
            try:
                has_staged_final = _path_exists_strict(staged_final)
            except OSError:
                has_staged_final = None
            staged_valid = False
            if has_staged_final is True:
                sf_st, sf_obj = _read_json_file_classified(staged_final)
                if sf_st == "io_error":
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not read pre-staged final manifest for imported project {self.project_id}.",
                        status_code=503,
                        category="storage",
                    )
                if sf_st != "ok" or not _validate_staged_manifest_obj(
                    sf_obj,
                    project_id=self.project_id,
                    project_dir=self.project_dir,
                    expected_manifest_sha256=expected_proj_sha,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Pre-staged final manifest for imported project {self.project_id} failed integrity validation.",
                        status_code=503,
                        category="storage",
                    )
                staged_valid = True
            elif has_staged_final is False:
                if cur_mf_st != "ok" or not _validate_staged_manifest_obj(
                    cur_mf_obj,
                    project_id=self.project_id,
                    project_dir=self.project_dir,
                    expected_manifest_sha256=expected_proj_sha,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Pre-staged final manifest for imported project {self.project_id} is missing and current manifest is not a valid clean state.",
                        status_code=503,
                        category="storage",
                    )
            else:
                live_check_obj = live_clean_candidate if live_clean_candidate is not None else cur_mf_obj
                if cur_mf_st != "ok" or not _validate_staged_manifest_obj(
                    live_check_obj,
                    project_id=self.project_id,
                    project_dir=self.project_dir,
                    expected_manifest_sha256=expected_proj_sha,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Live manifest or objects for project {self.project_id} failed validation during indeterminate reveal.",
                        status_code=503,
                        category="storage",
                    )

            marker_committed = False
            try:
                has_marker = _path_exists_strict(act_marker)
            except OSError:
                has_marker = True
            if has_marker:
                if _flip_marker_committed_inplace(act_marker, committed_marker_obj):
                    marker_committed = True
                else:
                    try:
                        _atomic_write_json(act_marker, committed_marker_obj)
                        marker_committed = True
                    except OSError:
                        marker_committed = False

            manifest_clean = False
            if has_staged_final is True and staged_valid:
                try:
                    os.replace(staged_final, self.manifest_path)
                    _fsync_dir(self.project_dir)
                    manifest_clean = True
                except OSError:
                    manifest_clean = False
            elif has_staged_final is False:
                manifest_clean = True

            if not (marker_committed or manifest_clean):
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Could not durably commit imported project {self.project_id} to disk; aborting activation.",
                    status_code=503,
                    category="storage",
                )

            with _STORE_LOCKS_GUARD:
                _COMMITTED_PROJECTS.add(self.project_id)
            if manifest_clean:
                # R20-H03: Remove dependent staged artifacts + _fsync_dir BEFORE unlinking marker!
                staged_cleaned = True
                for stale_s in (staged_manifest_path, staged_final):
                    try:
                        if _path_exists_strict(stale_s):
                            os.unlink(stale_s)
                            _fsync_dir(self.project_dir)
                    except OSError:
                        staged_cleaned = False
                if staged_cleaned:
                    try:
                        if _path_exists_strict(act_marker):
                            os.unlink(act_marker)
                            _fsync_dir(self.project_dir)
                    except OSError:
                        pass
            self.end_project_publication()
            from services.workspace_generation import bump_project_revision
            bump_project_revision(self.project_id)

    def finalize_staged_project_bundle(
        self,
        staged: dict[str, Any],
        *,
        keep_hidden: bool = False,
    ) -> None:
        """Atomically finalize or pre-stage a v3 project bundle on disk (R9-H02..R15-M03).

        - When ``keep_hidden=True`` (3-phase commit before live workspace swap):
          Pre-writes the clean finalized manifest (without ``activation_pending``) to
          ``.staged_manifest_final.json`` so any ENOSPC/storage error fails with 503 BEFORE live
          workspace mutation (R14-H05), while KEEPING ``manifest.json`` pending and
          ``.activating_project.json`` in ``state='activating'`` so an aborted live commit
          followed by rollback failure+restart deterministically removes the aborted project (R15-M03).
          Then ``commit_and_reveal_project()`` performs zero-allocation in-place marker flip +
          ``os.replace`` right after live workspace swap succeeds!
        - When ``keep_hidden=False`` (direct callers): immediately promotes ``manifest.json``,
          clears the marker, and ends project publication.
        """
        staged_manifest_path = os.path.join(self.project_dir, ".staged_manifest.json")
        staged_final_path = os.path.join(self.project_dir, ".staged_manifest_final.json")
        act_marker = _activating_project_marker(self.project_dir)
        with self._lock:
            committed_manifest = copy.deepcopy(staged.get("manifest") or {})
            if os.path.isfile(staged_manifest_path):
                src_st, src_m = _read_json_file_classified(staged_manifest_path)
                if src_st == "io_error":
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not read staged manifest for imported project {self.project_id}.",
                        status_code=503,
                        category="storage",
                    )
                if src_st != "ok" or not isinstance(src_m, dict):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Staged manifest for imported project {self.project_id} is malformed.",
                        status_code=503,
                        category="storage",
                    )
                committed_manifest = src_m
            elif os.path.isfile(self.manifest_path):
                cur_st, cur_m = _read_json_file_classified(self.manifest_path)
                if cur_st == "io_error":
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not read pending manifest for imported project {self.project_id}.",
                        status_code=503,
                        category="storage",
                    )
                if cur_st != "ok" or not isinstance(cur_m, dict):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Pending manifest for imported project {self.project_id} is malformed.",
                        status_code=503,
                        category="storage",
                    )
                committed_manifest = cur_m
            if isinstance(committed_manifest, dict):
                _validate_manifest_pending_flags_strict(committed_manifest, label=f"Staged manifest for project {self.project_id}")
                committed_manifest.pop("activation_pending", None)

            if keep_hidden:
                # R19-H01: NEVER recompute and overwrite the original marker digest from a possibly
                # tampered manifest! Preserve & enforce the original marker's manifest_sha256 + object checks!
                mk_st_p, mk_obj_p = _read_json_file_classified(act_marker)
                if mk_st_p == "io_error":
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not read activation marker for imported project {self.project_id}.",
                        status_code=503,
                        category="storage",
                    )
                if mk_st_p != "ok" or not isinstance(mk_obj_p, dict) or mk_obj_p.get("project_id") != self.project_id:
                    raise CheckpointRefusalError(
                        "corrupt_activation_marker",
                        f"Activation marker for imported project {self.project_id} is missing or malformed.",
                        status_code=503,
                        category="storage",
                    )
                orig_proj_sha = mk_obj_p.get("manifest_sha256")
                if not isinstance(orig_proj_sha, str) or not _SAFE_SHA256_RE.fullmatch(orig_proj_sha):
                    raise CheckpointRefusalError(
                        "corrupt_activation_marker",
                        f"Activation marker for imported project {self.project_id} lacks a valid manifest_sha256 digest.",
                        status_code=503,
                        category="storage",
                    )
                if not _validate_staged_manifest_obj(
                    committed_manifest,
                    project_id=self.project_id,
                    project_dir=self.project_dir,
                    expected_manifest_sha256=orig_proj_sha,
                ):
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Imported project {self.project_id} manifest diverged from its original activation digest or is missing objects.",
                        status_code=503,
                        category="storage",
                    )
                try:
                    _atomic_write_json(staged_final_path, committed_manifest)
                except OSError as exc:
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not durably finalize imported project {self.project_id}: {exc}",
                        status_code=503,
                        category="storage",
                    ) from exc
                # R18-L01: Advance ONLY internal manifest_rev during hidden project staging;
                # peer-visible project_revision advances strictly upon reveal in commit_and_reveal_project().
                from services.workspace_generation import bump_manifest_revision
                bump_manifest_revision(self.project_id)
                return

            mk_st_dp, mk_obj_dp = _read_json_file_classified(act_marker)
            if mk_st_dp == "io_error":
                raise CheckpointRefusalError(
                    "storage_io_error",
                    f"Could not read activation marker for imported project {self.project_id}.",
                    status_code=503,
                    category="storage",
                )
            if (
                mk_st_dp != "ok"
                or not isinstance(mk_obj_dp, dict)
                or mk_obj_dp.get("project_id") != self.project_id
                or not isinstance(mk_obj_dp.get("manifest_sha256"), str)
                or not _SAFE_SHA256_RE.fullmatch(mk_obj_dp["manifest_sha256"])
            ):
                raise CheckpointRefusalError(
                    "corrupt_activation_marker",
                    f"Activation marker for imported project {self.project_id} is missing, malformed, or lacks manifest_sha256.",
                    status_code=503,
                    category="storage",
                )
            expected_direct_proj_sha = mk_obj_dp["manifest_sha256"]
            if not _validate_staged_manifest_obj(
                committed_manifest,
                project_id=self.project_id,
                project_dir=self.project_dir,
                expected_manifest_sha256=expected_direct_proj_sha,
            ):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Imported project {self.project_id} manifest failed integrity validation before finalization.",
                    status_code=503,
                    category="storage",
                )
            direct_proj_sha = expected_direct_proj_sha

            manifest_committed = False
            bumped_rev: Optional[int] = None
            try:
                bumped_rev = self._write_manifest_locked(
                    committed_manifest,
                    exclude_project_marker=True,
                )
                manifest_committed = True
            except OSError:
                manifest_committed = False

            committed_marker_obj = {
                "manifest_sha256": direct_proj_sha,
                "project_id": self.project_id,
                "state": "committed",
            }
            if manifest_committed:
                with _STORE_LOCKS_GUARD:
                    _COMMITTED_PROJECTS.add(self.project_id)
                staged_dp_cleaned = True
                for stale_sp in (staged_manifest_path, staged_final_path):
                    try:
                        if _path_exists_strict(stale_sp):
                            os.unlink(stale_sp)
                            _fsync_dir(self.project_dir)
                    except OSError:
                        staged_dp_cleaned = False
                marker_removed = False
                if staged_dp_cleaned and os.path.isfile(act_marker):
                    try:
                        os.unlink(act_marker)
                        _fsync_dir(self.project_dir)
                        marker_removed = True
                    except OSError:
                        marker_removed = False
                if not marker_removed and os.path.isfile(act_marker):
                    if not _flip_marker_committed_inplace(act_marker, committed_marker_obj):
                        try:
                            _atomic_write_json(act_marker, committed_marker_obj)
                        except OSError:
                            pass
            else:
                try:
                    _atomic_write_json(act_marker, committed_marker_obj)
                except OSError as exc:
                    raise CheckpointRefusalError(
                        "storage_io_error",
                        f"Could not durably finalize imported project {self.project_id}: {exc}",
                        status_code=503,
                        category="storage",
                    ) from exc
                with _STORE_LOCKS_GUARD:
                    _COMMITTED_PROJECTS.add(self.project_id)
            if bumped_rev is None:
                from services.workspace_generation import bump_manifest_revision, bump_project_revision
                bump_manifest_revision(self.project_id)
                bump_project_revision(self.project_id)
            self.end_project_publication()

    def import_project_bundle(
        self,
        *,
        entries: list[dict[str, Any]],
        objects: dict[str, Any],
        thumbnails: Optional[dict[str, Any]] = None,
        limits: Optional[dict[str, Any]] = None,
        record_as_last: bool = True,
    ) -> dict[str, Any]:
        """Validate and atomically import checkpoints + deduplicated objects into a fresh project directory."""
        with self._lock:
            staged = self.stage_import_project_bundle(
                entries=entries,
                objects=objects,
                thumbnails=thumbnails,
                limits=limits,
            )
            try:
                return self._publish_staged_project_bundle_locked(staged, record_as_last=record_as_last)
            except BaseException:
                self.discard_staged_project_bundle(staged)
                raise


def decode_and_hydrate_v3_bundle_sessions(
    entries: list[Any],
    objects: Any,
    *,
    max_expanded_bytes: int = DEFAULT_MAX_EXPANDED_BYTES,
    max_bundle_bytes: int = MAX_SESSION_BUNDLE_BYTES,
) -> list[tuple[str, dict[str, Any]]]:
    """Bounded, SHA-256 verified, slot-hydrated historical checkpoint decoder shared with preflight (R13-M05).

    Enforces:
    - Required ``objects`` table whenever any checkpoint references ``state_ref`` / ``object_refs``.
    - ``MAX_BUNDLE_OBJECTS`` count limit, per-object & aggregate decompression caps, base64 validity,
      and exact SHA-256 verification of EVERY bundle object.
    - Slot-specific ``$ckpt_obj`` hydration (including deduplicated ``read_pools``!) BEFORE validating
      historical session structures.
    Returns a list of ``(checkpoint_id, hydrated_session_dict)`` pairs for historical dependency inspection.
    """
    from services.session_files import validate_read_pool_structures
    from services.sessions_endpoint import validate_session_top_level_types

    if not isinstance(entries, list):
        raise CheckpointRefusalError("corrupt_checkpoint", "Session v3.0 checkpoints.entries must be a list.")

    # Collect every referenced digest and validate entry structure first.
    referenced_digests: set[str] = set()
    inline_sessions: list[tuple[str, dict[str, Any]]] = []
    entry_state_refs: list[tuple[str, str, Any, Any]] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise CheckpointRefusalError("corrupt_checkpoint", f"Session v3.0 checkpoints.entries[{idx}] must be an object.")
        cid = str(entry.get("id") or f"entry_{idx}")
        inline_sess = entry.get("session")
        sref = entry.get("state_ref")
        orefs = entry.get("object_refs")
        if sref is not None:
            if not isinstance(sref, str) or not _SAFE_SHA256_RE.fullmatch(sref):
                raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: invalid state_ref.")
            referenced_digests.add(sref)
            entry_state_refs.append((cid, sref, entry.get("content_digest"), entry.get("summary")))
        elif isinstance(inline_sess, dict):
            inline_sessions.append((cid, inline_sess))
        else:
            raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: missing state_ref.")
        if orefs is not None:
            if not isinstance(orefs, list) or any(not isinstance(r, str) or not _SAFE_SHA256_RE.fullmatch(r) for r in orefs):
                raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: invalid object_refs.")
            referenced_digests.update(orefs)

    if referenced_digests and not isinstance(objects, dict):
        raise CheckpointRefusalError(
            "corrupt_checkpoint",
            "Session v3.0 checkpoints reference deduplicated objects, but the 'objects' table is missing or malformed.",
        )
    if objects is not None and not isinstance(objects, dict):
        raise CheckpointRefusalError("corrupt_checkpoint", "Session v3.0 objects section must be an object.")

    parsed_by_digest: dict[str, Any] = {}
    raw_len_by_digest: dict[str, int] = {}
    aggregate_expanded_cap = max(max_expanded_bytes, max_bundle_bytes * 4)
    total_expanded = 0
    total_compressed = 0

    if isinstance(objects, dict):
        if len(objects) > MAX_BUNDLE_OBJECTS:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Session v3.0 objects count ({len(objects)}) exceeds limit ({MAX_BUNDLE_OBJECTS}).",
            )
        missing_refs = sorted(d for d in referenced_digests if d not in objects)
        if missing_refs:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Historical checkpoint references missing object(s): {missing_refs[:4]!r}",
            )
        for digest, encoded in objects.items():
            if not isinstance(digest, str) or not _SAFE_SHA256_RE.fullmatch(digest):
                raise CheckpointRefusalError("corrupt_checkpoint", f"Invalid v3 object digest key: {digest!r}")
            if not isinstance(encoded, str) or not encoded.strip():
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Historical checkpoint object {digest[:12]}: expected base64 string.",
                )
            try:
                gz_bytes = base64.b64decode(encoded, validate=True)
            except Exception as exc:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Historical checkpoint object {digest[:12]} base64 decode failed: {exc}",
                ) from exc
            total_compressed += len(gz_bytes)
            if total_compressed > max_bundle_bytes:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Historical checkpoint objects exceed maximum bundle size ({max_bundle_bytes} bytes).",
                )
            per_obj_cap = min(
                max_expanded_bytes + _DEDUP_WRAPPER_ALLOWANCE_BYTES,
                max(0, aggregate_expanded_cap - total_expanded),
            )
            raw = _decompress_gzip_bounded(gz_bytes, per_obj_cap, digest)
            total_expanded += len(raw)
            if total_expanded > aggregate_expanded_cap:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    "Aggregate historical object decompression exceeds size budget.",
                )
            if sha256_hex(raw) != digest:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Historical checkpoint object {digest[:12]} failed SHA-256 digest verification.",
                )
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Historical checkpoint object {digest[:12]} is not valid JSON: {exc}",
                ) from exc
            parsed_by_digest[digest] = parsed
            raw_len_by_digest[digest] = len(raw)

    hydrated_sessions: list[tuple[str, dict[str, Any]]] = []
    for cid, inline_sess in inline_sessions:
        type_err = validate_session_top_level_types(inline_sess)
        if type_err:
            raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: {type_err}")
        rp_err = validate_read_pool_structures(inline_sess)
        if rp_err:
            raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: {rp_err}")
        hydrated_sessions.append((cid, inline_sess))

    seen_hydrated: dict[str, tuple[dict[str, Any], str, str]] = {}
    cumulative_hydrated = 0
    for cid, sref, declared_digest, raw_summary in entry_state_refs:
        if sref in seen_hydrated:
            cached_sess, cached_digest, cached_cap_mode = seen_hydrated[sref]
            # R14-M04 & R14-H11: Validate per-entry content_digest & summary capture_mode even on deduplicated entries!
            if declared_digest is not None and (not isinstance(declared_digest, str) or str(declared_digest) != cached_digest):
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Historical checkpoint {cid} record digest does not match payload digest.",
                )
            from services.checkpoint_schema import VALID_CAPTURE_MODES as _VCM2
            if isinstance(raw_summary, dict) and raw_summary.get("capture_mode") is not None:
                raw_m_cap = raw_summary.get("capture_mode")
                if not isinstance(raw_m_cap, str) or raw_m_cap not in _VCM2 or raw_m_cap != cached_cap_mode:
                    raise CheckpointRefusalError(
                        "corrupt_checkpoint",
                        f"Historical checkpoint {cid} summary capture_mode ({raw_m_cap!r}) conflicts with payload capture_mode ({cached_cap_mode!r}).",
                    )
            hydrated_sessions.append((cid, cached_sess))
            continue
        skeleton = parsed_by_digest.get(sref)
        if not isinstance(skeleton, dict):
            raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: state_ref object is not a dict.")
        sub_refs: set[str] = {sref}
        ordered_slot_refs = _collect_object_refs(skeleton, sub_refs)
        missing_sub = sorted(d for d in sub_refs if d not in parsed_by_digest)
        if missing_sub:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Historical checkpoint {cid} references missing slot object(s): {missing_sub[:4]!r}",
            )
        est_bytes = raw_len_by_digest[sref] + sum(raw_len_by_digest[d] for d in ordered_slot_refs)
        if est_bytes > max_expanded_bytes + _DEDUP_WRAPPER_ALLOWANCE_BYTES:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Historical checkpoint {cid} exceeds expanded size budget ({max_expanded_bytes} bytes).",
            )
        cumulative_hydrated += est_bytes
        if cumulative_hydrated > aggregate_expanded_cap:
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                "Hydrated historical checkpoints exceed aggregate expanded size budget.",
            )
        payload = _hydrate_dedup_objects(skeleton, lambda d: copy.deepcopy(parsed_by_digest[d]))
        if not isinstance(payload, dict) or payload.get("schema") != CHECKPOINT_PAYLOAD_SCHEMA:
            raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: invalid payload schema.")
        expected_digest = payload.get("content_digest")
        if not expected_digest or compute_payload_content_digest(payload) != expected_digest:
            raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: payload content_digest mismatch.")
        if declared_digest is not None and (not isinstance(declared_digest, str) or str(declared_digest) != str(expected_digest)):
            raise CheckpointRefusalError(
                "corrupt_checkpoint",
                f"Historical checkpoint {cid} record digest does not match payload digest.",
            )
        from services.checkpoint_schema import VALID_CAPTURE_MODES as _VCM3
        raw_cap = payload.get("capture_mode")
        if raw_cap is not None and (not isinstance(raw_cap, str) or raw_cap not in _VCM3):
            raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: invalid capture_mode {raw_cap!r}.")
        cap_mode = str(raw_cap or "headless")
        if isinstance(raw_summary, dict) and raw_summary.get("capture_mode") is not None:
            raw_m_cap = raw_summary.get("capture_mode")
            if not isinstance(raw_m_cap, str) or raw_m_cap not in _VCM3 or raw_m_cap != cap_mode:
                raise CheckpointRefusalError(
                    "corrupt_checkpoint",
                    f"Historical checkpoint {cid} summary capture_mode ({raw_m_cap!r}) conflicts with payload capture_mode ({cap_mode!r}).",
                )
        hist_sess = payload.get("session")
        if not isinstance(hist_sess, dict):
            raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: missing session object.")
        type_err = validate_session_top_level_types(hist_sess)
        if type_err:
            raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: {type_err}")
        rp_err = validate_read_pool_structures(hist_sess)
        if rp_err:
            raise CheckpointRefusalError("corrupt_checkpoint", f"Historical checkpoint {cid}: {rp_err}")
        seen_hydrated[sref] = (hist_sess, str(expected_digest), cap_mode)
        hydrated_sessions.append((cid, hist_sess))

    return hydrated_sessions
