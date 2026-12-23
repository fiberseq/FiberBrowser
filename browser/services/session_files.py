"""Locate a saved session's input files on another computer.

Sessions store absolute paths. When a session is opened elsewhere, those
paths rarely exist, so restore first checks every referenced local file and
lets the user relink missing ones: locating one file infers the folder
change for the rest, and a folder search matches the remaining basenames.
Each saved file also carries a small fingerprint (size + hash of the first
MiB) so a relinked candidate can be confirmed as the same file.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
import time
from typing import Iterable, Optional

from plugins.packs import pack_rebuilds_reference, restorer_for
from utils.validation import is_url

FINGERPRINT_HEAD_BYTES = 1 << 20
FINGERPRINT_TAIL_BYTES = 1 << 20
FULL_HASH_MAX_BYTES = 32 << 20
SEARCH_MAX_ENTRIES = 200_000
SEARCH_MAX_DEPTH = 8
SEARCH_MAX_SECONDS = 15.0

_REMOTE_PREFIXES = ("s3://", "gs://", "http://", "https://", "ftp://", "motif://", "ssh://")


def _is_local_path(path) -> bool:
    return (
        isinstance(path, str)
        and bool(path.strip())
        and not path.startswith(_REMOTE_PREFIXES)
        and not is_url(path)
    )


def _path_parts(path: str) -> list[str]:
    # Sessions can move between macOS/Linux and Windows.
    return [part for part in re.split(r"[\\/]+", path) if part]


def _basename(path: str) -> str:
    parts = _path_parts(path)
    return parts[-1] if parts else path


def derived_bundle_paths(dataset: dict) -> list[str]:
    """The `.fiberlayers` bundles a saved dataset had attached (its derived layers' sources)."""
    paths: list[str] = []
    if not isinstance(dataset, dict):
        return paths
    derived_layers = dataset.get("derived_layers")
    if not isinstance(derived_layers, dict):
        return paths
    for meta in derived_layers.values():
        if not isinstance(meta, dict) or meta.get("kind") == "state-rules":
            continue   # state-rule layers live in a cache folder: running the rules again rebuilds them
        raw_bp = meta.get("bundle_paths")
        candidates = raw_bp if isinstance(raw_bp, list) else [meta.get("bundle_path")]
        for path in candidates:
            if isinstance(path, str) and path and path not in paths:
                paths.append(path)
    return paths


def _unwrap_active_session(session: dict) -> dict:
    """For v3.0 session envelopes carrying checkpoints, return the active session core."""
    if isinstance(session, dict) and session.get("version") == "3.0" and isinstance(session.get("active"), dict):
        return session["active"]
    return session


def session_file_refs(session: dict) -> list[dict]:
    """Every local file a session restore would open, with a display label."""
    return _session_refs(_unwrap_active_session(session), _is_local_path)


def session_remote_refs(session: dict) -> list[dict]:
    """Every cluster file (``ssh://`` reference) a session restore would open."""
    from services.remote_sources import is_source_ref
    return _session_refs(_unwrap_active_session(session), is_source_ref)


def effective_standalone_gtf_path(session: dict) -> Optional[str]:
    """Return standalone ``gtf.path`` only when ``reference.pairs`` does not own references/annotations.

    Shared by dependency inventory (``_session_refs``) and reconstruction
    (``restore_session_into_state``) so both apply the exact same source-selection rule (R9-H10).
    """
    reference = session.get("reference") if isinstance(session.get("reference"), dict) else {}
    pairs = reference.get("pairs") if isinstance(reference.get("pairs"), list) else []
    if pairs:
        return None
    gtf_obj = session.get("gtf") if isinstance(session.get("gtf"), dict) else {}
    gtf_path = gtf_obj.get("path")
    if isinstance(gtf_path, str) and gtf_path.strip():
        return gtf_path
    return None


def resolve_read_pool_payload(
    dataset_data: dict,
    read_pools_section: Optional[dict] = None,
) -> Optional[dict]:
    """Canonical pop-out pool-payload lookup shared by inventory and reconstruction (R9-H10)."""
    meta = dataset_data.get("read_pool")
    if not isinstance(meta, dict):
        return None
    digest = str(meta.get("membership_digest") or "")
    pool_ref = str(meta.get("pool_ref") or "")
    pool_payload = None
    if isinstance(read_pools_section, dict):
        if pool_ref and isinstance(read_pools_section.get(pool_ref), dict):
            pool_payload = read_pools_section[pool_ref]
        elif digest and isinstance(read_pools_section.get(digest), dict):
            pool_payload = read_pools_section[digest]
        else:
            legacy_id = str(meta.get("id") or meta.get("pool_id") or "")
            if legacy_id and isinstance(read_pools_section.get(legacy_id), dict):
                pool_payload = read_pools_section[legacy_id]
    if pool_payload is None and isinstance(dataset_data.get("read_pool_payload"), dict):
        pool_payload = dataset_data["read_pool_payload"]
    return pool_payload


def validate_read_pool_structures(session: dict) -> Optional[str]:
    """Validate structural types of read_pool / read_pool_payload / read_pools source_paths (R10-M02)."""
    if not isinstance(session, dict):
        return "Session must be an object."
    raw_pools_map = session.get("read_pools")
    if raw_pools_map is not None:
        if not isinstance(raw_pools_map, dict):
            return "Session 'read_pools' must be an object."
        for pid, entry in raw_pools_map.items():
            if not isinstance(entry, dict):
                return f"Session read_pools[{pid!r}] must be an object."
            if "source_paths" in entry and entry["source_paths"] is not None:
                sp = entry["source_paths"]
                if not isinstance(sp, list) or any(not isinstance(p, str) or not p.strip() for p in sp):
                    return f"Session read_pools[{pid!r}].source_paths must be a list of non-empty strings."
    raw_datasets = session.get("datasets")
    if isinstance(raw_datasets, list):
        for idx, ds in enumerate(raw_datasets):
            if not isinstance(ds, dict):
                continue
            for field in ("read_pool", "read_pool_payload"):
                val = ds.get(field)
                if val is None:
                    continue
                if not isinstance(val, dict):
                    return f"Dataset[{idx}].{field} must be an object."
                if "source_paths" in val and val["source_paths"] is not None:
                    sp = val["source_paths"]
                    if not isinstance(sp, list) or any(not isinstance(p, str) or not p.strip() for p in sp):
                        return f"Dataset[{idx}].{field}.source_paths must be a list of non-empty strings."
    return None


def resolve_read_pool_source_paths(
    dataset_data: dict,
    read_pools_section: Optional[dict] = None,
) -> list[str]:
    """Canonical source BAM paths for a read-pool dataset, matching ``restore_read_pool_dataset``."""
    meta = dataset_data.get("read_pool")
    if not isinstance(meta, dict):
        return []
    pool_payload = resolve_read_pool_payload(dataset_data, read_pools_section)
    raw = (
        (pool_payload.get("source_paths") if isinstance(pool_payload, dict) else None)
        or meta.get("source_paths")
        or []
    )
    if not isinstance(raw, list):
        return []
    return [str(p) for p in raw if isinstance(p, str) and p.strip()]


def _session_refs(session: dict, keep) -> list[dict]:
    refs: list[dict] = []
    by_path: dict[str, dict] = {}

    def add(kind: str, label: Optional[str], path) -> None:
        if not keep(path):
            return
        existing = by_path.get(path)
        if existing is not None:
            # R20-H09: Aggregate all dependency roles per path and enforce the strongest
            # identity requirement — a later "reference" role MUST NEVER be shadowed by an
            # earlier non-reference role such as "track" or "dataset"!
            if kind == "reference" and existing.get("kind") != "reference":
                existing["kind"] = "reference"
                if label:
                    existing["label"] = label
            return
        entry = {"kind": kind, "label": label or _basename(path), "path": path}
        by_path[path] = entry
        refs.append(entry)

    raw_pools_map = session.get("read_pools") if isinstance(session.get("read_pools"), dict) else {}
    raw_datasets = session.get("datasets")
    for dataset in (raw_datasets if isinstance(raw_datasets, list) else []):
        if not isinstance(dataset, dict):
            continue
        lifted = dataset.get("data_type") == "bam_livelift" or bool(dataset.get("live_lift"))
        pool = dataset.get("read_pool")
        if isinstance(pool, dict):
            # A cluster pop-out's materialized BAM is private scratch; relink and fingerprint
            # the exact canonical source BAMs that restore_read_pool_dataset will open (R9-H10).
            for path in resolve_read_pool_source_paths(dataset, raw_pools_map):
                add("dataset", f"{dataset.get('label') or dataset.get('id')} (source)", path)
            continue
        if not lifted and (dataset.get("pack") or restorer_for(dataset) is not None):
            # A plugin pack's dataset: rebuilt from its source dataset (listed itself) on import,
            # or skipped by a build without that pack; its built files need no relinking.
            continue
        raw_paths = dataset.get("paths")
        for path in (raw_paths if isinstance(raw_paths, list) else []):
            add("dataset", dataset.get("label") or dataset.get("id"), path)
        if lifted:
            # A built-in restorer still opens real inputs; unlike derived
            # plugin datasets these need fingerprints and file relinking.
            spec = dataset.get("live_lift") if isinstance(dataset.get("live_lift"), dict) else {}
            add("lift map", dataset.get("label"), spec.get("manifest"))
            add("reference", "Live lift source FASTA", spec.get("source_fasta"))
        for path in derived_bundle_paths(dataset):
            add("derived layers", dataset.get("label") or dataset.get("id"), path)
        comp = dataset.get("companion_layers")
        if isinstance(comp, dict):
            for group in comp.values():
                items = [group] if isinstance(group, str) else (group if isinstance(group, list) else [])
                for path in items:
                    add("companion layers", dataset.get("label") or dataset.get("id"), path)
    for overlay in (session.get("overlays") if isinstance(session.get("overlays"), list) else []):
        if isinstance(overlay, dict):
            add("overlay", overlay.get("label"), overlay.get("path"))
    for track in (session.get("orthogonal_tracks") if isinstance(session.get("orthogonal_tracks"), list) else []):
        if isinstance(track, dict):
            add("track", track.get("label"), track.get("path"))

    reference = session.get("reference") if isinstance(session.get("reference"), dict) else {}
    pairs = reference.get("pairs") if isinstance(reference.get("pairs"), list) else []
    for pair in pairs:
        if isinstance(pair, dict):
            add("reference", pair.get("label"), pair.get("fasta"))
            add("annotation", pair.get("label"), pair.get("annotation"))
    if not pairs:
        # With reference pairs, load_reference_pairs replaces gtf_data/gtf_path completely.
        add("reference", "FASTA", reference.get("fasta_path"))
    standalone_gtf = effective_standalone_gtf_path(session)
    if standalone_gtf:
        add("annotation", "Gene annotation", standalone_gtf)

    for path in (reference.get("plasmids") if isinstance(reference.get("plasmids"), list) else []):
        add("reference", "Plasmid map", path)
    for link in (reference.get("plasmid_links") if isinstance(reference.get("plasmid_links"), list) else []):
        if isinstance(link, dict):
            add("reference", "Plasmid link map", link.get("map_path"))
            lpaths = link.get("paths")
            for p in (lpaths if isinstance(lpaths, list) else []):
                add("dataset", "Plasmid link dataset", p)

    # Datasets on another assembly with a FASTA/annotation of their own (services/panel_genomes.py).
    pg_obj = session.get("panel_genomes") if isinstance(session.get("panel_genomes"), dict) else {}
    pg_ctxs = pg_obj.get("contexts") if isinstance(pg_obj.get("contexts"), dict) else {}
    for key, source in pg_ctxs.items():
        if pack_rebuilds_reference("panel_genome", str(key), source):
            continue  # a plugin pack's own reference (rebuilt with its dataset)
        if isinstance(source, dict):
            label = str(key).split(":", 1)[-1]
            add("reference", f"{label} FASTA (own panel)", source.get("fasta_path"))
            add("annotation", f"{label} annotation (own panel)", source.get("gtf_path"))

    ann_obj = session.get("annotations") if isinstance(session.get("annotations"), dict) else {}
    for annotation in (ann_obj.get("files") if isinstance(ann_obj.get("files"), list) else []):
        if isinstance(annotation, dict):
            add("annotation", annotation.get("label"), annotation.get("path"))

    contact_map = session.get("contact_map") if isinstance(session.get("contact_map"), dict) else {}
    add("contact_map", "Contact map", contact_map.get("cool_file"))
    add("contact_map", "Contact map footprints", contact_map.get("bigbed_file"))

    # The meta-locus pool's BED (features/metaLocus: frontend.metaLocus.bed_path), reopened on restore.
    frontend = session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
    meta = frontend.get("metaLocus") if isinstance(frontend.get("metaLocus"), dict) else {}
    add("meta-locus", meta.get("name") or "Meta-locus BED", meta.get("bed_path"))

    # Saved pop-out tree nodes (including closed/greyed nodes) reference their native source BAMs.
    popout_tree = session.get("popout_tree") if isinstance(session.get("popout_tree"), dict) else {}
    tree_nodes = popout_tree.get("nodes") if isinstance(popout_tree.get("nodes"), dict) else {}
    for node in tree_nodes.values():
        if not isinstance(node, dict):
            continue
        label = node.get("custom_name") or node.get("label") or node.get("id")
        for path in node.get("source_paths", []) or []:
            add("dataset", f"{label} (pop-out tree source)", path)
    return refs


_FINGERPRINT_CACHE_MIN_BYTES = 64 * 1024
_FINGERPRINT_CACHE_MAX = 512
_FINGERPRINT_CACHE_LOCK = threading.Lock()
_BASIC_FP_CACHE: dict[tuple[int, int, int, int, int], dict] = {}
_STRONG_FP_CACHE: dict[tuple[int, int, int, int, int], dict] = {}
_INDEX_SHA_CACHE: dict[tuple[int, int, int, int, int], str] = {}


def _stat_cache_key(st: os.stat_result) -> tuple[int, int, int, int, int]:
    ctime_ns = getattr(st, "st_ctime_ns", int(st.st_ctime * 1e9))
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, ctime_ns)


def _cache_put(cache: dict, key: tuple, value) -> None:
    with _FINGERPRINT_CACHE_LOCK:
        if len(cache) >= _FINGERPRINT_CACHE_MAX:
            cache.pop(next(iter(cache)), None)
        cache[key] = value


def file_fingerprint(path: str) -> Optional[dict]:
    from services.lab.paths import open_read
    try:
        # A lab server: only inside its data roots, hashed from the checked descriptor.
        for _attempt in range(2):
            with open_read(path) as handle:
                st_before = os.fstat(handle.fileno())
                size = st_before.st_size
                stat_key = _stat_cache_key(st_before)
                if size >= _FINGERPRINT_CACHE_MIN_BYTES:
                    with _FINGERPRINT_CACHE_LOCK:
                        cached = _BASIC_FP_CACHE.get(stat_key)
                    if cached is not None:
                        return dict(cached)
                digest = hashlib.sha256()
                digest.update(handle.read(FINGERPRINT_HEAD_BYTES))
                st_after = os.fstat(handle.fileno())
                if _stat_cache_key(st_after) != stat_key:
                    continue
                result = {"size": size, "head_sha256": digest.hexdigest()}
                if size >= _FINGERPRINT_CACHE_MIN_BYTES:
                    _cache_put(_BASIC_FP_CACHE, stat_key, result)
                return dict(result)
        return None
    except OSError:  # PathDenied is a PermissionError
        return None


def session_file_fingerprints(session: dict) -> dict:
    """Fingerprints for the session's local files that exist right now."""
    fingerprints = {}
    for ref in session_file_refs(session):
        if os.path.isfile(ref["path"]):
            fingerprint = file_fingerprint(ref["path"])
            if fingerprint:
                fingerprints[ref["path"]] = fingerprint
    return fingerprints


class UnstableFileError(OSError):
    """Raised when a required dependency file changes concurrently or cannot be stably hashed."""


def strong_file_fingerprint(
    path: str,
    *,
    raise_on_unstable: bool = False,
    index_scheme: str = "v2",
    require_full_hash: bool = False,
) -> Optional[dict]:
    """Stronger content identity for exact checkpoints (size + head/tail hashes + index hash + full hash).

    Uses a checked ``open_read()`` descriptor before any cache lookup and verifies
    ``(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)`` stability before and after
    reading both the body and any companion index so preserved-mtime rewrites or
    concurrent modifications can never produce a stale or torn fingerprint.
    When ``require_full_hash=True`` (used for all reference FASTA dependencies, R17-H07),
    streams the complete file body into ``full_sha256`` even above ``FULL_HASH_MAX_BYTES``.
    When ``index_scheme="v1"``, reads ONLY the first existing legacy Phase 1 companion
    (``.bai`` -> ``.csi`` -> ``.fai``) without touching unused companions (R8-M03).
    When ``index_scheme="none"``, hashes only the primary file body.
    When ``raise_on_unstable=True``, raises :class:`UnstableFileError` instead of
    silently returning ``None`` if a readable file or discovered companion index
    mutates concurrently or becomes unreadable mid-hash.
    """
    from services.lab.paths import PathDenied, open_read
    try:
        for _attempt in range(2):
            with open_read(path) as handle:
                st_before = os.fstat(handle.fileno())
                size = st_before.st_size
                stat_key = _stat_cache_key(st_before)
                want_full = bool(require_full_hash or size <= FULL_HASH_MAX_BYTES)
                body_fp: Optional[dict] = None
                if size >= _FINGERPRINT_CACHE_MIN_BYTES:
                    with _FINGERPRINT_CACHE_LOCK:
                        cached = _STRONG_FP_CACHE.get((stat_key, True))
                        if cached is None and not want_full:
                            cached = _STRONG_FP_CACHE.get((stat_key, False))
                    if cached is not None and (not want_full or "full_sha256" in cached):
                        body_fp = dict(cached)
                if body_fp is None:
                    head = handle.read(FINGERPRINT_HEAD_BYTES)
                    head_sha256 = hashlib.sha256(head).hexdigest()
                    full_sha256: Optional[str] = None
                    if want_full:
                        full = hashlib.sha256(head)
                        while True:
                            chunk = handle.read(1 << 20)
                            if not chunk:
                                break
                            full.update(chunk)
                        full_sha256 = full.hexdigest()
                    if size <= FINGERPRINT_TAIL_BYTES:
                        tail_sha256 = head_sha256
                    else:
                        handle.seek(max(0, size - FINGERPRINT_TAIL_BYTES))
                        tail_sha256 = hashlib.sha256(handle.read(FINGERPRINT_TAIL_BYTES)).hexdigest()
                    st_after = os.fstat(handle.fileno())
                    if _stat_cache_key(st_after) != stat_key:
                        continue
                    body_fp = {
                        "size": size,
                        "head_sha256": head_sha256,
                        "tail_sha256": tail_sha256,
                    }
                    if full_sha256 is not None:
                        body_fp["full_sha256"] = full_sha256
                    if size >= _FINGERPRINT_CACHE_MIN_BYTES:
                        _cache_put(_STRONG_FP_CACHE, (stat_key, full_sha256 is not None), dict(body_fp))

                if index_scheme == "none":
                    if _stat_cache_key(os.fstat(handle.fileno())) != stat_key:
                        continue
                    return dict(body_fp)

                if index_scheme == "v1":
                    legacy_has_idx, legacy_idx_sha = _legacy_v1_index_fingerprint(path)
                    if _stat_cache_key(os.fstat(handle.fileno())) != stat_key:
                        continue
                    out = dict(body_fp)
                    out["has_index"] = legacy_has_idx
                    if legacy_idx_sha is not None:
                        out["index_sha256"] = legacy_idx_sha
                    return out

                def _companion_index_candidates(target: str) -> list[tuple[str, str]]:
                    low = target.lower()
                    if low.endswith(".bam"):
                        stem = os.path.splitext(target)[0]
                        # Complete htslib/pysam selection order (services/bam_handles.py & services/lab/paths.py)
                        return [
                            (".csi", target + ".csi"),
                            ("stem.csi", stem + ".csi"),
                            (".bai", target + ".bai"),
                            ("stem.bai", stem + ".bai"),
                        ]
                    if low.endswith(".cram"):
                        stem = os.path.splitext(target)[0]
                        return [
                            (".crai", target + ".crai"),
                            ("stem.crai", stem + ".crai"),
                        ]
                    if low.endswith((".fa", ".fasta", ".fna", ".fa.gz", ".fasta.gz", ".fna.gz", ".bgz")):
                        return [
                            (".fai", target + ".fai"),
                            (".gzi", target + ".gzi"),
                            (".csi", target + ".csi"),
                            (".tbi", target + ".tbi"),
                        ]
                    return [
                        (".csi", target + ".csi"),
                        (".bai", target + ".bai"),
                        (".fai", target + ".fai"),
                        (".tbi", target + ".tbi"),
                    ]

                found_indexes: list[tuple[str, str]] = []
                index_unstable = False
                for idx_key, idx_path in _companion_index_candidates(path):
                    try:
                        for _idx_try in range(2):
                            with open_read(idx_path) as idx_handle:
                                ist_before = os.fstat(idx_handle.fileno())
                                ikey = _stat_cache_key(ist_before)
                                idx_cached: Optional[str] = None
                                if ist_before.st_size >= _FINGERPRINT_CACHE_MIN_BYTES:
                                    with _FINGERPRINT_CACHE_LOCK:
                                        idx_cached = _INDEX_SHA_CACHE.get(ikey)
                                if idx_cached is not None:
                                    found_indexes.append((idx_key, idx_cached))
                                    break
                                idx_hash = hashlib.sha256()
                                while True:
                                    chunk = idx_handle.read(1 << 20)
                                    if not chunk:
                                        break
                                    idx_hash.update(chunk)
                                ist_after = os.fstat(idx_handle.fileno())
                                if _stat_cache_key(ist_after) != ikey:
                                    continue
                                idx_hex = idx_hash.hexdigest()
                                if ist_before.st_size >= _FINGERPRINT_CACHE_MIN_BYTES:
                                    _cache_put(_INDEX_SHA_CACHE, ikey, idx_hex)
                                found_indexes.append((idx_key, idx_hex))
                                break
                        else:
                            index_unstable = True
                            break
                    except FileNotFoundError:
                        continue
                    except PathDenied:
                        if raise_on_unstable:
                            raise UnstableFileError(f"Companion index access denied: {idx_path}")
                        return None
                    except OSError as exc:
                        if raise_on_unstable:
                            raise UnstableFileError(f"Companion index unreadable while fingerprinting: {idx_path}: {exc}") from exc
                        index_unstable = True
                        break
                if index_unstable:
                    continue
                # Verify body descriptor remained stable across companion index hashing too.
                if _stat_cache_key(os.fstat(handle.fileno())) != stat_key:
                    continue
                out = dict(body_fp)
                out["index_scheme"] = "v2"
                out["has_index"] = bool(found_indexes)
                if found_indexes:
                    out["index_sha256"] = found_indexes[0][1]
                    out["companion_indexes"] = {k: h for k, h in found_indexes}
                return out
        if raise_on_unstable:
            raise UnstableFileError(f"Dependency file changed while fingerprinting: {path}")
        return None
    except PathDenied:
        return None
    except UnstableFileError:
        raise
    except FileNotFoundError:
        return None
    except OSError as exc:
        if raise_on_unstable:
            raise UnstableFileError(f"Could not read dependency file for fingerprinting: {path}: {exc}") from exc
        return None


def _legacy_v1_index_fingerprint(path: str) -> tuple[bool, Optional[str]]:
    """Phase 1 companion-index selection order: first existing appended ``.bai``, ``.csi``, or ``.fai``."""
    from services.lab.paths import PathDenied, open_read
    for suffix in (".bai", ".csi", ".fai"):
        idx_path = path + suffix
        try:
            for _idx_try in range(2):
                with open_read(idx_path) as idx_handle:
                    ist_before = os.fstat(idx_handle.fileno())
                    ikey = _stat_cache_key(ist_before)
                    idx_cached: Optional[str] = None
                    if ist_before.st_size >= _FINGERPRINT_CACHE_MIN_BYTES:
                        with _FINGERPRINT_CACHE_LOCK:
                            idx_cached = _INDEX_SHA_CACHE.get(ikey)
                    if idx_cached is not None:
                        return True, idx_cached
                    idx_hash = hashlib.sha256()
                    while True:
                        chunk = idx_handle.read(1 << 20)
                        if not chunk:
                            break
                        idx_hash.update(chunk)
                    ist_after = os.fstat(idx_handle.fileno())
                    if _stat_cache_key(ist_after) != ikey:
                        continue
                    idx_hex = idx_hash.hexdigest()
                    if ist_before.st_size >= _FINGERPRINT_CACHE_MIN_BYTES:
                        _cache_put(_INDEX_SHA_CACHE, ikey, idx_hex)
                    return True, idx_hex
            raise UnstableFileError(f"Companion index changed while fingerprinting: {idx_path}")
        except FileNotFoundError:
            continue
        except PathDenied as exc:
            raise UnstableFileError(f"Companion index access denied: {idx_path}") from exc
        except OSError as exc:
            raise UnstableFileError(f"Companion index unreadable while fingerprinting: {idx_path}: {exc}") from exc
    return False, None


def session_strong_fingerprints(session: dict, *, strict: bool = True) -> dict:
    """Strong content fingerprints for every local file a checkpoint depends on.

    When ``strict=True``, raises :class:`UnstableFileError` if any local dependency
    changes concurrently or cannot be stably hashed so checkpoints never silently
    omit integrity coverage. Reference FASTA files always compute full-body
    ``full_sha256`` regardless of file size (R17-H07).
    """
    fingerprints = {}
    for ref in session_file_refs(session):
        p = ref["path"]
        require_full = ref.get("kind") == "reference"
        fp = strong_file_fingerprint(p, raise_on_unstable=strict, require_full_hash=require_full)
        if fp is None:
            if strict:
                raise UnstableFileError(f"Required dependency file is missing or unreadable: {p}")
            continue
        fingerprints[p] = fp
    return fingerprints


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _is_sha256_hex(val) -> bool:
    return isinstance(val, str) and len(val) == 64 and all(c in _HEX_CHARS for c in val)


def _main_sequence_digest_covered_paths(session: Any) -> set[str]:
    """Return the exact set of main-reference FASTA paths covered by ``session['reference']['sequence_digest']`` (R19-H08)."""
    if not isinstance(session, dict):
        return set()
    ref_blk = session.get("reference")
    if not isinstance(ref_blk, dict) or not _is_sha256_hex(ref_blk.get("sequence_digest")):
        return set()
    pairs = ref_blk.get("pairs")
    if isinstance(pairs, list) and pairs:
        return {
            str(p["fasta"])
            for p in pairs
            if isinstance(p, dict) and isinstance(p.get("fasta"), str) and p["fasta"]
        }
    fasta_p = ref_blk.get("fasta_path")
    return {str(fasta_p)} if isinstance(fasta_p, str) and fasta_p else set()


def _validate_single_strong_fingerprint(
    fp,
    path: str,
    *,
    require_full_hash: bool = False,
    allow_legacy_digest_fallback: bool = False,
) -> Optional[str]:
    """Validate a single strong_fingerprints entry strictly against Phase 1 or Phase 2 schema (R8-H15, R9-H10, R17-H07, R19-H08)."""
    if not isinstance(fp, dict) or not fp:
        return f"Malformed or empty strong fingerprint for '{path}'"
    size = fp.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return f"Malformed strong fingerprint size for '{path}'"
    if not _is_sha256_hex(fp.get("head_sha256")):
        return f"Malformed strong fingerprint head_sha256 for '{path}'"
    if not _is_sha256_hex(fp.get("tail_sha256")):
        return f"Malformed strong fingerprint tail_sha256 for '{path}'"
    scheme = fp.get("index_scheme")
    if scheme is not None and scheme not in ("v1", "v2"):
        return f"Unsupported strong fingerprint index_scheme {scheme!r} for '{path}'"
    # Both Phase 1 and Phase 2 ALWAYS emit full_sha256 for files <= FULL_HASH_MAX_BYTES (32 MiB) (R9-H10).
    # Reference entries ALWAYS require full_sha256 unless this exact path is covered by a verified
    # legacy (v1/pre-v2) main-reference sequence_digest (never for unrelated panel FASTAs, R19-H08!).
    if size <= FULL_HASH_MAX_BYTES or (require_full_hash and (scheme == "v2" or not allow_legacy_digest_fallback)):
        if not _is_sha256_hex(fp.get("full_sha256")):
            return f"Strong fingerprint missing required full_sha256 for '{path}'"
    elif "full_sha256" in fp and fp["full_sha256"] is not None and not _is_sha256_hex(fp["full_sha256"]):
        return f"Malformed strong fingerprint full_sha256 for '{path}'"
    # Both Phase 1 and Phase 2 ALWAYS emit boolean has_index (refuse stripped/downgraded entries) (R9-H10).
    if not isinstance(fp.get("has_index"), bool):
        return f"Strong fingerprint missing required boolean has_index for '{path}'"
    if "index_sha256" in fp and fp["index_sha256"] is not None and not _is_sha256_hex(fp["index_sha256"]):
        return f"Malformed strong fingerprint index_sha256 for '{path}'"
    if scheme == "v2":
        if fp["has_index"]:
            if not _is_sha256_hex(fp.get("index_sha256")):
                return f"v2 strong fingerprint missing index_sha256 for '{path}'"
            comp_idx = fp.get("companion_indexes")
            if (
                not isinstance(comp_idx, dict)
                or not comp_idx
                or any(not isinstance(k, str) or not k or not _is_sha256_hex(v) for k, v in comp_idx.items())
            ):
                return f"v2 strong fingerprint missing valid companion_indexes for '{path}'"
        elif "companion_indexes" in fp and fp["companion_indexes"] is not None:
            comp_idx = fp["companion_indexes"]
            if not isinstance(comp_idx, dict) or len(comp_idx) > 0:
                return f"v2 strong fingerprint with has_index=False has unexpected companion_indexes for '{path}'"
    elif fp["has_index"]:
        if not _is_sha256_hex(fp.get("index_sha256")):
            return f"Legacy strong fingerprint with has_index=True missing index_sha256 for '{path}'"
    return None


def validate_strong_fingerprints_block(
    session: dict,
    strong_fingerprints,
    *,
    require_complete: bool = True,
) -> list[str]:
    """Validate structure and dependency coverage of a checkpoint's ``strong_fingerprints`` block (R8-H15, R17-H07)."""
    errors: list[str] = []
    if not isinstance(strong_fingerprints, dict):
        return ["Checkpoint 'strong_fingerprints' must be an object mapping file paths to fingerprint records."]
    ref_kinds = (
        {ref["path"]: ref.get("kind") for ref in session_file_refs(session)}
        if isinstance(session, dict)
        else {}
    )
    covered_main_refs = _main_sequence_digest_covered_paths(session)
    for key, val in strong_fingerprints.items():
        if not isinstance(key, str) or not key.strip():
            errors.append("Checkpoint 'strong_fingerprints' contains a non-string or empty path key.")
            continue
        err = _validate_single_strong_fingerprint(
            val,
            key,
            require_full_hash=(ref_kinds.get(key) == "reference"),
            allow_legacy_digest_fallback=(key in covered_main_refs),
        )
        if err:
            errors.append(err)
    if require_complete and isinstance(session, dict):
        for ref in session_file_refs(session):
            orig = ref["path"]
            if orig not in strong_fingerprints:
                errors.append(f"Checkpoint 'strong_fingerprints' is missing required dependency '{orig}'.")
    return errors


_FASTA_DIGEST_CACHE: dict[tuple, str] = {}
_FASTA_DIGEST_CACHE_LOCK = threading.Lock()
_FASTA_DIGEST_CACHE_MAX = 128


def fasta_sequence_digest(fasta_path: Optional[str]) -> Optional[str]:
    """Compute a deterministic FULL-CONTENT + index SHA-256 identity for a local FASTA file (R15-H07, R16-H07, R17-H07).

    Returns None for remote URLs, denied paths, or unstable/unreadable files. Uses checked
    ``open_read()`` descriptors for both the FASTA and its companion ``.fai`` index, binds cache
    identity to complete ``(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)`` metadata on BOTH
    files, and revalidates both opened descriptors AND path stats after reading so preserved-mtime
    rewrites or concurrent index changes can never return a stale cached digest.
    """
    if not fasta_path or "://" in str(fasta_path):
        return None
    from services.lab.paths import PathDenied, open_read
    try:
        expanded = os.path.expanduser(str(fasta_path))
        real_p = os.path.realpath(expanded)
    except OSError:
        return None
    fai_path = real_p + ".fai"
    try:
        for _attempt in range(2):
            with open_read(real_p) as fh:
                st_before = os.fstat(fh.fileno())
                if not stat.S_ISREG(st_before.st_mode):
                    return None
                fasta_stat_key = _stat_cache_key(st_before)
                fai_fh = None
                fai_stat_key = None
                try:
                    try:
                        fai_fh = open_read(fai_path)
                    except FileNotFoundError:
                        fai_fh = None
                    except PathDenied:
                        return None
                    if fai_fh is not None:
                        fst_before = os.fstat(fai_fh.fileno())
                        if stat.S_ISREG(fst_before.st_mode):
                            fai_stat_key = _stat_cache_key(fst_before)
                        else:
                            fai_fh.close()
                            fai_fh = None
                    cache_key = (real_p, fasta_stat_key, fai_stat_key)
                    with _FASTA_DIGEST_CACHE_LOCK:
                        hit = _FASTA_DIGEST_CACHE.get(cache_key)
                    if hit is not None:
                        # Confirm path still points to the same unopened inode+metadata before returning hit.
                        if _stat_cache_key(os.stat(real_p)) != fasta_stat_key:
                            continue
                        if fai_stat_key is not None:
                            if _stat_cache_key(os.stat(fai_path)) != fai_stat_key:
                                continue
                        elif os.path.exists(fai_path):
                            continue
                        return hit
                    h = hashlib.sha256()
                    h.update(b"fasta-full-v1\x00")
                    while True:
                        chunk = fh.read(1024 * 1024)
                        if not chunk:
                            break
                        h.update(chunk)
                    h.update(b"\x00fai\x00")
                    if fai_fh is not None:
                        while True:
                            chunk = fai_fh.read(1024 * 1024)
                            if not chunk:
                                break
                            h.update(chunk)
                    # Re-verify BOTH opened descriptors AND path stats after reading!
                    if (
                        _stat_cache_key(os.fstat(fh.fileno())) != fasta_stat_key
                        or _stat_cache_key(os.stat(real_p)) != fasta_stat_key
                    ):
                        continue
                    if fai_fh is not None:
                        if (
                            _stat_cache_key(os.fstat(fai_fh.fileno())) != fai_stat_key
                            or _stat_cache_key(os.stat(fai_path)) != fai_stat_key
                        ):
                            continue
                    elif os.path.exists(fai_path):
                        continue
                    digest = h.hexdigest()
                finally:
                    if fai_fh is not None:
                        try:
                            fai_fh.close()
                        except OSError:
                            pass
                with _FASTA_DIGEST_CACHE_LOCK:
                    if len(_FASTA_DIGEST_CACHE) >= _FASTA_DIGEST_CACHE_MAX:
                        _FASTA_DIGEST_CACHE.clear()
                    _FASTA_DIGEST_CACHE[cache_key] = digest
                return digest
        return None
    except (OSError, PathDenied):
        return None


def annotation_file_digest(gtf_path: Optional[str]) -> Optional[str]:
    """Compute a deterministic full-content SHA-256 identity for a local GTF/annotation file (R20-H09).

    Uses checked ``open_read()`` descriptors with before/after descriptor and path stat revalidation.
    """
    if not gtf_path or "://" in str(gtf_path):
        return None
    from services.lab.paths import PathDenied, open_read
    try:
        expanded = os.path.expanduser(str(gtf_path))
        real_p = os.path.realpath(expanded)
    except OSError:
        return None
    try:
        for _attempt in range(2):
            with open_read(real_p) as fh:
                st_before = os.fstat(fh.fileno())
                if not stat.S_ISREG(st_before.st_mode):
                    return None
                stat_key = _stat_cache_key(st_before)
                h = hashlib.sha256()
                h.update(b"gtf-full-v1\x00")
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    h.update(chunk)
                if (
                    _stat_cache_key(os.fstat(fh.fileno())) != stat_key
                    or _stat_cache_key(os.stat(real_p)) != stat_key
                ):
                    continue
                return h.hexdigest()
        return None
    except (OSError, PathDenied):
        return None


def fasta_collection_sequence_digest(pairs: Any) -> Optional[str]:
    """Compute a deterministic full-content SHA-256 identity across an ordered reference collection (R16-H07)."""
    if not isinstance(pairs, list) or not pairs:
        return None
    items: list[list[Any]] = []
    for idx, pair in enumerate(pairs):
        if not isinstance(pair, dict) or not pair.get("fasta"):
            return None
        d = fasta_sequence_digest(str(pair["fasta"]))
        if not d:
            return None
        items.append([idx, d])
    import json as _json
    return hashlib.sha256(
        _json.dumps({"collection_v1": items}, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def verify_strong_fingerprints(
    session: dict,
    expected_fingerprints: dict,
    mapping: Optional[dict] = None,
) -> list[dict]:
    """Verify every expected local dependency against its stronger fingerprint (including index files).

    Supports both versioned Phase 2 (``index_scheme="v2"`` complete companion map) and legacy
    Phase 1 fingerprints (first existing appended ``.bai``/``.csi``/``.fai``) without touching
    unused Phase 2 companions (R8-M03), and refuses missing or malformed fingerprint entries (R8-H15).
    Returns a list of mismatch dicts (empty when all match).
    """
    from services.lab.paths import readable
    mapping = mapping or {}
    if not isinstance(expected_fingerprints, dict):
        return [{"path": "*", "resolved_path": "*", "reason": "malformed_strong_fingerprints"}]
    mismatches: list[dict] = []
    covered_main_refs = _main_sequence_digest_covered_paths(session)
    for ref in session_file_refs(session):
        orig = ref["path"]
        expected = expected_fingerprints.get(orig)
        candidate = mapping.get(orig, orig)
        if expected is None:
            mismatches.append({"path": orig, "resolved_path": candidate, "reason": "missing_fingerprint"})
            continue
        is_ref_kind = (ref.get("kind") == "reference")
        covered_by_main_digest = (orig in covered_main_refs)
        fp_err = _validate_single_strong_fingerprint(
            expected,
            orig,
            require_full_hash=is_ref_kind,
            allow_legacy_digest_fallback=covered_by_main_digest,
        )
        if fp_err is not None:
            mismatches.append({
                "path": orig,
                "resolved_path": candidate,
                "reason": "missing_full_reference_hash" if "full_sha256" in fp_err else "malformed_fingerprint",
            })
            continue
        if not os.path.isfile(candidate) or not readable(candidate):
            continue
        scheme = "v2" if expected.get("index_scheme") == "v2" else "v1"
        want_full = bool(is_ref_kind or "full_sha256" in expected)
        try:
            actual = strong_file_fingerprint(
                candidate,
                raise_on_unstable=True,
                index_scheme=scheme,
                require_full_hash=want_full,
            )
        except UnstableFileError:
            mismatches.append({"path": orig, "resolved_path": candidate, "reason": "unstable"})
            continue
        if actual is None:
            mismatches.append({"path": orig, "resolved_path": candidate, "reason": "unreadable"})
            continue
        if is_ref_kind and not _is_sha256_hex(expected.get("full_sha256")):
            if scheme == "v2" or not covered_by_main_digest:
                mismatches.append({"path": orig, "resolved_path": candidate, "reason": "missing_full_reference_hash"})
                continue
        body_mismatch = False
        for key in ("size", "head_sha256", "tail_sha256", "full_sha256"):
            if key in expected and actual.get(key) != expected.get(key):
                mismatches.append({
                    "path": orig,
                    "resolved_path": candidate,
                    "reason": f"{key}_mismatch",
                })
                body_mismatch = True
                break
        if body_mismatch:
            continue

        # Versioned companion-index comparison: v2 uses full companion_indexes; legacy Phase 1
        # uses Phase 1's exact .bai -> .csi -> .fai order without inspecting unused companions (R8-M03).
        if scheme == "v2":
            for key in ("has_index", "index_sha256", "companion_indexes"):
                if key in expected and actual.get(key) != expected.get(key):
                    mismatches.append({
                        "path": orig,
                        "resolved_path": candidate,
                        "reason": f"{key}_mismatch",
                    })
                    break
        elif scheme == "v1":
            for key in ("has_index", "index_sha256"):
                if key in expected and actual.get(key) != expected.get(key):
                    mismatches.append({
                        "path": orig,
                        "resolved_path": candidate,
                        "reason": f"{key}_mismatch",
                    })
                    break
    return mismatches


def external_hub_scan_digests(session: dict) -> dict[str, str]:
    """SHA-256 of manifest.json for every non-embedded external Feature Hub scan referenced in session."""
    from services.lab.paths import open_read
    frontend = session.get("frontend") if isinstance(session.get("frontend"), dict) else {}
    hub = frontend.get("featureHub") if isinstance(frontend.get("featureHub"), dict) else {}
    scans = hub.get("scans") if isinstance(hub.get("scans"), list) else []
    embedded_keys = {
        (b.get("scanId"), b.get("path"))
        for b in (session.get("hub_scans") or [])
        if isinstance(b, dict)
    }
    digests: dict[str, str] = {}
    for ref in scans:
        if not isinstance(ref, dict):
            continue
        if (ref.get("scanId"), ref.get("path")) in embedded_keys:
            continue
        scan_path = ref.get("path")
        if not isinstance(scan_path, str) or not scan_path:
            continue
        manifest_path = os.path.join(scan_path, "manifest.json")
        if os.path.isfile(manifest_path):
            try:
                with open_read(manifest_path) as fh:
                    h = hashlib.sha256()
                    while True:
                        chunk = fh.read(1 << 20)
                        if not chunk:
                            break
                        h.update(chunk)
                digests[scan_path] = h.hexdigest()
            except OSError:
                pass
    return digests


def verify_external_hub_scan_digests(
    session: dict,
    expected_digests: Optional[dict[str, str]],
    mapping: Optional[dict[str, str]] = None,
) -> list[dict]:
    """Verify external Feature Hub scan manifests still match their captured SHA-256 digests."""
    from services.lab.paths import open_read, readable
    if not isinstance(expected_digests, dict) or not expected_digests:
        return []
    mapping = mapping or {}
    mismatches: list[dict] = []
    for orig_path, expected_sha in expected_digests.items():
        if not isinstance(orig_path, str) or not isinstance(expected_sha, str):
            continue
        candidate_dir = mapping.get(orig_path, orig_path)
        manifest_path = os.path.join(str(candidate_dir), "manifest.json")
        if not os.path.isfile(manifest_path) or not readable(manifest_path):
            mismatches.append({"path": orig_path, "resolved_path": candidate_dir, "reason": "manifest_missing"})
            continue
        try:
            with open_read(manifest_path) as fh:
                h = hashlib.sha256()
                while True:
                    chunk = fh.read(1 << 20)
                    if not chunk:
                        break
                    h.update(chunk)
            if h.hexdigest() != expected_sha:
                mismatches.append({"path": orig_path, "resolved_path": candidate_dir, "reason": "manifest_changed"})
        except OSError:
            mismatches.append({"path": orig_path, "resolved_path": candidate_dir, "reason": "manifest_unreadable"})
    return mismatches


def _status(original: str, candidate: str, fingerprints: dict) -> str:
    from services.lab.paths import readable
    # A lab server: a file resolving outside its data roots is as good as missing
    # (never compared, so its size and content can't be probed).
    if not os.path.exists(candidate) or not readable(candidate):
        return "missing"
    expected = fingerprints.get(original)
    if expected and os.path.isfile(candidate) and file_fingerprint(candidate) != expected:
        return "changed"
    return "ok"


def _separator(path: str) -> str:
    return "\\" if "\\" in path and "/" not in path else "/"


def _split_root(path: str) -> tuple[str, list[str]]:
    """(root, components): root is "/", "C:", "\\\\server\\share" or "" (relative)."""
    unc = re.match(r"^[\\/]{2}([^\\/]+)[\\/]+([^\\/]+)", path)
    if unc:
        return f"\\\\{unc.group(1)}\\{unc.group(2)}", _path_parts(path[unc.end():])
    drive = re.match(r"^([A-Za-z]:)", path)
    if drive:
        return drive.group(1), _path_parts(path[2:])
    if path[:1] in ("/", "\\"):
        return path[0], _path_parts(path)
    return "", _path_parts(path)


def _build(root: str, parts: list[str], style: str) -> str:
    sep = _separator(style)
    body = sep.join(parts)
    if root.startswith("\\\\") or re.fullmatch(r"[A-Za-z]:", root):
        return root + sep + body if body else root + sep
    return root + body if root else body


def infer_prefix_change(old: str, new: str) -> Optional[tuple[str, list[str], str]]:
    """Folder change implied by relinking one file.

    ``/Users/a/data/x/r.bam`` -> ``/home/b/lab/x/r.bam`` shares the suffix
    ``x/r.bam``, so any path under ``/Users/a/data`` maps under ``/home/b/lab``.
    Roots (``/``, drive letters, UNC shares) are never treated as folders.
    """
    old_root, old_parts = _split_root(old)
    new_root, new_parts = _split_root(new)
    shared = 0
    while (
        shared < min(len(old_parts), len(new_parts))
        and old_parts[-1 - shared] == new_parts[-1 - shared]
    ):
        shared += 1
    # Nothing shared, or the whole old path shared: no folder change to apply.
    if shared == 0 or shared == len(old_parts):
        return None
    return old_root, old_parts[: len(old_parts) - shared], _build(new_root, new_parts[: len(new_parts) - shared], new)


def _apply_prefix(path: str, old_root: str, old_prefix: list[str], new_prefix: str, style: str) -> Optional[str]:
    root, parts = _split_root(path)
    # Same drive/share/root only: C:\old\x must not match D:\old\x.
    if root.lower() != old_root.lower():
        return None
    if len(parts) <= len(old_prefix) or parts[: len(old_prefix)] != old_prefix:
        return None
    sep = _separator(style)
    rest = sep.join(parts[len(old_prefix):])
    if not new_prefix:
        return rest  # relative stays relative
    return new_prefix + ("" if new_prefix.endswith(("/", "\\")) else sep) + rest


def _sibling(new: str, name: str) -> str:
    root, parts = _split_root(new)
    return _build(root, [*parts[:-1], name], new)


def _search_folder(root: str, basenames: set[str]) -> dict[str, list[str]]:
    from services.lab.paths import readable
    found: dict[str, list[str]] = {}
    root = os.path.abspath(os.path.expanduser(root))
    base_depth = root.rstrip(os.sep).count(os.sep)
    visited = 0
    deadline = time.monotonic() + SEARCH_MAX_SECONDS
    for directory, subdirs, files in os.walk(root):
        visited += len(files) + len(subdirs)
        if visited > SEARCH_MAX_ENTRIES or time.monotonic() > deadline:
            break
        if directory.count(os.sep) - base_depth >= SEARCH_MAX_DEPTH:
            subdirs[:] = []
        subdirs[:] = [name for name in subdirs if not name.startswith(".")]
        for name in files:
            if name in basenames and readable(os.path.join(directory, name)):  # a lab server's data roots
                found.setdefault(name, []).append(os.path.join(directory, name))
    return found


def _is_searchable_root(root: str) -> bool:
    from services.lab.paths import readable
    if not readable(root):
        return False  # a lab server: outside its data roots
    path = os.path.abspath(os.path.expanduser(root))
    # A whole-filesystem walk is never what the user meant.
    return os.path.isdir(path) and os.path.dirname(path) != path


def check_session_files(
    session: dict,
    *,
    mapping: Optional[dict] = None,
    anchor: Optional[dict] = None,
    search_root: Optional[str] = None,
) -> dict:
    """Status of every session file, extending ``mapping`` from optional hints.

    ``anchor`` is ``{"old": path, "new": path}`` for a file the user located;
    its folder change is tried on every other unresolved file. ``search_root``
    is a folder searched for the remaining files by basename.
    """
    checkpoint_count = 0
    if isinstance(session, dict) and session.get("version") == "3.0":
        cp_block = session.get("checkpoints")
        if isinstance(cp_block, dict) and isinstance(cp_block.get("entries"), list):
            checkpoint_count = len(cp_block["entries"])
    active = _unwrap_active_session(session)
    fingerprints = active.get("file_fingerprints", {}) or {}
    mapping = {old: new for old, new in (mapping or {}).items() if isinstance(new, str) and new}
    refs = session_file_refs(active)

    def unresolved() -> Iterable[dict]:
        for ref in refs:
            if _status(ref["path"], mapping.get(ref["path"], ref["path"]), fingerprints) == "missing":
                yield ref

    def identity(path: str) -> str:
        return os.path.normcase(os.path.abspath(os.path.expanduser(path)))

    def claimed() -> set[str]:
        # Files the session already uses (found in place or relinked) can't
        # also stand in for a different missing file.
        in_use = [mapping.get(ref["path"], ref["path"]) for ref in refs]
        return {identity(path) for path in in_use if os.path.exists(path)}

    if anchor and anchor.get("old") and anchor.get("new"):
        old, new = anchor["old"], os.path.expanduser(anchor["new"])
        mapping[old] = new
        change = infer_prefix_change(old, new)
        old_dir = _path_parts(old)[:-1]
        for ref in list(unresolved()):
            candidates = []
            if change:
                candidates.append(_apply_prefix(ref["path"], *change, new))
            # Files that sat beside the located one usually still do. Only
            # true siblings: a same-named file from another folder is not it.
            if _path_parts(ref["path"])[:-1] == old_dir:
                candidates.append(_sibling(new, _basename(ref["path"])))
            for candidate in candidates:
                if candidate and os.path.exists(candidate) and identity(candidate) not in claimed():
                    mapping[ref["path"]] = candidate
                    break

    if search_root and _is_searchable_root(search_root):
        pending = list(unresolved())
        found = _search_folder(search_root, {_basename(ref["path"]) for ref in pending})
        for ref in pending:
            candidates = [c for c in found.get(_basename(ref["path"]), []) if identity(c) not in claimed()]
            matching = [c for c in candidates if _status(ref["path"], c, fingerprints) == "ok"
                        and ref["path"] in fingerprints]
            # Only relink when the match is unambiguous; otherwise the user
            # locates it, rather than silently getting a same-named file.
            if len(matching) == 1:
                mapping[ref["path"]] = matching[0]
            elif not matching and len(candidates) == 1:
                mapping[ref["path"]] = candidates[0]

    files = []
    for ref in refs:
        resolved = mapping.get(ref["path"], ref["path"])
        files.append({
            **ref,
            "resolved_path": resolved,
            "status": _status(ref["path"], resolved, fingerprints),
            "relinked": resolved != ref["path"],
        })
    mapping = {old: new for old, new in mapping.items() if old != new}
    return {
        "files": files,
        # Files on a cluster: restore asks to connect to their host first.
        "remote": _remote_status(active),
        "mapping": mapping,
        "missing": sum(1 for f in files if f["status"] == "missing"),
        "changed": sum(1 for f in files if f["status"] == "changed"),
        **({"checkpoint_count": checkpoint_count} if checkpoint_count > 0 else {}),
    }


def apply_path_mapping(value, mapping: dict):
    """Replace every string exactly equal to a relinked path, anywhere in the session."""
    if not mapping:
        return value
    if isinstance(value, str):
        return mapping.get(value, value)
    if isinstance(value, list):
        return [apply_path_mapping(item, mapping) for item in value]
    if isinstance(value, dict):
        return {key: apply_path_mapping(item, mapping) for key, item in value.items()}
    return value


def _walk_typed_session_paths(
    session: dict,
    *,
    mapping: Optional[dict[str, str]] = None,
    collected: Optional[set[str]] = None,
) -> dict:
    """Single source of truth for typed file-dependency path fields in a session (R8-H13).

    Enumerates ONLY declared file-dependency fields — never mutating biological or UI
    identities such as chromosome names, selectedFeatures, selectedPeaks, labels, or IDs.
    When ``mapping`` is provided, returns a deep-copied session with ONLY those typed path
    fields remapped; when ``collected`` is provided, records every declared path string
    (and its normalized ``os.path.abspath`` for genome declarations) into ``collected``.
    """
    import copy

    out = copy.deepcopy(session) if mapping is not None else session
    if not isinstance(out, dict):
        return out

    def _visit_str(val):
        if not isinstance(val, str) or not val:
            return val
        if collected is not None:
            collected.add(val)
        if mapping is not None:
            return mapping.get(val, val)
        return val

    def _visit_str_list(items):
        if not isinstance(items, list):
            return items
        res = [_visit_str(x) for x in items]
        return res if mapping is not None else items

    def _visit_genome_decls(decls):
        if isinstance(decls, list):
            for entry in decls:
                if isinstance(entry, dict) and isinstance(entry.get("fasta_path"), str):
                    p = entry["fasta_path"]
                    if collected is not None:
                        collected.add(p)
                        if _is_local_path(p):
                            collected.add(os.path.abspath(p))
                    if mapping is not None:
                        if p in mapping:
                            entry["fasta_path"] = mapping[p]
                        elif _is_local_path(p) and os.path.abspath(p) in mapping:
                            entry["fasta_path"] = mapping[os.path.abspath(p)]
            return decls
        if isinstance(decls, dict):
            remapped = {}
            for k, v in decls.items():
                nk = k
                if isinstance(k, str) and k:
                    if collected is not None:
                        collected.add(k)
                        if _is_local_path(k):
                            collected.add(os.path.abspath(k))
                    if mapping is not None:
                        if k in mapping:
                            nk = mapping[k]
                        elif _is_local_path(k) and os.path.abspath(k) in mapping:
                            nk = mapping[os.path.abspath(k)]
                remapped[nk] = v
            return remapped if mapping is not None else decls
        return decls

    def _visit_pool(pool):
        if not isinstance(pool, dict):
            return
        if "source_paths" in pool:
            pool["source_paths"] = _visit_str_list(pool["source_paths"])
        if isinstance(pool.get("source_molecule_groups"), list):
            for pair in pool["source_molecule_groups"]:
                if isinstance(pair, list) and len(pair) >= 1 and isinstance(pair[0], str):
                    pair[0] = _visit_str(pair[0])
        if isinstance(pool.get("source_fingerprints"), list):
            for entry in pool["source_fingerprints"]:
                if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                    entry["path"] = _visit_str(entry["path"])
        elif isinstance(pool.get("source_fingerprints"), dict):
            sfp = {}
            for k, v in pool["source_fingerprints"].items():
                sfp[_visit_str(k) if isinstance(k, str) else k] = v
            if mapping is not None:
                pool["source_fingerprints"] = sfp

    def _visit_datasets(datasets):
        if not isinstance(datasets, list):
            return
        for ds in datasets:
            if not isinstance(ds, dict):
                continue
            if "paths" in ds:
                ds["paths"] = _visit_str_list(ds["paths"])
            if isinstance(ds.get("path"), str):
                ds["path"] = _visit_str(ds["path"])
            if isinstance(ds.get("molecule_groups"), list):
                for pair in ds["molecule_groups"]:
                    if isinstance(pair, list) and len(pair) >= 1 and isinstance(pair[0], str):
                        pair[0] = _visit_str(pair[0])
            cm = ds.get("chemistry_metadata")
            if isinstance(cm, dict) and isinstance(cm.get("files"), list):
                for entry in cm["files"]:
                    if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                        entry["path"] = _visit_str(entry["path"])
            dl = ds.get("derived_layers")
            if isinstance(dl, dict):
                for meta in dl.values():
                    if not isinstance(meta, dict):
                        continue
                    if isinstance(meta.get("bundle_path"), str):
                        meta["bundle_path"] = _visit_str(meta["bundle_path"])
                    if isinstance(meta.get("bundle_paths"), list):
                        meta["bundle_paths"] = _visit_str_list(meta["bundle_paths"])
            cl = ds.get("companion_layers")
            if isinstance(cl, dict):
                for ck, cv in list(cl.items()):
                    if isinstance(cv, str):
                        cl[ck] = _visit_str(cv)
                    elif isinstance(cv, list):
                        cl[ck] = _visit_str_list(cv)
            ll = ds.get("live_lift")
            if isinstance(ll, dict):
                for lk in ("manifest", "source_fasta"):
                    if isinstance(ll.get(lk), str):
                        ll[lk] = _visit_str(ll[lk])
            rp = ds.get("read_pool")
            if isinstance(rp, dict):
                _visit_pool(rp)
            rpp = ds.get("read_pool_payload")
            if isinstance(rpp, dict):
                _visit_pool(rpp)
            aa = ds.get("alt_allele")
            if isinstance(aa, dict) and isinstance(aa.get("source_fasta"), str):
                aa["source_fasta"] = _visit_str(aa["source_fasta"])

    def _visit_session_like(doc: dict):
        if not isinstance(doc, dict):
            return
        _visit_datasets(doc.get("datasets"))
        if isinstance(doc.get("read_pools"), dict):
            for pool in doc["read_pools"].values():
                _visit_pool(pool)
        if isinstance(doc.get("overlays"), list):
            for ov in doc["overlays"]:
                if isinstance(ov, dict) and isinstance(ov.get("path"), str):
                    ov["path"] = _visit_str(ov["path"])
        if isinstance(doc.get("orthogonal_tracks"), list):
            for tr in doc["orthogonal_tracks"]:
                if isinstance(tr, dict) and isinstance(tr.get("path"), str):
                    tr["path"] = _visit_str(tr["path"])
        ref = doc.get("reference")
        if isinstance(ref, dict):
            if isinstance(ref.get("fasta_path"), str):
                ref["fasta_path"] = _visit_str(ref["fasta_path"])
            if isinstance(ref.get("pairs"), list):
                for pair in ref["pairs"]:
                    if isinstance(pair, dict):
                        if isinstance(pair.get("fasta"), str):
                            pair["fasta"] = _visit_str(pair["fasta"])
                        if isinstance(pair.get("annotation"), str):
                            pair["annotation"] = _visit_str(pair["annotation"])
            if isinstance(ref.get("plasmids"), list):
                ref["plasmids"] = _visit_str_list(ref["plasmids"])
            if isinstance(ref.get("plasmid_links"), list):
                for link in ref["plasmid_links"]:
                    if isinstance(link, dict):
                        if isinstance(link.get("map_path"), str):
                            link["map_path"] = _visit_str(link["map_path"])
                        if isinstance(link.get("paths"), list):
                            link["paths"] = _visit_str_list(link["paths"])
            if "genome_declarations" in ref:
                ref["genome_declarations"] = _visit_genome_decls(ref["genome_declarations"])
        gtf = doc.get("gtf")
        if isinstance(gtf, dict) and isinstance(gtf.get("path"), str):
            gtf["path"] = _visit_str(gtf["path"])
        pg = doc.get("panel_genomes")
        if isinstance(pg, dict) and isinstance(pg.get("contexts"), dict):
            for ctx in pg["contexts"].values():
                if not isinstance(ctx, dict):
                    continue
                if isinstance(ctx.get("fasta_path"), str):
                    ctx["fasta_path"] = _visit_str(ctx["fasta_path"])
                if isinstance(ctx.get("gtf_path"), str):
                    ctx["gtf_path"] = _visit_str(ctx["gtf_path"])
                if "genome_declarations" in ctx:
                    ctx["genome_declarations"] = _visit_genome_decls(ctx["genome_declarations"])
        ann = doc.get("annotations")
        if isinstance(ann, dict) and isinstance(ann.get("files"), list):
            for af in ann["files"]:
                if isinstance(af, dict) and isinstance(af.get("path"), str):
                    af["path"] = _visit_str(af["path"])
        cm = doc.get("contact_map")
        if isinstance(cm, dict):
            for ck in ("cool_file", "bigbed_file", "path"):
                if isinstance(cm.get(ck), str):
                    cm[ck] = _visit_str(cm[ck])
        for run_block_key in ("consensus_runs", "accessibility_runs"):
            rb = doc.get(run_block_key)
            if isinstance(rb, dict) and isinstance(rb.get("runs"), list):
                for run in rb["runs"]:
                    if not isinstance(run, dict) or not isinstance(run.get("sources"), dict):
                        continue
                    for src in run["sources"].values():
                        if not isinstance(src, dict):
                            continue
                        if isinstance(src.get("paths"), list):
                            src["paths"] = _visit_str_list(src["paths"])
                        if isinstance(src.get("files"), list):
                            for entry in src["files"]:
                                if isinstance(entry, list) and len(entry) >= 1 and isinstance(entry[0], str):
                                    entry[0] = _visit_str(entry[0])
        for fp_key in ("file_fingerprints", "strong_fingerprints"):
            fps = doc.get(fp_key)
            if isinstance(fps, dict):
                remapped_fp = {}
                for k, v in fps.items():
                    remapped_fp[_visit_str(k) if isinstance(k, str) else k] = v
                if mapping is not None:
                    doc[fp_key] = remapped_fp
        if isinstance(doc.get("external_files"), list):
            doc["external_files"] = _visit_str_list(doc["external_files"])

    _visit_session_like(out)
    fe = out.get("frontend")
    if isinstance(fe, dict):
        meta = fe.get("metaLocus")
        if isinstance(meta, dict) and isinstance(meta.get("bed_path"), str):
            meta["bed_path"] = _visit_str(meta["bed_path"])
        hist = fe.get("history")
        if isinstance(hist, list):
            for item in hist:
                if isinstance(item, dict):
                    _visit_session_like(item)
    return out


def collect_typed_session_paths(session: dict) -> set[str]:
    """Return every declared file-dependency path in ``session`` eligible for typed relinking (R8-H13)."""
    paths: set[str] = set()
    _walk_typed_session_paths(session, mapping=None, collected=paths)
    return paths


def apply_typed_path_mapping(
    session: dict,
    mapping: dict,
    *,
    strict_keys: bool = True,
) -> dict:
    """Relink ONLY enumerated file-dependency fields in ``session`` (R8-H13).

    When ``strict_keys=True``, rejects any ``path_mapping`` key that does not correspond
    to a declared file dependency in ``session`` (preventing silent rewriting of chromosome
    names, selected feature IDs, or other biological/UI identities).
    """
    if not mapping:
        return session
    if not isinstance(mapping, dict):
        raise ValueError("path_mapping must be an object mapping original paths to replacement paths.")
    for k, v in mapping.items():
        if not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip():
            raise ValueError("path_mapping keys and values must be non-empty strings.")
    if strict_keys:
        declared = collect_typed_session_paths(session)
        # Also allow abspath forms of declared local paths (e.g., genome_declarations relinking).
        declared_expanded = set(declared)
        for p in declared:
            if _is_local_path(p):
                declared_expanded.add(os.path.abspath(p))
        unknown = [k for k in mapping if k not in declared_expanded]
        if unknown:
            raise ValueError(
                f"Unknown path_mapping key(s) do not match any declared session file dependency: {unknown[:5]}"
            )
    return _walk_typed_session_paths(session, mapping=mapping, collected=None)


def _remote_status(session: dict) -> dict:
    refs = [ref["path"] for ref in session_remote_refs(session)]
    if not refs:
        return {"refs": [], "targets": [], "disconnected": 0}
    from services.remote_endpoint import refs_status
    try:
        return refs_status(refs)
    except PermissionError:
        return {"refs": [], "targets": [], "disconnected": 0}
