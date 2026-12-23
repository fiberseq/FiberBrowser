"""Genome loading routines shared by API routers and legacy server wrappers."""
from __future__ import annotations

import gzip
import os
import shutil
import threading
import urllib.request
import weakref


# Lock hierarchy (services/lock_order; every path takes them in this order, never the reverse; tests check it):
#   0. operation locks         one workspace's operation on one key (catalog group load/unload, demo load).
#   1. state_lock(state)       per state owner (base workspace, the template of public visitors, a tour/workspace
#                              copy-on-write state): dataset mutations (add, remove, merge, unmerge, registration,
#                              catalog, insertion registration) and publication on the main reference (genome/
#                              FASTA/GTF load, session import, chromosomes from a header, plasmid maps, links and
#                              frames, circular flags, declarations, primer paths, demo clearing). Re-entrant.
#   2. reference_lock(ctx)     a panel genome's context: reference-only writers on a view take it alone; writers
#                              touching datasets and a view's reference take 1 then 2 (reference_write_lock).
#   3. panel_genomes._LOCK     the process-wide panel registry: bookkeeping only, never any I/O.
#   4. download_lock(...)      one per cache file: downloads and cache allocation.
# Slow work (downloads, FASTA open, header reads, file inspection) happens before 1 where it can (dataset
# registration, panel attach, plasmid maps, GTF route); loads that publish a reference hold 1 or 2 for their whole
# length, as do a session import and an insertion registration (each opens small files under 1). Writers outside
# the hierarchy by design: BrowserState.__init__ and server startup (before serving), the DAF-C state's own
# chromosomes (a separate state), insertion_identify's private snapshot. Nothing here is ever waited for on the
# event loop: routes that reach these locks run in worker threads.
_owner_locks_guard = threading.Lock()
_owner_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_owner_locks_by_id: dict = {}
# Rank-0 per-owner operation locks serializing concurrent registry genome/annotation loads
# strictly OUTSIDE state_lock / reference_lock so slow downloads & FASTA/GTF opens never
# hold state_lock (R14-M07).
_genome_op_locks_guard = threading.Lock()
_genome_op_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_genome_op_locks_by_id: dict = {}


def _genome_load_op_lock(state) -> threading.RLock:
    owner = reference_owner(state)
    with _genome_op_locks_guard:
        try:
            lock = _genome_op_locks.get(owner)
            if lock is None:
                lock = _genome_op_locks[owner] = threading.RLock()
            return lock
        except TypeError:
            return _genome_op_locks_by_id.setdefault(id(owner), threading.RLock())


def reference_owner(state):
    """The object whose reference attributes a write through ``state`` replaces: a panel genome's view
    (panel_genomes.GenomeView, one per request) writes to its shared context; a session forked from a shared
    template (public visitors) to the template; anything else to itself (a tour tab's or workspace's
    copy-on-write state writes its own copy, never the template's)."""
    ctx = getattr(state, "__dict__", {}).get("_genome_context")
    if ctx is not None:
        return reference_owner(ctx)
    d = getattr(state, "__dict__", {})
    template = d.get("_template")
    if template is not None and not d.get("_cow_shared"):
        # A session forked from a shared template (public visitors): its reference writes go to the template.
        return reference_owner(template)
    return state


def pending_annotation(state):
    """The registry genome whose annotation waits for a download confirmation on this state's reference (kept
    on ``reference_owner``: a panel view and its shared context, a forked session and its template, agree)."""
    return getattr(reference_owner(state), "__dict__", {}).get("pending_annotation")


def set_pending_annotation(state, genome_id) -> None:
    object.__setattr__(reference_owner(state), "pending_annotation", genome_id)


def reference_lock(state) -> threading.RLock:
    """The lock every replacement of a reference holds, for its whole length (clearing, FASTA, annotation,
    genome id, collection metadata): two at once would interleave them (hg38's annotation and id over mm10's
    sequence). One per reference owner (``reference_owner``), so two views of one panel genome share it and tour
    tabs don't wait on each other. Re-entrant: a session import holds it around its own FASTA load. Taken only in
    worker threads (never on the event loop)."""
    from services.lock_order import CONTEXT, STATE, OrderedLock
    owner = reference_owner(state)
    is_context = bool(getattr(owner, "__dict__", {}).get("_panel_context")) or \
        getattr(state, "__dict__", {}).get("_genome_context") is not None
    with _owner_locks_guard:
        try:
            lock = _owner_locks.get(owner)
            if lock is None:
                lock = _owner_locks[owner] = OrderedLock(STATE, f"state:{type(owner).__name__}@{id(owner):x}")
        except TypeError:  # not weak-referenceable
            lock = _owner_locks_by_id.setdefault(id(owner), OrderedLock(STATE, f"state@{id(owner):x}"))
        if is_context and lock.level == STATE:
            lock.level, lock.name = CONTEXT, lock.name.replace("state:", "context:", 1)
        return lock


def state_lock(state) -> threading.RLock:
    """The lock of a state's datasets and main reference (lock 1 above). A panel view's datasets are its base
    state's, so a view resolves to that state's lock; otherwise the same lock as ``reference_lock``."""
    base = getattr(state, "__dict__", {}).get("_genome_base")
    return reference_lock(base if base is not None else state)


class reference_write_lock:
    """The locks of a writer that touches a state's datasets and its reference: ``state_lock`` then
    ``reference_lock`` (one lock for a plain state; the base workspace then the context for a panel view)."""

    def __init__(self, state):
        self._locks = [state_lock(state)]
        ref = reference_lock(state)
        if ref is not self._locks[0]:
            self._locks.append(ref)

    def __enter__(self):
        for lock in self._locks:
            lock.acquire()
        return self

    def __exit__(self, *exc):
        for lock in reversed(self._locks):
            lock.release()
        return False


def publishes_reference(fn):
    """Decorator: ``fn(state, ...)`` writes reference fields in memory only; it runs under
    ``reference_write_lock(state)``."""
    import functools

    @functools.wraps(fn)
    def wrapper(state, *args, **kwargs):
        with reference_write_lock(state):
            return fn(state, *args, **kwargs)
    return wrapper


def _fasta_stem(path) -> str:
    stem = os.path.basename(str(path or ""))
    for ext in (".fa.gz", ".fasta.gz", ".fna.gz", ".fa", ".fasta", ".fna"):
        if stem.lower().endswith(ext):
            return stem[: -len(ext)]
    return stem


def genome_fasta_loaded(state, genome_id: str) -> bool:
    """The state's sequence is this genome's: its id and a FASTA that is that genome's (the one a registry load of
    it installed, or a user's FASTA named for it, ``--fasta hg38.fa``), with no annotation download pending for it.
    Says nothing about the annotation (``genome_already_loaded`` does)."""
    if pending_annotation(state) == genome_id:
        # Its annotation waits for a download confirmation: the confirmed retry finishes it.
        return False
    return genome_sequence_loaded(state, genome_id)


def genome_sequence_loaded(state, genome_id: str) -> bool:
    """The state's sequence is this genome's (``genome_fasta_loaded`` without the pending-annotation condition): a
    confirmed annotation download then loads only the annotation, never the registry FASTA over the user's own."""
    if getattr(state, "current_genome", None) != genome_id or getattr(state, "fasta", None) is None:
        return False
    fasta_path = getattr(state, "fasta_path", None)
    installed = getattr(state, "registry_fasta", None)
    return installed == (genome_id, fasta_path) or _fasta_stem(fasta_path) == genome_id


def genome_already_loaded(state, genome_id: str) -> bool:
    """The state already has this genome, coherently: its id, a FASTA that is that genome's (the one a registry
    load of it installed, or a user's FASTA named for it, ``--fasta hg38.fa``) and no other registry genome's
    annotation. A mixed state (another genome's sequence or annotation under this id) is loaded again."""
    if not genome_fasta_loaded(state, genome_id):
        return False
    gtf_path = getattr(state, "gtf_path", None)
    if gtf_path and os.path.dirname(os.path.abspath(gtf_path)) == _genome_cache_dir() \
            and os.path.basename(gtf_path) != f"{genome_id}.gtf":
        return False
    return True


def _genome_cache_dir() -> str:
    return os.path.abspath(os.path.join(os.path.expanduser("~"), ".fiberhmm", "genomes"))


def already_loaded_result(state, genome_id: str, info: dict) -> dict:
    return {
        "success": True, "genome_id": genome_id, "name": info.get("name", genome_id),
        "already_loaded": True, "message": "Genome already loaded",
        "fasta_loaded": True, "fasta_path": getattr(state, "fasta_path", None),
        "gtf_loaded": getattr(state, "gtf_data", None) is not None,
    }


def _check_genome_load_preconditions_locked(
    state,
    *,
    expected_generation: int | None,
    expected_project_epoch: int | None,
    expected_mutation_sig: tuple | None,
    expected_reference_rev: int | None = None,
) -> None:
    from services.checkpoint_schema import CheckpointRefusalError
    from services.workspace_generation import (
        WorkspaceReplacedError,
        assert_workspace_not_publishing,
        check_request_generation,
        workspace_generation,
        workspace_project_epoch,
        workspace_reference_rev,
    )
    check_request_generation(state, context="Load genome")
    assert_workspace_not_publishing(state, context="Load genome")
    if expected_generation is not None and workspace_generation(state) != expected_generation:
        raise WorkspaceReplacedError(
            expected_generation,
            workspace_generation(state),
            "Workspace was replaced before genome load could install.",
        )
    if expected_project_epoch is not None and workspace_project_epoch(state) != expected_project_epoch:
        raise CheckpointRefusalError(
            "project_switched",
            "Workspace project changed before genome load could install.",
            status_code=409,
            category="conflict",
        )
    if expected_reference_rev is not None and workspace_reference_rev(state) != int(expected_reference_rev):
        raise CheckpointRefusalError(
            "reference_changed",
            "Reference or annotation changed before genome load could install.",
            status_code=409,
            category="conflict",
        )
    if expected_mutation_sig is not None:
        from services.checkpoints import _live_mutation_signature_locked
        if _live_mutation_signature_locked(state) != expected_mutation_sig:
            raise CheckpointRefusalError(
                "workspace_mutated",
                "Workspace changed after safety checkpoint was created; refusing stale genome load.",
                status_code=409,
                category="conflict",
            )


def _close_handle_off_lock(state, handle) -> None:
    """Close a retired FASTA handle strictly outside reference_lock/state_lock, unless borrowed from a template."""
    if handle is None:
        return
    template = getattr(state, "__dict__", {}).get("_template")
    if handle is getattr(template, "fasta", None):
        return
    try:
        handle.close()
    except Exception:
        pass


def load_genome_blocking(
    state,
    genome_id: str,
    info: dict,
    progress=None,
    *,
    expected_generation: int | None = None,
    expected_project_epoch: int | None = None,
    expected_mutation_sig: tuple | None = None,
    expected_reference_rev: int | None = None,
) -> dict:
    """Load a registered genome into the provided browser state.

    Stages cache verification, downloads, FASTA opening, and GTF parsing completely OFF
    ``reference_lock(state)`` / ``state_lock(state)`` under a Rank-0 per-owner operation lock,
    holding ``reference_lock(state)`` only for brief identity-checked in-memory installation (R14-M07, R16-H09).
    """
    from services import download_progress
    from services.checkpoints import _live_mutation_signature_locked
    from services.server_activity import track_activity
    from services.workspace_generation import (
        bump_workspace_mutation_rev,
        bump_workspace_reference_rev,
        workspace_generation,
        workspace_project_epoch,
        workspace_reference_rev,
    )
    from state.browser_state import BrowserState

    genome_name = info.get("name") or genome_id
    with track_activity("genome_load", f"Loading reference {genome_name}…", state=state, phase="preparing reference"), \
            download_progress.tracking(genome_id, label=info.get("name"), callback=progress), \
            _genome_load_op_lock(state):
        # 1) Brief locked check: validate workspace identity & check if sequence/annotation already loaded.
        with reference_lock(state):
            _check_genome_load_preconditions_locked(
                state,
                expected_generation=expected_generation,
                expected_project_epoch=expected_project_epoch,
                expected_mutation_sig=expected_mutation_sig,
                expected_reference_rev=expected_reference_rev,
            )
            if download_progress.cancelled():
                return {"success": False, "genome_id": genome_id, "name": info.get("name", genome_id),
                        "cancelled": True, "fasta_loaded": False, "fasta_error": "Cancelled: nothing was changed"}
            eff_gen = expected_generation if expected_generation is not None else workspace_generation(state)
            eff_epoch = expected_project_epoch if expected_project_epoch is not None else workspace_project_epoch(state)
            eff_ref_rev = expected_reference_rev if expected_reference_rev is not None else workspace_reference_rev(state)
            init_ref_id = (
                getattr(state, "current_genome", None),
                getattr(state, "fasta_path", None),
                id(getattr(state, "fasta", None)),
            )
            seq_loaded = genome_sequence_loaded(state, genome_id)
            need_ann = annotation_needed(state, genome_id, info) if seq_loaded else False
            if seq_loaded and not need_ann:
                return already_loaded_result(state, genome_id, info)
            had_foreign_gtf = getattr(state, "gtf_data", None) is not None
            previous_genome = getattr(state, "current_genome", None)

        # 2) Sequence already loaded; stage only missing/foreign annotation OFF-LOCK.
        if seq_loaded and need_ann:
            gtf_data, gtf_cache_path, ann_res = _stage_registry_annotation_off_lock(genome_id, info)
            with reference_lock(state):
                _check_genome_load_preconditions_locked(
                    state,
                    expected_generation=eff_gen,
                    expected_project_epoch=eff_epoch,
                    expected_mutation_sig=expected_mutation_sig,
                    expected_reference_rev=eff_ref_rev,
                )
                cur_ref_id = (
                    getattr(state, "current_genome", None),
                    getattr(state, "fasta_path", None),
                    id(getattr(state, "fasta", None)),
                )
                if cur_ref_id != init_ref_id:
                    from services.checkpoint_schema import CheckpointRefusalError
                    raise CheckpointRefusalError(
                        "reference_changed",
                        "Active reference changed while loading gene annotations.",
                        status_code=409,
                        category="conflict",
                    )
                result = already_loaded_result(state, genome_id, info)
                result.update(ann_res)
                result["gtf_loaded"] = bool(result.get("gtf_loaded"))
                if result["gtf_loaded"]:
                    state.gtf_data = gtf_data
                    state.gtf_path = gtf_cache_path
                    set_pending_annotation(state, None)
                    result["message"] = "Genome already loaded; its annotation loaded"
                    bump_workspace_mutation_rev(state)
                    bump_workspace_reference_rev(state)
                elif result.get("needs_confirmation"):
                    # R15-H11: Never leave another genome's annotation attached when awaiting confirmation.
                    if had_foreign_gtf and (
                        previous_genome != genome_id
                        or registry_annotation_of(state) not in (None, genome_id)
                        or annotation_fits(state) is False
                    ):
                        state.gtf_data = None
                        state.gtf_path = None
                        bump_workspace_reference_rev(state)
                    set_pending_annotation(state, genome_id)
                elif had_foreign_gtf and not result.get("cancelled"):
                    state.gtf_data = None
                    state.gtf_path = None
                    bump_workspace_mutation_rev(state)
                    bump_workspace_reference_rev(state)
                result["_post_install_mutation_sig"] = _live_mutation_signature_locked(state)
                result["_post_install_generation"] = workspace_generation(state)
                return result

        # 3) Full genome load: stage FASTA & annotation completely OFF reference_lock / state_lock (R14-M07)!
        orig_load_fasta = getattr(BrowserState, "_orig_load_fasta_fn", BrowserState._load_fasta)
        use_staged_fasta = (
            isinstance(state, BrowserState)
            and hasattr(state, "stage_fasta_off_lock")
            and "_load_fasta" not in getattr(state, "__dict__", {})
            and type(state)._load_fasta is orig_load_fasta
        )
        if not use_staged_fasta:
            # Custom test mock state overriding _load_fasta: run off-lock against a staging call only if safe,
            # or fall back to legacy path for non-BrowserState test doubles while keeping real BrowserState 100% off-lock.
            with reference_lock(state):
                _check_genome_load_preconditions_locked(
                    state,
                    expected_generation=eff_gen,
                    expected_project_epoch=eff_epoch,
                    expected_mutation_sig=expected_mutation_sig,
                    expected_reference_rev=eff_ref_rev,
                )
                result = _load_genome_unlocked(state, genome_id, info)
                if result.get("fasta_loaded") and getattr(state, "fasta", None) is not None:
                    state.registry_fasta = (genome_id, getattr(state, "fasta_path", None))
                    result["fasta_path"] = getattr(state, "fasta_path", None)
                if result.get("success") or result.get("fasta_loaded"):
                    bump_workspace_mutation_rev(state)
                    bump_workspace_reference_rev(state)
                result["_post_install_mutation_sig"] = _live_mutation_signature_locked(state)
                result["_post_install_generation"] = workspace_generation(state)
                return result

        staged_fasta = None
        retired_fasta = None
        try:
            result = {"success": False, "genome_id": genome_id, "name": info["name"]}
            fasta_error = "No FASTA for this genome"
            try:
                print(f"\n=== Loading genome: {info['name']} ===")
                local_genome_dir = os.path.join(os.path.expanduser("~"), ".fiberhmm", "genomes")
                fasta_urls = list(info.get("fasta_urls") or [])
                fasta_url = info.get("fasta_url")
                if fasta_url and fasta_url not in fasta_urls:
                    fasta_urls.insert(0, fasta_url)
                fai_urls = list(info.get("fai_urls") or [])
                fai_url = info.get("fai_url")
                primary_url = fasta_urls[0] if fasta_urls else fasta_url
                if primary_url:
                    from state.browser_state import cached_fasta_path, verified_cached_fasta
                    local_fasta = cached_fasta_path(local_genome_dir, fasta_urls or [primary_url])
                    verified = None
                    if os.path.exists(local_fasta):
                        print(f"  FASTA (cached): {local_fasta}")
                        verified = verified_cached_fasta(fasta_urls or [primary_url])
                    if verified:
                        staged_fasta, fasta_error = state.stage_fasta_off_lock(verified)
                    else:
                        download_progress.stage("downloading", "sequence")
                        print(f"  FASTA: {primary_url} (+{len(fasta_urls) - 1} fallbacks)")
                        staged_fasta, fasta_error = state.stage_fasta_off_lock(
                            primary_url,
                            fai_url=fai_url,
                            fasta_urls=fasta_urls,
                            fai_urls=fai_urls,
                        )
                if fasta_error is None and staged_fasta is not None:
                    result["fasta_loaded"] = True
                    result["fasta_path"] = staged_fasta.get("path")
                else:
                    result["fasta_loaded"] = False
                    result["fasta_error"] = "Failed to download or load FASTA (non-fatal)"
                    print("  FASTA not available; genome will load without sequence view")
            except Exception as exc:
                print(f"  ERROR loading remote FASTA: {exc}")
                result["fasta_error"] = str(exc)
                result["fasta_loaded"] = False

            if download_progress.cancelled() and not result.get("fasta_loaded"):
                result.update(cancelled=True, fasta_error="Cancelled: nothing was changed")
                return result

            from services.http_download import confirmation_needed
            pending = confirmation_needed()
            if pending is not None and not result.get("fasta_loaded"):
                result.update(needs_confirmation=True, download=dict(pending))
                result.pop("fasta_error", None)
                return result

            gtf_data, gtf_cache_path, ann_res = _stage_registry_annotation_off_lock(genome_id, info)
            result.update(ann_res)

            if result.get("cancelled"):
                # Cancelled while annotation downloaded: nothing in live state was touched!
                result.update(
                    success=False,
                    fasta_loaded=False,
                    gtf_loaded=False,
                    fasta_error="Cancelled: nothing was changed",
                    gtf_error="Cancelled: nothing was changed",
                )
                result.pop("fasta_path", None)
                return result

            result["success"] = bool(result.get("gtf_loaded", False) or result.get("fasta_loaded", False))

            # 4) Short pure-in-memory installation under reference_lock(state) with full revalidation!
            with reference_lock(state):
                _check_genome_load_preconditions_locked(
                    state,
                    expected_generation=eff_gen,
                    expected_project_epoch=eff_epoch,
                    expected_mutation_sig=expected_mutation_sig,
                    expected_reference_rev=eff_ref_rev,
                )
                switching = getattr(state, "current_genome", None) != genome_id
                if staged_fasta is not None and result.get("fasta_loaded"):
                    retired_fasta = state.install_staged_fasta_locked(staged_fasta)
                    staged_fasta = None  # ownership transferred to state
                    state.registry_fasta = (genome_id, getattr(state, "fasta_path", None))
                    result["fasta_path"] = getattr(state, "fasta_path", None)
                elif result["success"] and switching and not result.get("fasta_loaded"):
                    retired_fasta = getattr(state, "fasta", None)
                    state.fasta = None
                    state.fasta_path = None

                if result.get("gtf_loaded"):
                    state.gtf_data = gtf_data
                    state.gtf_path = gtf_cache_path
                    set_pending_annotation(state, None)
                elif result.get("needs_confirmation"):
                    # R15-H11: Never preserve a previous genome's GTF under a switched genome ID while
                    # awaiting annotation confirmation (even when contig lengths match!).
                    if result["success"] and (switching or registry_annotation_of(state) not in (None, genome_id)):
                        state.gtf_data = None
                        state.gtf_path = None
                    set_pending_annotation(state, genome_id)
                elif result["success"] and switching:
                    state.gtf_data = None
                    state.gtf_path = None

                if result["success"]:
                    state.current_genome = genome_id
                if result["success"] or result.get("fasta_loaded"):
                    bump_workspace_mutation_rev(state)
                    bump_workspace_reference_rev(state)
                result["_post_install_mutation_sig"] = _live_mutation_signature_locked(state)
                result["_post_install_generation"] = workspace_generation(state)
            return result
        finally:
            if staged_fasta is not None:
                BrowserState.dispose_staged_fasta(staged_fasta)
            if retired_fasta is not None:
                _close_handle_off_lock(state, retired_fasta)


def registry_annotation_path(genome_id: str) -> str:
    """Where a registry genome's annotation is cached (~/.fiberhmm/genomes/<id>.gtf)."""
    return os.path.join(_genome_cache_dir(), f"{genome_id}.gtf")


def registry_annotation_of(state) -> "str | None":
    """The registry genome whose cached annotation is the loaded one, else None (none loaded, or the user's own)."""
    gtf_path = getattr(state, "gtf_path", None)
    if not gtf_path or getattr(state, "gtf_data", None) is None:
        return None
    path = os.path.abspath(str(gtf_path))
    if os.path.dirname(path) != _genome_cache_dir() or not path.endswith(".gtf"):
        return None
    from services.genome_registry import GENOME_REGISTRY
    stem = os.path.basename(path)[: -len(".gtf")]
    return stem if stem in GENOME_REGISTRY else None


def _alias_keys(name) -> set:
    lower = str(name or "").lower()
    stripped = lower[3:] if lower.startswith("chr") else lower
    keys = {lower, stripped, f"chr{stripped}"}
    if stripped in ("m", "mt"):
        keys |= {"m", "mt", "chrm", "chrmt"}
    return keys


# At least this share of the annotation's transcripts must lie on the reference's contigs for it to belong to that
# reference. A yeast annotation over dm6 shares only chrX and chrM (about 6% of its transcripts); an annotation of the
# right assembly is near 100% (scaffolds a FASTA leaves out cost a little).
ANNOTATION_FIT_SHARE = 0.5


def annotation_fits(state) -> "bool | None":
    """Whether the loaded annotation belongs to the loaded reference by contig names (its transcripts' contigs are
    the reference's): None when either is missing."""
    gtf = getattr(state, "gtf_data", None)
    transcripts = gtf.get("transcripts") if isinstance(gtf, dict) else None
    fasta = getattr(state, "fasta", None)
    if transcripts is None or not len(transcripts) or "chrom" not in transcripts or fasta is None:
        return None
    try:
        names = list(fasta.references)
    except Exception:
        return None
    names += list((getattr(state, "plasmid_sequences", None) or {}).keys())
    reference = set()
    for name in names:
        reference |= _alias_keys(name)
    counts = transcripts["chrom"].value_counts()
    total = int(counts.sum())
    on_reference = sum(int(n) for chrom, n in counts.items() if _alias_keys(chrom) & reference)
    if total > 0 and on_reference / total >= ANNOTATION_FIT_SHARE:
        # Contig names alone don't tell mammals apart (mouse chr1-19, X, Y are all hg38 names). When the reference's
        # contig lengths are a known whole assembly (its contigs are complete), transcripts running past their ends
        # are another assembly's (a whole mouse GTF over hg38 has hundreds on chr13-19 and X). A partial reference
        # (the first Mb of chr1 named hg38.fa) is never judged so: features beyond it are only out of view.
        # Circular contigs are left out (a gene may wrap their origin).
        complete = _complete_contigs(fasta)
        if complete:
            return not _transcripts_past_contig_ends(state, fasta, transcripts, on_reference, complete)
        return True
    # Few of its transcripts on the reference: another genome's annotation, or a reference that is part of a
    # genome (chr3 of hg38 under a whole-genome GTF). The species of each side decides when both are known.
    annotation_species = _species(_genome_from_names([str(c) for c in counts.index]))
    reference_species = _species(_reference_genome(state, fasta, names))
    if annotation_species and reference_species:
        return annotation_species == reference_species
    return total > 0 and on_reference / total >= ANNOTATION_FIT_SHARE


def _complete_contigs(fasta) -> set:
    """Alias keys of the reference's contigs known to be whole: its contig lengths identify a known assembly
    (services/assembly_fingerprint) and the contig has that assembly's length exactly. A cropped contig beside
    whole ones (chr1 whole, chr2's first Mb) is not among them."""
    try:
        from services.assembly_fingerprint import Contig, canonical_contigs, fingerprint
        lengths = {str(n): int(fasta.get_reference_length(n)) for n in fasta.references}
        fp = fingerprint([Contig(n, l) for n, l in lengths.items()])
        if fp.kind != "genome" or not fp.assembly:
            return set()
        canonical = {}
        for name, length in canonical_contigs(fp.assembly).items():
            for key in _alias_keys(name):
                canonical[key] = int(length)
        complete = set()
        for name, length in lengths.items():
            keys = _alias_keys(name)
            if any(canonical.get(k) == length for k in keys):
                complete |= keys
        return complete
    except Exception:
        return set()


def _transcripts_past_contig_ends(state, fasta, transcripts, on_reference: int, complete: set) -> bool:
    """At least ``max(2, 0.1%)`` of the transcripts on the reference end past their contig's length."""
    try:
        lengths = {}
        for name in fasta.references:
            for key in _alias_keys(name):
                lengths[key] = int(fasta.get_reference_length(name))
        circular = set()
        for name in (getattr(state, "circular_chroms", None) or ()):
            circular |= _alias_keys(name)
        ends = transcripts.groupby("chrom")["end"]
        past = 0
        for chrom, chrom_ends in ends:
            keys = _alias_keys(chrom)
            if keys & circular or not keys & complete:
                continue
            length = next((lengths[k] for k in keys if k in lengths), None)
            if length is not None:
                past += int((chrom_ends > length).sum())
        return past >= max(2, on_reference // 1000)
    except Exception:
        return False


_SPECIES = {"hg38": "human", "hg19": "human", "mm39": "mouse", "mm10": "mouse", "dm6": "fly", "sacCer3": "yeast",
            "ce11": "worm", "danRer11": "zebrafish", "rn7": "rat"}


def _species(genome_id) -> "str | None":
    return _SPECIES.get(genome_id, genome_id) if genome_id else None


def _genome_from_names(names) -> "str | None":
    from services.motifs import genome_from_chroms
    return genome_from_chroms(names)


def _reference_genome(state, fasta, names) -> "str | None":
    """The reference's genome: its registry id, else its contig lengths' assembly, else its contig names'."""
    current = getattr(state, "current_genome", None)
    if current in _SPECIES:
        return current
    try:
        from services.assembly_fingerprint import Contig, fingerprint
        fp = fingerprint([Contig(str(n), int(fasta.get_reference_length(n))) for n in fasta.references])
        if fp.kind == "genome" and fp.assembly:
            return fp.assembly
    except Exception:
        pass
    return _genome_from_names(names)


def annotation_needed(state, genome_id: str, info: dict) -> bool:
    """A loaded registry genome lacks its annotation: none is loaded, it waits for a download confirmation, or the
    one loaded is another registry genome's or does not fit the reference's contigs. The user's own annotation that
    fits is kept."""
    if not info.get("gtf_url"):
        return False
    if getattr(state, "gtf_data", None) is None or pending_annotation(state) == genome_id:
        return True
    of = registry_annotation_of(state)
    if of is not None:
        return of != genome_id
    return annotation_fits(state) is False


def load_genome_annotation_blocking(
    state,
    genome_id: str,
    info: dict,
    progress=None,
    *,
    expected_generation: int | None = None,
    expected_project_epoch: int | None = None,
    expected_reference_rev: int | None = None,
) -> dict:
    """The registry genome's default annotation in place of the loaded one ("Reset to dm6 genes"): from the cache,
    else downloaded (with the download policy of a genome load). Stages download & parsing OFF-LOCK (R14-M07) and
    revalidates workspace generation, project epoch, reference rev, and active reference before publication (R15-H10, R16-H09)."""
    from services.download_progress import tracking
    from services.server_activity import track_activity
    genome_name = info.get("name") or genome_id
    with track_activity("gtf_load", f"Loading {genome_name} gene annotations…", state=state, phase="loading GTF"), \
            tracking(genome_id, label=info.get("name"), callback=progress), \
            _genome_load_op_lock(state):
        return _load_genome_annotation(
            state,
            genome_id,
            info,
            expected_generation=expected_generation,
            expected_project_epoch=expected_project_epoch,
            expected_reference_rev=expected_reference_rev,
        )


def _load_genome_annotation(
    state,
    genome_id: str,
    info: dict,
    *,
    expected_generation: int | None = None,
    expected_project_epoch: int | None = None,
    expected_reference_rev: int | None = None,
) -> dict:
    result = {"success": False, "genome_id": genome_id, "name": info.get("name", genome_id)}
    from services import download_progress
    from services.checkpoint_schema import CheckpointRefusalError
    from services.workspace_generation import (
        WorkspaceReplacedError,
        assert_workspace_not_publishing,
        bump_workspace_mutation_rev,
        bump_workspace_reference_rev,
        check_request_generation,
        workspace_generation,
        workspace_project_epoch,
        workspace_reference_rev,
    )
    with reference_write_lock(state):
        check_request_generation(state, context="Load genome annotation")
        assert_workspace_not_publishing(state, context="Load genome annotation")
        init_gen = workspace_generation(state)
        init_epoch = workspace_project_epoch(state)
        init_ref_rev = workspace_reference_rev(state)
        if expected_generation is not None and init_gen != int(expected_generation):
            raise WorkspaceReplacedError(
                expected_generation,
                init_gen,
                "Workspace was replaced before genome annotation load started.",
            )
        if expected_project_epoch is not None and init_epoch != int(expected_project_epoch):
            raise CheckpointRefusalError(
                "project_switched",
                "Workspace project changed before genome annotation load started.",
                status_code=409,
                category="conflict",
            )
        if expected_reference_rev is not None and init_ref_rev != int(expected_reference_rev):
            raise CheckpointRefusalError(
                "reference_changed",
                "Reference or annotation changed before genome annotation load started.",
                status_code=409,
                category="conflict",
            )
        if download_progress.cancelled():
            result.update(cancelled=True, gtf_loaded=False, gtf_error="Cancelled: the annotation was not changed")
            return result
        if not info.get("gtf_url"):
            result["gtf_error"] = f"{genome_id} has no annotation to load"
            return result
        init_ref_id = (
            getattr(state, "current_genome", None),
            getattr(state, "fasta_path", None),
            id(getattr(state, "fasta", None)),
        )
    # Check reference assembly compatibility strictly OFF reference_write_lock (avoids md5/stat I/O under lock, R15-M05).
    from services.genome_check import loaded_reference
    reference = loaded_reference(state)
    if reference["kind"] == "fasta" and reference["assembly"] and reference["assembly"] != genome_id:
        result["gtf_error"] = f"The loaded reference is {reference['assembly']}, not {genome_id}: switch the genome instead"
        return result
    gtf_data, gtf_cache_path, ann_res = _stage_registry_annotation_off_lock(genome_id, info)
    result.update(ann_res)
    with reference_write_lock(state):
        check_request_generation(state, context="Load genome annotation")
        assert_workspace_not_publishing(state, context="Load genome annotation")
        cur_gen = workspace_generation(state)
        if cur_gen != init_gen:
            raise WorkspaceReplacedError(
                init_gen,
                cur_gen,
                "Workspace was replaced while loading gene annotations.",
            )
        cur_epoch = workspace_project_epoch(state)
        if cur_epoch != init_epoch:
            raise CheckpointRefusalError(
                "project_switched",
                "Workspace project changed while loading gene annotations.",
                status_code=409,
                category="conflict",
            )
        cur_ref_id = (
            getattr(state, "current_genome", None),
            getattr(state, "fasta_path", None),
            id(getattr(state, "fasta", None)),
        )
        if cur_ref_id != init_ref_id or workspace_reference_rev(state) != init_ref_rev:
            raise CheckpointRefusalError(
                "reference_changed",
                "Active reference or annotation changed while loading gene annotations.",
                status_code=409,
                category="conflict",
            )
        if result.get("gtf_loaded"):
            state.gtf_data = gtf_data
            state.gtf_path = gtf_cache_path
            set_pending_annotation(state, None)
            if getattr(state, "fasta", None) is None and getattr(state, "current_genome", None) is None:
                state.current_genome = genome_id
            bump_workspace_mutation_rev(state)
            bump_workspace_reference_rev(state)
        elif result.get("needs_confirmation"):
            set_pending_annotation(state, genome_id)
    result["success"] = bool(result.get("gtf_loaded"))
    return result


def _stage_registry_annotation_off_lock(genome_id: str, info: dict) -> tuple[object, str | None, dict]:
    """Download/verify & parse a registry GTF completely OFF ``reference_lock`` / ``state_lock`` (R14-M07)."""
    gtf_url = info.get("gtf_url")
    if not gtf_url:
        return None, None, {}
    out: dict = {}
    from services import download_progress
    try:
        cache_dir = os.path.join(os.path.expanduser("~"), ".fiberhmm", "genomes")
        os.makedirs(cache_dir, exist_ok=True)
        gtf_cache_path = os.path.join(cache_dir, f"{genome_id}.gtf")

        from services.download_locks import holding
        with holding(os.path.abspath(gtf_cache_path)):
            _download_gtf(gtf_url, gtf_cache_path)

        from services.gene_annotations import load_gtf
        download_progress.stage("indexing", "genes")
        gtf_data = load_gtf(gtf_cache_path)
        download_progress.check()
        gene_count = len(gtf_data.get("transcripts", [])) if gtf_data else 0
        print(f"  GTF loaded: {gene_count} transcripts")
        out["gtf_loaded"] = True
        out["gene_count"] = gene_count
        return gtf_data, gtf_cache_path, out
    except Exception as exc:
        from services.http_download import DownloadCancelled, LargeDownload, confirmation_needed
        if isinstance(exc, DownloadCancelled):
            print("  GTF download cancelled")
            out.update(cancelled=True, gtf_loaded=False, gtf_error="Cancelled: the annotation was not changed")
            return None, None, out
        if isinstance(exc, LargeDownload):
            print(f"  GTF needs confirmation: {exc}")
            out.update(needs_confirmation=True, download=dict(confirmation_needed() or {
                "kind": "confirm", "url": exc.url, "bytes": exc.total, "threshold": exc.threshold}))
            out["gtf_loaded"] = False
            return None, None, out
        if download_progress.cancelled():
            print(f"  GTF download cancelled ({exc})")
            out.update(cancelled=True, gtf_loaded=False, gtf_error="Cancelled: the annotation was not changed")
            return None, None, out
        print(f"  ERROR loading GTF: {exc}")
        out["gtf_error"] = str(exc)
        out["gtf_loaded"] = False
        return None, None, out


def _load_registry_annotation(state, genome_id: str, info: dict, result: dict) -> None:
    """Legacy locked helper delegating to ``_stage_registry_annotation_off_lock``."""
    gtf_data, gtf_cache_path, ann_res = _stage_registry_annotation_off_lock(genome_id, info)
    result.update(ann_res)
    if result.get("gtf_loaded"):
        state.gtf_data = gtf_data
        state.gtf_path = gtf_cache_path
        result.pop("gtf_error", None)
        set_pending_annotation(state, None)
    elif result.get("needs_confirmation"):
        set_pending_annotation(state, genome_id)


# The shared reference fields (BrowserState._SHARED_MUTABLE): a switch cancelled half-way puts them back.
REFERENCE_FIELDS = ('gtf_data', 'gtf_path', 'fasta', 'fasta_path', 'fasta_error', 'reference_pairs', 'chroms',
                    'chrom_map', 'current_genome', 'circular_chroms', 'plasmid_sequences', 'plasmid_metadata',
                    '_gtf_reference_lengths', 'registry_fasta')
_MISSING = object()


def _reference_snapshot(state) -> dict:
    import copy
    out = {}
    for name in REFERENCE_FIELDS:
        value = getattr(state, name, _MISSING)
        out[name] = copy.copy(value) if isinstance(value, (dict, list, set)) else value
    return out


def _restore_reference(state, snapshot: dict) -> None:
    """The reference as ``snapshot`` had it. A FASTA handle opened since is dropped, not closed: a workspace forked
    meanwhile may borrow it (sandbox.py, when it could not reopen the file), and closing it under that workspace would
    fail its next fetch (audit 63 g1); the handle closes when the last holder lets it go."""
    for name, value in snapshot.items():
        if value is _MISSING:
            continue
        try:
            setattr(state, name, value)
        except AttributeError:
            pass


def _load_genome_unlocked(state, genome_id: str, info: dict) -> dict:
    result = {"success": False, "genome_id": genome_id, "name": info["name"]}
    fasta_error = "No FASTA for this genome"
    previous_genome = getattr(state, "current_genome", None)
    before = _reference_snapshot(state)

    try:
        print(f"\n=== Loading genome: {info['name']} ===")
        local_genome_dir = os.path.join(os.path.expanduser("~"), ".fiberhmm", "genomes")

        fasta_urls = list(info.get("fasta_urls") or [])
        fasta_url = info.get("fasta_url")
        if fasta_url and fasta_url not in fasta_urls:
            fasta_urls.insert(0, fasta_url)
        fai_urls = list(info.get("fai_urls") or [])
        fai_url = info.get("fai_url")

        primary_url = fasta_urls[0] if fasta_urls else fasta_url
        if primary_url:
            # The same cache file the download uses (one per source).
            from state.browser_state import cached_fasta_path, verified_cached_fasta

            local_fasta = cached_fasta_path(local_genome_dir, fasta_urls or [primary_url])

            verified = None
            if os.path.exists(local_fasta):
                # A cached reference opens only with an index verified to describe it (rebuilt when it does
                # not; refused when it cannot be): the same check the download path makes. A compressed
                # cache is decompressed first; one that is not a FASTA at all is removed and downloaded again.
                print(f"  FASTA (cached): {local_fasta}")
                verified = verified_cached_fasta(fasta_urls or [primary_url])
            if verified:
                fasta_error = state._load_fasta(verified)
            else:
                from services import download_progress
                download_progress.stage("downloading", "sequence")
                print(f"  FASTA: {primary_url} (+{len(fasta_urls) - 1} fallbacks)")
                fasta_error = state._load_fasta(
                    primary_url,
                    fai_url=fai_url,
                    fasta_urls=fasta_urls,
                    fai_urls=fai_urls,
                )

        # _load_fasta returns None on success; on failure the previous
        # genome's handle may still be open, so don't judge by state.fasta.
        if fasta_error is None and state.fasta is not None:
            result["fasta_loaded"] = True
        else:
            result["fasta_loaded"] = False
            result["fasta_error"] = "Failed to download or load FASTA (non-fatal)"
            print("  FASTA not available; genome will load without sequence view")
    except Exception as exc:
        print(f"  ERROR loading remote FASTA: {exc}")
        result["fasta_error"] = str(exc)
        result["fasta_loaded"] = False

    from services import download_progress
    if download_progress.cancelled() and not result.get("fasta_loaded"):
        # Cancelled while the sequence downloaded: nothing changed (the partial file is gone).
        result.update(cancelled=True, fasta_error="Cancelled: nothing was changed")
        return result

    # The FASTA is over the download warning size and was not confirmed (services/http_download.py): nothing was
    # downloaded and nothing changes (no annotation without its sequence); the caller asks the user first.
    from services.http_download import confirmation_needed
    pending = confirmation_needed()
    if pending is not None and not result.get("fasta_loaded"):
        result.update(needs_confirmation=True, download=dict(pending))
        result.pop("fasta_error", None)
        return result

    _load_registry_annotation(state, genome_id, info, result)

    if result.get("cancelled"):
        # Cancelled while the annotation downloaded, after the sequence loaded: the switch is undone, so the genome
        # and its annotation are the ones before (the sequence stays in the cache for the next load). Also a reload
        # of the current genome's id (its sequence replaced): what it had before stays (audit 63 g1).
        _restore_reference(state, before)
        result.update(success=False, fasta_loaded=False, gtf_loaded=False, fasta_error="Cancelled: nothing was changed",
                      gtf_error="Cancelled: nothing was changed")
        return result

    result["success"] = result.get("gtf_loaded", False) or result.get("fasta_loaded", False)
    if result["success"]:
        # Switching genomes: whatever wasn't replaced belongs to the previous
        # genome (e.g. human sequence under mouse annotations); drop it.
        switching = previous_genome != genome_id
        if switching and not result.get("fasta_loaded"):
            _close_fasta(state)
        if switching and not result.get("gtf_loaded"):
            state.gtf_data = None
            state.gtf_path = None
        state.current_genome = genome_id
    return result


def _close_fasta(state) -> None:
    handle = getattr(state, "fasta", None)
    # A sandbox that couldn't reopen its template's reference borrows the
    # template's handle: dropping it here must not close it for the main tab.
    template = getattr(state, "__dict__", {}).get("_template")
    if handle is not None and handle is not getattr(template, "fasta", None):
        try:
            handle.close()
        except Exception:
            pass
    state.fasta = None
    state.fasta_path = None


def _download_gtf(gtf_url: str, gtf_cache_path: str) -> None:
    """The registry annotation into the cache, unless it is there (callers hold its download lock)."""
    if os.path.exists(gtf_cache_path):
        print(f"  GTF cached: {gtf_cache_path}")
    else:
        print(f"  Downloading GTF: {gtf_url}")
        tmp_path = gtf_cache_path + ".tmp"
        gz_path = tmp_path + ".gz"
        try:
            from services import download_progress
            download_progress.stage("downloading", "genes")
            _http_fetch(gtf_url, gz_path)   # complete or it raises (http_download), nothing published
            with open(gz_path, "rb") as fh:
                # Compressed or not by its bytes, not its URL: a mirror's ``genes.gtf.gz?token=...`` is still gzip,
                # and a plain GTF behind a ``.gz`` name is not.
                compressed = fh.read(2) == b"\x1f\x8b"
            if compressed:
                download_progress.stage("decompressing", "genes")   # a cancel before this stops here
                print("  Decompressing GTF...")
                with gzip.open(gz_path, "rb") as f_in:
                    with open(tmp_path, "wb") as f_out:
                        shutil.copyfileobj(f_in, f_out)
                os.remove(gz_path)
            else:
                os.replace(gz_path, tmp_path)
            os.rename(tmp_path, gtf_cache_path)
        except BaseException:
            # A failed or truncated download leaves no temporary behind: the next load tries again.
            for leftover in (gz_path, tmp_path):
                try:
                    os.remove(leftover)
                except OSError:
                    pass
            raise
        print(f"  GTF saved: {gtf_cache_path}")


def _http_fetch(*args, **kwargs):
    """A download with finite deadlines (services/http_download.fetch; tests replace it there)."""
    from services import http_download
    return http_download.fetch(*args, **kwargs)
