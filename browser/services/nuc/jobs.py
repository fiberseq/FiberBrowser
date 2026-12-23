"""Nucleosome jobs: calibrate each dataset (once) and compute live outputs for a view's records.

One job takes datasets, a view and optional source regions (graph paths), and per dataset:

1. resolves its calibration record (``services.nuc.calibration``: a bound scan's, the cache's, else computed);
2. makes that record and the settings the dataset's active configuration (``active_config``);
3. computes outputs for every record of the view (native: the view; live lift: the source windows of the view's
   lift plan; plus any explicit source regions) and stores them (``services.nuc.store``);
4. (regularity is not computed here: ``services.nuc.regularity`` computes tiles on demand)
5. drops the read caches of every dataset reading those files and declares the ``nucsz``/``nucseg``/``nucreg`` layers, so the
   next read fetch carries them (the dataset's ``source_identity`` changes with the store's revision).

Each job waits for the workers it replaces, then takes the compute lock (one nucleosome compute at a time).
Progress uses ``consensus_progress.update_progress``; cancellation is checked while waiting and between records.
"""
from __future__ import annotations

import contextvars
import json
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional

from services.consensus_progress import finish_progress, update_progress

_COMPUTE_LOCK = threading.Lock()
_INIT_LOCK = threading.Lock()
_LIVE = ('queued', 'running', 'cancelling')
_REPLACED = 'Replaced by a newer run'
MAX_JOBS_KEPT = 24
MAX_VIEW_BP = 2_000_000


@dataclass
class ActiveConfig:
    settings: dict
    settings_hash: str
    calibrations: dict         # real path -> CalibrationRef (files of several scan datasets keep their own record)
    policy: dict

    @property
    def calibration(self):
        """The first file's record (one record for every file unless the files come from several scan datasets)."""
        return next(iter(self.calibrations.values()))

    def config_for(self, path: str):
        from .inputs import real
        from .inputs import output_config
        cal = self.calibrations.get(path) or self.calibrations.get(real(path))
        return output_config(cal, self.policy) if cal is not None else None

    def config_for_canonical(self, real_path: str):
        """Pure in-memory lookup using an already-canonicalized path (ZERO os.path.realpath under locks, R14-M12)."""
        from .inputs import output_config
        cal = self.calibrations.get(real_path)
        return output_config(cal, self.policy) if cal is not None else None

    def summary(self) -> dict:
        digests = {c.digest for c in self.calibrations.values()}
        return dict(settingsHash=self.settings_hash, calibration=self.calibration.summary(),
                    perFile=len(digests) > 1)


def _session(state):
    with _INIT_LOCK:
        if 'nuc_jobs' not in state.__dict__:
            state.nuc_jobs = {}
            state.nuc_jobs_lock = threading.RLock()
            state.nuc_active = {}
            # Moved by dispose_session (a session import): work planned under an older generation never registers
            # a job nor installs a configuration in the replacement session.
            # R18-H08: Never reset an already-advanced nuc_session_generation back to 0 on lazy re-init!
            state.__dict__.setdefault('nuc_session_generation', 0)
    return state.nuc_jobs, state.nuc_jobs_lock


def session_generation(state) -> int:
    _session(state)
    return state.nuc_session_generation


def active_config(state, dataset_id: str) -> Optional[ActiveConfig]:
    _session(state)
    return state.nuc_active.get(dataset_id)


def config_identity(cfg: Optional[ActiveConfig]) -> Optional[tuple]:
    """A content identity of an active configuration for response-cache keys (never ``id()``, which a later object
    can reuse): the settings hash, each file's calibration record digest and the read policy."""
    if cfg is None:
        return None
    import json
    calibrations = getattr(cfg, 'calibrations', None)
    if calibrations is None:      # a configuration-like object without per-file records: its one record
        cal = getattr(cfg, 'calibration', None)
        calibrations = {'': cal} if cal is not None else {}
    cals = tuple(sorted((str(p), str(getattr(c, 'settings_hash', '')), str(getattr(c, 'digest', c)))
                        for p, c in calibrations.items()))
    return (str(getattr(cfg, 'settings_hash', '')), cals,
            json.dumps(getattr(cfg, 'policy', None), sort_keys=True, default=str))


def _summary(job: dict) -> dict:
    return {k: v for k, v in job.items() if not k.startswith('_')}


def _cores(request: dict) -> int:
    import os
    want = request.get('workers')
    n = int(want) if isinstance(want, int) and want > 0 else max(1, min(4, (os.cpu_count() or 2) // 2))
    return max(1, min(n, os.cpu_count() or 1))


def ensure_config(state, source, settings: dict, settings_hash: str, policy: dict, *, cores: int = 1,
                  progress=None, cancel=None, generation: Optional[int] = None) -> ActiveConfig:
    """The dataset's active configuration for these settings: a stored calibration, else one computed now."""
    from services.genome_loading import state_lock
    from services.workspace_generation import (
        assert_workspace_not_publishing,
        bump_workspace_mutation_rev,
        workspace_generation,
    )
    from .calibration import compute_calibration, find_calibration
    from .engine import module_version
    from .inputs import real
    init_ws_gen = workspace_generation(state)
    init_nuc_gen = int(getattr(state, 'nuc_session_generation', 0))
    version = module_version()
    filters = policy.get('filters') or {}
    cals = find_calibration(state, source, settings_hash, version, filters)
    if cals is None:
        cal = compute_calibration(source, settings, settings_hash, version, policy, cores=cores, progress=progress,
                                  cancel=cancel)
        cals = {p: cal for p in source.paths}
    # Pre-canonicalize ALL paths strictly OUTSIDE state_lock / nuc_jobs_lock (R14-M12)!
    canon_cals = {real(p): cal for p, cal in cals.items()}
    canon_paths = tuple(real(p) for p in source.paths)
    cfg = ActiveConfig(settings, settings_hash, canon_cals, policy)
    _jobs, lock = _session(state)
    # Serialize calibration publication with workspace replacement using the canonical lock order:
    # state_lock(state) -> nuc jobs lock, verifying generation & advancing mutation_rev atomically (R13-H05, R14-M12).
    with state_lock(state):
        with lock:
            # a job cancelled meanwhile (replaced, or its session disposed) never installs its configuration
            if cancel is not None and getattr(cancel, 'is_set', None) is not None and cancel.is_set():
                raise InterruptedError('cancelled')
            if generation is not None and generation != state.nuc_session_generation:
                raise InterruptedError('cancelled')
            if workspace_generation(state) != init_ws_gen or int(getattr(state, 'nuc_session_generation', 0)) != init_nuc_gen:
                raise InterruptedError('cancelled')
            assert_workspace_not_publishing(state, context='Nucleosome calibration')
            state.nuc_active[source.browser_id] = cfg
            bump_workspace_mutation_rev(state)
            # Another dataset reading one of these files under another configuration loses its outputs there (the store
            # holds one configuration per file): pure in-memory canonical lookups ONLY (zero realpath under locks!).
            my_configs = None
            for other, ocfg in list(state.nuc_active.items()):
                if other != source.browser_id:
                    if my_configs is None:
                        my_configs = {cp: cfg.config_for_canonical(cp) for cp in canon_paths}
                    if any(ocfg.config_for_canonical(cp) not in (None, my_configs[cp]) for cp in canon_paths):
                        state.nuc_active.pop(other, None)
                        bump_workspace_mutation_rev(state)
    from .reference import watch
    watch(state)
    return cfg


#: The layers regularity tiles and patches feed (services/nuc/layers.py). Tiles or patches computed for a view change
#: only rows that carry these.
REGULARITY_LAYERS = ('nucreg', 'nucpatch')


def refresh_after(state, paths, layers=None) -> List[str]:
    """Drop the read caches of the datasets reading ``paths`` and (re)declare their nuc layers. ``layers``: only the
    cached rows carrying one of these are dropped (regularity tiles or patches added: the panels' ordinary rows stay
    warm); None drops every cached row (calls computed)."""
    from services.dataset_registration import invalidate_dataset_caches, invalidate_dataset_layer_caches
    from .inputs import datasets_using
    from .layers import declare_layers
    touched = sorted({d for p in paths for d in datasets_using(state, p)})
    for ds_id in touched:
        try:
            if layers is None:
                invalidate_dataset_caches(state, ds_id)
            else:
                invalidate_dataset_layer_caches(state, ds_id, layers)
        except Exception:   # pragma: no cover - caches are rebuilt on the next miss anyway
            pass
    declare_layers(state, set(touched))
    return touched


def plan_request(state, request: dict) -> dict:
    """Validated inputs of a job (raises ValueError with a message for the user)."""
    from .engine import resolve_settings
    from .inputs import nuc_source
    ids = [str(d) for d in dict.fromkeys(request.get('datasets') or [])]
    if not ids:
        raise ValueError('Choose at least one dataset')
    sources = [nuc_source(state, d) for d in ids]
    chrom = str(request.get('chrom') or '')
    start, end = int(request.get('start') or 0), int(request.get('end') or 0)
    extra = request.get('sourceRegions') or []
    # Each dataset's own views (the panel's columns: a linked locus computes at its own view), else one view for all.
    views: Dict[str, list] = {}
    for v in request.get('views') or []:
        try:
            ds, c, a, b = str(v['datasetId']), str(v['chrom']), int(v['start']), int(v['end'])
        except (KeyError, TypeError, ValueError):
            raise ValueError('views: {datasetId, chrom, start, end} each') from None
        if b <= a:
            raise ValueError(f'views: an empty view for {ds}')
        views.setdefault(ds, []).append((c, a, b))
    if chrom and end > start:
        for s in sources:
            views.setdefault(s.browser_id, []).append((chrom, start, end))
    if not views and not extra:
        raise ValueError('Give a view (chrom, start, end), views or source regions')
    for ds_views in views.values():
        for c, a, b in ds_views:
            if b - a > MAX_VIEW_BP:
                raise ValueError(f'The view is {b - a:,} bp; the nucleosome panel computes up to {MAX_VIEW_BP:,} bp '
                                 'live (scan larger regions with fiberhmm-scan and open the scan)')
    settings, sh = resolve_settings(request.get('parameters') or None)
    gap = _request_max_terminal_gap()
    from .calibration import require_calibration_filters
    require_calibration_filters(dict(max_terminal_gap=gap))   # refused up front, before any job starts
    regions: Dict[str, list] = {}
    for r in extra:
        try:
            regions.setdefault(str(r['datasetId']), []).append((str(r['contig']), int(r['start']), int(r['end'])))
        except (KeyError, TypeError, ValueError):
            raise ValueError('sourceRegions: {datasetId, contig, start, end} each') from None
    return dict(sources=sources, chrom=chrom, start=start, end=end, views=views, settings=settings, settings_hash=sh,
                source_regions=regions, include_duplicates=request_toggle(request, 'include_duplicates'),
                include_qcfail=request_toggle(request, 'include_qcfail'),
                hide_uncalled=_request_hides_uncalled(),
                min_footprints=_request_min_footprints(),
                min_fp_quality=_request_min_fp_quality(),
                max_terminal_gap=gap,
                signal=_request_signal(state), quality=_request_quality(state),
                spanning=_request_spanning(), cores=_cores(request))


NO_READS_PASS = 'No reads pass the current filters'


def filtered_empty(error: BaseException) -> bool:
    """Whether FiberHMM's nucleosome calibration found no record passing the read policy (its ValueError), as
    opposed to an invalid input or a broken calibration."""
    return 'no records passing the read policy' in str(error)


def _request_spanning() -> bool:
    """Spanning reads only (the toolbar's); captured in the plan and its key (Codex r1 H6)."""
    from services.signal_evidence import request_spanning
    return request_spanning()


def _request_hides_uncalled() -> bool:
    """The request's read filters (Min footprints never shows uncalled reads unless it asks for all reads);
    captured in the plan, since the job's worker thread has no request."""
    from services.signal_evidence import request_hide_uncalled
    return request_hide_uncalled()


def _request_min_footprints() -> int:
    """Min footprints' threshold of the request (the browser's value, default 5); captured in the plan."""
    from services.signal_evidence import request_min_footprints
    return request_min_footprints()


def _request_max_terminal_gap() -> int:
    from services.signal_evidence import request_max_terminal_gap
    return request_max_terminal_gap()


def _request_min_fp_quality() -> int:
    from services.signal_evidence import request_min_fp_quality
    return request_min_fp_quality()


def _request_signal(state) -> dict:
    """The request's signal filters (only the set ones); captured in the plan (audit 63 B-H6)."""
    from services.signal_evidence import active_signal_filters
    return {k: True for k, v in active_signal_filters(state).items() if v}


def _request_quality(state) -> list:
    """The layer-quality filters in force (only those with a minimum); captured in the plan."""
    from services.read_policy import ReadPolicy, _quality_tuple
    from services.read_quality_filters import active_quality_filters
    return ReadPolicy(quality=_quality_tuple(active_quality_filters(state))).quality_filters


def _plan_key(plan: dict) -> tuple:
    """Compute identity after validation/normalization, independent of request order and worker count."""
    return (tuple(sorted((s.browser_id,
                          tuple(sorted(set(plan['views'].get(s.browser_id, [])))),
                          tuple(sorted(set(plan['source_regions'].get(s.browser_id, [])))))
                         for s in plan['sources'])),
            plan['settings_hash'], plan['include_duplicates'], plan.get('include_qcfail', False),
            plan.get('hide_uncalled', True), plan.get('min_footprints', 0), plan.get('min_fp_quality', 0),
            json.dumps(plan.get('signal') or {}, sort_keys=True), json.dumps(plan.get('quality') or [], sort_keys=True),
            bool(plan.get('spanning'))) + ((('max_terminal_gap', int(plan['max_terminal_gap'])),)
                                           if plan.get('max_terminal_gap', 500) != 500 else ())


def submit(state, request: dict) -> dict:
    from .inputs import browser_read_policy
    from .live import compute_regions, source_regions
    generation = session_generation(state)          # before planning: an import meanwhile disowns this request
    plan = plan_request(state, request)
    # (an older page's `sites` field is ignored: the Sites step left with the panel's Sites tab)
    key = _plan_key(plan)
    jobs, lock = _session(state)

    def worker():
        from services.server_activity import track_activity
        ds_ids = [s.browser_id for s in plan.get('sources') or () if getattr(s, 'browser_id', None)]
        with track_activity("nuc_job", "Analysing nucleosomes…", state=state, datasets=ds_ids, phase="queued") as _act:
            job['_activity_handle'] = _act
            try:
                _worker_body()
            finally:
                job.pop('_activity_handle', None)

    def _worker_body():
        from .compute_pool import ComputePool, compute_workers
        cancel = job['_cancel']
        computing = False
        pool = None

        def checkpoint():
            if cancel.is_set() or state.nuc_session_generation != generation:
                raise InterruptedError('cancelled')

        try:
            for thread in previous:
                while thread.is_alive():
                    checkpoint()
                    thread.join(timeout=0.05)
            # Preserve serialization across sessions too; acquiring the lock is itself cancellable.
            while not computing:
                checkpoint()
                computing = _COMPUTE_LOCK.acquire(timeout=0.05)
            with lock:
                checkpoint()
                job['status'] = 'running'
                update_progress(job, 'starting', 'Starting')
            with lock:
                job['timings'] = dict(calibration=0., molecules=0.)
            n = len(plan['sources'])
            # Worker processes for the molecules (one pool for every dataset of the job; Low memory: none).
            workers = compute_workers(state)
            pool = ComputePool(workers) if workers > 1 else None
            for i, source in enumerate(plan['sources']):
                checkpoint()
                policy = browser_read_policy(state, include_duplicates=plan['include_duplicates'],
                                             include_qcfail=plan.get('include_qcfail', False),
                                             hide_uncalled=plan.get('hide_uncalled', True),
                                             min_footprints=plan.get('min_footprints', 0),
                                             min_fp_quality=plan.get('min_fp_quality', 0),
                                             signal=plan.get('signal') or {}, quality_filters=plan.get('quality') or [],
                                             max_terminal_gap=plan.get('max_terminal_gap', 500))

                def cal_progress(message, _label=source.label, _i=i):
                    with lock:
                        if cancel.is_set():
                            return
                        update_progress(job, f'calibrating ({_i + 1}/{n})', f'{_label}: {message}', task='calibration')
                with lock:
                    checkpoint()
                    update_progress(job, f'calibrating ({i + 1}/{n})', f'{source.label}: calibration', task='calibration')
                cal_started = time.perf_counter()
                try:
                    cfg = ensure_config(state, source, plan['settings'], plan['settings_hash'], policy,
                                        cores=plan['cores'], progress=cal_progress, cancel=cancel,
                                        generation=generation)
                except ValueError as error:
                    if not filtered_empty(error):
                        raise
                    # The read filters leave this dataset no record to calibrate on: an empty result for it, in
                    # neutral words; the other datasets still run (owner decision 2, Codex r1 M5).
                    with lock:
                        job['timings']['calibration'] += time.perf_counter()-cal_started
                        job['results'][source.browser_id] = dict(empty=True, complete=True, records=0, computed=0,
                                                                 cached=0, undecodable={}, withoutCalls=0,
                                                                 datasets=[], message=NO_READS_PASS)
                    continue
                with lock:
                    job['timings']['calibration'] += time.perf_counter()-cal_started
                # the dataset's regularity reference (its calibration population's decode) beside the molecules
                from .reference import start_background
                from .regularity import dataset_params
                start_background(source.paths, cfg, dataset_params(state, source.browser_id))
                checkpoint()
                regions = []
                for c, a, b in plan['views'].get(source.browser_id, []):
                    regions += source_regions(state, source, c, a, b)
                regions += plan['source_regions'].get(source.browser_id, [])

                def rec_progress(records, computed, _label=source.label, _i=i):
                    with lock:
                        if cancel.is_set():
                            return
                        update_progress(job, f'molecules ({_i + 1}/{n})',
                                        f'{_label}: {computed:,} molecules computed of {records:,} records',
                                        task='molecules')
                molecules_started = time.perf_counter()
                try:
                    checkpoint()
                    stats = compute_regions(source, regions, plan['settings'], cfg.calibrations, policy,
                                            progress=rec_progress, cancel=cancel,
                                            **({'pool': pool} if pool is not None else {}))
                finally:
                    with lock:
                        job['timings']['molecules'] += time.perf_counter()-molecules_started
                    # Outputs are published batch by batch: a cancelled or failed compute refreshes what it wrote.
                    touched = refresh_after(state, source.paths)
                    with lock:
                        job['results'][source.browser_id] = dict(calibration=cfg.calibration.summary(), datasets=touched,
                                                                 records=0, computed=0, cached=0, undecodable={}, withoutCalls=0,
                                                                 regions=[list(r) for r in regions], complete=False)
                with lock:
                    job['results'][source.browser_id].update(complete=True,
                                                             **{k: v for k, v in stats.items() if k != 'fraction'})
            if pool is not None:
                pool.close()
                pool = None
            with lock:
                checkpoint()
                job['status'] = 'complete'
                results = list(job['results'].values())
                job['message'] = (NO_READS_PASS if results and all(r.get('empty') for r in results) else 'Done')
                finish_progress(job)
        except (InterruptedError, KeyboardInterrupt):
            with lock:
                job['status'] = 'cancelled'
                job['message'] = job.get('_cancel_message', 'Cancelled')
        except BaseException as error:   # noqa: BLE001 - the job records every failure
            with lock:
                if cancel.is_set():
                    job['status'] = 'cancelled'
                    job['message'] = job.get('_cancel_message', 'Cancelled')
                else:
                    job['status'] = 'error'
                    job['message'] = str(error) or type(error).__name__
                    job['error'] = job['message']
        finally:
            if pool is not None:
                try:
                    pool.close()
                except Exception:   # pragma: no cover - the workers stop with the pool either way
                    pass
            with lock:
                job['finished_at'] = time.time()
            if computing:
                _COMPUTE_LOCK.release()

    with lock:
        if state.nuc_session_generation != generation:
            raise ValueError(SESSION_REPLACED)
        for old in reversed(list(jobs.values())):
            if old['status'] in ('queued', 'running') and old['_plan_key'] == key:
                return _summary(old)
        # Include workers finishing their final cleanup, even if their status has already become terminal.
        previous = [j['_thread'] for j in jobs.values() if j['_thread'].is_alive()]
        for old in jobs.values():
            if old['status'] in ('queued', 'running'):
                old['_cancel'].set()
                old['_cancel_message'] = old['message'] = _REPLACED
                old['status'] = 'cancelling'
        job_id = uuid.uuid4().hex[:12]
        job = dict(job_id=job_id, status='queued', stage='queued',
                   message='Waiting for the previous run to stop' if previous else 'Queued', created_at=time.time(),
                   datasets=[dict(datasetId=s.browser_id, label=s.label, kind=s.kind) for s in plan['sources']],
                   view=dict(chrom=plan['chrom'], start=plan['start'], end=plan['end']),
                   settingsHash=plan['settings_hash'], results={}, _cancel=threading.Event(), _plan_key=key)
        job['_thread'] = threading.Thread(target=contextvars.copy_context().run, args=(worker,),
                                          name=f'fiberbrowser-nuc-{job_id}', daemon=True)
        jobs[job_id] = job
        for old in sorted(jobs.values(), key=lambda j: j['created_at'])[:-MAX_JOBS_KEPT]:
            if old['status'] not in _LIVE and not old['_thread'].is_alive():
                jobs.pop(old['job_id'], None)
        job['_thread'].start()
        return _summary(job)


def get_job(state, job_id: str) -> dict:
    jobs, lock = _session(state)
    with lock:
        job = jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return _summary(job)


def list_jobs(state) -> list:
    jobs, lock = _session(state)
    with lock:
        return [_summary(j) for j in sorted(jobs.values(), key=lambda j: j['created_at'])]


def cancel(state, job_id: str) -> dict:
    jobs, lock = _session(state)
    with lock:
        job = jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job['status'] in ('queued', 'running'):
            job['_cancel'].set()
            job['status'] = 'cancelling'
            job['message'] = 'Cancelling'
        return _summary(job)


SESSION_REPLACED = 'Another session was opened while this request was being prepared; compute again'


def dispose_session(state) -> None:
    """A session is being imported: cancel this workspace's nucleosome jobs (they never install a configuration in
    the replacement session) and drop the session's active configurations and live cohorts, so a dataset id the
    new session reuses starts without the old one's calibration."""
    jobs, lock = _session(state)
    with lock:
        state.nuc_session_generation = int(getattr(state, 'nuc_session_generation', 0) or 0) + 1
        for job in jobs.values():
            if job['status'] in ('queued', 'running', 'cancelling'):
                job['_cancel'].set()
                job['_disposed'] = True
                job['_cancel_message'] = job['message'] = 'Cancelled: another session was opened'
                job['status'] = 'cancelling'
        nuc_active = getattr(state, 'nuc_active', None)
        if isinstance(nuc_active, dict):
            nuc_active.clear()
    from .observations import _COHORT_LOCK
    with _COHORT_LOCK:
        state.__dict__.pop('_nuc_cohorts', None)


def wait(state, job_id: str, timeout: Optional[float] = None) -> dict:
    jobs, lock = _session(state)
    with lock:
        thread = jobs[job_id]['_thread']
    thread.join(timeout=timeout)
    if thread.is_alive():
        raise TimeoutError(job_id)
    return get_job(state, job_id)

def request_toggle(request: dict, name: str) -> bool:
    """A body switch (include_duplicates / include_qcfail), else the request's captured read policy (query
    parameters), as scan planning resolves them (Codex r6 M2: an absent body switch read as False)."""
    value = (request or {}).get(name)
    if isinstance(value, str):
        return value.strip().lower() not in ('', '0', 'false', 'no', 'off')
    if value is not None:
        return bool(value)
    from services.signal_evidence import request_include_duplicates, request_include_qcfail
    return bool(request_include_duplicates() if name == 'include_duplicates' else request_include_qcfail())
