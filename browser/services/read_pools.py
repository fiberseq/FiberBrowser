"""Private indexed BAM materialization and membership registry for cluster pop-outs (3.2).

Each popped-out cluster dataset owns:
- immutable provenance (`source_dataset_id`, `source_paths`, `source_identity`, `origin`, `fit_id`, `cluster_ids`,
  `mode`, `membership`, `membership_digest`, `generation`, `count`, `fit_count`, `refill_count`),
- exact canonical member read IDs and per-admission provenance (`admissions`: window + policy per cohort slice)
  stored in the workspace's pool registry (never exposed as scratch file paths),
- private, coordinate-sorted, indexed BAM file(s) built once per (source files, admissions, contig links)
  inside `upload_dir()/read_pools/` (skipped by Library history, readable by lab servers, exempt from top-level
  upload retention cleanup).

Every native BAM consumer (read display, clustering, metaprofiles, Quantify, Find classes/consensus, Hub scans,
nucleosome panel, coverage, read stats, headless/Playwright figures, exports) reads the private BAM directly, so
parent-only reads can never leak across the population boundary.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

POOL_SCHEMA = "fiberbrowser.read_pool/2"
POOL_DIR_ENV = "FIBERBROWSER_READ_POOL_DIR"
MAX_POPOUT_CREATED = 8
MAX_POPOUT_MEMBERS = 500_000
VALID_MODES = ("follow", "freeze")
VALID_MEMBERSHIPS = ("current", "fit")

_BUILD_LOCKS: dict[str, threading.Lock] = {}
_BUILD_LOCKS_GUARD = threading.Lock()
_ARTIFACT_REFS: dict[str, int] = {}
_ARTIFACT_REFS_GUARD = threading.Lock()


class ReadPoolError(ValueError):
    """Raised when a read pool cannot be validated, materialized, refreshed, or restored."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def read_pool_dir_path() -> str:
    """Pure path computation for the read-pool directory with ZERO filesystem I/O (safe under state_lock, R10-M01)."""
    configured = os.environ.get(POOL_DIR_ENV)
    if configured:
        path = configured
    else:
        from services.upload_store import UPLOAD_DIR_ENV
        up_cfg = os.environ.get(UPLOAD_DIR_ENV)
        if up_cfg:
            up_base = os.path.abspath(os.path.expanduser(up_cfg))
        else:
            up_base = os.path.join(os.path.expanduser("~"), ".fiberhmm", "uploads")
        path = os.path.join(up_base, "read_pools")
    return os.path.abspath(os.path.expanduser(path))


def read_pool_dir() -> str:
    """Private directory for materialized cluster pop-out BAMs (under upload_dir by default)."""
    configured = os.environ.get(POOL_DIR_ENV)
    if configured:
        path = configured
    else:
        from services.upload_store import upload_dir
        path = os.path.join(upload_dir(), "read_pools")
    path = os.path.abspath(os.path.expanduser(path))
    os.makedirs(path, exist_ok=True)
    return path


def is_read_pool_path(path: Any) -> bool:
    try:
        pool_root = read_pool_dir_path()
        return os.path.commonpath([os.path.abspath(str(path)), pool_root]) == pool_root
    except (ValueError, TypeError):
        return False


def normalize_mode(mode: Optional[str]) -> str:
    raw = str(mode or "follow").strip().lower()
    if raw == "snapshot":
        return "freeze"
    if raw not in VALID_MODES:
        raise ReadPoolError(f"Unsupported pop-out mode {mode!r}; expected 'follow' or 'freeze'.")
    return raw


def normalize_membership(membership: Optional[str]) -> str:
    raw = str(membership or "current").strip().lower()
    if raw not in VALID_MEMBERSHIPS:
        raise ReadPoolError(f"Unsupported membership policy {membership!r}; expected 'current' or 'fit'.")
    return raw


def canonical_members(ids: Iterable[str]) -> list[str]:
    """Deduplicated, sorted canonical member read IDs."""
    return sorted({str(r) for r in ids if r})


def membership_digest(ids: Iterable[str]) -> str:
    """SHA-256 hex digest over canonical sorted unique member IDs (shared with UI and Python)."""
    members = canonical_members(ids)
    payload = "\n".join(members).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def normalize_window(raw: dict[str, Any]) -> dict[str, Any]:
    chrom = str(raw.get("chrom") or "").strip()
    if not chrom:
        raise ReadPoolError("Pop-out origin window must name a chromosome.")
    start = max(0, int(raw.get("start", 0)))
    end = int(raw.get("end", 0))
    if end <= start:
        raise ReadPoolError(f"Invalid pop-out window {chrom}:{start}-{end} (end must exceed start).")
    return {"chrom": chrom, "start": start, "end": end}


def merge_windows(windows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge overlapping or adjacent windows on the same chromosome in deterministic order."""
    by_chrom: dict[str, list[tuple[int, int]]] = {}
    for raw in windows:
        w = normalize_window(raw)
        by_chrom.setdefault(w["chrom"], []).append((w["start"], w["end"]))
    merged: list[dict[str, Any]] = []
    for chrom in sorted(by_chrom):
        intervals = sorted(by_chrom[chrom])
        cur_s, cur_e = intervals[0]
        for s, e in intervals[1:]:
            if s <= cur_e:
                cur_e = max(cur_e, e)
            else:
                merged.append({"chrom": chrom, "start": cur_s, "end": cur_e})
                cur_s, cur_e = s, e
        merged.append({"chrom": chrom, "start": cur_s, "end": cur_e})
    return merged


def _build_lock(key: str) -> threading.Lock:
    with _BUILD_LOCKS_GUARD:
        lock = _BUILD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _BUILD_LOCKS[key] = lock
        return lock


def _discard_dir_handles(directory: str) -> None:
    if not directory or not os.path.isdir(directory):
        return
    try:
        from services.file_handles import handles
        for entry in os.listdir(directory):
            if entry.endswith(".bam"):
                handles.discard(os.path.join(directory, entry))
    except Exception:
        pass


def _retain_artifact(artifact_key: str) -> None:
    if not artifact_key:
        return
    with _ARTIFACT_REFS_GUARD:
        _ARTIFACT_REFS[artifact_key] = _ARTIFACT_REFS.get(artifact_key, 0) + 1


def _release_artifact(artifact_key: str, materialized_dir: Optional[str] = None) -> None:
    """Decrement reference count and evict zero-ref cache dir safely under the artifact's build lock."""
    if not artifact_key:
        return
    with _build_lock(artifact_key):
        should_evict = False
        with _ARTIFACT_REFS_GUARD:
            count = _ARTIFACT_REFS.get(artifact_key, 0)
            if count <= 1:
                _ARTIFACT_REFS.pop(artifact_key, None)
                should_evict = True
            else:
                _ARTIFACT_REFS[artifact_key] = count - 1
        if should_evict:
            target = materialized_dir or os.path.join(read_pool_dir(), artifact_key)
            if target and is_read_pool_path(target) and os.path.isdir(target):
                _discard_dir_handles(target)
                shutil.rmtree(target, ignore_errors=True)


def release_artifact_ref(artifact_key: str, materialized_dir: Optional[str] = None) -> None:
    """Release a retained artifact reference held prior to (or outside of) pool registration."""
    _release_artifact(artifact_key, materialized_dir)


def artifact_ref_count(artifact_key: str) -> int:
    """Return the current process-wide reference count for a materialized read-pool artifact."""
    if not artifact_key:
        return 0
    with _ARTIFACT_REFS_GUARD:
        return int(_ARTIFACT_REFS.get(artifact_key, 0))


def evict_unreferenced_artifact(artifact_key: str, materialized_dir: Optional[str] = None) -> None:
    """Remove an artifact dir created during a failed batch if no live pool holds a reference to it."""
    if not artifact_key:
        return
    with _build_lock(artifact_key):
        with _ARTIFACT_REFS_GUARD:
            refs = _ARTIFACT_REFS.get(artifact_key, 0)
        if refs <= 0:
            target = materialized_dir or os.path.join(read_pool_dir(), artifact_key)
            if target and is_read_pool_path(target) and os.path.isdir(target):
                _discard_dir_handles(target)
                shutil.rmtree(target, ignore_errors=True)


def _file_stamps(paths: list[str]) -> list[list[Any]]:
    out = []
    for path in paths:
        try:
            st = os.stat(path)
            out.append([os.path.abspath(str(path)), st.st_mtime_ns, st.st_size])
        except OSError:
            out.append([str(path), None, None])
    return out


def compute_source_fingerprints(paths: list[str]) -> dict[str, dict[str, Any]]:
    from services.session_files import file_fingerprint
    fps: dict[str, dict[str, Any]] = {}
    for p in paths:
        if "://" in str(p):
            continue
        fp = file_fingerprint(str(p))
        if fp is not None:
            fps[str(p)] = fp
    return fps


def normalize_admissions(
    admissions: Optional[list[dict[str, Any]]],
    *,
    windows: list[dict[str, Any]],
    member_ids: Iterable[str],
    default_policy,
) -> list[dict[str, Any]]:
    """Normalize per-admission cohort slices (members, window, policy) so widening/re-materialization
    preserves every previously admitted molecule under its exact original window and ReadPolicy."""
    from services.read_policy import policy_from_dict

    if admissions:
        out: list[dict[str, Any]] = []
        for raw in admissions:
            if not isinstance(raw, dict):
                continue
            mems = canonical_members(raw.get("members") or [])
            if not mems:
                continue
            raw_wins = raw.get("windows")
            if isinstance(raw_wins, list) and raw_wins:
                wins = merge_windows(raw_wins)
            elif isinstance(raw.get("window"), dict):
                wins = [normalize_window(raw["window"])]
            else:
                wins = merge_windows(windows)
            pol = policy_from_dict(raw.get("policy")) if isinstance(raw.get("policy"), dict) else default_policy
            if pol is None:
                pol = default_policy
            out.append({
                "members": mems,
                "windows": wins,
                "policy": pol.as_dict(),
                "_policy_obj": pol,
            })
        if out:
            return out

    mems = canonical_members(member_ids)
    wins = merge_windows(windows)
    return [{
        "members": mems,
        "windows": wins,
        "policy": default_policy.as_dict(),
        "_policy_obj": default_policy,
    }]


def strip_admission_runtime(admissions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return JSON-serializable admission slices without internal `_policy_obj` references."""
    return [
        {
            "members": canonical_members(a.get("members") or []),
            "windows": [dict(w) for w in (a.get("windows") or [])],
            "policy": dict(a.get("policy") or {}),
        }
        for a in admissions
    ]


def _artifact_key(
    source_paths: list[str],
    normalized_admissions: list[dict[str, Any]],
    contig_links: Optional[dict] = None,
) -> str:
    slice_sig = [
        {
            "digest": membership_digest(a["members"]),
            "windows": a["windows"],
            "policy": repr(a["_policy_obj"].key()),
        }
        for a in normalized_admissions
    ]
    blob = json.dumps(
        {
            "schema": POOL_SCHEMA,
            "files": _file_stamps(source_paths),
            "admissions": slice_sig,
            "links": repr(sorted((contig_links or {}).items())),
        },
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]


def _query_windows(state: Any, chrom: str, start: int, end: int) -> list[tuple[int, int]]:
    if state is not None:
        try:
            from services.circular_genome import circular_query_segments_for_region
            segments = circular_query_segments_for_region(state, chrom, int(start), int(end))
            if segments:
                return [(max(0, int(lo)), int(hi)) for lo, hi, _shift in segments if hi > lo]
        except Exception:
            pass
    return [(max(0, int(start)), int(end))]


def _record_matches_members(
    qname: str,
    occ_index: int,
    wanted_exact: set[str],
    wanted_base: set[str],
    *,
    present_qnames: set[str],
    qname_counts: dict[str, int],
) -> Optional[str]:
    """Return the matched canonical member key if this alignment record belongs to the pool, else None.

    Literal QNAME matches always take precedence. A synthetic segment-suffixed analysis ID
    (``f"{qname}_{occ}"``) is accepted ONLY when:
    1. ``qname`` itself is not directly matched,
    2. ``qname`` actually has multiple alignments in the fetched window (genuine multi-segment read), AND
    3. ``f"{qname}_{occ}"`` is not a literal QNAME present in the source BAM (so selecting literal read
       ``r_0`` can never pull in unrelated read ``r``).
    """
    if qname in wanted_exact:
        return qname
    if qname not in wanted_base:
        return None
    if qname_counts.get(qname, 0) <= 1:
        return None
    seg_key = f"{qname}_{occ_index}"
    if seg_key in present_qnames:
        return None
    if seg_key in wanted_exact:
        return seg_key
    return None


def reconstruct_molecule_groups(
    materialized_paths: list[str],
    library_indices: list[int],
    source_paths: list[str],
    source_molecule_groups: Optional[list] = None,
) -> list[list[str]]:
    """Map dataset-specific portable `source_molecule_groups` onto this pool's materialized BAMs
    using exact `library_indices` (never shared through the artifact cache and never misaligned when
    an earlier source library had zero matching reads)."""
    if not source_molecule_groups or not materialized_paths:
        return []
    src_group_map = {
        os.path.abspath(str(p)): str(g)
        for p, g in source_molecule_groups
        if p and g
    }
    out: list[list[str]] = []
    for mat_path, lib_idx in zip(materialized_paths, library_indices):
        if 0 <= int(lib_idx) < len(source_paths):
            grp = src_group_map.get(os.path.abspath(str(source_paths[int(lib_idx)])))
            if grp:
                out.append([mat_path, grp])
    return out


def _validate_cached_artifact(final_dir: str) -> Optional[dict[str, Any]]:
    """Verify `ready.json` and every BAM + `.bai` file exist and are non-empty; return metadata or None."""
    ready_file = os.path.join(final_dir, "ready.json")
    if not os.path.isfile(ready_file):
        return None
    try:
        with open(ready_file, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
        files = meta.get("files")
        lib_indices = meta.get("library_indices")
        if (
            meta.get("schema") != POOL_SCHEMA
            or not isinstance(files, list)
            or not files
            or not isinstance(lib_indices, list)
            or len(lib_indices) != len(files)
        ):
            return None
        paths = [os.path.join(final_dir, name) for name in files]
        for p in paths:
            if not (os.path.isfile(p) and os.path.getsize(p) > 0):
                return None
            bai = p + ".bai"
            if not (os.path.isfile(bai) and os.path.getsize(bai) > 0):
                return None
        meta["dir"] = final_dir
        meta["paths"] = paths
        return meta
    except (OSError, ValueError, KeyError, TypeError):
        return None


def materialize_read_pool_bams(
    state: Any,
    source_paths: list[str],
    windows: list[dict[str, Any]],
    member_ids: Iterable[str],
    *,
    policy=None,
    contig_links: Optional[dict] = None,
    source_molecule_groups: Optional[list] = None,
    spanning_windows: Optional[list[dict[str, Any]]] = None,
    admissions: Optional[list[dict[str, Any]]] = None,
    retain_ref: bool = False,
) -> dict[str, Any]:
    """Build (or reuse) coordinate-sorted, indexed private BAM subset(s) containing exactly the eligible
    records of ``member_ids`` across ``windows`` (or per-admission ``admissions`` slices) under their
    exact ``ReadPolicy``.

    Generates one coordinate-sorted indexed BAM per non-empty source library in original library order,
    preserving headers, records, tags, and SAM record SHA-256 identities verbatim.
    """
    import pysam
    from services.background_work import checkpoint
    from services.graph_lift import lift_hidden_predicate
    from services.legacy_frame import bam_legacy_frame_for
    from services.read_policy import ReadPolicy
    from services.read_selection import base_read_id
    from services.record_offsets import region_records
    from services.remote_sources.opening import open_alignment_file
    from services.signal_bam_input import empty_cohort_message, record_exclusion, terminal_gap_rejected
    from services.signal_evidence import signal_header
    from utils.chrom import resolve_reference_name

    if not source_paths:
        raise ReadPoolError("Source dataset has no BAM files.")
    canonical = canonical_members(member_ids)
    if not canonical and not admissions:
        raise ReadPoolError("No eligible reads selected for cluster pop-out.")

    effective_policy = policy if policy is not None else ReadPolicy.capture(state)
    norm_admissions = normalize_admissions(
        admissions,
        windows=windows,
        member_ids=canonical,
        default_policy=effective_policy,
    )
    all_wanted = canonical_members(m for a in norm_admissions for m in a["members"])
    if not all_wanted:
        raise ReadPoolError("No eligible reads selected for cluster pop-out.")
    if len(all_wanted) > MAX_POPOUT_MEMBERS:
        raise ReadPoolError(
            f"Selected cluster contains {len(all_wanted):,} reads; limit is {MAX_POPOUT_MEMBERS:,}."
        )

    all_merged_windows = merge_windows([w for a in norm_admissions for w in a["windows"]] + list(windows))
    key = _artifact_key(source_paths, norm_admissions, contig_links)
    base_dir = read_pool_dir()
    final_dir = os.path.join(base_dir, key)

    from services.server_activity import track_activity, waiting_on_lock

    with track_activity(
        "popout_materialize", "Creating cluster dataset…", state=state,
        phase="preparing", done=0, total=len(all_wanted), unit="reads",
    ) as _pool_act:
        build_lock = _build_lock(key)
        if not build_lock.acquire(blocking=False):
            with waiting_on_lock("Waiting for another cluster dataset build…"):
                build_lock.acquire()
        try:
            result = _materialize_read_pool_bams_locked(
                state=state, source_paths=source_paths, norm_admissions=norm_admissions,
                all_wanted=all_wanted, all_merged_windows=all_merged_windows, key=key,
                base_dir=base_dir, final_dir=final_dir, contig_links=contig_links,
                source_molecule_groups=source_molecule_groups, activity=_pool_act,
            )
            if retain_ref:
                # Acquire a temporary reference while still holding build_lock so closing another
                # pop-out sharing this artifact cannot delete the directory before registration.
                _retain_artifact(key)
            return result
        finally:
            build_lock.release()


def _materialize_read_pool_bams_locked(
    *, state, source_paths, norm_admissions, all_wanted, all_merged_windows,
    key, base_dir, final_dir, contig_links, source_molecule_groups, activity,
) -> dict[str, Any]:
    import pysam
    from services.background_work import checkpoint
    from services.graph_lift import lift_hidden_predicate
    from services.legacy_frame import bam_legacy_frame_for
    from services.read_selection import base_read_id
    from services.record_offsets import region_records
    from services.remote_sources.opening import open_alignment_file
    from services.signal_bam_input import empty_cohort_message, record_exclusion, terminal_gap_rejected
    from services.signal_evidence import signal_header
    from utils.chrom import resolve_reference_name

    if True:
        cached = _validate_cached_artifact(final_dir)
        if cached is not None:
            cached["artifact_key"] = key
            cached["reused"] = True
            cached["molecule_groups"] = reconstruct_molecule_groups(
                cached["paths"],
                cached["library_indices"],
                source_paths,
                source_molecule_groups,
            )
            return cached

        staging = tempfile.mkdtemp(prefix=f".pool-{key[:8]}-", dir=base_dir)
        try:
            lib_files: list[str] = []
            lib_indices: list[int] = []
            matched_members: set[str] = set()
            matched_qnames: set[str] = set()
            total_records = 0
            filtered_counts: dict[str, int] = {}

            for lib_idx, src_path in enumerate(source_paths):
                checkpoint()
                activity.update(
                    phase=f"scanning source BAM {lib_idx + 1}/{len(source_paths)}" if len(source_paths) > 1 else "scanning source BAM",
                    done=len(matched_members),
                    total=len(all_wanted),
                    unit="reads",
                )
                records = []
                # Deduplicate same physical record fetched across multiple admission windows using
                # (full SAM record SHA-256, occurrence index within one fetch segment), preserving
                # distinct records at the same coordinate (e.g. different tags or identical copies).
                seen_physical: set[tuple[str, int]] = set()
                with open_alignment_file(src_path, "rb") as bam:
                    header_dict = bam.header.to_dict()
                    signal_provenance = signal_header(header_dict)
                    lift_hidden = lift_hidden_predicate(bam.header)
                    legacy_frame = bam_legacy_frame_for(src_path, bam.header)

                    # Cross-window deduplication state: pass 0 emits every matched record without SHA-256;
                    # later passes only hash records whose cheap (ref, start, flag, qname, cigar) signature
                    # appeared in an earlier pass, preserving exact H10 distinct-tag / duplicate-copy semantics.
                    single_admission = len(norm_admissions) == 1
                    seen_fast_recs: dict[tuple, list[Any]] = {}
                    seen_fast_sha_counts: dict[tuple, dict[str, int]] = {}
                    pass_idx = 0

                    for adm in norm_admissions:
                        slice_policy = adm["_policy_obj"]
                        slice_wanted_exact = set(adm["members"])
                        slice_wanted_base: set[str] = set(slice_wanted_exact)
                        for rid in slice_wanted_exact:
                            base = base_read_id(rid)
                            if base:
                                slice_wanted_base.add(base)
                        slice_wins = adm["windows"]
                        use_linear_fetch = len(slice_wanted_base) > 2000

                        for win in slice_wins:
                            want_chrom = win["chrom"]
                            bam_chrom = resolve_reference_name(want_chrom, bam.references, links=contig_links)
                            if bam_chrom is None:
                                continue
                            seg_windows = _query_windows(state, want_chrom, win["start"], win["end"])
                            single_pass = single_admission and len(slice_wins) == 1 and len(seg_windows) == 1
                            for seg_lo, seg_hi in seg_windows:
                                region_for_check = {"chrom": want_chrom, "start": seg_lo, "end": seg_hi}
                                fetched: list[Any] = []
                                present_qnames: set[str] = set()
                                qname_counts: dict[str, int] = {}
                                raw_iter = (
                                    bam.fetch(bam_chrom, seg_lo, seg_hi)
                                    if use_linear_fetch
                                    else region_records(
                                        bam,
                                        src_path,
                                        bam_chrom,
                                        seg_lo,
                                        seg_hi,
                                        named=True,
                                        keep=slice_wanted_base.__contains__,
                                    )
                                )
                                for i, read in enumerate(raw_iter):
                                    if not i & 255:
                                        checkpoint()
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
                                seg_sha_occ: dict[tuple, dict[str, int]] = {}
                                pass_new_recs: dict[tuple, list[Any]] = {}
                                pass_new_shas: dict[tuple, list[str]] = {}
                                for read in fetched:
                                    qname = read.query_name
                                    if not qname or qname not in slice_wanted_base:
                                        continue
                                    if lift_hidden is not None and lift_hidden(read):
                                        continue
                                    occ = qname_occ.get(qname, 0)
                                    qname_occ[qname] = occ + 1
                                    matched_key = _record_matches_members(
                                        qname,
                                        occ,
                                        slice_wanted_exact,
                                        slice_wanted_base,
                                        present_qnames=present_qnames,
                                        qname_counts=qname_counts,
                                    )
                                    if matched_key is None:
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
                                        filtered_counts[why] = filtered_counts.get(why, 0) + 1
                                        continue
                                    if single_pass:
                                        records.append(read)
                                    elif pass_idx == 0:
                                        fast_sig = (read.reference_id, read.reference_start, read.flag, qname, read.cigarstring)
                                        pass_new_recs.setdefault(fast_sig, []).append(read)
                                        records.append(read)
                                    else:
                                        fast_sig = (read.reference_id, read.reference_start, read.flag, qname, read.cigarstring)
                                        if fast_sig not in seen_fast_recs and fast_sig not in seen_fast_sha_counts:
                                            pass_new_recs.setdefault(fast_sig, []).append(read)
                                            records.append(read)
                                        else:
                                            sha_counts = seen_fast_sha_counts.get(fast_sig)
                                            if sha_counts is None:
                                                sha_counts = {}
                                                for prev in seen_fast_recs.pop(fast_sig, ()):
                                                    psha = hashlib.sha256(prev.to_string().encode("utf-8")).hexdigest()
                                                    sha_counts[psha] = sha_counts.get(psha, 0) + 1
                                                seen_fast_sha_counts[fast_sig] = sha_counts
                                            rec_sha = hashlib.sha256(read.to_string().encode("utf-8")).hexdigest()
                                            seg_counts = seg_sha_occ.setdefault(fast_sig, {})
                                            cur_occ = seg_counts.get(rec_sha, 0)
                                            seg_counts[rec_sha] = cur_occ + 1
                                            if cur_occ >= sha_counts.get(rec_sha, 0):
                                                pass_new_shas.setdefault(fast_sig, []).append(rec_sha)
                                                records.append(read)
                                    matched_members.add(matched_key)
                                    matched_qnames.add(qname)
                                    if not (len(matched_members) & 255):
                                        activity.set_progress(len(matched_members), len(all_wanted), unit="reads")
                                if not single_pass:
                                    for fsig, added_recs in pass_new_recs.items():
                                        seen_fast_recs.setdefault(fsig, []).extend(added_recs)
                                    for fsig, added_shas in pass_new_shas.items():
                                        sc = seen_fast_sha_counts.setdefault(fsig, {})
                                        for rsha in added_shas:
                                            sc[rsha] = sc.get(rsha, 0) + 1
                                pass_idx += 1

                    if records:
                        n_write = len(records)
                        activity.update(phase="writing subset BAM", done=0, total=n_write, unit="reads")
                        if pass_idx > 1:
                            records.sort(key=lambda r: (r.reference_id, r.reference_start))
                        filename = f"lib_{lib_idx}.bam"
                        out_bam = os.path.join(staging, filename)
                        bam_threads = min(4, max(1, os.cpu_count() or 1))
                        with pysam.AlignmentFile(out_bam, "wb", header=bam.header, threads=bam_threads) as out_handle:
                            for write_idx, rec in enumerate(records, 1):
                                if not (write_idx & 255):
                                    checkpoint()
                                    activity.set_progress(write_idx, n_write, unit="reads")
                                out_handle.write(rec)
                        activity.set_progress(n_write, n_write, unit="reads", force=True)
                        activity.update(phase="indexing BAM", done=None, total=None, unit=None)
                        try:
                            pysam.index("-@", str(bam_threads), out_bam)
                        except Exception:
                            pysam.index(out_bam)
                        lib_files.append(filename)
                        lib_indices.append(lib_idx)
                        total_records += len(records)

            if total_records == 0:
                msg = (
                    empty_cohort_message(filtered_counts)
                    if filtered_counts
                    else "No eligible reads from the selected clusters overlap the defining window."
                )
                raise ReadPoolError(msg, status_code=400)

            actual_members = canonical_members(matched_members)
            actual_digest = membership_digest(actual_members)
            meta = {
                "schema": POOL_SCHEMA,
                "files": lib_files,
                "library_indices": lib_indices,
                "records": total_records,
                "reads": len(matched_qnames),
                "matched_members": actual_members,
                "membership_digest": actual_digest,
                "filtered": filtered_counts,
                "windows": all_merged_windows,
            }
            tmp_ready = os.path.join(staging, "ready.json")
            with open(tmp_ready, "w", encoding="utf-8") as fh:
                json.dump(meta, fh)

            # Repair incomplete/corrupt existing cache dirs atomically under the build lock.
            if os.path.exists(final_dir):
                if _validate_cached_artifact(final_dir) is not None:
                    shutil.rmtree(staging, ignore_errors=True)
                else:
                    corrupt_dir = tempfile.mkdtemp(prefix=f".corrupt-{key[:8]}-", dir=base_dir)
                    shutil.rmtree(corrupt_dir, ignore_errors=True)
                    _discard_dir_handles(final_dir)
                    os.replace(final_dir, corrupt_dir)
                    try:
                        os.replace(staging, final_dir)
                    finally:
                        shutil.rmtree(corrupt_dir, ignore_errors=True)
            else:
                os.replace(staging, final_dir)
        except Exception:
            if os.path.isdir(staging):
                shutil.rmtree(staging, ignore_errors=True)
            raise

        final_meta = _validate_cached_artifact(final_dir)
        if final_meta is None:
            raise ReadPoolError("Materialized read pool artifact failed verification.", status_code=500)
        final_meta["artifact_key"] = key
        final_meta["reused"] = False
        final_meta["molecule_groups"] = reconstruct_molecule_groups(
            final_meta["paths"],
            final_meta["library_indices"],
            source_paths,
            source_molecule_groups,
        )
        return final_meta


@dataclass
class ReadPoolRecord:
    """Server-owned immutable membership & materialization state for one pop-out dataset."""

    dataset_id: str
    metadata: dict[str, Any]
    members: frozenset[str]
    starting_members: frozenset[str]
    fit_members: frozenset[str]
    windows: list[dict[str, Any]]
    source_paths: list[str]
    source_fingerprints: dict[str, dict[str, Any]]
    materialized_dir: str
    materialized_paths: list[str]
    artifact_key: str
    source_policy: dict[str, Any] = field(default_factory=dict)
    admissions: list[dict[str, Any]] = field(default_factory=list)
    library_indices: list[int] = field(default_factory=list)
    source_molecule_groups: list[list[str]] = field(default_factory=list)
    exact_qname_only: bool = False
    source_generation: Optional[int] = None

    def copy(self) -> "ReadPoolRecord":
        return ReadPoolRecord(
            dataset_id=self.dataset_id,
            metadata=json.loads(json.dumps(self.metadata)),
            members=self.members,
            starting_members=self.starting_members,
            fit_members=self.fit_members,
            windows=[dict(w) for w in self.windows],
            source_paths=list(self.source_paths),
            source_fingerprints={k: dict(v) for k, v in self.source_fingerprints.items()},
            materialized_dir=self.materialized_dir,
            materialized_paths=list(self.materialized_paths),
            artifact_key=self.artifact_key,
            source_policy=dict(self.source_policy),
            admissions=json.loads(json.dumps(self.admissions)),
            library_indices=list(self.library_indices),
            source_molecule_groups=[list(g) for g in self.source_molecule_groups],
            exact_qname_only=bool(self.exact_qname_only),
            source_generation=self.source_generation,
        )


def pool_registry(state: Any) -> dict[str, ReadPoolRecord]:
    reg = state.__dict__.get("_read_pools")
    if reg is None:
        reg = {}
        state.__dict__["_read_pools"] = reg
    return reg


def register_pool_record(
    state: Any,
    record: ReadPoolRecord,
    *,
    transfer_artifact_ref: bool = False,
    defer_release: bool = False,
) -> Optional[tuple[str, str]]:
    """Register ``record`` on ``state``.

    When ``defer_release=True`` (for callers holding ``state_lock(state)``, R12-M05),
    returns any replaced ``(artifact_key, materialized_dir)`` pair instead of invoking
    filesystem cleanup under the lock; the caller MUST pass it to ``release_artifact_ref``
    strictly outside ``state_lock``.
    """
    reg = pool_registry(state)
    prior = reg.get(record.dataset_id)
    to_release: Optional[tuple[str, str]] = None
    if prior is None:
        if not transfer_artifact_ref:
            _retain_artifact(record.artifact_key)
        reg[record.dataset_id] = record
    elif prior.artifact_key == record.artifact_key:
        reg[record.dataset_id] = record
        if transfer_artifact_ref:
            # prior already holds one reference; drop the duplicate temporary reference cleanly.
            to_release = (record.artifact_key, record.materialized_dir)
    else:
        if not transfer_artifact_ref:
            _retain_artifact(record.artifact_key)
        reg[record.dataset_id] = record
        to_release = (prior.artifact_key, prior.materialized_dir)
    if to_release is not None and not defer_release:
        _release_artifact(*to_release)
        return None
    return to_release


def get_pool_record(state: Any, dataset_id: str) -> Optional[ReadPoolRecord]:
    return pool_registry(state).get(dataset_id)


def detach_pool(state: Any, dataset_id: str) -> Optional[ReadPoolRecord]:
    """Pure in-memory detach of a read-pool record (safe under state_lock; release artifact outside lock, R11-M01)."""
    reg = state.__dict__.get("_read_pools")
    if not isinstance(reg, dict):
        return None
    return reg.pop(dataset_id, None)


def detach_all_pools(state: Any) -> list[ReadPoolRecord]:
    """Pure in-memory detach of all read-pool records (release artifacts strictly outside state_lock, R11-M01)."""
    reg = state.__dict__.get("_read_pools")
    if not isinstance(reg, dict) or not reg:
        return []
    items = list(reg.values())
    reg.clear()
    return items


def release_pool(state: Any, dataset_id: str) -> None:
    record = detach_pool(state, dataset_id)
    if record is not None:
        _release_artifact(record.artifact_key, record.materialized_dir)


def clear_all_pools(state: Any) -> None:
    """Release every read pool record owned by `state` (used on session replacement and session disposal)."""
    release_detached_pools(detach_all_pools(state))


def release_detached_pools(records: Iterable[ReadPoolRecord]) -> None:
    """Release artifact references previously detached via ``detach_all_pools``."""
    for record in records:
        _release_artifact(record.artifact_key, record.materialized_dir)


def clone_pool_registry(template: Any, target: Any, included_ids: set[str]) -> None:
    """Copy pool registry entries for datasets carried into a forked session."""
    src = template.__dict__.get("_read_pools")
    if not isinstance(src, dict) or not src:
        return
    dest = pool_registry(target)
    for did, rec in src.items():
        if did in included_ids:
            copied = rec.copy()
            _retain_artifact(copied.artifact_key)
            dest[did] = copied
            ds = getattr(target, "datasets", {}).get(did)
            if ds is not None and getattr(ds, "is_unmaterialized_pool", None) and ds.is_unmaterialized_pool():
                ds._paths = list(ds._paths)
                ds._pool_materialize_lock = threading.RLock()
                ds._pool_materializer = lambda _state=target, _did=did: ensure_pool_materialized(_state, _did)


def pool_clipped_windows(windows: Iterable[dict[str, Any]], chrom: str, start: int, end: int) -> list[tuple[int, int]]:
    """Return ordered, disjoint ``(lo, hi)`` ranges of `windows` on `chrom` clipped inside ``[start, end)``."""
    from utils.chrom import get_chrom_variants
    variants = set(get_chrom_variants(chrom))
    clipped: list[tuple[int, int]] = []
    for w in windows:
        if not isinstance(w, dict):
            continue
        w_chrom = w.get("chrom")
        if w_chrom != chrom and w_chrom not in variants:
            continue
        lo = max(int(start), int(w.get("start", 0)))
        hi = min(int(end), int(w.get("end", 0)))
        if hi > lo:
            clipped.append((lo, hi))
    if not clipped:
        return []
    clipped.sort()
    merged: list[tuple[int, int]] = [clipped[0]]
    for lo, hi in clipped[1:]:
        if lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def source_cache_matches_pool(state: Any, rec: ReadPoolRecord) -> bool:
    """True when the live source dataset still matches the pool's captured identity and generation."""
    from services.dataset_generation import dataset_generation

    src_id = rec.metadata.get("source_dataset_id")
    if not src_id or rec.source_generation is None:
        return False
    src_ds = getattr(state, "datasets", {}).get(src_id)
    if src_ds is None:
        return False
    if dataset_generation(state, src_id) != rec.source_generation:
        return False
    live_paths = src_ds.logical_paths() if hasattr(src_ds, "logical_paths") else list(getattr(src_ds, "paths", None) or [])
    if list(live_paths) != list(rec.source_paths):
        return False
    expected_identity = rec.metadata.get("source_identity")
    if expected_identity and src_ds.to_dict().get("source_identity") != expected_identity:
        return False
    return True


def pool_chrom_windows(windows: Iterable[dict[str, Any]], chrom: str) -> list[tuple[int, int]]:
    """Return ordered, disjoint ``(lo, hi)`` ranges of `windows` on `chrom` (without clipping)."""
    from utils.chrom import get_chrom_variants
    variants = set(get_chrom_variants(chrom))
    ranges: list[tuple[int, int]] = []
    for w in windows:
        if not isinstance(w, dict):
            continue
        w_chrom = w.get("chrom")
        if w_chrom != chrom and w_chrom not in variants:
            continue
        lo = int(w.get("start", 0))
        hi = int(w.get("end", 0))
        if hi > lo:
            ranges.append((lo, hi))
    if not ranges:
        return []
    ranges.sort()
    merged: list[tuple[int, int]] = [ranges[0]]
    for lo, hi in ranges[1:]:
        if lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def ensure_pool_materialized(state: Any, dataset_id: str) -> list[str]:
    """Lazily materialize a read-pool dataset's private subset BAM(s) atomically with state_lock."""
    from services.genome_loading import state_lock
    from services.plasmid_reconcile import contig_links as get_contig_links
    from services.read_policy import ReadPolicy, policy_from_dict

    lock = state_lock(state)
    with lock:
        rec = get_pool_record(state, dataset_id)
        ds = getattr(state, "datasets", {}).get(dataset_id)
        if rec is None or ds is None:
            return []
        if rec.materialized_paths and all(os.path.isfile(p) for p in rec.materialized_paths):
            ds._paths = list(rec.materialized_paths)
            ds._path = rec.materialized_paths[0]
            ds._pool_materializer = None
            return list(rec.materialized_paths)
        snap_paths = list(rec.source_paths)
        snap_windows = [dict(w) for w in rec.windows]
        snap_members = sorted(rec.members)
        snap_policy = policy_from_dict(rec.source_policy) if rec.source_policy else ReadPolicy.capture(state)
        snap_groups = [list(g) for g in rec.source_molecule_groups]
        snap_admissions = json.loads(json.dumps(rec.admissions)) if rec.admissions else None
        snap_links = get_contig_links(state)

    mat = materialize_read_pool_bams(
        state,
        snap_paths,
        snap_windows,
        snap_members,
        policy=snap_policy,
        contig_links=snap_links,
        source_molecule_groups=snap_groups,
        admissions=snap_admissions,
        retain_ref=True,
    )
    with lock:
        live_ds = getattr(state, "datasets", {}).get(dataset_id)
        live_rec = get_pool_record(state, dataset_id)
        if live_ds is not ds or live_rec is not rec:
            # Pool was concurrently closed, replaced, or refreshed (Follow) while materializing.
            release_artifact_ref(mat["artifact_key"], mat["dir"])
            if live_ds is ds and live_rec is not None and live_rec.materialized_paths:
                return list(live_rec.materialized_paths)
            return []
        updated = live_rec.copy()
        updated.materialized_dir = mat["dir"]
        updated.materialized_paths = list(mat["paths"])
        updated.artifact_key = mat["artifact_key"]
        updated.library_indices = list(mat["library_indices"])
        register_pool_record(state, updated, transfer_artifact_ref=True)
        if mat.get("molecule_groups"):
            ds.molecule_groups = [list(g) for g in mat["molecule_groups"]]
        if isinstance(getattr(ds, "read_pool", None), dict):
            ds.read_pool["library_indices"] = list(mat["library_indices"])
        ds._paths = list(mat["paths"])
        ds._path = mat["paths"][0] if mat["paths"] else ""
        ds._pool_materializer = None
        return list(mat["paths"])


def _build_session_pool_payload(rec: ReadPoolRecord) -> dict[str, Any]:
    from services.sessions_endpoint import _portable_path
    return {
        "version": 1,
        "members": sorted(rec.members),
        "starting_members": sorted(rec.starting_members),
        "fit_members": sorted(rec.fit_members),
        "windows": [dict(w) for w in rec.windows],
        "admissions": strip_admission_runtime(rec.admissions) if rec.admissions else [],
        "source_policy": dict(rec.source_policy),
        "source_paths": [_portable_path(p) for p in rec.source_paths],
        "source_molecule_groups": [
            [_portable_path(p), str(g)] for p, g in rec.source_molecule_groups if p and g
        ],
        # Stored as list of dicts (paths as values) so apply_path_mapping relinks moved source files cleanly.
        "source_fingerprints": [
            {"path": _portable_path(p), **dict(fp)}
            for p, fp in sorted(rec.source_fingerprints.items())
        ],
    }


def pool_payload_key(rec: ReadPoolRecord) -> str:
    """Full-content hash for session deduplication so pools sharing member names but differing in
    windows, fit counts, admissions, policy, or source fingerprints never overwrite each other."""
    payload = _build_session_pool_payload(rec)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def pool_session_payloads(state: Any) -> dict[str, dict[str, Any]]:
    """Deduplicated top-level `read_pools` map keyed by full payload hash for session export."""
    out: dict[str, dict[str, Any]] = {}
    reg = pool_registry(state)
    for did in getattr(state, "dataset_order", ()):
        rec = reg.get(did)
        if rec is None:
            continue
        key = pool_payload_key(rec)
        if key not in out:
            out[key] = _build_session_pool_payload(rec)
    return out


def pool_session_entry(dataset: Any, state: Any = None) -> Optional[dict[str, Any]]:
    """Dataset-level `read_pool` entry for session export (portable source paths, never scratch paths)."""
    meta = getattr(dataset, "read_pool", None)
    if not isinstance(meta, dict):
        return None
    from services.sessions_endpoint import _portable_path
    entry = json.loads(json.dumps(meta))
    entry["source_paths"] = [_portable_path(p) for p in (entry.get("source_paths") or [])]
    if state is not None:
        rec = get_pool_record(state, getattr(dataset, "id", ""))
        if rec is not None:
            entry["pool_ref"] = pool_payload_key(rec)
    return {"read_pool": entry}
