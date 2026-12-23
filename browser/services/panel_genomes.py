"""Datasets on another assembly than the main genome, each with its own reference.

A BAM aligned to dm6 opened beside the hg38 demo used to offer only "load dm6",
which replaced hg38 for every panel. Here a dataset can be given a reference
of its own instead: a registry genome (``dm6``), a FASTA (and annotation) the
user picks, or none at all (the chromosomes of the BAM header, e.g. a plasmid
or amplicon; its sequence when the header's ``UR`` FASTA is on this computer).

The main genome stays where it always was (``state.fasta``, ``state.gtf_data``,
``state.chroms`` ...). Every other reference is a context: a bare
``BrowserState`` with only its reference loaded, so the app's own FASTA,
registry and GTF loaders are reused. One context per key, shared by every
dataset on that assembly, dropped when its last dataset goes:

    state.genome_contexts = {"dm6": <BrowserState>, ...}
    state.dataset_genomes = {"dm6_bam": "dm6", ...}

A request carrying ``panel_genome=<key>`` (state/dependencies.get_state) is served
from ``genome_view(state, key)``: the session's state with that context's
reference in place of the main one, so the sequence, genes, gene search,
chromosome list, top-windows and primer endpoints answer for the panel's
assembly without changing them.
"""
from __future__ import annotations

import os
import re
import threading
from typing import Any, Optional

# The reference a context carries (the attributes a view takes from it).
REFERENCE_ATTRS = (
    'gtf_data', 'gtf_path', 'fasta', 'fasta_path', 'fasta_error', 'reference_pairs',
    'chroms', 'chrom_map', 'current_genome', 'circular_chroms',
    'plasmid_sequences', 'plasmid_metadata', '_gtf_reference_lengths',
    # The registry genome whose download is this reference's FASTA (services/genome_loading).
    'registry_fasta',
    # Primer design reads the primer FASTA / BLAST database the main genome
    # was set up with: a panel on another assembly must not use them.
    'primer_fasta', 'primer_blast_db', 'primer_blast_db_pin',
)
MAIN = 'main'
# One change to the references at a time (key choice, loading, assignment, pruning).
from services.lock_order import REGISTRY as _REGISTRY_LEVEL, OrderedLock as _OrderedLock
_LOCK = _OrderedLock(_REGISTRY_LEVEL, "panel_genomes._LOCK")  # level 3 (services/lock_order)
_KEY_RE = re.compile(r'[^A-Za-z0-9_.-]+')


class GenomeUnavailable(LookupError):
    """``panel_genome=<key>`` names no loaded reference."""


class NeedsConfirmation(Exception):
    """A registry genome's FASTA download is over the warning size and was not confirmed: nothing is attached."""

    def __init__(self, genome_id: str, name: str, download: dict):
        super().__init__(f"{genome_id}: download over the warning size")
        self.genome_id, self.name, self.download = genome_id, name, download


# ---------------------------------------------------------------------------
# Per-state registries (a forked session may predate them: read with getattr)
# ---------------------------------------------------------------------------

def contexts(state) -> dict:
    found = getattr(state, '__dict__', {}).get('genome_contexts')
    if found is None:
        found = {}
        try:
            object.__setattr__(state, 'genome_contexts', found)
        except Exception:
            pass
    return found


def assignments(state) -> dict:
    found = getattr(state, '__dict__', {}).get('dataset_genomes')
    if found is None:
        found = {}
        try:
            object.__setattr__(state, 'dataset_genomes', found)
        except Exception:
            pass
    return found


def start_loci(state) -> dict:
    """dataset id -> {'key', 'locus'}: where its panel opens on its own reference
    (its best-covered window, found when it was given the reference). A window
    opened later (a fresh browser profile) starts its panels there too (audit L12)."""
    found = getattr(state, '__dict__', {}).get('panel_genome_loci')
    if found is None:
        found = {}
        try:
            object.__setattr__(state, 'panel_genome_loci', found)
        except Exception:
            pass
    return found


def dataset_genome(state, dataset_id: Optional[str]) -> Optional[str]:
    """The key of the dataset's own reference, or None (the main genome)."""
    if not dataset_id:
        return None
    key = assignments(state).get(dataset_id)
    return key if key in contexts(state) else None


# ---------------------------------------------------------------------------
# The view a request with ``panel_genome=<key>`` is served from
# ---------------------------------------------------------------------------

def _view_class():
    from state.browser_state import BrowserState

    global _VIEW_CLASS
    if _VIEW_CLASS is None:
        class GenomeView(BrowserState):
            """The session's state with another reference in place of the main one.

            ``__dict__`` is a shallow copy of the base state's (its datasets,
            caches and settings are the same objects), with the reference
            attributes taken from the context. Attribute writes go through to
            the base state (reference attributes to the context), so nothing an
            endpoint stores is lost when the request ends.
            """

            def __setattr__(self, name, value):
                d = self.__dict__
                if name in REFERENCE_ATTRS:
                    # The shared context only: the view keeps no copy (reads go to the context, live).
                    setattr(d['_genome_context'], name, value)
                    return
                setattr(d['_genome_base'], name, value)
                object.__setattr__(self, name, value)

            def __getattr__(self, name):
                # Reference attributes are never copied into the view: read live from the context, so a
                # request that waited for the context's reference lock sees what the previous load left.
                if name in REFERENCE_ATTRS:
                    return getattr(self.__dict__['_genome_context'], name, None)
                # Not copied (set on the base after the view was made, or a
                # template-routed attribute of a forked session): ask the base.
                if name.startswith('__'):
                    raise AttributeError(name)
                return getattr(self.__dict__['_genome_base'], name)

        _VIEW_CLASS = GenomeView
    return _VIEW_CLASS


_VIEW_CLASS = None


def is_view(state) -> bool:
    return _VIEW_CLASS is not None and isinstance(state, _VIEW_CLASS)


def genome_view(state, key: Optional[str]):
    """``state`` for ``panel_genome=<key>``: itself for the main genome, else a view
    with that context's reference. Raises GenomeUnavailable for an unknown key."""
    if not key or key == MAIN:
        return state
    ctx = contexts(state).get(key)
    if ctx is None:
        # The main genome named by its id (a panel saved before a switch).
        if key == getattr(state, 'current_genome', None):
            return state
        raise GenomeUnavailable(key)
    cls = _view_class()
    view = object.__new__(cls)
    d = dict(state.__dict__)
    for name in REFERENCE_ATTRS:
        d.pop(name, None)  # read live from the context (GenomeView.__getattr__)
    d['_genome_base'] = state
    d['_genome_context'] = ctx
    d['_genome_key'] = key
    view.__dict__.update(d)
    return view


def mixed_references(state, dataset_ids) -> bool:
    """These datasets are on more than one reference (the main genome counts as one)."""
    if is_view(state):
        return False
    ids = [d for d in (dataset_ids or []) if d]
    if not ids:
        ids = list(getattr(state, 'dataset_order', None) or [])
    return len({dataset_genome(state, d) for d in ids}) > 1


def for_datasets(state, dataset_ids) -> Any:
    """The state an analysis of these datasets reads its reference from: their
    own reference's view when they all have the same one, else ``state``.
    (Footprint sequences and motif species, DAF evidence contexts.)"""
    if is_view(state):
        return state
    ids = [d for d in (dataset_ids or []) if d]
    if not ids:
        return state
    keys = {dataset_genome(state, d) for d in ids}
    if len(keys) != 1:
        return state
    (key,) = keys
    return genome_view(state, key) if key else state


# ---------------------------------------------------------------------------
# Loading a reference into a context
# ---------------------------------------------------------------------------

from contextvars import ContextVar

_pending_activity_owner: ContextVar = ContextVar("_panel_genome_activity_owner", default=None)


def _empty_context(owner_state=None):
    from state.browser_state import BrowserState
    # Reference loaders reuse this state; analyses use the owning workspace's
    # view. Loading a FASTA must not reset machine budgets or Auto's browser tier.
    ctx = BrowserState(None, reference_only=True)
    object.__setattr__(ctx, '_panel_context', True)  # its lock is a context lock (services/lock_order)
    # R19-M01: Private loading context starts at generation 1 until admitted into the live owning
    # workspace under state_lock(owner); mark as staged candidate during off-lock loading so
    # owner-generation headers (e.g. gen >= 2) do not spuriously reject off-lock loading.
    object.__setattr__(ctx, '_is_staged_candidate', True)
    owner = owner_state if owner_state is not None else _pending_activity_owner.get()
    if owner is not None:
        object.__setattr__(ctx, '_activity_owner', owner)
    return ctx


def _annotation_pending(ctx) -> bool:
    """A registry context whose annotation waits for a download confirmation (services/genome_loading)."""
    from services.genome_loading import pending_annotation
    return pending_annotation(ctx) is not None


def _context_info(key: str, ctx) -> dict:
    gtf = getattr(ctx, 'gtf_data', None)
    transcripts = gtf.get('transcripts') if isinstance(gtf, dict) else None
    spec = getattr(ctx, '_panel_genome_spec', None) or {}
    chroms = list(getattr(ctx, 'chroms', None) or [])
    return {
        'key': key,
        'label': spec.get('label') or key,
        'kind': spec.get('kind'),
        'genome_id': spec.get('genome_id'),
        'assembly': spec.get('assembly'),
        'fasta_path': getattr(ctx, 'fasta_path', None),
        'gtf_path': getattr(ctx, 'gtf_path', None),
        'has_fasta': getattr(ctx, 'fasta', None) is not None,
        'has_gtf': transcripts is not None and len(transcripts) > 0,
        'gene_count': int(len(transcripts)) if transcripts is not None else 0,
        'n_chroms': len(chroms),
        # The annotation download waiting for confirmation (url, bytes, threshold), when it is.
        'annotation_pending': (spec.get('annotation_pending') or None) if _annotation_pending(ctx) else None,
        # Why the last confirmed annotation download failed (it still waits), else None.
        'annotation_error': spec.get('annotation_error') or None,
        'chroms': [{'name': c.name, 'size': int(c.size), 'circular': bool(getattr(c, 'circular', False))}
                   for c in chroms[:2000]],
    }


def _stem(path: str) -> str:
    base = os.path.basename(str(path).split('?', 1)[0])
    for ext in ('.fa.gz', '.fasta.gz', '.fna.gz', '.fa', '.fasta', '.fna'):
        if base.lower().endswith(ext):
            return base[: -len(ext)]
    return base


def _unique_key(state, wanted: str, same) -> str:
    """``wanted``, or ``wanted-2``... when another reference already has that key."""
    existing = contexts(state)
    key = wanted
    n = 2
    while key in existing and not same(existing[key]):
        key = f'{wanted}-{n}'
        n += 1
    return key


def _load_registry(genome_id: str):
    from services.genome_loading import load_genome_blocking
    from services.genome_registry import GENOME_REGISTRY
    from services.runtime import allow_shared_writes

    info = GENOME_REGISTRY[genome_id]
    ctx = _empty_context()
    with allow_shared_writes():
        result = load_genome_blocking(ctx, genome_id, info)
    if result.get('cancelled'):
        # Cancelled during its sequence or its annotation: nothing is attached (a half-loaded context is dropped).
        raise _Cancelled('Cancelled: nothing was attached')
    if not result.get('success') and result.get('needs_confirmation'):
        # Its FASTA is over the download warning size (a caller that asks: services/http_download.download_policy).
        raise NeedsConfirmation(genome_id, info.get('name') or genome_id, dict(result.get('download') or {}))
    if not result.get('success'):
        raise RuntimeError(result.get('fasta_error') or result.get('gtf_error') or f'Could not load {genome_id}')
    from services.assembly_fingerprint import short_name
    ctx._panel_genome_spec = {'kind': 'registry', 'genome_id': genome_id, 'assembly': genome_id,
                              'label': genome_id, 'source': {'genome_id': genome_id},
                              'default_gtf_path': getattr(ctx, 'gtf_path', None),
                              'name': info.get('name') or short_name(genome_id)}
    if result.get('needs_confirmation'):
        # Its annotation is over the download warning size and was not confirmed: the context has the sequence
        # only, says so (``annotation_pending``), and the next attachment (the confirmed retry) finishes it.
        ctx._panel_genome_spec['annotation_pending'] = dict(result.get('download') or {})
    elif result.get('gtf_error') and getattr(ctx, 'gtf_data', None) is None:
        # R20-H09: Record default annotation failure explicitly so session_restore & strict checks never lose it silently!
        ctx._panel_genome_spec['annotation_error'] = str(result['gtf_error'])
    return ctx


def _stage_annotation_for_context(state, ctx, genome_id: str) -> dict:
    """Stage the annotation of a registry context that waited for confirmation completely OFF-LOCK (R19-H02).

    NEVER mutates ``ctx`` before owning-workspace admission under ``state_lock(state)``!
    Returns a staged annotation bundle for atomic, guarded installation inside ``attach()``.
    """
    from services import download_progress
    from services.genome_loading import (
        _stage_registry_annotation_off_lock,
        reference_lock,
        state_lock,
    )
    from services.genome_registry import GENOME_REGISTRY
    from services.runtime import allow_shared_writes
    from services.server_activity import track_activity
    from services.workspace_generation import (
        assert_workspace_not_publishing,
        check_request_generation,
        workspace_reference_rev,
    )

    info = GENOME_REGISTRY[genome_id]
    is_staged = bool(getattr(state, '_is_staged_candidate', False))
    from contextlib import nullcontext
    with (nullcontext() if is_staged else state_lock(state)):
        if not is_staged:
            check_request_generation(state, context='Resume panel genome annotation')
            assert_workspace_not_publishing(state, context='Resume panel genome annotation')
        with reference_lock(ctx):
            pre_ref_rev = workspace_reference_rev(ctx)
            init_ref_id = (
                getattr(ctx, 'current_genome', None),
                getattr(ctx, 'fasta_path', None),
                id(getattr(ctx, 'fasta', None)),
            )
    owner = _pending_activity_owner.get() or state
    with track_activity("genome_load", f"Loading annotation for {info.get('name') or genome_id}…", state=owner, phase="loading gene annotations"), \
            download_progress.tracking(genome_id, label=info.get("name")), \
            allow_shared_writes():
        gtf_data, gtf_cache_path, ann_res = _stage_registry_annotation_off_lock(genome_id, info)
    if ann_res.get('cancelled'):
        raise _Cancelled('Cancelled: the annotation was not loaded')
    return {
        '_staged_annotation_resume': True,
        'target_ctx': ctx,
        'genome_id': genome_id,
        'pre_ref_rev': pre_ref_rev,
        'init_ref_id': init_ref_id,
        'gtf_data': gtf_data,
        'gtf_cache_path': gtf_cache_path,
        'ann_res': ann_res,
    }


def _apply_staged_annotation_locked(state, staged: dict) -> None:
    """Install a staged annotation resume under ``state_lock(state) -> reference_lock(ctx) -> _LOCK`` (R19-H02)."""
    from services.checkpoint_schema import CheckpointRefusalError
    from services.genome_loading import reference_lock, set_pending_annotation
    from services.workspace_generation import (
        bump_workspace_mutation_rev,
        bump_workspace_reference_rev,
        workspace_reference_rev,
    )

    ctx = staged['target_ctx']
    genome_id = staged['genome_id']
    ann_res = staged['ann_res']
    gtf_data = staged['gtf_data']
    gtf_cache_path = staged['gtf_cache_path']
    with reference_lock(ctx):
        with _LOCK:
            if contexts(state).get(genome_id) is not ctx:
                raise _NeedsContext(genome_id)
            cur_ref_id = (
                getattr(ctx, 'current_genome', None),
                getattr(ctx, 'fasta_path', None),
                id(getattr(ctx, 'fasta', None)),
            )
            if workspace_reference_rev(ctx) != staged['pre_ref_rev'] or cur_ref_id != staged['init_ref_id']:
                raise CheckpointRefusalError(
                    'reference_changed',
                    f'Panel genome {genome_id} changed while its annotation was loading; refusing stale install.',
                    status_code=409,
                    category='conflict',
                )
            spec = getattr(ctx, '_panel_genome_spec', None)
            if ann_res.get('needs_confirmation'):
                if isinstance(spec, dict):
                    spec['annotation_pending'] = dict(ann_res.get('download') or {})
                    spec.pop('annotation_error', None)
            elif ann_res.get('gtf_loaded') and gtf_data is not None:
                ctx.gtf_data = gtf_data
                ctx.gtf_path = gtf_cache_path
                set_pending_annotation(ctx, None)
                if isinstance(spec, dict):
                    spec.pop('annotation_pending', None)
                    spec.pop('annotation_error', None)
                    spec['default_gtf_path'] = gtf_cache_path
                bump_workspace_reference_rev(ctx)
                bump_workspace_reference_rev(state)
                bump_workspace_mutation_rev(state)
            else:
                if isinstance(spec, dict):
                    spec['annotation_error'] = str(ann_res.get('gtf_error') or f'Could not load the {genome_id} annotation')
                set_pending_annotation(ctx, genome_id)


def _load_fasta_context(fasta_path: str, gtf_path: Optional[str]):
    from services.server_activity import track_activity
    label = _stem(fasta_path)
    owner = _pending_activity_owner.get()
    with track_activity("genome_load", f"Loading reference {label}…", state=owner, phase="opening FASTA") as act:
        ctx = _empty_context(owner_state=owner)
        err = ctx._load_fasta(fasta_path)
        if err:
            raise RuntimeError(err)
        if gtf_path:
            act.update(phase="loading gene annotations")
            from services.gene_annotations import load_gtf
            ctx.gtf_data = load_gtf(gtf_path)
            ctx.gtf_path = gtf_path
        from services.genome_check import loaded_reference
        assembly = loaded_reference(ctx).get('assembly')
        ctx._panel_genome_spec = {'kind': 'fasta', 'genome_id': None, 'assembly': assembly, 'label': label,
                                  'source': {'fasta_path': fasta_path, **({'gtf_path': gtf_path} if gtf_path else {})}}
        # A reference a plugin pack built: named for what it is, however it is attached.
        from plugins.packs import run_hooks
        run_hooks("fasta_context", ctx, fasta_path)
        return ctx


def _header_fasta(dataset) -> Optional[str]:
    """The FASTA a BAM header's ``UR`` names, when it is on this computer (with its index)."""
    from services.remote_sources.opening import open_alignment_file
    for path in (getattr(dataset, 'paths', None) or [getattr(dataset, 'path', '')]):
        from services.signed_urls import split_index
        if not split_index(str(path))[0].lower().split('?', 1)[0].endswith(('.bam', '.cram', '.sam')):
            continue
        try:
            with open_alignment_file(path, 'rb', check_sq=False) as bam:
                for sq in bam.header.to_dict().get('SQ', []):
                    ur = str(sq.get('UR') or '')
                    if ur.startswith('file:'):
                        ur = ur[5:]
                    if ur and os.path.isfile(ur) and os.path.isfile(ur + '.fai'):
                        return ur
        except Exception:
            continue
    return None


def _load_contigs_context(state, dataset_id: str):
    """No reference: the dataset's own contigs (and the header's FASTA when it is here)."""
    from models.domain import ChromInfo
    from services.genome_check import dataset_header
    from utils.chrom import build_chrom_map

    dataset = state.datasets[dataset_id]
    ctx = _empty_context()
    fasta = _header_fasta(dataset)
    if fasta and ctx._load_fasta(fasta) is None:
        kind = 'header_fasta'
    else:
        header = dataset_header(dataset)
        if not header['contigs']:
            raise RuntimeError(header.get('error') or 'No contigs in the file header')
        chroms = [ChromInfo(name=c.name, size=int(c.length)) for c in header['contigs']]
        ctx.chroms = chroms
        ctx.chrom_map = build_chrom_map(chroms)
        kind = 'contigs'
    label = str(getattr(dataset, 'label', None) or dataset_id)
    ctx._panel_genome_spec = {'kind': kind, 'genome_id': None, 'assembly': None,
                              'label': f'{label} contigs', 'source': {'contigs': True, 'dataset_id': dataset_id}}
    return ctx


def _same_source(ctx, source: dict) -> bool:
    spec = getattr(ctx, '_panel_genome_spec', None) or {}
    current = dict(spec.get('source') or {})
    if current.get('fasta_path'):
        current.pop('gtf_path', None)
        if getattr(ctx, 'gtf_path', None):
            current['gtf_path'] = ctx.gtf_path
    return current == source


def attach(state, dataset_ids: list[str], *, genome_id: Optional[str] = None,
           fasta_path: Optional[str] = None, gtf_path: Optional[str] = None,
           contigs: bool = False, span: int = 10_000, key: Optional[str] = None) -> dict:
    """Give these datasets their own reference; returns it and where each one's reads are.

    ``key``: the key to use for a FASTA or contigs reference (a session's
    own, so its panels find it again), unless another reference has it."""
    # Loading a reference (a registry download, a FASTA, a header) happens before the locks: _LOCK is
    # process-wide and every session's dataset removal / prune waits on it, so it is held only for bookkeeping.
    from contextlib import nullcontext
    from services.checkpoint_schema import CheckpointRefusalError
    from services.genome_loading import state_lock
    from services.genome_registry import GENOME_REGISTRY as _GENOME_REGISTRY  # noqa: F401 - pre-import off-lock
    from services.workspace_generation import (
        WorkspaceReplacedError,
        assert_workspace_not_publishing,
        check_request_generation,
        is_workspace_publishing,
        workspace_generation,
    )
    is_staged = bool(getattr(state, '_is_staged_candidate', False))
    key_hint, force = key, False
    detached: list = []
    # R20-H07: Capture original generation and dataset identities under state_lock BEFORE staging
    # and preserve them across retries (NEVER overwrite with post-retry generation!).
    with (nullcontext() if is_staged else state_lock(state)):
        if not is_staged:
            check_request_generation(state, context='Attach panel genome')
            assert_workspace_not_publishing(state, context='Attach panel genome')
        init_gen = workspace_generation(state)
        _init_ds_map = getattr(state, 'datasets', {}) or {}
        init_datasets = {d: _init_ds_map.get(d) for d in (dataset_ids or [])}
    attach_gen = init_gen
    while True:
        try:
            prepared = _prepare_context(state, dataset_ids, genome_id=genome_id, fasta_path=fasta_path,
                                        gtf_path=gtf_path, contigs=contigs, force=force)
        except NeedsConfirmation as asked:
            # Nothing attached: the caller asks the user and retries with the download confirmed.
            return {'success': False, 'genome': None, 'main': False, 'loci': {}, 'needs_confirmation': True,
                    'name': asked.name, 'download': asked.download}
        except _Cancelled as cancelled:
            # The user cancelled the download: nothing more is attached or changed.
            return {'success': False, 'genome': None, 'main': False, 'loci': {}, 'cancelled': True,
                    'error': str(cancelled)}
        detached = []
        unused_prepared = None
        try:
            with (nullcontext() if is_staged else state_lock(state)):
                if not is_staged:
                    check_request_generation(state, context='Attach panel genome')
                    assert_workspace_not_publishing(state, context='Attach panel genome')
                    cur_gen = workspace_generation(state)
                    if cur_gen != init_gen:
                        if prepared is not None and not isinstance(prepared, dict):
                            unused_prepared = prepared
                        raise WorkspaceReplacedError(init_gen, cur_gen, 'Attach panel genome: workspace was replaced while staging.')
                # R20-H07: Validate ALL admission prerequisites (dataset existence & object identity,
                # valid genome_id) BEFORE modifying shared context annotations or owner revisions!
                if not dataset_ids:
                    if prepared is not None and not isinstance(prepared, dict):
                        unused_prepared = prepared
                    raise ValueError('No dataset given')
                cur_datasets = getattr(state, 'datasets', {}) or {}
                if not is_staged:
                    for d in dataset_ids:
                        if init_datasets.get(d) is not None and cur_datasets.get(d) is not init_datasets[d]:
                            if prepared is not None and not isinstance(prepared, dict):
                                unused_prepared = prepared
                            raise CheckpointRefusalError(
                                'workspace_mutated',
                                f'Dataset {d!r} was removed or replaced while panel genome was staging.',
                                status_code=409,
                                category='conflict',
                            )
                missing_now = [d for d in dataset_ids if d not in cur_datasets]
                if missing_now:
                    if prepared is not None and not isinstance(prepared, dict):
                        unused_prepared = prepared
                    raise KeyError(f"Dataset not found: {', '.join(missing_now)}")
                if genome_id and genome_id not in _GENOME_REGISTRY:
                    if prepared is not None and not isinstance(prepared, dict):
                        unused_prepared = prepared
                    raise KeyError(f'Unknown genome: {genome_id}')
                if isinstance(prepared, dict) and prepared.get('_staged_annotation_resume'):
                    if genome_id != getattr(state, 'current_genome', None):
                        try:
                            _apply_staged_annotation_locked(state, prepared)
                        except _NeedsContext:
                            force = True
                            continue
                    prepared_ctx = None
                else:
                    prepared_ctx = prepared
                    if prepared_ctx is not None and hasattr(prepared_ctx, '__dict__'):
                        prepared_ctx.__dict__.pop('_is_staged_candidate', None)
                with _LOCK:
                    try:
                        key, main = _attach_locked(
                            state, dataset_ids, genome_id=genome_id, fasta_path=fasta_path,
                            gtf_path=gtf_path, contigs=contigs, key_hint=key_hint, prepared=prepared_ctx,
                            detached_out=detached,
                        )
                    except _NeedsContext:
                        # The context it saw went away before this commit (its last dataset detached): load it again,
                        # outside the lock, and retry. Never loaded under _LOCK.
                        force = True
                        continue
                    attach_gen = init_gen
                    info = None if main else _context_info(key, contexts(state)[key])
                    break
        except BaseException:
            if unused_prepared is not None:
                _close_panel_handles([unused_prepared])
            raise
    _close_panel_handles(detached)
    loci = _loci(state, None if main else key, dataset_ids, span) if span else {}
    if not main:
        with (nullcontext() if is_staged else state_lock(state)):
            if is_staged or (workspace_generation(state) == attach_gen and not is_workspace_publishing(state)):
                with _LOCK:
                    remembered = start_loci(state)
                    for dataset_id, locus in loci.items():
                        if assignments(state).get(dataset_id) == key:
                            remembered[dataset_id] = {'key': key, 'locus': dict(locus)}
    out = {'success': True, 'genome': info, 'main': main, 'loci': loci}
    if info and info.get('annotation_error'):
        out['annotation_error'] = info['annotation_error']
    if info and info.get('annotation_pending'):
        # The sequence is attached; its annotation waits for the confirmed retry (``confirm_large``).
        spec = getattr(contexts(state).get(key), '_panel_genome_spec', None) or {}
        out.update(needs_confirmation=True, download=dict(info['annotation_pending']),
                   name=spec.get('name') or info.get('label') or key)
    return out


class _Cancelled(Exception):
    """The registry download was cancelled (Cancel on the download card, or a client's progress callback)."""


class _NeedsContext(Exception):
    """_attach_locked needs a context nobody prepared (no loading under _LOCK)."""


def _prepare_context(state, dataset_ids, *, genome_id, fasta_path, gtf_path, contigs, force=False):
    """The context ``attach`` would create, loaded outside the registry lock, or None when none is needed
    (the main genome, a reference this session already has, nothing valid asked: ``_attach_locked`` decides)."""
    datasets = getattr(state, 'datasets', {}) or {}
    if not dataset_ids or any(d not in datasets for d in dataset_ids):
        return None
    if genome_id:
        from services.genome_registry import GENOME_REGISTRY
        if genome_id not in GENOME_REGISTRY or genome_id == getattr(state, 'current_genome', None):
            return None
        with _LOCK:
            existing = contexts(state).get(genome_id)
            if existing is not None and not force and not _annotation_pending(existing):
                return None
        if existing is not None and not force:
            # R19-H02: Stage annotation completely OFF-LOCK without mutating `existing` in place;
            # installation happens under state_lock(state) -> reference_lock(existing) -> _LOCK!
            tok = _pending_activity_owner.set(state)
            try:
                return _stage_annotation_for_context(state, existing, genome_id)
            finally:
                _pending_activity_owner.reset(tok)
        tok = _pending_activity_owner.set(state)
        try:
            return _load_registry(genome_id)
        finally:
            _pending_activity_owner.reset(tok)
    if fasta_path:
        source = {'fasta_path': fasta_path, **({'gtf_path': gtf_path} if gtf_path else {})}
        with _LOCK:
            if any(_same_source(c, source) for c in contexts(state).values()) and not force:
                return None
        tok = _pending_activity_owner.set(state)
        try:
            return _load_fasta_context(fasta_path, gtf_path)
        finally:
            _pending_activity_owner.reset(tok)
    if contigs and len(dataset_ids) == 1:
        return _load_contigs_context(state, dataset_ids[0])
    return None


def _attach_locked(state, dataset_ids, *, genome_id, fasta_path, gtf_path, contigs, key_hint,
                   prepared=None, detached_out: Optional[list] = None):
    datasets = getattr(state, 'datasets', {}) or {}
    missing = [d for d in dataset_ids if d not in datasets]
    if missing:
        raise KeyError(f"Dataset not found: {', '.join(missing)}")
    if not dataset_ids:
        raise ValueError('No dataset given')
    ctxs = contexts(state)
    if genome_id:
        from services.genome_registry import GENOME_REGISTRY
        if genome_id not in GENOME_REGISTRY:
            raise KeyError(f'Unknown genome: {genome_id}')
        if genome_id == getattr(state, 'current_genome', None):
            # It is the main genome: the datasets simply follow it.
            changed_any = False
            for dataset_id in dataset_ids:
                if assignments(state).pop(dataset_id, None) is not None:
                    changed_any = True
            if detached_out is not None:
                _dropped, det = prune(state, defer_close=True)
                detached_out.extend(det)
            else:
                prune(state)
            if changed_any:
                # R18-H01: Removing a custom panel-genome assignment mutates reference mapping!
                from services.workspace_generation import bump_workspace_mutation_rev, bump_workspace_reference_rev
                bump_workspace_mutation_rev(state)
                bump_workspace_reference_rev(state)
            return None, True
        key = genome_id
        if key not in ctxs or (prepared is not None and _annotation_pending(ctxs[key])):
            # (A context whose annotation waited for confirmation is replaced by the one loaded again.)
            if prepared is None:
                raise _NeedsContext(key)
            ctxs[key] = prepared
    elif fasta_path:
        source = {'fasta_path': fasta_path, **({'gtf_path': gtf_path} if gtf_path else {})}
        wanted = key_hint if key_hint and key_hint.startswith('fasta:') else 'fasta:' + _KEY_RE.sub('_', _stem(fasta_path))
        key = _unique_key(state, wanted, lambda c: _same_source(c, source))
        if key not in ctxs:
            if prepared is None:
                raise _NeedsContext(key)
            ctxs[key] = prepared
    elif contigs:
        if len(dataset_ids) != 1:
            raise ValueError("A dataset's own contigs are for that dataset only")
        source = {'contigs': True, 'dataset_id': dataset_ids[0]}
        wanted = key_hint if key_hint and key_hint.startswith('contigs:') else 'contigs:' + _KEY_RE.sub('_', dataset_ids[0])
        key = _unique_key(state, wanted, lambda c: _same_source(c, source))
        if key not in ctxs:
            if prepared is None:
                raise _NeedsContext(key)
            ctxs[key] = prepared
    else:
        raise ValueError('Say which reference: genome_id, fasta_path or contigs')
    for dataset_id in dataset_ids:
        assignments(state)[dataset_id] = key
    if detached_out is not None:
        _dropped, det = prune(state, defer_close=True)
        detached_out.extend(det)
    else:
        prune(state)
    from services.workspace_generation import bump_workspace_mutation_rev, bump_workspace_reference_rev
    bump_workspace_mutation_rev(state)
    bump_workspace_reference_rev(state)
    return key, False


def _loci(state, key: Optional[str], dataset_ids: list[str], span: int) -> dict:
    """Each dataset's best-covered window on its reference (where its panel opens)."""
    from services.random_window import top_covered_windows
    view = genome_view(state, key)
    out = {}
    for dataset_id in dataset_ids:
        try:
            found = top_covered_windows(view, span=max(100, int(span)), dataset_id=dataset_id, n=1, fit=True)
            windows = found.get('windows') or []
            if windows:
                w = windows[0]
                out[dataset_id] = {'chrom': w['chrom'], 'start': int(w['start']), 'end': int(w['end'])}
        except Exception:
            continue
    return out


def _close_panel_handles(detached: list) -> None:
    for handle in detached:
        if handle is not None:
            try:
                handle.close()
            except Exception:
                pass


def detach(state, dataset_ids: list[str]) -> dict:
    from contextlib import nullcontext
    from services.genome_loading import state_lock
    from services.workspace_generation import (
        assert_workspace_not_publishing,
        bump_workspace_mutation_rev,
        bump_workspace_reference_rev,
        check_request_generation,
    )
    is_staged = bool(getattr(state, '_is_staged_candidate', False))
    with (nullcontext() if is_staged else state_lock(state)):
        if not is_staged:
            check_request_generation(state, context='Detach panel genome')
            assert_workspace_not_publishing(state, context='Detach panel genome')
        with _LOCK:
            for dataset_id in dataset_ids:
                assignments(state).pop(dataset_id, None)
            dropped, detached = prune(state, defer_close=True)
            bump_workspace_mutation_rev(state)
            bump_workspace_reference_rev(state)
    _close_panel_handles(detached)
    return {'success': True, 'dropped': dropped}


def prune(state, *, defer_close: bool = False):
    """Detach the references no dataset uses any more.

    When ``defer_close=True``, returns ``(dropped, detached_handles)`` WITHOUT closing native
    FASTA handles so callers holding ``state_lock(state)`` close them strictly outside locks (R14-M06).
    """
    detached: list = []
    with _LOCK:
        datasets = getattr(state, 'datasets', {}) or {}
        for dataset_id in list(assignments(state)):
            if dataset_id not in datasets:
                assignments(state).pop(dataset_id, None)
        remembered = start_loci(state)
        for dataset_id, entry in list(remembered.items()):
            if assignments(state).get(dataset_id) != entry.get('key'):
                remembered.pop(dataset_id, None)  # closed, or on another reference now
        used = set(assignments(state).values())
        dropped = []
        ctxs = contexts(state)
        for key in list(ctxs):
            if key in used:
                continue
            ctx = ctxs.pop(key)
            dropped.append(key)
            handle = getattr(ctx, 'fasta', None)
            if handle is not None:
                ctx.fasta = None
                detached.append(handle)
    if defer_close:
        return dropped, detached
    _close_panel_handles(detached)
    return dropped


def release_main_genome(state, *, defer_close: bool = False):
    """The main genome is now a registry genome some datasets had as their own:
    they use the main one, and that second copy is closed.

    When ``defer_close=True``, returns ``(released, detached_contexts)`` without closing file handles
    so callers holding ``state_lock(state)`` can close handles strictly outside the lock (R16-M04).
    """
    detached: list = []
    with _LOCK:
        current = getattr(state, 'current_genome', None)
        if not current:
            return ([], []) if defer_close else []
        released = [d for d, k in assignments(state).items() if k == current]
        for dataset_id in released:
            assignments(state).pop(dataset_id, None)
        _dropped, detached = prune(state, defer_close=True)
    if defer_close:
        return released, detached
    _close_panel_handles(detached)
    return released


def clear(state) -> None:
    """Forget every own reference (a session import replaces them)."""
    with _LOCK:
        assignments(state).clear()
        _dropped, detached = prune(state, defer_close=True)
    _close_panel_handles(detached)


def payload(state) -> dict:
    """``GET /api/panel_genomes``: the references besides the main one and who uses them."""
    with _LOCK:
        return _payload(state)


def _payload(state) -> dict:
    ctxs = contexts(state)
    owners: dict[str, list[str]] = {}
    for dataset_id, key in assignments(state).items():
        if key in ctxs:
            owners.setdefault(key, []).append(dataset_id)
    return {
        'main': {'genome_id': getattr(state, 'current_genome', None),
                 'fasta_path': getattr(state, 'fasta_path', None)},
        'genomes': [{**_context_info(key, ctx), 'datasets': owners.get(key, [])} for key, ctx in ctxs.items()],
        'datasets': {d: k for d, k in assignments(state).items() if k in ctxs},
        # Where a panel with no locus on its reference yet opens (a fresh window).
        'loci': {d: dict(entry['locus']) for d, entry in start_loci(state).items()
                 if entry.get('key') in ctxs and assignments(state).get(d) == entry.get('key')},
    }


# ---------------------------------------------------------------------------
# A track file on another assembly than the main genome
# ---------------------------------------------------------------------------

def _reference_fit(chroms, contigs: dict) -> float:
    """The share of a track's data (weights) on a reference's chromosomes, at
    coordinates that fit them (a size that matches, an end within the length)."""
    from utils.chrom import normalize_chrom_name
    sizes: dict[str, int] = {}
    for c in chroms or []:
        name = getattr(c, 'name', None)
        if name is None:
            continue
        size = int(getattr(c, 'size', 0) or 0)
        sizes.setdefault(str(name), size)
        sizes.setdefault('~' + normalize_chrom_name(str(name)), size)
    total = fit = 0.0
    for name, info in contigs.items():
        weight = float(info.get('weight') or 0)
        total += weight
        size = sizes.get(name, sizes.get('~' + normalize_chrom_name(name)))
        if size is None:
            continue
        if info.get('size') and size and int(info['size']) != size:
            continue  # same name, another assembly (chrX of dm6 is not chrX of hg38)
        ends = info.get('ends')
        if ends is not None and size and weight:
            # BED: each interval within the chromosome counts (one past its end doesn't sink the rest).
            fit += weight * sum(1 for end in ends if int(end) <= size) / max(1, len(ends))
            continue
        fit += weight
    return fit / total if total else 1.0


def _main_reference_name(state) -> str:
    genome = getattr(state, 'current_genome', None)
    if genome:
        return str(genome)
    fasta = getattr(state, 'fasta_path', None)
    return _stem(fasta) if fasta else 'the loaded reference'


def track_reference_warning(state, name: str, contigs: dict) -> Optional[str]:
    """A warning when a track's chromosomes are not the main genome's (None: they are).

    ``contigs``: chromosome -> {'weight': how much of the track is there (BED
    intervals, or a bigWig's chromosome length), 'ends': the BED intervals'
    ends, or 'size': the file's length for it}. Tracks are drawn in the main view, so a
    dm6 BED added while hg38 is the main genome shows nothing (audit L11). The
    panel references (``dm6`` for a dataset's own panel) it does fit are named.
    """
    if is_view(state) or not contigs:
        return None
    main_chroms = list(getattr(state, 'chroms', None) or [])
    if not main_chroms or _reference_fit(main_chroms, contigs) >= 0.5:
        return None
    from utils.chrom import normalize_chrom_name
    main_names = {normalize_chrom_name(str(c.name)) for c in main_chroms}
    by_weight = sorted(contigs, key=lambda c: (-float(contigs[c].get('weight') or 0), c))
    missing = [c for c in by_weight if normalize_chrom_name(c) not in main_names]
    shown = missing[:3] or by_weight[:3]
    listed = ', '.join(shown) + (', …' if len(missing) > 3 else '')
    main = _main_reference_name(state)
    with _LOCK:
        others = [_context_info(key, ctx)['label'] for key, ctx in contexts(state).items()
                  if _reference_fit(getattr(ctx, 'chroms', None), contigs) >= 0.5]
    if not missing:
        if any(info.get('size') for info in contigs.values()):
            return (f"{name}: its chromosomes ({listed}) have other lengths than on {main}, the main genome: "
                    "it was made for another assembly, so what it shows there is misplaced.")
        return (f"{name}: most of its intervals lie past the ends of {main}'s chromosomes ({listed}): "
                "was it made for another assembly?")
    if others:
        where = ' or '.join(others)
        return (f"{name}: its chromosomes ({listed}) are not on {main}, the main genome; they match {where}. "
                f"Tracks are drawn in the main view, so it shows nothing until {where} is the main genome.")
    return (f"{name}: its chromosomes ({listed}) are not on {main}, the main genome, so it shows nothing there. "
            "Was it made for another assembly?")


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def snapshot_panel_gtf_paths_locked(state) -> dict[str, str]:
    """Pure in-memory snapshot of live panel context local GTF paths for off-lock identity hashing (R20-H09)."""
    out: dict[str, str] = {}
    ctxs = contexts(state)
    if not assignments(state) or not ctxs:
        return out
    for key, ctx in ctxs.items():
        if getattr(ctx, 'gtf_data', None) is None:
            continue
        gp = getattr(ctx, 'gtf_path', None)
        if isinstance(gp, str) and gp and '://' not in gp:
            out[str(key)] = gp
    return out


def session_export(state, portable=lambda p: p, *, include_strict_metadata: bool = False) -> Optional[dict]:
    ctxs = contexts(state)
    if not assignments(state) or not ctxs:
        return None
    specs = {}
    for key, ctx in ctxs.items():
        spec = getattr(ctx, '_panel_genome_spec', None) or {}
        source = dict(spec.get('source') or {})
        # A reference a plugin pack or a core feature built (its contig): marked, so the session's file check leaves
        # it to what rebuilds it.
        for marker in ('pack', 'built_by'):
            if spec.get(marker):
                source[marker] = spec[marker]
        # Annotation and topology can be edited after the reference was attached.
        annotation = getattr(ctx, 'gtf_path', None)
        # Registry defaults are downloaded on restore; only overrides need a file path.
        if annotation and annotation != spec.get('default_gtf_path'):
            source['gtf_path'] = annotation
        if include_strict_metadata:
            source['has_gtf'] = bool(getattr(ctx, 'gtf_data', None) is not None)
        source['circular_chroms'] = dict(getattr(ctx, 'circular_chroms', None) or {})
        for name in ('fasta_path', 'gtf_path'):
            if source.get(name):
                source[name] = portable(source[name])
        specs[key] = source
    out = {'contexts': specs, 'datasets': {d: k for d, k in assignments(state).items() if k in ctxs}}
    # Where each panel starts in a window opened later (restored with the session).
    loci = {d: dict(entry['locus']) for d, entry in start_loci(state).items()
            if entry.get('key') in ctxs and assignments(state).get(d) == entry.get('key')}
    if loci:
        out['loci'] = loci
    return out


def _restore_start_loci(state, saved_loci: Any, dataset_ids: list[str]) -> None:
    """The saved start windows of these datasets, on the reference they have now."""
    if not isinstance(saved_loci, dict):
        return
    with _LOCK:
        ctxs = contexts(state)
        for dataset_id in dataset_ids:
            locus = saved_loci.get(dataset_id)
            key = assignments(state).get(dataset_id)
            ctx = ctxs.get(key) if key else None
            if not isinstance(locus, dict) or ctx is None:
                continue
            try:
                chrom, start, end = str(locus['chrom']), int(locus['start']), int(locus['end'])
            except (KeyError, TypeError, ValueError):
                continue
            size = next((int(c.size) for c in (getattr(ctx, 'chroms', None) or []) if c.name == chrom), None)
            # On that reference and within its chromosome (a relinked, shorter FASTA: the fallback).
            if size is not None and 0 <= start < end <= size:
                start_loci(state)[dataset_id] = {'key': key, 'locus': {'chrom': chrom, 'start': start, 'end': end}}


def session_restore(state, saved: Any) -> dict:
    """Re-attach the saved datasets to their references. Problems are reported, never raised."""
    clear(state)
    if not isinstance(saved, dict):
        return {'restored': 0, 'failed': []}
    specs = saved.get('contexts') or {}
    by_key: dict[str, list[str]] = {}
    for dataset_id, key in (saved.get('datasets') or {}).items():
        if dataset_id in (getattr(state, 'datasets', {}) or {}):
            by_key.setdefault(str(key), []).append(dataset_id)
    restored, failed = 0, []
    for key, dataset_ids in by_key.items():
        source = specs.get(key) or {}
        try:
            if source.get('genome_id'):
                result = attach(state, dataset_ids, genome_id=source['genome_id'], span=0)
            elif source.get('fasta_path'):
                result = attach(state, dataset_ids, fasta_path=source['fasta_path'],
                                gtf_path=source.get('gtf_path'), span=0, key=key)
            elif source.get('contigs'):
                result = attach(state, dataset_ids[:1], contigs=True, span=0, key=key)
            else:
                raise ValueError('no reference recorded')
            restored_key = assignments(state).get(dataset_ids[0])
            ctx = contexts(state).get(restored_key)
            if not result.get('success'):
                failed.append({'genome': key, 'datasets': dataset_ids,
                               'error': str(result.get('error') or 'could not attach panel genome')})
                continue
            if ctx is not None:
                annotation = source.get('gtf_path')
                from services.genome_loading import reference_lock
                gtf = None
                if annotation and annotation != getattr(ctx, 'gtf_path', None):
                    from services.gene_annotations import load_gtf
                    try:
                        gtf = load_gtf(annotation)    # parsed outside the context's lock
                    except Exception as exc:
                        # The reference is attached (kept): only its saved annotation failed. Reported as such,
                        # never as a failed restore of an assignment that stands (audit 63 e6).
                        failed.append({'genome': key, 'datasets': dataset_ids, 'attached': True,
                                       'error': f'attached without its saved annotation: {exc}'})
                with reference_lock(ctx):
                    if gtf is not None:
                        ctx.gtf_data = gtf
                        ctx.gtf_path = annotation
                    if isinstance(source.get('circular_chroms'), dict):
                        ctx.circular_chroms = dict(source['circular_chroms'])
                        ctx.refresh_circular_chrom_flags()
                # R20-H09: Report missing/failed default registry annotation explicitly instead of
                # silently succeeding with failed=[].
                if not annotation and getattr(ctx, 'gtf_data', None) is None:
                    reg_gid = source.get('genome_id')
                    reg_expects_gtf = False
                    if reg_gid and source.get('has_gtf') is not False:
                        from services.genome_registry import GENOME_REGISTRY
                        reg_info = GENOME_REGISTRY.get(reg_gid) or {}
                        reg_expects_gtf = bool(reg_info.get('gtf_url') or reg_info.get('gtf_urls'))
                    if result.get('annotation_error') or result.get('needs_confirmation') or source.get('has_gtf') is True or reg_expects_gtf:
                        failed.append({
                            'genome': key,
                            'datasets': dataset_ids,
                            'attached': True,
                            'error': str(
                                result.get('annotation_error')
                                or ('default gene annotation requires download confirmation' if result.get('needs_confirmation') else 'attached without its expected gene annotation')
                            ),
                        })
            restored += len(dataset_ids) if result.get('success') else 0
            _restore_start_loci(state, saved.get('loci'), dataset_ids)
        except Exception as exc:
            failed.append({'genome': key, 'datasets': dataset_ids, 'error': str(exc)})
    return {'restored': restored, 'failed': failed}
