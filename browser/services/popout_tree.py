"""Pop-out tree: lineage, organization, lazy reopening, trimming, undo, and portable persistence.

Design contract:
- Save everything by default: closing or minimizing a pop-out dataset NEVER deletes its tree node.
  Nodes remain in the tree (marked ``status="closed"`` when closed) with their authoritative saved
  read-ID list and recipe/provenance until explicitly trimmed by the user.
- Authoritative membership = saved read-ID lists (no re-clustering, no saved BAMs; private BAMs in
  ``read_pool_dir()`` are only a disposable lazily-built cache).
- Linked twins popped out together share a ``twin_group_id`` so every view pairs them.
- Window grouping metadata carries the fitted genomic window, nearest gene label (when GTF is loaded
  on the owning reference/panel genome), optional user window name, and ``meta_locus_name`` (BED name)
  for meta-locus pop-outs.
- Standalone Save tree… / Open tree… (whole tree or one branch) checks source BAMs against saved
  read-ID lists and explicitly reports how many saved read IDs are missing if a source BAM changed.
- Undo/redo for trims stores scoped inverse operations so intervening edits (new pop-outs, notes,
  folders, window names, refreshed memberships) are never reverted.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from services.read_pools import (
    ReadPoolError,
    ReadPoolRecord,
    artifact_ref_count,
    canonical_members,
    compute_source_fingerprints,
    get_pool_record,
    is_read_pool_path,
    materialize_read_pool_bams,
    membership_digest,
    normalize_admissions,
    normalize_mode,
    pool_registry,
    register_pool_record,
    release_artifact_ref,
    strip_admission_runtime,
)

TREE_SCHEMA = "fiberbrowser.popout_tree/1"
TREE_VERSION = "1.0"
MAX_UNDO_STEPS = 30
_NODE_OPEN_LOCKS: dict[tuple[int, str], threading.Lock] = {}
_NODE_OPEN_LOCKS_GUARD = threading.Lock()


def _node_open_lock(base: Any, node_id: str) -> threading.Lock:
    key = (id(base), node_id)
    with _NODE_OPEN_LOCKS_GUARD:
        lock = _NODE_OPEN_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _NODE_OPEN_LOCKS[key] = lock
        return lock


def _base_state(state: Any) -> Any:
    """Resolve panel-genome views back to the owning workspace state."""
    return getattr(state, "__dict__", {}).get("_genome_base") or state


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _empty_tree() -> dict[str, Any]:
    return {
        "nodes": {},               # node_id -> node dict (JSON-safe metadata, without huge members array)
        "node_order": [],          # list[str]
        "payloads": {},            # node_id -> authoritative read-ID payload dict
        "folders": [],             # list[{id, name, parent_id, created_at}]
        "window_names": {},        # window_key -> custom user name
        "undo_stack": [],          # list[scoped trim inverse operation]
        "redo_stack": [],          # list[scoped trim redo operation]
        "trimmed_popout_ids": set(),  # known removed pop-out IDs (never re-synthesized as native sources)
        "seq": 0,                  # monotonic counter for folder / twin / token IDs
        "gen": 0,                  # monotonic generation bumped on clear / replace / trim
    }


def _tree_state(state: Any) -> dict[str, Any]:
    base = _base_state(state)
    tree = base.__dict__.get("_popout_tree")
    if not isinstance(tree, dict):
        tree = _empty_tree()
        base.__dict__["_popout_tree"] = tree
    else:
        tree.setdefault("trimmed_popout_ids", set())
        tree.setdefault("gen", 0)
    return tree


def tree_node_ids_locked(state: Any) -> set[str]:
    """Return all node IDs currently recorded in the pop-out tree (open and closed).

    Must be called while holding ``state_lock(state)``. Used by dataset ID allocation so newly
    created pop-outs never overwrite a closed historical node's ID.
    """
    base = _base_state(state)
    tree = base.__dict__.get("_popout_tree")
    if not isinstance(tree, dict):
        return set()
    return set((tree.get("nodes") or {}).keys())


def clear_popout_tree(state: Any) -> None:
    """Reset the pop-out tree on session replacement or disposal."""
    base = _base_state(state)
    old = base.__dict__.get("_popout_tree")
    prev_gen = int(old.get("gen", 0)) if isinstance(old, dict) else 0
    fresh = _empty_tree()
    fresh["gen"] = prev_gen + 1
    base.__dict__["_popout_tree"] = fresh


def clone_popout_tree(template: Any, target: Any) -> None:
    """Deep-copy pop-out tree state into a forked session."""
    src = _base_state(template).__dict__.get("_popout_tree")
    if not isinstance(src, dict):
        return
    copied = copy.deepcopy(src)
    copied["undo_stack"] = []
    copied["redo_stack"] = []
    copied.setdefault("trimmed_popout_ids", set())
    copied["gen"] = int(copied.get("gen", 0)) + 1
    _base_state(target).__dict__["_popout_tree"] = copied


def _next_id(tree: dict[str, Any], prefix: str) -> str:
    used = {str(f.get("id") or "") for f in (tree.get("folders") or []) if isinstance(f, dict)}
    used.update(
        str(n.get("twin_group_id") or "")
        for n in (tree.get("nodes") or {}).values()
        if isinstance(n, dict) and n.get("twin_group_id")
    )
    seq = int(tree.get("seq", 0))
    while True:
        seq += 1
        cand = f"{prefix}_{seq}"
        if cand not in used:
            tree["seq"] = seq
            return cand


def _next_token(tree: dict[str, Any]) -> str:
    tree["seq"] = int(tree.get("seq", 0)) + 1
    return f"tok_{tree['seq']}"


def _advance_seq_from_imported(tree: dict[str, Any]) -> None:
    max_seq = int(tree.get("seq", 0))
    candidates: list[str] = [
        str(f.get("id") or "") for f in (tree.get("folders") or []) if isinstance(f, dict)
    ]
    candidates.extend(
        str(n.get("twin_group_id") or "")
        for n in (tree.get("nodes") or {}).values()
        if isinstance(n, dict) and n.get("twin_group_id")
    )
    for cid in candidates:
        parts = cid.rsplit("_", 1)
        if len(parts) == 2 and parts[1].isdigit():
            max_seq = max(max_seq, int(parts[1]))
    tree["seq"] = max_seq


def _norm_paths(paths: Iterable[Any]) -> tuple[str, ...]:
    out: list[str] = []
    for p in paths or ():
        s = str(p or "").strip()
        if not s:
            continue
        out.append(s if "://" in s else os.path.abspath(s))
    return tuple(out)


def _strip_internal_fields(node: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(node)
    for k in list(out.keys()):
        if k.startswith("_"):
            out.pop(k, None)
    return out


def window_key_for(
    window: Optional[dict[str, Any]],
    meta_locus_name: Optional[str] = None,
    *,
    panel_genome_key: Optional[str] = None,
) -> Optional[str]:
    if meta_locus_name and str(meta_locus_name).strip():
        return f"meta:{str(meta_locus_name).strip()}"
    if not isinstance(window, dict):
        return None
    chrom = str(window.get("chrom") or "").strip()
    if not chrom:
        return None
    if chrom.startswith("meta:"):
        return chrom
    try:
        start = max(0, int(window.get("start", 0)))
        end = int(window.get("end", 0))
    except (TypeError, ValueError):
        return None
    if end <= start:
        return None
    base_key = f"{chrom}:{start}-{end}"
    pgk = str(panel_genome_key or "").strip()
    return f"{pgk}@{base_key}" if pgk else base_key


def _gene_label_for_window(
    state: Any,
    window: Optional[dict[str, Any]],
    meta_locus_name: Optional[str] = None,
    *,
    panel_genome_key: Optional[str] = None,
) -> Optional[str]:
    if meta_locus_name or not isinstance(window, dict):
        return None
    chrom = str(window.get("chrom") or "").strip()
    if not chrom or chrom.startswith("meta:"):
        return None
    try:
        start = max(0, int(window.get("start", 0)))
        end = int(window.get("end", 0))
    except (TypeError, ValueError):
        return None
    if end <= start:
        return None
    base = _base_state(state)
    ref_state = base
    if panel_genome_key:
        try:
            from services.panel_genomes import genome_view
            ref_state = genome_view(base, str(panel_genome_key))
        except Exception:
            ref_state = base
    if getattr(ref_state, "gtf_data", None) is None:
        return None
    try:
        from services.region_detect import nearest_gene_label
        info = nearest_gene_label(ref_state, chrom, start, end)
        if isinstance(info, dict) and info.get("gene"):
            return str(info.get("label") or info["gene"])
    except Exception:
        pass
    return None


def _fitting_window_from(meta: dict[str, Any], rec: ReadPoolRecord, src_ds: Any = None) -> Optional[dict[str, Any]]:
    """Prefer the immutable clustering fit viewport (when captured) over the current viewport at pop-out time."""
    for candidate in (
        meta.get("fit_window"),
        meta.get("fit_model"),
        getattr(src_ds, "cluster_model", None) if src_ds is not None else None,
        meta.get("origin"),
        rec.windows[0] if rec.windows else None,
    ):
        if isinstance(candidate, dict) and candidate.get("chrom") and candidate.get("end") is not None:
            try:
                st = max(0, int(candidate.get("start", 0)))
                en = int(candidate.get("end", 0))
                ch = str(candidate["chrom"]).strip()
                if ch and en > st:
                    return {"chrom": ch, "start": st, "end": en}
            except (TypeError, ValueError):
                continue
    return None


def _step_label_from(
    cluster_ids: list[int],
    cluster_labels: Optional[dict[str, str]],
    label: str,
    source_label: Optional[str] = None,
) -> str:
    if cluster_ids:
        cl = cluster_labels or {}
        if len(cluster_ids) == 1:
            cid = int(cluster_ids[0])
            named = cl.get(str(cid))
            if named and str(named).strip():
                return str(named).strip()
            return "Unassigned" if cid == -1 else f"Cluster {cid}"
        names = [
            str(cl[str(c)]).strip() if str(c) in cl and str(cl[str(c)]).strip()
            else ("Unassigned" if int(c) == -1 else str(int(c)))
            for c in cluster_ids
        ]
        if any(str(c) in cl for c in cluster_ids):
            return " + ".join(names)
        return f"Clusters {' + '.join(names)}"
    if source_label and label.startswith(f"{source_label} · "):
        return label[len(source_label) + 3:]
    return label


def compute_cache_dir_bytes(directory: Optional[str]) -> int:
    """Actual disk bytes used by a private read-pool BAM cache directory (0 if absent/unmaterialized)."""
    if not directory or not is_read_pool_path(directory) or not os.path.isdir(directory):
        return 0
    total = 0
    try:
        for entry in os.scandir(directory):
            if entry.is_file():
                try:
                    total += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        return 0
    return total


def _live_cache_info(state: Any, node_id: str) -> tuple[int, bool, Optional[str]]:
    """Return ``(cache_bytes, materialized, artifact_key)`` for a live pop-out dataset."""
    base = _base_state(state)
    rec = get_pool_record(base, node_id)
    if rec is None:
        return 0, False, None
    cbytes = compute_cache_dir_bytes(rec.materialized_dir)
    return cbytes, cbytes > 0, rec.artifact_key


def _make_source_node(
    tree: dict[str, Any],
    state: Any,
    dataset_id: str,
    ds: Any = None,
    *,
    source_paths: Optional[list[str]] = None,
) -> dict[str, Any]:
    if ds is None:
        ds = getattr(_base_state(state), "datasets", {}).get(dataset_id)
    label = str(getattr(ds, "label", None) or dataset_id)
    color = str(getattr(ds, "color", None) or "#4b5563")
    paths = list(getattr(ds, "paths", None) or source_paths or [])
    return {
        "id": dataset_id,
        "kind": "source",
        "dataset_id": dataset_id,
        "parent_id": None,
        "root_dataset_id": dataset_id,
        "twin_group_id": None,
        "label": label,
        "custom_name": None,
        "note": "",
        "color": color,
        "folder_id": None,
        "created_at": _now_iso(),
        "window": None,
        "window_key": None,
        "window_gene_label": None,
        "meta_locus_name": None,
        "panel_genome_key": None,
        "cluster_ids": [],
        "cluster_labels": {},
        "step_label": label,
        "mode": None,
        "membership": None,
        "count": 0,
        "fit_count": 0,
        "refill_count": 0,
        "membership_digest": "",
        "recipe": None,
        "source_paths": paths,
        "source_fingerprints": compute_source_fingerprints(paths) if paths else {},
        "source_molecule_groups": [
            [str(p), str(g)] for p, g in (getattr(ds, "molecule_groups", []) or []) if p and g
        ],
        "status": "open" if ds is not None else "closed",
        "cache_bytes": 0,
        "cache_materialized": False,
        "artifact_key": None,
        "missing_read_ids_count": 0,
        "expected_read_ids_count": 0,
        "missing_warning": None,
        "_token": _next_token(tree),
    }


def _ensure_source_node(
    tree: dict[str, Any],
    state: Any,
    dataset_id: str,
    *,
    source_paths: Optional[list[str]] = None,
) -> Optional[dict[str, Any]]:
    existing = tree["nodes"].get(dataset_id)
    if existing is not None:
        return existing
    # Never synthesize a native source node for a known trimmed pop-out ID (M3).
    if dataset_id in (tree.get("trimmed_popout_ids") or set()):
        return None
    live_ds = getattr(_base_state(state), "datasets", {}).get(dataset_id)
    if live_ds is not None and getattr(live_ds, "read_pool", None):
        return None
    node = _make_source_node(tree, state, dataset_id, ds=live_ds, source_paths=source_paths)
    tree["nodes"][dataset_id] = node
    if dataset_id not in tree["node_order"]:
        tree["node_order"].append(dataset_id)
    return node


def _payload_from_record(ds: Any, rec: ReadPoolRecord) -> dict[str, Any]:
    return {
        "members": sorted(rec.members),
        "starting_members": sorted(rec.starting_members),
        "fit_members": sorted(rec.fit_members),
        "windows": [dict(w) for w in rec.windows],
        "admissions": strip_admission_runtime(rec.admissions) if rec.admissions else [],
        "source_policy": dict(rec.source_policy),
        "source_paths": list(rec.source_paths),
        "source_fingerprints": {k: dict(v) for k, v in rec.source_fingerprints.items()},
        "source_molecule_groups": [list(g) for g in rec.source_molecule_groups],
        "read_pool": copy.deepcopy(getattr(ds, "read_pool", None) or rec.metadata),
        "allow_missing": False,
        "available_members": None,
    }


def _json_safe_fit_model(fit_model: Any) -> Optional[dict[str, Any]]:
    if not isinstance(fit_model, dict):
        return None
    try:
        return json.loads(json.dumps(fit_model))
    except (TypeError, ValueError):
        return None


def _recipe_from_metadata(meta: dict[str, Any], source_policy: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    fit_model = _json_safe_fit_model(meta.get("fit_model"))
    peaks = (fit_model or {}).get("peak_regions") if isinstance(fit_model, dict) else None
    return {
        "kind": meta.get("kind", "cluster"),
        "source_dataset_id": meta.get("source_dataset_id"),
        "source_panel_id": meta.get("source_panel_id"),
        "source_identity": meta.get("source_identity") or "",
        "origin": copy.deepcopy(meta.get("origin")),
        "fit_window": copy.deepcopy(meta.get("fit_window") or meta.get("origin")),
        "fitted_region": copy.deepcopy(meta.get("fitted_region") or meta.get("origin")),
        "fit_id": meta.get("fit_id"),
        "fit_revision": meta.get("fit_revision"),
        "fit_model": fit_model,
        "label_space": meta.get("label_space"),
        "strand": meta.get("strand"),
        "panel_genome_key": meta.get("panel_genome_key"),
        "cluster_ids": list(meta.get("cluster_ids") or []),
        "cluster_labels": copy.deepcopy(meta.get("cluster_labels") or {}),
        "mode": meta.get("mode", "follow"),
        "membership": meta.get("membership", "current"),
        "meta_locus_name": meta.get("meta_locus_name"),
        "peak_count": len(peaks) if isinstance(peaks, list) else 0,
        "peak_regions": copy.deepcopy(peaks) if isinstance(peaks, list) else None,
        "source_policy": copy.deepcopy(source_policy or {}),
    }


def _upsert_popout_node(
    tree: dict[str, Any],
    state: Any,
    ds: Any,
    rec: ReadPoolRecord,
    *,
    twin_group_id: Optional[str] = None,
    cluster_labels: Optional[dict[str, str]] = None,
    meta_locus_name: Optional[str] = None,
    skip_cache_stat: bool = False,
) -> dict[str, Any]:
    base = _base_state(state)
    did = str(ds.id)
    meta = getattr(ds, "read_pool", None) or rec.metadata or {}
    existing = tree["nodes"].get(did)
    src_id = str(meta.get("source_dataset_id") or "")

    # Preserve authoritative lineage parent when the node already exists (e.g. after Trim this re-parenting; M3).
    if existing is not None:
        parent_id = existing.get("parent_id")
        parent_node = tree["nodes"].get(parent_id) if parent_id else None
        root_dataset_id = existing.get("root_dataset_id") or (parent_node["root_dataset_id"] if parent_node else did)
    else:
        parent_node = tree["nodes"].get(src_id) if src_id else None
        if src_id and parent_node is None:
            parent_node = _ensure_source_node(tree, base, src_id, source_paths=rec.source_paths)
        parent_id = parent_node["id"] if parent_node is not None else None
        root_dataset_id = parent_node["root_dataset_id"] if parent_node is not None else did

    src_ds = base.datasets.get(src_id) if src_id else None
    fit_win = existing.get("window") if (existing and isinstance(existing.get("window"), dict)) else _fitting_window_from(meta, rec, src_ds)
    eff_meta_name = meta_locus_name or meta.get("meta_locus_name") or (existing.get("meta_locus_name") if existing else None)
    pgk = meta.get("panel_genome_key") or (existing.get("panel_genome_key") if existing else None)
    wkey = window_key_for(fit_win, eff_meta_name, panel_genome_key=pgk)
    gene_label = (
        meta.get("window_gene_label")
        or (existing.get("window_gene_label") if existing else None)
        or _gene_label_for_window(base, fit_win, eff_meta_name, panel_genome_key=pgk)
    )
    eff_twin = twin_group_id or meta.get("twin_group_id") or (existing.get("twin_group_id") if existing else None)
    eff_clabels = dict(cluster_labels or meta.get("cluster_labels") or (existing.get("cluster_labels") if existing else {}) or {})
    cids = [int(c) for c in (meta.get("cluster_ids") or [])]
    src_label = parent_node["label"] if parent_node is not None else None
    step_label = meta.get("step_label") or _step_label_from(cids, eff_clabels, str(ds.label), src_label)

    # Stamp enriched provenance fields onto live read_pool metadata so frontend & sessions see them.
    if isinstance(getattr(ds, "read_pool", None), dict):
        if fit_win:
            ds.read_pool["fit_window"] = copy.deepcopy(fit_win)
        if eff_twin:
            ds.read_pool["twin_group_id"] = eff_twin
        if gene_label:
            ds.read_pool["window_gene_label"] = gene_label
        if eff_meta_name:
            ds.read_pool["meta_locus_name"] = eff_meta_name
        ds.read_pool["step_label"] = step_label
        if eff_clabels:
            ds.read_pool["cluster_labels"] = eff_clabels
        rec.metadata = copy.deepcopy(ds.read_pool)

    if skip_cache_stat:
        cbytes, materialized, akey = 0, False, getattr(rec, "artifact_key", None)
    else:
        cbytes, materialized, akey = _live_cache_info(base, did)
    keep_authoritative_partial = bool(existing and int(existing.get("missing_read_ids_count") or 0) > 0)
    node = {
        "id": did,
        "kind": "popout",
        "dataset_id": did,
        "parent_id": parent_id,
        "root_dataset_id": root_dataset_id,
        "twin_group_id": eff_twin,
        "label": str(existing["label"] if existing and existing.get("custom_name") else ds.label),
        "custom_name": existing.get("custom_name") if existing else None,
        "note": existing.get("note", "") if existing else "",
        "color": str(getattr(ds, "color", None) or "#2563eb"),
        "folder_id": existing.get("folder_id") if existing else None,
        "created_at": existing.get("created_at") if existing else _now_iso(),
        "window": copy.deepcopy(fit_win),
        "window_key": wkey,
        "window_gene_label": gene_label,
        "meta_locus_name": eff_meta_name,
        "panel_genome_key": pgk,
        "cluster_ids": cids,
        "cluster_labels": eff_clabels,
        "step_label": step_label,
        "mode": meta.get("mode", "follow"),
        "membership": meta.get("membership", "current"),
        "count": int(meta.get("count", len(rec.members))),
        "fit_count": int(meta.get("fit_count", len(rec.fit_members))),
        "refill_count": int(meta.get("refill_count", max(0, len(rec.members) - len(rec.fit_members)))),
        "membership_digest": str(meta.get("membership_digest") or membership_digest(rec.members)),
        "recipe": _recipe_from_metadata(ds.read_pool if isinstance(ds.read_pool, dict) else meta, rec.source_policy),
        "source_paths": list(rec.source_paths),
        "source_fingerprints": {k: dict(v) for k, v in rec.source_fingerprints.items()},
        "source_molecule_groups": [list(g) for g in rec.source_molecule_groups],
        "status": "open",
        "cache_bytes": cbytes,
        "cache_materialized": materialized,
        "artifact_key": akey,
        "missing_read_ids_count": existing.get("missing_read_ids_count", 0) if existing else 0,
        "expected_read_ids_count": existing.get("expected_read_ids_count", int(meta.get("count", len(rec.members)))) if existing else int(meta.get("count", len(rec.members))),
        "missing_warning": existing.get("missing_warning") if existing else None,
        "_token": existing.get("_token") if existing and existing.get("_token") else _next_token(tree),
    }
    tree["nodes"][did] = node
    if did not in tree["node_order"]:
        tree["node_order"].append(did)
    if not keep_authoritative_partial or did not in tree["payloads"]:
        tree["payloads"][did] = _payload_from_record(ds, rec)
    tree["trimmed_popout_ids"].discard(did)
    return node


def record_popout_batch_locked(
    state: Any,
    created_pairs: list[tuple[Any, ReadPoolRecord]],
    req_payload: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Record a newly committed pop-out batch inside the caller's ``state_lock(state)``.

    Linked-twin pairing rule (M2):
    - When the request explicitly supplies ``twin_pair_key`` on sources (from the UI picker, where
      linked panels share ``linkGroup::labelSpace`` and unlinked panels pass ``""``), pair ONLY
      sources carrying the same non-empty ``twin_pair_key`` (plus cluster_ids for ``separate`` or
      ``"union"`` for ``union`` so linked panels pair even if one panel had 0 reads in a cluster).
    - When no source supplies ``twin_pair_key`` (direct API / Python multi-source calls), pair
      distinct sources sharing ``(label_space, fit_id, cluster_ids)``.
    """
    if not created_pairs:
        return []

    clabels_by_source: dict[str, dict[str, str]] = {}
    meta_by_source: dict[str, Optional[str]] = {}
    twin_key_by_source: dict[str, str] = {}
    combine_by_source: dict[str, str] = {}
    has_explicit_linkage = False

    if isinstance(req_payload, dict):
        for spec in req_payload.get("sources") or []:
            if not isinstance(spec, dict):
                continue
            sid = str(spec.get("source_dataset_id") or "")
            if not sid:
                continue
            if isinstance(spec.get("cluster_labels"), dict):
                clabels_by_source[sid] = {str(k): str(v) for k, v in spec["cluster_labels"].items()}
            if spec.get("meta_locus_name"):
                meta_by_source[sid] = str(spec["meta_locus_name"]).strip() or None
            if "twin_pair_key" in spec and spec["twin_pair_key"] is not None:
                has_explicit_linkage = True
                twin_key_by_source[sid] = str(spec["twin_pair_key"]).strip()
            combine_by_source[sid] = str(spec.get("combine") or "separate").strip().lower()

    buckets: dict[tuple[Any, ...], list[int]] = {}
    for idx, (ds, _rec) in enumerate(created_pairs):
        meta = getattr(ds, "read_pool", None) or {}
        src_id = str(meta.get("source_dataset_id") or "")
        cids_key = tuple(sorted(int(c) for c in (meta.get("cluster_ids") or [])))
        if has_explicit_linkage:
            tkey = twin_key_by_source.get(src_id, "")
            if not tkey:
                continue  # Explicitly unlinked panel -> never pair as twin!
            comb = combine_by_source.get(src_id, "separate")
            group_key: tuple[Any, ...] = ("linked", tkey, "union" if comb == "union" else cids_key)
        else:
            label_space = str(meta.get("label_space") or "")
            fit_id = str(meta.get("fit_id") or "")
            group_key = ("implicit", label_space, fit_id, cids_key)
        buckets.setdefault(group_key, []).append(idx)

    tree = _tree_state(state)
    twin_id_for_idx: dict[int, str] = {}
    for idxs in buckets.values():
        distinct_sources = {
            str((getattr(created_pairs[i][0], "read_pool", None) or {}).get("source_dataset_id") or "")
            for i in idxs
        }
        if len(idxs) >= 2 and len(distinct_sources) >= 2:
            tid = _next_id(tree, "twin")
            for i in idxs:
                twin_id_for_idx[i] = tid

    nodes: list[dict[str, Any]] = []
    for idx, (ds, rec) in enumerate(created_pairs):
        src_id = str((getattr(ds, "read_pool", None) or {}).get("source_dataset_id") or "")
        node = _upsert_popout_node(
            tree,
            state,
            ds,
            rec,
            twin_group_id=twin_id_for_idx.get(idx),
            cluster_labels=clabels_by_source.get(src_id),
            meta_locus_name=meta_by_source.get(src_id),
        )
        nodes.append(node)
    return nodes


def record_popout_batch(
    state: Any,
    created_pairs: list[tuple[Any, ReadPoolRecord]],
    req_payload: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Record a newly committed pop-out batch in the tree, acquiring ``state_lock(state)``."""
    if not created_pairs:
        return []
    from services.genome_loading import state_lock

    with state_lock(state):
        return record_popout_batch_locked(state, created_pairs, req_payload=req_payload)


def sync_popout_node(state: Any, dataset_id: str, *, skip_cache_stat: bool = False) -> Optional[dict[str, Any]]:
    """Sync a live pop-out dataset's latest metadata/membership into the tree (refresh, freeze, restore)."""
    from services.genome_loading import state_lock

    with state_lock(state):
        base = _base_state(state)
        ds = base.datasets.get(dataset_id)
        rec = get_pool_record(base, dataset_id)
        if ds is None or rec is None or not getattr(ds, "read_pool", None):
            return None
        tree = _tree_state(base)
        return _upsert_popout_node(tree, base, ds, rec, skip_cache_stat=skip_cache_stat)


def on_dataset_closed(state: Any, dataset_id: str) -> None:
    """Called when a dataset is closed (×): keep its tree node (greyed / closed) instead of deleting it."""
    base = _base_state(state)
    if base.__dict__.get("_popout_tree_trimming"):
        return
    tree = base.__dict__.get("_popout_tree")
    if not isinstance(tree, dict):
        return
    node = tree["nodes"].get(dataset_id)
    if node is None:
        return
    ds = base.datasets.get(dataset_id)
    rec = get_pool_record(base, dataset_id)
    # Preserve authoritative saved read-ID list when opened with missing IDs (H4).
    if (
        ds is not None
        and rec is not None
        and node.get("kind") == "popout"
        and int(node.get("missing_read_ids_count") or 0) == 0
    ):
        tree["payloads"][dataset_id] = _payload_from_record(ds, rec)
        meta = getattr(ds, "read_pool", None) or rec.metadata or {}
        node["count"] = int(meta.get("count", len(rec.members)))
        node["fit_count"] = int(meta.get("fit_count", len(rec.fit_members)))
        node["refill_count"] = int(meta.get("refill_count", max(0, len(rec.members) - len(rec.fit_members))))
        node["membership_digest"] = str(meta.get("membership_digest") or membership_digest(rec.members))
        node["mode"] = meta.get("mode", node.get("mode"))
    node["status"] = "closed"
    node["cache_bytes"] = 0
    node["cache_materialized"] = False
    node["artifact_key"] = None


def _reconcile_locked(state: Any, *, skip_cache_stat: bool = False) -> dict[str, Any]:
    """Ensure `_popout_tree` reflects every live pop-out dataset, open/closed status, gene label, and cache bytes."""
    base = _base_state(state)
    tree = _tree_state(base)

    # Backfill any live pop-out datasets not yet recorded in the tree.
    for did in list(getattr(base, "dataset_order", ())):
        ds = base.datasets.get(did)
        if ds is None or not getattr(ds, "read_pool", None):
            continue
        rec = get_pool_record(base, did)
        if rec is None:
            continue
        if did not in tree["nodes"]:
            _upsert_popout_node(tree, base, ds, rec, skip_cache_stat=skip_cache_stat)

    # Refresh live status, cache size, labels, and nearest-gene window label.
    for nid in list(tree["node_order"]):
        node = tree["nodes"].get(nid)
        if node is None:
            continue
        live_ds = base.datasets.get(nid)
        # Verify kind compatibility before treating a live dataset as this tree node (H2).
        is_matching_live = (
            live_ds is not None
            and (
                (node.get("kind") == "popout" and bool(getattr(live_ds, "read_pool", None)))
                or (node.get("kind") == "source" and not getattr(live_ds, "read_pool", None))
            )
        )
        if is_matching_live:
            node["status"] = "open"
            node["color"] = str(getattr(live_ds, "color", None) or node.get("color") or "#4b5563")
            if node.get("kind") == "popout":
                if not skip_cache_stat:
                    cbytes, materialized, akey = _live_cache_info(base, nid)
                    node["cache_bytes"] = cbytes
                    node["cache_materialized"] = materialized
                    node["artifact_key"] = akey
                meta = getattr(live_ds, "read_pool", None)
                if isinstance(meta, dict):
                    node["mode"] = meta.get("mode", node.get("mode"))
                    if int(node.get("missing_read_ids_count") or 0) == 0:
                        node["count"] = int(meta.get("count", node.get("count", 0)))
                        node["fit_count"] = int(meta.get("fit_count", node.get("fit_count", 0)))
                        node["refill_count"] = int(meta.get("refill_count", node.get("refill_count", 0)))
                        node["membership_digest"] = str(meta.get("membership_digest") or node.get("membership_digest") or "")
        else:
            node["status"] = "closed"
            node["cache_bytes"] = 0
            node["cache_materialized"] = False
            node["artifact_key"] = None

        if node.get("kind") == "popout" and not node.get("window_gene_label") and node.get("window") and not node.get("meta_locus_name"):
            glabel = _gene_label_for_window(
                base,
                node["window"],
                node.get("meta_locus_name"),
                panel_genome_key=node.get("panel_genome_key"),
            )
            if glabel:
                node["window_gene_label"] = glabel
                if is_matching_live and isinstance(getattr(live_ds, "read_pool", None), dict):
                    live_ds.read_pool["window_gene_label"] = glabel

    return tree


def _serialize_tree_locked(state: Any, tree: dict[str, Any], *, include_members: bool = False) -> dict[str, Any]:
    seen_artifacts: dict[str, int] = {}
    nodes_out: dict[str, Any] = {}
    for nid in tree["node_order"]:
        node = tree["nodes"].get(nid)
        if node is None:
            continue
        item = _strip_internal_fields(node)
        akey = item.get("artifact_key")
        if akey and item.get("cache_bytes", 0) > 0 and akey not in seen_artifacts:
            seen_artifacts[akey] = int(item["cache_bytes"])
        if include_members and nid in tree["payloads"]:
            item["members"] = list(tree["payloads"][nid].get("members") or [])
        nodes_out[nid] = item

    undo_stack = tree.get("undo_stack") or []
    redo_stack = tree.get("redo_stack") or []
    return {
        "success": True,
        "schema": TREE_SCHEMA,
        "nodes": nodes_out,
        "node_order": [nid for nid in tree["node_order"] if nid in nodes_out],
        "folders": copy.deepcopy(tree.get("folders") or []),
        "window_names": dict(tree.get("window_names") or {}),
        "total_cache_bytes": sum(seen_artifacts.values()),
        "can_undo": len(undo_stack) > 0,
        "can_redo": len(redo_stack) > 0,
        "undo_label": undo_stack[-1]["label"] if undo_stack else None,
        "redo_label": redo_stack[-1]["label"] if redo_stack else None,
    }


def get_tree_payload(state: Any, *, include_members: bool = False) -> dict[str, Any]:
    from services.genome_loading import state_lock

    with state_lock(state):
        tree = _reconcile_locked(state)
        return _serialize_tree_locked(state, tree, include_members=include_members)


# ---------------------------------------------------------------------------
# Source BAM verification & missing saved read-ID check (H4, H6, M7)
# ---------------------------------------------------------------------------

def _scan_present_member_ids(
    state: Any,
    source_paths: list[str],
    windows: list[dict[str, Any]],
    saved_members: list[str],
    *,
    saved_policy: Optional[dict[str, Any]] = None,
    admissions: Optional[list[dict[str, Any]]] = None,
    contig_links: Optional[dict] = None,
) -> tuple[set[str], list[str]]:
    """Scan readable source BAM(s) across saved admission windows applying ReadPolicy (`record_exclusion`)
    to determine exactly which saved read IDs are present (NO re-clustering).

    Returns ``(matched_ids, read_errors)`` so damaged/unindexed BAMs never abort import/restore (H6).
    """
    from services.graph_lift import lift_hidden_predicate
    from services.legacy_frame import bam_legacy_frame_for
    from services.read_policy import ReadPolicy, policy_from_dict
    from services.read_pools import _query_windows, _record_matches_members
    from services.read_selection import base_read_id
    from services.record_offsets import region_records
    from services.remote_sources.opening import open_alignment_file
    from services.signal_bam_input import record_exclusion, terminal_gap_rejected
    from services.signal_evidence import signal_header
    from utils.chrom import resolve_reference_name

    effective_policy = (
        policy_from_dict(saved_policy)
        if isinstance(saved_policy, dict) and saved_policy
        else ReadPolicy.capture(_base_state(state))
    )
    norm_adm = normalize_admissions(
        admissions if isinstance(admissions, list) and admissions else None,
        windows=windows,
        member_ids=saved_members,
        default_policy=effective_policy,
    )
    matched: set[str] = set()
    read_errors: list[str] = []

    for src_path in source_paths:
        if "://" not in str(src_path) and not os.path.isfile(str(src_path)):
            continue
        try:
            with open_alignment_file(src_path, "rb") as bam:
                header_dict = bam.header.to_dict()
                signal_provenance = signal_header(header_dict)
                lift_hidden = lift_hidden_predicate(bam.header)
                legacy_frame = bam_legacy_frame_for(src_path, bam.header)

                for adm in norm_adm:
                    slice_policy = adm["_policy_obj"]
                    slice_wanted_exact = set(adm["members"])
                    slice_wanted_base: set[str] = set(slice_wanted_exact)
                    for rid in slice_wanted_exact:
                        base = base_read_id(rid)
                        if base:
                            slice_wanted_base.add(base)
                    for win in adm["windows"]:
                        want_chrom = win["chrom"]
                        bam_chrom = resolve_reference_name(want_chrom, bam.references, links=contig_links)
                        if bam_chrom is None:
                            continue
                        for seg_lo, seg_hi in _query_windows(_base_state(state), want_chrom, win["start"], win["end"]):
                            region_for_check = {"chrom": want_chrom, "start": seg_lo, "end": seg_hi}
                            fetched: list[Any] = []
                            present_qnames: set[str] = set()
                            qname_counts: dict[str, int] = {}
                            for read in region_records(
                                bam,
                                src_path,
                                bam_chrom,
                                seg_lo,
                                seg_hi,
                                named=True,
                                keep=slice_wanted_base.__contains__,
                            ):
                                if read.is_unmapped or read.is_secondary:
                                    continue
                                qn = read.query_name
                                if not qn or qn not in slice_wanted_base:
                                    continue
                                present_qnames.add(qn)
                                qname_counts[qn] = qname_counts.get(qn, 0) + 1
                                fetched.append(read)
                            gap_rejected = (
                                terminal_gap_rejected(
                                    src_path,
                                    bam_chrom,
                                    seg_lo,
                                    seg_hi,
                                    slice_policy.max_terminal_gap,
                                    records=fetched,
                                    min_fp_quality=slice_policy.min_fp_quality,
                                )
                                if fetched
                                else frozenset()
                            )
                            qname_occ: dict[str, int] = {}
                            for read in fetched:
                                qname = read.query_name
                                if not qname or qname not in slice_wanted_base:
                                    continue
                                if lift_hidden is not None and lift_hidden(read):
                                    continue
                                occ = qname_occ.get(qname, 0)
                                qname_occ[qname] = occ + 1
                                mkey = _record_matches_members(
                                    qname,
                                    occ,
                                    slice_wanted_exact,
                                    slice_wanted_base,
                                    present_qnames=present_qnames,
                                    qname_counts=qname_counts,
                                )
                                if mkey is None:
                                    continue
                                why = record_exclusion(
                                    read,
                                    signal_provenance,
                                    region_for_check,
                                    slice_policy,
                                    legacy_frame=legacy_frame,
                                    gap_rejected=gap_rejected,
                                )
                                if why is not None:
                                    continue
                                matched.add(mkey)
        except Exception as exc:
            read_errors.append(f"{os.path.basename(str(src_path))}: {exc}")

    return matched, read_errors


def _normalize_saved_fps(raw_fps: Any) -> dict[str, dict[str, Any]]:
    if isinstance(raw_fps, dict):
        return {str(k): dict(v) for k, v in raw_fps.items() if isinstance(v, dict)}
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_fps, list):
        for item in raw_fps:
            if isinstance(item, dict) and item.get("path"):
                out[str(item["path"])] = {k: v for k, v in item.items() if k != "path"}
    return out


def check_node_source_bams(
    state: Any,
    node_label: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Check a pop-out node's source BAMs against its authoritative saved read-ID list.

    - Fast path: ONLY when every source path is local, exists on disk, and matches its saved
      fingerprint 1:1 (never silently assumes remote or mixed remote+local sources are intact; H4).
    - Partial multi-BAM path: when some source BAMs are missing/unreadable but others survive,
      still scans the surviving BAMs so surviving saved read IDs remain available (M7, H6).
    - Changed/damaged path: never raises raw BAM errors; converts unreadable files into clean
      per-node warnings (H6).
    """
    from services.plasmid_reconcile import contig_links as get_contig_links
    from services.session_files import file_fingerprint

    saved_members = canonical_members(payload.get("members") or [])
    expected = len(saved_members)
    source_paths = [str(p) for p in (payload.get("source_paths") or []) if p]
    local_paths = [p for p in source_paths if "://" not in p]
    remote_paths = [p for p in source_paths if "://" in p]
    saved_fps = _normalize_saved_fps(payload.get("source_fingerprints"))

    missing_files = [p for p in local_paths if not os.path.isfile(p)]
    present_paths = [p for p in source_paths if ("://" in p) or os.path.isfile(p)]

    if not source_paths or not present_paths:
        msg = (
            f"Source BAM missing for '{node_label}': {', '.join(os.path.basename(p) for p in missing_files) or 'no source path'}. "
            f"{expected:,} saved read IDs cannot be verified."
        )
        return {
            "label": node_label,
            "expected": expected,
            "available": 0,
            "missing": expected,
            "source_missing": True,
            "source_changed": False,
            "missing_files": missing_files,
            "present_paths": [],
            "available_members": [],
            "missing_sample": saved_members[:10],
            "warning": msg,
        }

    # Fast fingerprint check ONLY when all sources are local, all exist, and every saved fingerprint matches (H4).
    fingerprints_match = False
    if not remote_paths and not missing_files and local_paths and saved_fps:
        norm_local = {os.path.abspath(p): p for p in local_paths}
        norm_saved = {os.path.abspath(k): v for k, v in saved_fps.items()}
        if set(norm_local.keys()) == set(norm_saved.keys()):
            fingerprints_match = all(
                file_fingerprint(raw_p) == norm_saved[abs_p] for abs_p, raw_p in norm_local.items()
            )

    if fingerprints_match:
        return {
            "label": node_label,
            "expected": expected,
            "available": expected,
            "missing": 0,
            "source_missing": False,
            "source_changed": False,
            "missing_files": [],
            "present_paths": list(present_paths),
            "available_members": saved_members,
            "missing_sample": [],
            "warning": None,
        }

    # Changed, remote, partially missing, or unfingerprinted source(s): scan surviving readable BAM(s).
    meta = payload.get("read_pool") if isinstance(payload.get("read_pool"), dict) else {}
    windows = payload.get("windows") or meta.get("windows") or ([meta["origin"]] if isinstance(meta.get("origin"), dict) else [])
    if not windows:
        msg = f"Source BAM changed for '{node_label}', and no saved window is available to verify {expected:,} read IDs."
        return {
            "label": node_label,
            "expected": expected,
            "available": 0,
            "missing": expected,
            "source_missing": bool(missing_files),
            "source_changed": True,
            "missing_files": missing_files,
            "present_paths": list(present_paths),
            "available_members": [],
            "missing_sample": saved_members[:10],
            "warning": msg,
        }

    links = get_contig_links(_base_state(state))
    present_set, read_errors = _scan_present_member_ids(
        state,
        present_paths,
        windows,
        saved_members,
        saved_policy=payload.get("source_policy"),
        admissions=payload.get("admissions"),
        contig_links=links,
    )
    available_members = [m for m in saved_members if m in present_set]
    missing_members = [m for m in saved_members if m not in present_set]
    missing_count = len(missing_members)
    available_count = len(available_members)

    # Filter out paths that threw read errors so materialization skips damaged BAMs when others survive.
    err_basenames = {e.split(":", 1)[0] for e in read_errors}
    usable_paths = [p for p in present_paths if os.path.basename(p) not in err_basenames] or list(present_paths)

    parts: list[str] = []
    if missing_files:
        parts.append(f"Missing source BAM(s) ({', '.join(os.path.basename(p) for p in missing_files)})")
    if read_errors:
        parts.append(f"Unreadable source BAM(s) ({'; '.join(read_errors)})")
    prefix = "; ".join(parts) if parts else "Source BAM changed"

    if missing_count > 0:
        msg = (
            f"{prefix} for '{node_label}': "
            f"{missing_count:,} of {expected:,} saved read IDs are missing ({available_count:,} available)."
        )
    elif parts:
        msg = f"{prefix} for '{node_label}', but all {expected:,} saved read IDs are still present in surviving sources."
    elif remote_paths:
        msg = None  # Remote scan succeeded with all saved read IDs confirmed present.
    else:
        msg = (
            f"Source BAM changed for '{node_label}', "
            f"but all {expected:,} saved read IDs are still present."
        )

    return {
        "label": node_label,
        "expected": expected,
        "available": available_count,
        "missing": missing_count,
        "source_missing": bool((missing_files or read_errors) and available_count == 0),
        "source_changed": bool(not missing_files and not read_errors and not remote_paths) or bool(missing_count > 0),
        "missing_files": missing_files,
        "read_errors": read_errors,
        "present_paths": usable_paths,
        "available_members": available_members,
        "missing_sample": missing_members[:10],
        "warning": msg,
    }


# ---------------------------------------------------------------------------
# Lazy node open / restore (closed -> open on click) (H4, H5, M4, M6, M7)
# ---------------------------------------------------------------------------

def _filter_admissions_to_members(admissions: list[dict[str, Any]], keep: set[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for adm in admissions:
        if not isinstance(adm, dict):
            continue
        mems = [m for m in (adm.get("members") or []) if m in keep]
        if mems:
            out.append({
                "members": canonical_members(mems),
                "windows": [dict(w) for w in (adm.get("windows") or [])],
                "policy": dict(adm.get("policy") or {}),
            })
    return out


def open_tree_nodes(
    state: Any,
    node_ids: Iterable[str],
    *,
    allow_missing: bool = True,
    partial_ok: bool = False,
) -> dict[str, Any]:
    """Ensure the requested tree node(s) are open live datasets (lazily materializing closed pop-outs).

    - Prepares all datasets off-lock, verifies actual materialized membership against saved IDs (H4),
      and commits atomically under ONE ``state_lock`` after validating tree identity & node tokens
      so concurrent trims or session replacements can never resurrect nodes (H5).
    - When ``partial_ok=False`` (default), any failure rolls back cleanly with zero leaked datasets (M6).
    - When ``partial_ok=True``, per-node failures are reported in ``failed_nodes`` while valid nodes open.
    """
    from services.cluster_popout import (
        _assign_panel_genome_if_present,
        _inherit_source_metadata,
        _panel_genome_key_for,
        default_cluster_color,
    )
    from services.dataset_registration import prepare_read_pool_dataset
    from services.file_handles import release_dataset_handles
    from services.genome_loading import state_lock
    from services.plasmid_reconcile import contig_links as get_contig_links
    from services.read_policy import ReadPolicy, policy_from_dict
    from state.browser_state import build_chrom_map

    wanted_ids = list(dict.fromkeys(str(nid) for nid in node_ids if nid))
    if not wanted_ids:
        raise ReadPoolError("No pop-out tree node IDs specified.", status_code=400)

    base = _base_state(state)
    # Acquire per-node locks in sorted order to avoid deadlocks on concurrent multi-node opens.
    open_locks = [_node_open_lock(base, nid) for nid in sorted(wanted_ids)]
    for lk in open_locks:
        lk.acquire()

    staged_entries: list[dict[str, Any]] = []
    retained_refs: list[tuple[str, str]] = []
    prepared_datasets: list[Any] = []
    already_open_dicts: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    missing_by_node: dict[str, dict[str, Any]] = {}
    failed_nodes: list[dict[str, Any]] = []

    try:
        # Phase 1: Snapshot tree identity, node tokens, and payloads under state_lock.
        snapshots: dict[str, tuple[dict[str, Any], dict[str, Any], Optional[dict[str, Any]], Any]] = {}
        with state_lock(base):
            tree = _reconcile_locked(base)
            expected_tree_obj = tree
            for nid in wanted_ids:
                node = tree["nodes"].get(nid)
                if node is None:
                    err = ReadPoolError(f"Pop-out tree node not found: {nid!r}", status_code=404)
                    if not partial_ok:
                        raise err
                    failed_nodes.append({"node_id": nid, "label": nid, "error": str(err)})
                    continue
                live_ds = base.datasets.get(nid)
                if live_ds is not None:
                    is_pop = bool(getattr(live_ds, "read_pool", None))
                    if (node.get("kind") == "popout" and is_pop) or (node.get("kind") == "source" and not is_pop):
                        already_open_dicts[nid] = live_ds.to_dict()
                        continue
                    err = ReadPoolError(
                        f"Cannot open '{node.get('custom_name') or node.get('label') or nid}': dataset ID {nid!r} is occupied by another dataset.",
                        status_code=409,
                    )
                    if not partial_ok:
                        raise err
                    failed_nodes.append({"node_id": nid, "label": str(node.get("label") or nid), "error": str(err)})
                    continue
                snapshots[nid] = (
                    copy.deepcopy(node),
                    copy.deepcopy(tree["payloads"].get(nid)) if nid in tree["payloads"] else {},
                    expected_tree_obj,
                    node.get("_token"),
                )

        # Phase 2: Prepare / materialize every closed node OFF-lock.
        need_chroms = not bool(getattr(base, "chroms", None))
        for nid in wanted_ids:
            if nid not in snapshots:
                continue
            node_snap, payload_snap, expected_tree_obj, expected_token = snapshots[nid]
            label = str(node_snap.get("custom_name") or node_snap.get("label") or nid)
            try:
                if node_snap.get("kind") == "source":
                    src_paths = [str(p) for p in (node_snap.get("source_paths") or []) if p]
                    if not src_paths:
                        raise ReadPoolError(f"Source dataset {label!r} has no saved file paths.", status_code=400)
                    for p in src_paths:
                        if "://" not in p and not os.path.isfile(p):
                            raise ReadPoolError(f"Source file not found: {p}", status_code=404)
                    path_arg = src_paths if len(src_paths) > 1 else src_paths[0]
                    ds_obj, chroms = prepare_read_pool_dataset(
                        nid,
                        path_arg,
                        label=label,
                        configure=lambda d, _n=node_snap: (
                            setattr(d, "color", _n.get("color") or d.color),
                            setattr(d, "molecule_groups", [list(g) for g in (_n.get("source_molecule_groups") or [])])
                            if _n.get("source_molecule_groups") else None,
                        ),
                        need_chroms=need_chroms,
                    )
                    need_chroms = False
                    prepared_datasets.append(ds_obj)
                    staged_entries.append({
                        "kind": "source",
                        "nid": nid,
                        "ds_obj": ds_obj,
                        "chroms": chroms,
                        "expected_tree": expected_tree_obj,
                        "expected_token": expected_token,
                    })
                    continue

                if not isinstance(payload_snap, dict) or not payload_snap.get("members"):
                    raise ReadPoolError(
                        f"Saved read-ID list is unavailable for pop-out {label!r}.",
                        status_code=409,
                    )

                canonical_saved = canonical_members(payload_snap.get("members") or [])
                saved_expected = len(canonical_saved)
                check = check_node_source_bams(base, label, payload_snap)
                if check["source_missing"]:
                    raise ReadPoolError(check["warning"], status_code=404)
                if check["missing"] > 0 and not allow_missing:
                    raise ReadPoolError(check["warning"], status_code=409)
                if check["available"] <= 0:
                    raise ReadPoolError(
                        f"Cannot open '{label}': all {check['expected']:,} saved read IDs are missing from the source BAM.",
                        status_code=409,
                    )

                active_members = canonical_members(check["available_members"])
                active_set = set(active_members)
                meta = copy.deepcopy(payload_snap.get("read_pool") or {})
                all_source_paths = [str(p) for p in (payload_snap.get("source_paths") or node_snap.get("source_paths") or []) if p]
                usable_paths = [str(p) for p in (check.get("present_paths") or all_source_paths) if p]
                usable_norm = set(_norm_paths(usable_paths))
                windows = payload_snap.get("windows") or meta.get("windows") or ([node_snap["window"]] if node_snap.get("window") else [])
                saved_policy = payload_snap.get("source_policy")
                policy = policy_from_dict(saved_policy) if isinstance(saved_policy, dict) and saved_policy else ReadPolicy.capture(base)
                saved_admissions = payload_snap.get("admissions")
                filtered_admissions = (
                    _filter_admissions_to_members(saved_admissions, active_set)
                    if isinstance(saved_admissions, list) and saved_admissions
                    else None
                )
                portable_mol_groups = [
                    [str(p), str(g)]
                    for p, g in (payload_snap.get("source_molecule_groups") or node_snap.get("source_molecule_groups") or [])
                    if p and g and (("://" in str(p) and str(p) in usable_norm) or ("://" not in str(p) and os.path.abspath(str(p)) in usable_norm))
                ]
                links = get_contig_links(base)

                mat = materialize_read_pool_bams(
                    base,
                    usable_paths,
                    windows,
                    active_members,
                    policy=policy,
                    contig_links=links,
                    source_molecule_groups=portable_mol_groups,
                    admissions=filtered_admissions,
                    retain_ref=True,
                )
                art_pair = (mat["artifact_key"], mat["dir"])
                retained_refs.append(art_pair)

                # Post-materialization verification against canonical authoritative saved IDs (H4)!
                matched_set = frozenset(mat["matched_members"])
                actual_missing_ids = [m for m in canonical_saved if m not in matched_set]
                actual_missing_count = len(actual_missing_ids)
                actual_available = len(canonical_saved) - actual_missing_count

                eff_warning = check["warning"]
                if actual_missing_count > 0:
                    eff_warning = (
                        f"Source BAM changed for '{label}': "
                        f"{actual_missing_count:,} of {saved_expected:,} saved read IDs are missing ({actual_available:,} materialized)."
                    )
                    if not allow_missing:
                        raise ReadPoolError(eff_warning, status_code=409)

                if eff_warning:
                    warnings.append(eff_warning)
                if actual_missing_count > 0 or check["source_changed"] or check["missing_files"]:
                    missing_by_node[nid] = {
                        "label": label,
                        "missing": actual_missing_count,
                        "expected": saved_expected,
                        "available": actual_available,
                        "source_changed": bool(check["source_changed"] or actual_missing_count > 0),
                        "source_missing": False,
                        "warning": eff_warning,
                    }

                starting_set = frozenset(canonical_members(payload_snap.get("starting_members") or active_members)) & matched_set
                fit_set = frozenset(canonical_members(payload_snap.get("fit_members") or [])) & matched_set
                mode = normalize_mode(meta.get("mode") or node_snap.get("mode") or "follow")
                src_id = meta.get("source_dataset_id") or node_snap.get("parent_id")
                src_ds = base.datasets.get(src_id) if src_id else None
                recipe = node_snap.get("recipe") if isinstance(node_snap.get("recipe"), dict) else {}

                restored_meta = copy.deepcopy(meta)
                restored_meta.setdefault("version", 1)
                restored_meta.setdefault("kind", "cluster")
                restored_meta["mode"] = mode
                if not restored_meta.get("source_identity") and recipe.get("source_identity"):
                    restored_meta["source_identity"] = recipe["source_identity"]
                if not restored_meta.get("fit_model") and recipe.get("fit_model"):
                    restored_meta["fit_model"] = copy.deepcopy(recipe["fit_model"])
                restored_meta["source_paths"] = list(all_source_paths)
                restored_meta["library_indices"] = list(mat["library_indices"])
                restored_meta["windows"] = [dict(w) for w in mat["windows"]]
                restored_meta["count"] = len(matched_set)
                restored_meta["fit_count"] = len(fit_set)
                restored_meta["refill_count"] = len(matched_set - fit_set)
                restored_meta["membership_digest"] = mat["membership_digest"]
                if node_snap.get("twin_group_id"):
                    restored_meta["twin_group_id"] = node_snap["twin_group_id"]
                if node_snap.get("window_gene_label"):
                    restored_meta["window_gene_label"] = node_snap["window_gene_label"]
                if node_snap.get("meta_locus_name"):
                    restored_meta["meta_locus_name"] = node_snap["meta_locus_name"]
                if node_snap.get("step_label"):
                    restored_meta["step_label"] = node_snap["step_label"]
                if mode == "follow":
                    saved_ident = restored_meta.get("source_identity") or ""
                    if src_ds is None:
                        restored_meta["follow_status"] = "paused"
                        restored_meta["follow_pause_reason"] = "Source dataset is not open; keeping frozen molecules."
                    elif (
                        actual_missing_count > 0
                        or check["source_changed"]
                        or (saved_ident and src_ds.to_dict().get("source_identity") != saved_ident)
                    ):
                        restored_meta["follow_status"] = "paused"
                        restored_meta["follow_pause_reason"] = "Source dataset changed; keeping frozen molecules."
                    else:
                        restored_meta["follow_status"] = "active"
                        restored_meta["follow_pause_reason"] = None

                mat_paths = mat["paths"]
                path_arg = mat_paths if len(mat_paths) > 1 else mat_paths[0]
                color = node_snap.get("color") or default_cluster_color((restored_meta.get("cluster_ids") or [0])[0])

                def _configure(ds_obj, _rm=restored_meta, _src=src_ds, _mg=mat.get("molecule_groups"), _pmg=portable_mol_groups, _c=color):
                    ds_obj.color = _c
                    ds_obj.read_pool = copy.deepcopy(_rm)
                    _inherit_source_metadata(_src, ds_obj, remapped_groups=_mg, portable_groups=_pmg)

                ds_obj, chroms = prepare_read_pool_dataset(
                    nid,
                    path_arg,
                    label=label,
                    configure=_configure,
                    need_chroms=need_chroms,
                )
                need_chroms = False
                prepared_datasets.append(ds_obj)

                restored_admissions = (
                    strip_admission_runtime(filtered_admissions)
                    if filtered_admissions
                    else [{"members": sorted(matched_set), "windows": [dict(w) for w in mat["windows"]], "policy": policy.as_dict()}]
                )
                rec = ReadPoolRecord(
                    dataset_id=nid,
                    metadata=copy.deepcopy(ds_obj.read_pool),
                    members=matched_set,
                    starting_members=starting_set or matched_set,
                    fit_members=fit_set,
                    windows=[dict(w) for w in mat["windows"]],
                    source_paths=list(all_source_paths),
                    source_fingerprints=compute_source_fingerprints(usable_paths),
                    materialized_dir=mat["dir"],
                    materialized_paths=list(mat_paths),
                    artifact_key=mat["artifact_key"],
                    source_policy=policy.as_dict(),
                    admissions=restored_admissions,
                    library_indices=list(mat["library_indices"]),
                    source_molecule_groups=portable_mol_groups,
                )
                gkey = restored_meta.get("panel_genome_key") or (_panel_genome_key_for(base, src_id) if src_id and src_ds is not None else None)
                staged_entries.append({
                    "kind": "popout",
                    "nid": nid,
                    "ds_obj": ds_obj,
                    "chroms": chroms,
                    "rec": rec,
                    "art_pair": art_pair,
                    "gkey": gkey,
                    "expected_tree": expected_tree_obj,
                    "expected_token": expected_token,
                    "actual_missing": actual_missing_count,
                    "saved_expected": saved_expected,
                    "eff_warning": eff_warning,
                })
            except Exception as exc:
                if not partial_ok:
                    raise
                msg = str(exc)
                warnings.append(msg)
                failed_nodes.append({"node_id": nid, "label": label, "error": msg})

        # Phase 3: Atomically validate tree identity + node tokens and publish ALL staged datasets under ONE state_lock (H5, M6).
        opened_by_id: dict[str, dict[str, Any]] = dict(already_open_dicts)
        with state_lock(base):
            cur_tree = base.__dict__.get("_popout_tree")
            for entry in staged_entries:
                nid = entry["nid"]
                if cur_tree is not entry["expected_tree"]:
                    err = ReadPoolError("Workspace session was replaced while reopening pop-out.", status_code=409)
                    if not partial_ok:
                        raise err
                    failed_nodes.append({"node_id": nid, "label": nid, "error": str(err)})
                    continue
                cur_node = cur_tree["nodes"].get(nid)
                if cur_node is None or cur_node.get("_token") != entry["expected_token"]:
                    err = ReadPoolError(f"Pop-out node {nid!r} was trimmed or replaced while reopening.", status_code=409)
                    if not partial_ok:
                        raise err
                    failed_nodes.append({"node_id": nid, "label": nid, "error": str(err)})
                    continue
                if nid in base.datasets:
                    opened_by_id[nid] = base.datasets[nid].to_dict()
                    continue

                ds_obj = entry["ds_obj"]
                base.datasets[nid] = ds_obj
                if nid not in base.dataset_order:
                    base.dataset_order.append(nid)
                if ds_obj in prepared_datasets:
                    prepared_datasets.remove(ds_obj)
                if not getattr(base, "chroms", None) and entry.get("chroms") is not None:
                    base.chroms = entry["chroms"]
                    base.chrom_map = build_chrom_map(base.chroms)
                if hasattr(base, "infer_circular_chroms_from_dataset"):
                    base.infer_circular_chroms_from_dataset(ds_obj)

                if entry["kind"] == "popout":
                    register_pool_record(base, entry["rec"], transfer_artifact_ref=True)
                    if entry["art_pair"] in retained_refs:
                        retained_refs.remove(entry["art_pair"])
                    _assign_panel_genome_if_present(base, nid, entry["gkey"])
                    cur_node["status"] = "open"
                    cur_node["count"] = len(entry["rec"].members)
                    cur_node["fit_count"] = len(entry["rec"].fit_members)
                    cur_node["refill_count"] = len(entry["rec"].members - entry["rec"].fit_members)
                    cur_node["missing_read_ids_count"] = entry["actual_missing"]
                    cur_node["expected_read_ids_count"] = entry["saved_expected"]
                    cur_node["missing_warning"] = entry["eff_warning"]
                    cbytes, materialized, akey = _live_cache_info(base, nid)
                    cur_node["cache_bytes"] = cbytes
                    cur_node["cache_materialized"] = materialized
                    cur_node["artifact_key"] = akey
                else:
                    cur_node["status"] = "open"

                opened_by_id[nid] = ds_obj.to_dict()

            tree_payload = _serialize_tree_locked(base, _reconcile_locked(base))

        opened_datasets = [opened_by_id[nid] for nid in wanted_ids if nid in opened_by_id]
        return {
            "success": True,
            "datasets": opened_datasets,
            "warnings": warnings,
            "missing_reads_by_node": missing_by_node,
            "failed_nodes": failed_nodes,
            "tree": tree_payload,
        }
    finally:
        for ds_obj in prepared_datasets:
            release_dataset_handles(ds_obj)
        for akey, adir in retained_refs:
            release_artifact_ref(akey, adir)
        for lk in reversed(open_locks):
            lk.release()


# ---------------------------------------------------------------------------
# Node annotations (rename, notes, folder assignment), folders & window names
# ---------------------------------------------------------------------------

def update_node_metadata(
    state: Any,
    node_id: str,
    *,
    custom_name: Any = ...,
    note: Any = ...,
    folder_id: Any = ...,
) -> dict[str, Any]:
    from services.genome_loading import state_lock

    with state_lock(state):
        base = _base_state(state)
        tree = _reconcile_locked(base)
        node = tree["nodes"].get(node_id)
        if node is None:
            raise ReadPoolError(f"Pop-out tree node not found: {node_id!r}", status_code=404)
        updated_ds = None
        if custom_name is not ...:
            cleaned = str(custom_name).strip() if custom_name is not None else ""
            node["custom_name"] = cleaned or None
            live_ds = base.datasets.get(node_id)
            if live_ds is not None:
                live_ds.label = node["custom_name"] or node["label"]
                updated_ds = live_ds.to_dict()
        if note is not ...:
            node["note"] = str(note or "")
        if folder_id is not ...:
            fid = str(folder_id).strip() if folder_id is not None else ""
            if fid:
                if not any(f["id"] == fid for f in tree["folders"]):
                    raise ReadPoolError(f"Folder not found: {fid!r}", status_code=404)
                node["folder_id"] = fid
            else:
                node["folder_id"] = None
        return {
            "success": True,
            "node": _strip_internal_fields(node),
            **({"dataset": updated_ds} if updated_ds is not None else {}),
            "tree": _serialize_tree_locked(base, tree),
        }


def create_folder(state: Any, name: str, *, parent_id: Optional[str] = None) -> dict[str, Any]:
    from services.genome_loading import state_lock

    cleaned = str(name or "").strip()
    if not cleaned:
        raise ReadPoolError("Folder name cannot be empty.", status_code=400)
    with state_lock(state):
        base = _base_state(state)
        tree = _reconcile_locked(base)
        pid = str(parent_id).strip() if parent_id else None
        if pid and not any(f["id"] == pid for f in tree["folders"]):
            raise ReadPoolError(f"Parent folder not found: {pid!r}", status_code=404)
        folder = {
            "id": _next_id(tree, "folder"),
            "name": cleaned,
            "parent_id": pid,
            "created_at": _now_iso(),
        }
        tree["folders"].append(folder)
        return {"success": True, "folder": copy.deepcopy(folder), "tree": _serialize_tree_locked(base, tree)}


def update_folder(state: Any, folder_id: str, *, name: Any = ..., parent_id: Any = ...) -> dict[str, Any]:
    from services.genome_loading import state_lock

    with state_lock(state):
        base = _base_state(state)
        tree = _reconcile_locked(base)
        folder = next((f for f in tree["folders"] if f["id"] == folder_id), None)
        if folder is None:
            raise ReadPoolError(f"Folder not found: {folder_id!r}", status_code=404)
        if name is not ...:
            cleaned = str(name or "").strip()
            if not cleaned:
                raise ReadPoolError("Folder name cannot be empty.", status_code=400)
            folder["name"] = cleaned
        if parent_id is not ...:
            pid = str(parent_id).strip() if parent_id else None
            if pid == folder_id:
                raise ReadPoolError("A folder cannot be its own parent.", status_code=400)
            if pid:
                if not any(f["id"] == pid for f in tree["folders"]):
                    raise ReadPoolError(f"Parent folder not found: {pid!r}", status_code=404)
                by_id = {f["id"]: f for f in tree["folders"]}
                cur = pid
                while cur:
                    if cur == folder_id:
                        raise ReadPoolError("Circular folder nesting is not allowed.", status_code=400)
                    cur = by_id.get(cur, {}).get("parent_id")
            folder["parent_id"] = pid
        return {"success": True, "folder": copy.deepcopy(folder), "tree": _serialize_tree_locked(base, tree)}


def delete_folder(state: Any, folder_id: str) -> dict[str, Any]:
    """Delete a user folder, unfiling its nodes and re-parenting child folders without deleting any datasets."""
    from services.genome_loading import state_lock

    with state_lock(state):
        base = _base_state(state)
        tree = _reconcile_locked(base)
        folder = next((f for f in tree["folders"] if f["id"] == folder_id), None)
        if folder is None:
            raise ReadPoolError(f"Folder not found: {folder_id!r}", status_code=404)
        parent_id = folder.get("parent_id")
        tree["folders"] = [f for f in tree["folders"] if f["id"] != folder_id]
        for child_f in tree["folders"]:
            if child_f.get("parent_id") == folder_id:
                child_f["parent_id"] = parent_id
        for node in tree["nodes"].values():
            if node.get("folder_id") == folder_id:
                node["folder_id"] = parent_id
        return {"success": True, "tree": _serialize_tree_locked(base, tree)}


def set_window_name(state: Any, window_key: str, name: Optional[str]) -> dict[str, Any]:
    from services.genome_loading import state_lock

    key = str(window_key or "").strip()
    if not key:
        raise ReadPoolError("window_key is required.", status_code=400)
    with state_lock(state):
        base = _base_state(state)
        tree = _reconcile_locked(base)
        cleaned = str(name).strip() if name is not None else ""
        if cleaned:
            tree["window_names"][key] = cleaned
        else:
            tree["window_names"].pop(key, None)
        return {"success": True, "window_names": dict(tree["window_names"]), "tree": _serialize_tree_locked(base, tree)}


# ---------------------------------------------------------------------------
# Explicit Trim ("Trim this" re-parents children / "Trim branch" / multi-select) + Scoped Undo/Redo (H2, H3, L1)
# ---------------------------------------------------------------------------

def _descendants_of(nodes: dict[str, dict[str, Any]], root_ids: Iterable[str]) -> set[str]:
    children_of: dict[str, list[str]] = {}
    for nid, node in nodes.items():
        pid = node.get("parent_id")
        if pid:
            children_of.setdefault(pid, []).append(nid)
    seen: set[str] = set()
    stack = list(root_ids)
    while stack:
        cur = stack.pop()
        if cur in seen or cur not in nodes:
            continue
        seen.add(cur)
        for ch in children_of.get(cur, ()):
            if ch not in seen:
                stack.append(ch)
    return seen


def _plan_trim_locked(
    base: Any,
    tree: dict[str, Any],
    node_ids: Iterable[str],
    mode: str,
) -> dict[str, Any]:
    mode_norm = str(mode or "this").strip().lower()
    if mode_norm not in ("this", "branch"):
        raise ReadPoolError(f"Unsupported trim mode {mode!r}; expected 'this' or 'branch'.", status_code=400)

    nodes = tree["nodes"]
    requested = [str(nid) for nid in node_ids if str(nid) in nodes]
    if not requested:
        raise ReadPoolError("Select at least one node in the pop-out tree to trim.", status_code=400)

    if mode_norm == "branch":
        raw_trimmed = _descendants_of(nodes, requested)
    else:
        raw_trimmed = set(requested)

    trimmed_popouts = {nid for nid in raw_trimmed if nodes[nid].get("kind") == "popout"}
    if not trimmed_popouts:
        raise ReadPoolError("No pop-out datasets in selection to trim.", status_code=400)

    # Determine surviving children that need re-parenting ("Trim this").
    reparent_map: dict[str, tuple[Optional[str], Optional[str]]] = {}
    for nid, node in nodes.items():
        if nid in trimmed_popouts or node.get("kind") != "popout":
            continue
        pid = node.get("parent_id")
        if pid in trimmed_popouts:
            anc = pid
            visited: set[str] = {nid}
            while anc and anc in trimmed_popouts and anc not in visited:
                visited.add(anc)
                anc = nodes.get(anc, {}).get("parent_id")
            new_pid = anc if anc and anc not in trimmed_popouts else None
            reparent_map[nid] = (pid, new_pid)

    # Compute exact reads freed & unique cache disk bytes truly reclaimed across ALL workspaces (L1).
    reads_freed = sum(int(nodes[nid].get("count", 0)) for nid in trimmed_popouts)
    reg = pool_registry(base)
    trimmed_ref_counts: dict[str, int] = {}
    artifact_dirs: dict[str, Optional[str]] = {}
    closed_dataset_ids: list[str] = []

    for nid in tree["node_order"]:
        if nid not in trimmed_popouts:
            continue
        live_ds = base.datasets.get(nid)
        rec = reg.get(nid)
        # Only close live datasets that are genuine read-pool pop-outs (H2).
        if live_ds is not None and rec is not None and getattr(live_ds, "read_pool", None):
            closed_dataset_ids.append(nid)
        if rec is not None and rec.artifact_key:
            trimmed_ref_counts[rec.artifact_key] = trimmed_ref_counts.get(rec.artifact_key, 0) + 1
            artifact_dirs.setdefault(rec.artifact_key, rec.materialized_dir)

    cache_bytes_freed = 0
    for akey, drop_refs in trimmed_ref_counts.items():
        global_refs = artifact_ref_count(akey)
        # Reclaimed only if process-wide references drop to 0 (handles forked workspaces accurately; L1).
        if global_refs <= drop_refs:
            cache_bytes_freed += compute_cache_dir_bytes(artifact_dirs.get(akey))

    # Empty source roots with zero remaining pop-out descendants are tidied out of the tree (BAMs stay open).
    remaining_popout_parents: set[str] = set()
    for nid, node in nodes.items():
        if nid in trimmed_popouts or node.get("kind") != "popout":
            continue
        pid = reparent_map[nid][1] if nid in reparent_map else node.get("parent_id")
        cur = pid
        seen: set[str] = set()
        while cur and cur not in seen:
            seen.add(cur)
            remaining_popout_parents.add(cur)
            cur = nodes.get(cur, {}).get("parent_id")
    orphan_sources = {
        nid for nid, node in nodes.items()
        if node.get("kind") == "source" and nid not in remaining_popout_parents
    }

    ordered_trimmed = [nid for nid in tree["node_order"] if nid in trimmed_popouts]
    return {
        "mode": mode_norm,
        "trimmed_popouts": trimmed_popouts,
        "ordered_trimmed": ordered_trimmed,
        "orphan_sources": orphan_sources,
        "reparent_map": reparent_map,
        "closed_dataset_ids": closed_dataset_ids,
        "freed": {
            "datasets": len(trimmed_popouts),
            "reads": reads_freed,
            "cache_bytes": cache_bytes_freed,
        },
    }


def trim_nodes(
    state: Any,
    node_ids: Iterable[str],
    *,
    mode: str = "this",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Explicitly trim pop-out nodes ('this' re-parents children; 'branch' trims descendants), undoable via scoped delta (H3)."""
    from services.genome_loading import state_lock

    with state_lock(state):
        base = _base_state(state)
        tree = _reconcile_locked(base)
        plan = _plan_trim_locked(base, tree, node_ids, mode)
        if dry_run:
            return {
                "success": True,
                "dry_run": True,
                "mode": plan["mode"],
                "freed": plan["freed"],
                "trimmed_node_ids": plan["ordered_trimmed"],
                "reparented_node_ids": sorted(plan["reparent_map"].keys()),
                "closed_dataset_ids": plan["closed_dataset_ids"],
            }

        remove_all = plan["trimmed_popouts"] | plan["orphan_sources"]
        n_ds = plan["freed"]["datasets"]
        n_reads = plan["freed"]["reads"]
        label = f"Trim {n_ds} dataset{'s' if n_ds != 1 else ''} ({n_reads:,} reads)"

        # Scoped inverse delta: stores ONLY the removed nodes/payloads, reparent edges, and open IDs (H3)!
        op_delta = {
            "label": label,
            "mode": plan["mode"],
            "removed_order": [nid for nid in tree["node_order"] if nid in remove_all],
            "removed_nodes": {nid: copy.deepcopy(tree["nodes"][nid]) for nid in remove_all if nid in tree["nodes"]},
            "removed_payloads": {nid: copy.deepcopy(tree["payloads"][nid]) for nid in remove_all if nid in tree["payloads"]},
            "trimmed_popouts": list(plan["ordered_trimmed"]),
            "reparent_changes": {cid: [old_p, new_p] for cid, (old_p, new_p) in plan["reparent_map"].items()},
            "open_trimmed_popouts": list(plan["closed_dataset_ids"]),
        }
        tree["undo_stack"].append(op_delta)
        if len(tree["undo_stack"]) > MAX_UNDO_STEPS:
            del tree["undo_stack"][0]
        tree["redo_stack"].clear()

        # Re-parent surviving children ("Trim this").
        for child_id, (_old_p, new_parent) in plan["reparent_map"].items():
            child_node = tree["nodes"].get(child_id)
            if child_node is not None:
                child_node["parent_id"] = new_parent

        # Close open trimmed pop-out datasets (releasing their private BAM caches).
        base.__dict__["_popout_tree_trimming"] = True
        try:
            for did in plan["closed_dataset_ids"]:
                live_ds = base.datasets.get(did)
                if live_ds is not None and getattr(live_ds, "read_pool", None) and get_pool_record(base, did) is not None:
                    base._remove_dataset_locked(did)
        finally:
            base.__dict__.pop("_popout_tree_trimming", None)

        # Remove trimmed pop-out nodes, payloads, and now-empty source roots.
        for nid in remove_all:
            tree["nodes"].pop(nid, None)
            tree["payloads"].pop(nid, None)
        tree["node_order"] = [nid for nid in tree["node_order"] if nid not in remove_all]
        tree["trimmed_popout_ids"].update(plan["trimmed_popouts"])
        tree["gen"] = int(tree.get("gen", 0)) + 1

        tree = _reconcile_locked(base)
        return {
            "success": True,
            "dry_run": False,
            "mode": plan["mode"],
            "freed": plan["freed"],
            "trimmed_node_ids": plan["ordered_trimmed"],
            "reparented_node_ids": sorted(plan["reparent_map"].keys()),
            "closed_dataset_ids": plan["closed_dataset_ids"],
            "tree": _serialize_tree_locked(base, tree),
        }


def undo_trim(state: Any) -> dict[str, Any]:
    """Undo the most recent trim WITHOUT reverting intervening notes, folders, window names, or new pop-outs (H3, M6)."""
    from services.genome_loading import state_lock

    base = _base_state(state)
    with state_lock(base):
        tree = _reconcile_locked(base)
        if not tree["undo_stack"]:
            raise ReadPoolError("Nothing to undo in pop-out tree.", status_code=400)

        op = tree["undo_stack"].pop()
        restored_ids: list[str] = []
        valid_folder_ids = {f["id"] for f in tree["folders"]}

        # Re-insert ONLY the nodes & payloads removed by this trim op.
        for nid in op["removed_order"]:
            if nid in tree["nodes"]:
                continue  # Already exists (e.g. re-added source root for a subsequent pop-out); preserve current edits!
            raw_node = copy.deepcopy(op["removed_nodes"][nid])
            raw_node["status"] = "open" if nid in base.datasets else "closed"
            raw_node["cache_bytes"] = 0
            raw_node["cache_materialized"] = False
            raw_node["artifact_key"] = None
            raw_node["_token"] = _next_token(tree)
            if raw_node.get("folder_id") and raw_node["folder_id"] not in valid_folder_ids:
                raw_node["folder_id"] = None
            tree["nodes"][nid] = raw_node
            if nid not in tree["node_order"]:
                tree["node_order"].append(nid)
            if nid in op["removed_payloads"]:
                tree["payloads"][nid] = copy.deepcopy(op["removed_payloads"][nid])
            tree["trimmed_popout_ids"].discard(nid)
            restored_ids.append(nid)

        # Restore parent edges ONLY for surviving children still pointing at the reparented target.
        for child_id, (old_parent, new_parent) in (op.get("reparent_changes") or {}).items():
            child_node = tree["nodes"].get(child_id)
            if child_node is not None and child_node.get("parent_id") == new_parent and (old_parent is None or old_parent in tree["nodes"]):
                child_node["parent_id"] = old_parent

        tree["redo_stack"].append(op)
        if len(tree["redo_stack"]) > MAX_UNDO_STEPS:
            del tree["redo_stack"][0]
        tree["gen"] = int(tree.get("gen", 0)) + 1
        to_reopen = [
            nid for nid in (op.get("open_trimmed_popouts") or [])
            if nid in tree["nodes"] and nid not in base.datasets
        ]
        action_label = op["label"]

    restored_datasets: list[dict[str, Any]] = []
    warnings: list[str] = []
    failed_nodes: list[dict[str, Any]] = []
    if to_reopen:
        # partial_ok=True so missing source BAMs leave nodes closed with a clear warning instead of corrupting undo (M6).
        res = open_tree_nodes(base, to_reopen, allow_missing=True, partial_ok=True)
        restored_datasets = res.get("datasets") or []
        warnings = res.get("warnings") or []
        failed_nodes = res.get("failed_nodes") or []

    return {
        "success": True,
        "direction": "undo",
        "action_label": action_label,
        "restored_datasets": restored_datasets,
        "closed_dataset_ids": [],
        "warnings": warnings,
        "failed_nodes": failed_nodes,
        "tree": get_tree_payload(base),
    }


def redo_trim(state: Any) -> dict[str, Any]:
    """Redo the most recently undone trim WITHOUT touching unrelated intervening edits (H3)."""
    from services.genome_loading import state_lock

    base = _base_state(state)
    with state_lock(base):
        tree = _reconcile_locked(base)
        if not tree["redo_stack"]:
            raise ReadPoolError("Nothing to redo in pop-out tree.", status_code=400)

        op = tree["redo_stack"].pop()
        redo_targets = [nid for nid in (op.get("trimmed_popouts") or []) if nid in tree["nodes"]]
        if not redo_targets:
            raise ReadPoolError("Nothing left to redo in pop-out tree.", status_code=400)

        plan = _plan_trim_locked(base, tree, redo_targets, op.get("mode") or "this")
        remove_all = plan["trimmed_popouts"] | plan["orphan_sources"]

        new_undo_op = {
            "label": op["label"],
            "mode": plan["mode"],
            "removed_order": [nid for nid in tree["node_order"] if nid in remove_all],
            "removed_nodes": {nid: copy.deepcopy(tree["nodes"][nid]) for nid in remove_all if nid in tree["nodes"]},
            "removed_payloads": {nid: copy.deepcopy(tree["payloads"][nid]) for nid in remove_all if nid in tree["payloads"]},
            "trimmed_popouts": list(plan["ordered_trimmed"]),
            "reparent_changes": {cid: [old_p, new_p] for cid, (old_p, new_p) in plan["reparent_map"].items()},
            "open_trimmed_popouts": list(plan["closed_dataset_ids"]),
        }
        tree["undo_stack"].append(new_undo_op)
        if len(tree["undo_stack"]) > MAX_UNDO_STEPS:
            del tree["undo_stack"][0]

        for child_id, (_old_p, new_parent) in plan["reparent_map"].items():
            child_node = tree["nodes"].get(child_id)
            if child_node is not None:
                child_node["parent_id"] = new_parent

        base.__dict__["_popout_tree_trimming"] = True
        try:
            for did in plan["closed_dataset_ids"]:
                live_ds = base.datasets.get(did)
                if live_ds is not None and getattr(live_ds, "read_pool", None) and get_pool_record(base, did) is not None:
                    base._remove_dataset_locked(did)
        finally:
            base.__dict__.pop("_popout_tree_trimming", None)

        for nid in remove_all:
            tree["nodes"].pop(nid, None)
            tree["payloads"].pop(nid, None)
        tree["node_order"] = [nid for nid in tree["node_order"] if nid not in remove_all]
        tree["trimmed_popout_ids"].update(plan["trimmed_popouts"])
        tree["gen"] = int(tree.get("gen", 0)) + 1

        tree_payload = _serialize_tree_locked(base, _reconcile_locked(base))
        return {
            "success": True,
            "direction": "redo",
            "action_label": op["label"],
            "restored_datasets": [],
            "closed_dataset_ids": plan["closed_dataset_ids"],
            "warnings": [],
            "failed_nodes": [],
            "tree": tree_payload,
        }


# ---------------------------------------------------------------------------
# Portable standalone Save tree… / Open tree… AND Session export / import (H1, H2, H6, M1, M4, M5, M8, L2)
# ---------------------------------------------------------------------------

def _portable_payload(payload: dict[str, Any], *, cwd: Optional[str] = None) -> dict[str, Any]:
    from services.sessions_endpoint import _portable_path

    raw_fps = _normalize_saved_fps(payload.get("source_fingerprints"))
    return {
        "version": 1,
        "members": canonical_members(payload.get("members") or []),
        "starting_members": canonical_members(payload.get("starting_members") or payload.get("members") or []),
        "fit_members": canonical_members(payload.get("fit_members") or []),
        "windows": [dict(w) for w in (payload.get("windows") or [])],
        "admissions": strip_admission_runtime(payload.get("admissions") or []),
        "source_policy": dict(payload.get("source_policy") or {}),
        "source_paths": [_portable_path(p, cwd=cwd) for p in (payload.get("source_paths") or []) if p],
        "source_molecule_groups": [
            [_portable_path(p, cwd=cwd), str(g)] for p, g in (payload.get("source_molecule_groups") or []) if p and g
        ],
        "source_fingerprints": [
            {"path": _portable_path(p, cwd=cwd), **dict(fp)} for p, fp in sorted(raw_fps.items())
        ],
    }


def _payload_ref_key(portable_payload: dict[str, Any]) -> str:
    raw = json.dumps(portable_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _portable_node(node: dict[str, Any], pool_ref: Optional[str], *, cwd: Optional[str] = None) -> dict[str, Any]:
    from services.sessions_endpoint import _portable_path

    out = _strip_internal_fields(node)
    out["source_paths"] = [_portable_path(p, cwd=cwd) for p in (out.get("source_paths") or []) if p]
    out["source_molecule_groups"] = [
        [_portable_path(p, cwd=cwd), str(g)] for p, g in (out.get("source_molecule_groups") or []) if p and g
    ]
    raw_fps = _normalize_saved_fps(out.get("source_fingerprints"))
    out["source_fingerprints"] = [
        {"path": _portable_path(p, cwd=cwd), **dict(fp)} for p, fp in sorted(raw_fps.items())
    ]
    out.pop("cache_bytes", None)
    out.pop("cache_materialized", None)
    out.pop("artifact_key", None)
    if pool_ref:
        out["pool_ref"] = pool_ref
    return out


def _export_tree_locked(
    state: Any,
    *,
    branch_node_id: Optional[str] = None,
    include_twins: bool = True,
    cwd: Optional[str] = None,
    skip_cache_stat: bool = False,
) -> dict[str, Any]:
    """Caller MUST already hold ``state_lock(state)``. Zero filesystem I/O when ``cwd`` is supplied and ``skip_cache_stat=True``."""
    base = _base_state(state)
    tree = _reconcile_locked(base, skip_cache_stat=skip_cache_stat)
    nodes = tree["nodes"]

    if branch_node_id:
        if branch_node_id not in nodes:
            raise ReadPoolError(f"Branch node not found: {branch_node_id!r}", status_code=404)
        seeds = {branch_node_id}
        if include_twins:
            tgroup = nodes[branch_node_id].get("twin_group_id")
            if tgroup:
                for nid, n in nodes.items():
                    if n.get("twin_group_id") == tgroup:
                        seeds.add(nid)
        included = _descendants_of(nodes, seeds)
        if include_twins:
            twin_groups = {nodes[nid].get("twin_group_id") for nid in included if nodes[nid].get("twin_group_id")}
            if twin_groups:
                extra = {nid for nid, n in nodes.items() if n.get("twin_group_id") in twin_groups}
                included |= _descendants_of(nodes, extra)
        for nid in list(included):
            cur = nodes[nid].get("parent_id")
            seen_anc: set[str] = set()
            while cur and cur in nodes and cur not in seen_anc:
                seen_anc.add(cur)
                included.add(cur)
                cur = nodes[cur].get("parent_id")
        scope = "branch"
    else:
        included = set(nodes.keys())
        scope = "whole"

    ordered_ids = [nid for nid in tree["node_order"] if nid in included]
    read_pools: dict[str, dict[str, Any]] = {}
    nodes_out: dict[str, dict[str, Any]] = {}
    used_folders: set[str] = set()
    used_windows: set[str] = set()
    active_node_ids: list[str] = []

    for nid in ordered_ids:
        node = nodes[nid]
        pool_ref = None
        if node.get("kind") == "popout":
            payload = tree["payloads"].get(nid)
            if payload is not None:
                port = _portable_payload(payload, cwd=cwd)
                pool_ref = _payload_ref_key(port)
                if pool_ref not in read_pools:
                    read_pools[pool_ref] = port
        if node.get("folder_id"):
            used_folders.add(node["folder_id"])
        if node.get("window_key"):
            used_windows.add(node["window_key"])
        if node.get("status") == "open":
            active_node_ids.append(nid)
        nodes_out[nid] = _portable_node(node, pool_ref, cwd=cwd)

    if scope == "whole":
        folders_out = copy.deepcopy(tree["folders"])
        win_names_out = dict(tree["window_names"])
    else:
        f_by_id = {f["id"]: f for f in tree["folders"]}
        keep_f = set(used_folders)
        for fid in list(keep_f):
            cur = f_by_id.get(fid, {}).get("parent_id")
            while cur and cur in f_by_id and cur not in keep_f:
                keep_f.add(cur)
                cur = f_by_id[cur].get("parent_id")
        folders_out = [copy.deepcopy(f) for f in tree["folders"] if f["id"] in keep_f]
        win_names_out = {k: v for k, v in tree["window_names"].items() if k in used_windows}

    return {
        "schema": TREE_SCHEMA,
        "version": TREE_VERSION,
        "created_at": _now_iso(),
        "scope": scope,
        "branch_root_id": branch_node_id,
        "node_order": ordered_ids,
        "nodes": nodes_out,
        "folders": folders_out,
        "window_names": win_names_out,
        "active_node_ids": active_node_ids,
        "read_pools": read_pools,
    }


def export_tree(
    state: Any,
    *,
    branch_node_id: Optional[str] = None,
    include_twins: bool = True,
    cwd: Optional[str] = None,
) -> dict[str, Any]:
    """Export the whole pop-out tree or a single branch as a portable JSON payload (read-ID lists, no BAMs)."""
    from services.genome_loading import state_lock

    if cwd is None:
        cwd = os.getcwd()
    with state_lock(state):
        return _export_tree_locked(
            state,
            branch_node_id=branch_node_id,
            include_twins=include_twins,
            cwd=cwd,
            skip_cache_stat=True,
        )


def _same_node_identity(
    base: Any,
    existing_node: Optional[dict[str, Any]],
    existing_payload: Optional[dict[str, Any]],
    incoming_node: dict[str, Any],
    incoming_payload: Optional[dict[str, Any]],
    nid: str,
) -> bool:
    """Determine whether an incoming standalone-imported node represents the exact same dataset/membership as an existing ID (H2)."""
    live_ds = base.datasets.get(nid)
    inc_kind = incoming_node.get("kind")
    inc_paths = _norm_paths(incoming_node.get("source_paths") or (incoming_payload or {}).get("source_paths") or [])

    if live_ds is not None:
        live_is_pop = bool(getattr(live_ds, "read_pool", None))
        if inc_kind == "source":
            if live_is_pop:
                return False
            live_paths = _norm_paths(getattr(live_ds, "paths", None) or [])
            return bool(inc_paths and live_paths == inc_paths)
        # Incoming popout vs live dataset: must ALSO be a popout with matching native source paths & exact membership!
        if not live_is_pop:
            return False
        live_rec = get_pool_record(base, nid)
        if live_rec is None or not incoming_payload:
            return False
        inc_members = set(canonical_members(incoming_payload.get("members") or []))
        return _norm_paths(live_rec.source_paths) == inc_paths and set(live_rec.members) == inc_members

    if existing_node is not None:
        if existing_node.get("kind") != inc_kind:
            return False
        ex_paths = _norm_paths(existing_node.get("source_paths") or (existing_payload or {}).get("source_paths") or [])
        if inc_kind == "source":
            return bool(inc_paths and ex_paths == inc_paths)
        ex_mems = set(canonical_members((existing_payload or {}).get("members") or []))
        inc_mems = set(canonical_members((incoming_payload or {}).get("members") or []))
        return ex_paths == inc_paths and ex_mems == inc_mems

    return True


def import_tree(
    state: Any,
    tree_data: dict[str, Any],
    *,
    path_mapping: Optional[dict[str, str]] = None,
    merge: bool = True,
    check_only: bool = False,
    open_active: bool = False,
    open_nodes: Optional[list[str]] = None,
    _is_session_restore: bool = False,
) -> dict[str, Any]:
    """Load a standalone saved pop-out tree (whole or branch), checking source BAMs for missing read IDs.

    - Private BAMs are NOT built eagerly on import; they remain a disposable lazily-built cache created
      only when the user clicks/opens a node (or passes ``open_active=True`` / ``open_nodes``).
    - Standalone imports validate identity before reusing any live or existing node ID (H2) and remap
      colliding folder & twin IDs when merging independent trees (M1).
    - Replacement mode (``merge=False``) closes existing live pop-outs outside the imported tree and
      clears obsolete undo/redo history (M5).
    """
    from services.dataset_registration import unique_dataset_id
    from services.genome_loading import state_lock
    from services.session_files import apply_path_mapping

    if not isinstance(tree_data, dict):
        raise ReadPoolError("Tree file must be a JSON object.", status_code=400)
    schema = tree_data.get("schema")
    if schema and schema != TREE_SCHEMA:
        raise ReadPoolError(f"Unsupported pop-out tree schema {schema!r}; expected {TREE_SCHEMA!r}.", status_code=400)
    raw_nodes = tree_data.get("nodes")
    if not isinstance(raw_nodes, dict):
        raise ReadPoolError("Tree file is missing 'nodes'.", status_code=400)

    data = apply_path_mapping(copy.deepcopy(tree_data), path_mapping or {})
    nodes_in: dict[str, dict[str, Any]] = data.get("nodes") or {}
    node_order_in: list[str] = [
        str(nid) for nid in (data.get("node_order") or list(nodes_in.keys()))
        if str(nid) in nodes_in
    ]
    for nid in nodes_in:
        if str(nid) not in node_order_in:
            node_order_in.append(str(nid))
    read_pools_in: dict[str, dict[str, Any]] = data.get("read_pools") or {}

    base = _base_state(state)
    warnings: list[str] = []
    missing_reads_by_node: dict[str, dict[str, Any]] = {}
    source_changed_nodes: list[str] = []
    total_missing_reads = 0

    staged_nodes: dict[str, dict[str, Any]] = {}
    staged_payloads: dict[str, dict[str, Any]] = {}

    for nid in node_order_in:
        raw_node = _strip_internal_fields(nodes_in[nid])
        raw_node["id"] = nid
        raw_node.setdefault("dataset_id", nid)
        raw_node["source_fingerprints"] = _normalize_saved_fps(raw_node.get("source_fingerprints"))
        raw_node["status"] = "closed"
        raw_node["cache_bytes"] = 0
        raw_node["cache_materialized"] = False
        raw_node["artifact_key"] = None

        if raw_node.get("kind") == "popout":
            pool_ref = str(raw_node.get("pool_ref") or "")
            digest = str(raw_node.get("membership_digest") or "")
            pool_entry = (
                read_pools_in.get(pool_ref)
                or (read_pools_in.get(digest) if digest else None)
                or raw_node.get("read_pool_payload")
            )
            if not isinstance(pool_entry, dict) or not pool_entry.get("members"):
                label = str(raw_node.get("custom_name") or raw_node.get("label") or nid)
                msg = f"Saved tree is missing read-ID list for '{label}'."
                warnings.append(msg)
                raw_node["missing_warning"] = msg
                raw_node["missing_read_ids_count"] = int(raw_node.get("count") or 0)
                raw_node["expected_read_ids_count"] = int(raw_node.get("count") or 0)
                staged_nodes[nid] = raw_node
                continue

            saved_members = canonical_members(pool_entry.get("members") or [])
            saved_fps = _normalize_saved_fps(pool_entry.get("source_fingerprints") or raw_node.get("source_fingerprints"))
            src_paths = [str(p) for p in (pool_entry.get("source_paths") or raw_node.get("source_paths") or []) if p]
            origin = raw_node.get("window")
            windows = pool_entry.get("windows") or ([origin] if isinstance(origin, dict) else [])
            recipe = raw_node.get("recipe") if isinstance(raw_node.get("recipe"), dict) else {}
            saved_ident = str(pool_entry.get("source_identity") or recipe.get("source_identity") or "")
            read_pool_meta = {
                "version": 1,
                "kind": "cluster",
                "source_dataset_id": raw_node.get("parent_id") or recipe.get("source_dataset_id") or raw_node.get("root_dataset_id") or "",
                "source_panel_id": recipe.get("source_panel_id"),
                "source_identity": saved_ident,
                "source_paths": list(src_paths),
                "origin": copy.deepcopy(recipe.get("origin") or origin or (windows[0] if windows else None)),
                "fit_window": copy.deepcopy(origin or recipe.get("fit_window") or (windows[0] if windows else None)),
                "fitted_region": copy.deepcopy(recipe.get("fitted_region") or origin or (windows[0] if windows else None)),
                "fit_id": recipe.get("fit_id"),
                "fit_revision": recipe.get("fit_revision"),
                "fit_model": copy.deepcopy(recipe.get("fit_model")) if isinstance(recipe.get("fit_model"), dict) else None,
                "label_space": recipe.get("label_space"),
                "strand": recipe.get("strand"),
                "panel_genome_key": raw_node.get("panel_genome_key") or recipe.get("panel_genome_key"),
                "cluster_ids": list(raw_node.get("cluster_ids") or recipe.get("cluster_ids") or []),
                "cluster_labels": dict(raw_node.get("cluster_labels") or recipe.get("cluster_labels") or {}),
                "mode": raw_node.get("mode") or recipe.get("mode") or "freeze",
                "membership": raw_node.get("membership") or recipe.get("membership") or "current",
                "membership_digest": digest or membership_digest(saved_members),
                "generation": 1,
                "count": len(saved_members),
                "fit_count": int(raw_node.get("fit_count") or len(pool_entry.get("fit_members") or [])),
                "refill_count": int(raw_node.get("refill_count") or 0),
                "windows": [dict(w) for w in windows],
                "follow_status": "paused" if raw_node.get("mode") == "follow" else "frozen",
                "follow_pause_reason": None,
                "twin_group_id": raw_node.get("twin_group_id"),
                "window_gene_label": raw_node.get("window_gene_label"),
                "meta_locus_name": raw_node.get("meta_locus_name"),
                "step_label": raw_node.get("step_label"),
            }
            payload = {
                "members": saved_members,
                "starting_members": canonical_members(pool_entry.get("starting_members") or saved_members),
                "fit_members": canonical_members(pool_entry.get("fit_members") or []),
                "windows": [dict(w) for w in windows],
                "admissions": strip_admission_runtime(pool_entry.get("admissions") or []),
                "source_policy": dict(pool_entry.get("source_policy") or recipe.get("source_policy") or {}),
                "source_paths": list(src_paths),
                "source_fingerprints": saved_fps,
                "source_molecule_groups": [list(g) for g in (pool_entry.get("source_molecule_groups") or raw_node.get("source_molecule_groups") or [])],
                "read_pool": read_pool_meta,
                "allow_missing": True,
                "available_members": None,
            }

            label = str(raw_node.get("custom_name") or raw_node.get("label") or nid)
            check = check_node_source_bams(base, label, payload)
            raw_node["expected_read_ids_count"] = check["expected"]
            raw_node["missing_read_ids_count"] = check["missing"]
            raw_node["missing_warning"] = check["warning"]
            raw_node["count"] = check["expected"]
            if check["warning"]:
                warnings.append(check["warning"])
            if check["missing"] > 0 or check["source_changed"] or check["source_missing"] or check.get("missing_files") or check.get("read_errors"):
                total_missing_reads += int(check["missing"])
                if check["source_changed"]:
                    source_changed_nodes.append(nid)
                missing_reads_by_node[nid] = {
                    "label": label,
                    "missing": check["missing"],
                    "expected": check["expected"],
                    "available": check["available"],
                    "source_changed": check["source_changed"],
                    "source_missing": check["source_missing"],
                    "missing_sample": check["missing_sample"],
                    "warning": check["warning"],
                }
            staged_payloads[nid] = payload

        staged_nodes[nid] = raw_node

    if check_only:
        return {
            "success": True,
            "check_only": True,
            "nodes_checked": len(staged_nodes),
            "warnings": warnings,
            "missing_reads_by_node": missing_reads_by_node,
            "total_missing_reads": total_missing_reads,
            "source_changed_nodes": source_changed_nodes,
        }

    closed_dataset_ids: list[str] = []
    id_remap: dict[str, str] = {}

    with state_lock(base):
        tree = _tree_state(base)
        if not merge:
            # Replacement semantics (M5): close existing live pop-out datasets not kept by this import,
            # clear tree state & history, and bump generation!
            keep_ids = set(staged_nodes.keys())
            base.__dict__["_popout_tree_trimming"] = True
            try:
                for did in list(getattr(base, "dataset_order", ())):
                    live_ds = base.datasets.get(did)
                    if live_ds is None or not getattr(live_ds, "read_pool", None):
                        continue
                    keep_same = (
                        did in keep_ids
                        and (
                            _is_session_restore
                            or _same_node_identity(base, tree["nodes"].get(did), tree["payloads"].get(did), staged_nodes[did], staged_payloads.get(did), did)
                        )
                    )
                    if not keep_same:
                        base._remove_dataset_locked(did)
                        closed_dataset_ids.append(did)
            finally:
                base.__dict__.pop("_popout_tree_trimming", None)
            tree["nodes"].clear()
            tree["node_order"].clear()
            tree["payloads"].clear()
            tree["folders"].clear()
            tree["window_names"].clear()
            tree["undo_stack"].clear()
            tree["redo_stack"].clear()
            tree["trimmed_popout_ids"].clear()
            tree["gen"] = int(tree.get("gen", 0)) + 1
        elif not _is_session_restore:
            _reconcile_locked(base)

        # Remap colliding folder IDs & twin_group_ids when merging independent standalone trees (M1).
        existing_folder_ids = {f["id"] for f in tree["folders"]}
        folder_remap: dict[str, str] = {}
        incoming_folders = [copy.deepcopy(f) for f in (data.get("folders") or []) if isinstance(f, dict) and f.get("id")]
        for f in incoming_folders:
            old_fid = str(f["id"])
            if merge and not _is_session_restore and old_fid in existing_folder_ids:
                new_fid = _next_id(tree, "folder")
                folder_remap[old_fid] = new_fid
                existing_folder_ids.add(new_fid)
            else:
                folder_remap[old_fid] = old_fid
                existing_folder_ids.add(old_fid)
        for f in incoming_folders:
            new_fid = folder_remap[str(f["id"])]
            f["id"] = new_fid
            if f.get("parent_id"):
                f["parent_id"] = folder_remap.get(str(f["parent_id"]), f["parent_id"])
            if not any(ef["id"] == new_fid for ef in tree["folders"]):
                tree["folders"].append(f)

        existing_twin_ids = {
            str(n["twin_group_id"])
            for n in tree["nodes"].values()
            if isinstance(n, dict) and n.get("twin_group_id")
        }
        twin_remap: dict[str, str] = {}
        for nid in node_order_in:
            tg = staged_nodes.get(nid, {}).get("twin_group_id")
            if not tg:
                continue
            stg = str(tg)
            if stg in twin_remap:
                continue
            if merge and not _is_session_restore and stg in existing_twin_ids:
                new_tg = _next_id(tree, "twin")
                twin_remap[stg] = new_tg
                existing_twin_ids.add(new_tg)
            else:
                twin_remap[stg] = stg
                existing_twin_ids.add(stg)

        # Validate dataset/node ID identity on standalone import and remap colliding IDs (H2).
        taken_ids: dict[str, bool] = {
            **{k: True for k in base.datasets},
            **{k: True for k in tree["nodes"]},
        }
        for nid in node_order_in:
            if nid not in staged_nodes:
                continue
            if _is_session_restore:
                id_remap[nid] = nid
                taken_ids[nid] = True
                continue
            if nid in taken_ids:
                same = _same_node_identity(
                    base,
                    tree["nodes"].get(nid),
                    tree["payloads"].get(nid),
                    staged_nodes[nid],
                    staged_payloads.get(nid),
                    nid,
                )
                if same:
                    id_remap[nid] = nid
                else:
                    fresh_id = unique_dataset_id(nid, taken_ids)
                    id_remap[nid] = fresh_id
                    taken_ids[fresh_id] = True
            else:
                id_remap[nid] = nid
                taken_ids[nid] = True

        # Apply remapped IDs across node references, missing maps, and window names.
        for wk, wn in (data.get("window_names") or {}).items():
            if wk and wn:
                tree["window_names"][str(wk)] = str(wn)

        remapped_missing: dict[str, dict[str, Any]] = {}
        for old_k, val in missing_reads_by_node.items():
            remapped_missing[id_remap.get(old_k, old_k)] = val
        missing_reads_by_node = remapped_missing
        source_changed_nodes = [id_remap.get(k, k) for k in source_changed_nodes]

        remapped_order: list[str] = []
        for old_nid in node_order_in:
            if old_nid not in staged_nodes:
                continue
            new_nid = id_remap[old_nid]
            remapped_order.append(new_nid)
            st_node = staged_nodes[old_nid]
            st_node["id"] = new_nid
            st_node["dataset_id"] = new_nid
            if st_node.get("parent_id"):
                st_node["parent_id"] = id_remap.get(str(st_node["parent_id"]), st_node["parent_id"])
            if st_node.get("root_dataset_id"):
                st_node["root_dataset_id"] = id_remap.get(str(st_node["root_dataset_id"]), st_node["root_dataset_id"])
            if st_node.get("folder_id"):
                st_node["folder_id"] = folder_remap.get(str(st_node["folder_id"]), st_node["folder_id"])
            if st_node.get("twin_group_id"):
                st_node["twin_group_id"] = twin_remap.get(str(st_node["twin_group_id"]), st_node["twin_group_id"])
            if isinstance(st_node.get("recipe"), dict) and st_node["recipe"].get("source_dataset_id"):
                st_node["recipe"]["source_dataset_id"] = id_remap.get(
                    str(st_node["recipe"]["source_dataset_id"]),
                    st_node["recipe"]["source_dataset_id"],
                )
            st_node["_token"] = _next_token(tree)
            tree["nodes"][new_nid] = st_node
            if new_nid not in tree["node_order"]:
                tree["node_order"].append(new_nid)
            tree["trimmed_popout_ids"].discard(new_nid)

            live_ds = base.datasets.get(new_nid)
            if live_ds is not None and _is_session_restore:
                if st_node.get("custom_name"):
                    live_ds.label = st_node["custom_name"]
                if isinstance(getattr(live_ds, "read_pool", None), dict):
                    for k in ("twin_group_id", "window_gene_label", "meta_locus_name", "step_label"):
                        if st_node.get(k):
                            live_ds.read_pool[k] = st_node[k]
                    live_rec = get_pool_record(base, new_nid)
                    if live_rec is not None:
                        live_rec.metadata = copy.deepcopy(live_ds.read_pool)

            if old_nid in staged_payloads:
                st_payload = staged_payloads[old_nid]
                if isinstance(st_payload.get("read_pool"), dict):
                    rp = st_payload["read_pool"]
                    if rp.get("source_dataset_id"):
                        rp["source_dataset_id"] = id_remap.get(str(rp["source_dataset_id"]), rp["source_dataset_id"])
                    if st_node.get("twin_group_id"):
                        rp["twin_group_id"] = st_node["twin_group_id"]
                live_rec = get_pool_record(base, new_nid) if (live_ds is not None and _is_session_restore) else None
                if (
                    _is_session_restore
                    and live_ds is not None
                    and live_rec is not None
                    and int(st_node.get("missing_read_ids_count") or 0) == 0
                ):
                    tree["payloads"][new_nid] = _payload_from_record(live_ds, live_rec)
                else:
                    tree["payloads"][new_nid] = st_payload

        _advance_seq_from_imported(tree)
        _reconcile_locked(base)

    # Optionally lazily open specified or previously active nodes (both source and popout; M5, M6).
    opened_datasets: list[dict[str, Any]] = []
    failed_nodes: list[dict[str, Any]] = []
    targets_to_open: list[str] = []
    if open_nodes:
        targets_to_open = [id_remap.get(str(nid), str(nid)) for nid in open_nodes if id_remap.get(str(nid), str(nid)) in remapped_order]
    elif open_active:
        for raw_aid in (data.get("active_node_ids") or []):
            mapped_aid = id_remap.get(str(raw_aid), str(raw_aid))
            if mapped_aid not in remapped_order:
                continue
            miss_info = missing_reads_by_node.get(mapped_aid)
            if miss_info and (miss_info.get("source_missing") or miss_info.get("available", 1) <= 0):
                continue
            targets_to_open.append(mapped_aid)

    if targets_to_open:
        open_res = open_tree_nodes(base, targets_to_open, allow_missing=True, partial_ok=True)
        opened_datasets = open_res.get("datasets") or []
        warnings.extend(open_res.get("warnings") or [])
        failed_nodes.extend(open_res.get("failed_nodes") or [])

    return {
        "success": True,
        "nodes_loaded": len(remapped_order),
        "warnings": warnings,
        "missing_reads_by_node": missing_reads_by_node,
        "total_missing_reads": total_missing_reads,
        "source_changed_nodes": source_changed_nodes,
        "opened_datasets": opened_datasets,
        "closed_dataset_ids": closed_dataset_ids,
        "failed_nodes": failed_nodes,
        "id_remap": {k: v for k, v in id_remap.items() if k != v},
        "tree": get_tree_payload(base),
    }


# ---------------------------------------------------------------------------
# Session integration (export into session JSON + restore on session import) (H1, H6, M8, L2)
# ---------------------------------------------------------------------------

def export_tree_for_session(
    state: Any,
    session: dict[str, Any],
    *,
    already_locked: bool = False,
    cwd: Optional[str] = None,
) -> None:
    """Attach the full pop-out tree (including closed/greyed nodes, folders, window names) to an owner session.

    Enforces tree access restrictions (H1): remote/viewer/public session exports never include
    private closed-node history, notes, closed source paths, or closed read-ID pools.
    """
    from services.remote_access import current_request_is_remote
    from services.runtime import get_public_mode

    if current_request_is_remote() or get_public_mode():
        return

    if already_locked:
        exported = _export_tree_locked(state, cwd=cwd, skip_cache_stat=True)
    else:
        exported = export_tree(state, cwd=cwd)
    # Persist whenever any nodes, folders, or custom window names exist (L2).
    if not (exported.get("nodes") or exported.get("folders") or exported.get("window_names")):
        return
    extra_pools = exported.pop("read_pools", {}) or {}
    if extra_pools:
        read_pools = session.setdefault("read_pools", {})
        for key, payload in extra_pools.items():
            if key not in read_pools:
                read_pools[key] = payload
        session["version"] = "2.1"
    session["popout_tree"] = exported


def restore_tree_from_session(state: Any, session: dict[str, Any], results: Optional[dict[str, Any]] = None) -> None:
    """Restore saved pop-out tree (including closed nodes, folders, notes, window names) during session import.

    Per-node source errors never abort session restore (H6) and missing-ID summaries are attached to ``results`` (M8).
    """
    saved_tree = session.get("popout_tree")
    if not isinstance(saved_tree, dict) or not (
        saved_tree.get("nodes") or saved_tree.get("folders") or saved_tree.get("window_names")
    ):
        get_tree_payload(state)
        return
    try:
        combined = copy.deepcopy(saved_tree)
        combined["read_pools"] = dict(session.get("read_pools") or {})
        res = import_tree(
            state,
            combined,
            merge=True,
            check_only=False,
            open_active=False,
            _is_session_restore=True,
        )
        if isinstance(results, dict):
            results["popout_tree_nodes_restored"] = res.get("nodes_loaded", 0)
            if res.get("warnings"):
                results["popout_tree_warnings"] = res["warnings"]
            if res.get("total_missing_reads", 0) > 0:
                results["popout_tree_missing_reads"] = res["total_missing_reads"]
            if res.get("missing_reads_by_node"):
                results["popout_tree_missing_by_node"] = res["missing_reads_by_node"]
    except Exception as exc:
        if isinstance(results, dict):
            results.setdefault("popout_tree_warnings", []).append(f"Pop-out tree restore warning: {exc}")
