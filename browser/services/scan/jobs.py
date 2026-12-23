"""``ScanJobManager``: live scans into the browser's scan cache through ``fiberhmm.scan.run_units``.

One job scans the planned units (``planning.build_plan``) module by module, each module into its own cache
directory keyed by (datasets, reference, read policy, unit mode, module version and settings), so a module subset
never rewrites another module's results. Grid (view) directories accumulate: every job passes the union of the
units scanned there before and the new ones, with ``continue_run=True, extend=True``, and ``run_units`` reuses
every unit whose key still matches. Units an open scan already computed with the same key are not computed at
all (precomputed). When a module directory is done it is opened in the registry like any scan (``source =
'cache'``), so there is one reader and one format.

The job runs on a single-worker executor of its own (the consensus pattern: per-session job dicts, progress
through ``consensus_progress.update_progress``, cancellation by event: ``run_units`` stops at the next unit).
"""
from __future__ import annotations

import contextvars
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from services.consensus_progress import finish_progress, update_progress

_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix='fiberhmm-scan')
_INIT_LOCK = threading.Lock()
MAX_JOBS_KEPT = 24


class ScanCancelled(Exception):
    pass


def _session(state):
    with _INIT_LOCK:
        if 'scan_jobs' not in state.__dict__:
            state.scan_jobs = {}
            state.scan_jobs_lock = threading.RLock()
    return state.scan_jobs, state.scan_jobs_lock


def _summary(job: dict) -> dict:
    return {k: v for k, v in job.items() if not k.startswith('_')}


class _Progress:
    """run_units' progress sink: JSON-able job progress (units completed of total), per module."""

    def __init__(self, job, lock, module, index, count):
        self.job, self.lock, self.module, self.index, self.count = job, lock, module, index, count

    def report(self, stage, message, **work):
        if self.job['_cancel'].is_set():
            return
        with self.lock:
            done, total = work.get('completed'), work.get('total')
            extra = {}
            if isinstance(done, int) and isinstance(total, int) and 0 <= done <= total:
                extra = dict(completed=done, total=total, unit='units')
            update_progress(self.job, f'{self.module} ({self.index + 1}/{self.count})', str(message), task=self.module,
                            **extra)


def _plan_file(cache_dir: str) -> Path:
    return Path(str(cache_dir).rstrip('/') + '.plan.json')


def _previous_units(cache_dir: str):
    from fiberhmm.scan.types import ScanUnit
    p = _plan_file(cache_dir)
    if not p.is_file() or not (Path(cache_dir) / 'manifest.json').is_file():
        return []
    try:
        return [ScanUnit.from_json(u) for u in json.loads(p.read_text()).get('units') or []]
    except (OSError, ValueError, TypeError, KeyError):
        return []


def module_units(plan: dict, module: dict):
    """(units to pass to run_units, units_info, number to compute) for one module of a plan, or None when the
    cache directory already holds exactly what is needed."""
    from fiberhmm.scan.types import ScanUnit
    from .planning import union_units
    cov = plan['coverage'][module['name']]
    needed = [ScanUnit.from_json(u) for u in plan['units'] if u['unit_id'] not in cov['precomputed']]
    if not needed:
        return None
    info = dict(plan['units_info'])
    if plan['scope'] == 'view':
        previous = _previous_units(module['cache_dir'])
        units = union_units(previous, needed, plan.get('contig_order'))
        if previous and {u.unit_id for u in units} == {u.unit_id for u in previous} and not cov['to_compute']:
            return None
        rank = plan.get('contig_order') or {}
        info['contigs'] = sorted({u.chrom for u in units}, key=lambda c: rank.get(c, len(rank)))   # header order
    else:
        units = needed
        if (Path(module['cache_dir']) / 'manifest.json').is_file() and not cov['to_compute']:
            return None
    return units, info, len([u for u in units if u.unit_id in set(cov['to_compute'])])


def _write_read_filter_provenance(cache_dir, plan: dict, job_id: str = '') -> None:
    """The browser's read policy of each submission (its filters, a parameter file's conflicting values, the opt-ins
    and which ones were used) beside the scan's manifest: one line per submission in ``browser_read_policy.jsonl``
    (a scan extended under another waiver keeps both; Codex r1 M8), and the latest in ``browser_read_policy.json``."""
    provenance = plan.get('browser_read_policy')
    if not provenance:
        return
    try:
        import time as _time
        # What was asked: the requested place and the plan's units (Codex r2 M6: waivers of successive extensions
        # of one view cache could not be told apart).
        # Which opened scan covered each module, and why a scan that differs only in Max gap or read policy was or
        # was not reused (Codex sr-r1 M4: only the external-reuse receipt had it).
        decisions = {m: dict(precomputed_by=sorted(set((c.get('precomputed') or {}).values())),
                             reuse=(c.get('reuse') or {}).get('text'),
                             not_reused=[r.get('reason') for r in c.get('not_reused') or ()])
                     for m, c in (plan.get('coverage') or {}).items()}
        record = dict(provenance, job_id=job_id, written_at=_time.time(), where=plan.get('where'), scan_reuse=decisions,
                      units=[u.get('unit_id') if isinstance(u, dict) else getattr(u, 'unit_id', str(u))
                             for u in (plan.get('units') or [])][:5000])
        with open(Path(cache_dir) / 'browser_read_policy.jsonl', 'a', encoding='utf-8') as log:
            log.write(json.dumps(record, sort_keys=True, default=str) + '\n')
        path = Path(cache_dir) / 'browser_read_policy.json'
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(record, sort_keys=True, indent=1, default=str))
        os.replace(tmp, path)
    except OSError:   # provenance never fails a scan
        pass


def submit(state, request: dict, *, runner=None) -> dict:
    """Plan and queue a live scan; returns the job summary. ``runner`` replaces ``run_units`` (tests)."""
    from .planning import build_plan
    from .registry import generation as scan_generation
    plan = build_plan(state, request)
    born = scan_generation(state)
    jobs, lock = _session(state)
    with lock:
        if any(j['status'] in ('queued', 'running', 'cancelling') for j in jobs.values()):
            raise ValueError('A scan is already running in this session: wait for it or cancel it')
        job_id = uuid.uuid4().hex[:12]
        job = dict(job_id=job_id, status='queued', stage='queued', message='Queued', created_at=time.time(),
                   scope=plan['scope'], where=plan['where'], modules=plan['module_names'],
                   datasets=[dict(datasetId=d['browser_id'], label=d['label'], scanDataset=d['dataset_id']) for d in plan['datasets']],
                   coverage={m: dict(total=c['total'], precomputed=len(c['precomputed']), cached=len(c['cached']),
                                     toCompute=len(c['to_compute']), reuse=(c.get('reuse') or {}).get('text'),
                                     notReused=[r['reason'] for r in c.get('not_reused') or ()])
                             for m, c in plan['coverage'].items()},
                   cli=plan['cli'], scans=[], computed_units=0, _cancel=threading.Event(), _plan=plan,
                   read_filters=plan.get('browser_read_policy'))
        jobs[job_id] = job
        for old in sorted(jobs.values(), key=lambda j: j['created_at'])[:-MAX_JOBS_KEPT]:
            if old['status'] not in ('queued', 'running', 'cancelling'):
                jobs.pop(old['job_id'], None)

    def worker():
        from services.server_activity import track_activity
        ds_ids = [d['browser_id'] for d in plan.get('datasets') or () if d.get('browser_id')]
        with track_activity("hub_scan", "Scanning features…", state=state, datasets=ds_ids, phase="queued") as _act:
            job['_activity_handle'] = _act
            try:
                _worker_body()
            finally:
                job.pop('_activity_handle', None)

    def _worker_body():
        from fiberhmm.scan import run_units as fh_run_units
        from .registry import open_scan
        run = runner or fh_run_units
        datasets = [dict(dataset_id=d['dataset_id'], paths=d['paths'], chemistry=d['chemistry']) for d in plan['datasets']]
        try:
            with lock:
                job['status'] = 'running'
                update_progress(job, 'starting', 'Starting')
            count = len(plan['modules'])
            for i, module in enumerate(plan['modules']):
                if job['_cancel'].is_set():
                    raise ScanCancelled()
                planned = module_units(plan, module)
                if planned is not None:
                    units, info, computing = planned
                    Path(module['cache_dir']).parent.mkdir(parents=True, exist_ok=True)
                    existing = (Path(module['cache_dir']) / 'manifest.json').is_file() or \
                        (Path(module['cache_dir']) / 'work' / 'scan_key.json').is_file()
                    params = {module['name']: plan['parameters'][module['name']]} if module['name'] in plan['parameters'] else {}
                    execute = run
                    inputs = datasets
                    if any(d.get('live_lift') for d in plan['datasets']):
                        from .live_evidence import run_live_units
                        execute = lambda ds, units, **kw: run_live_units(state, ds, units, runner=run, **kw)
                        inputs = plan['datasets']
                    from services.nuc.scan import live_registry
                    registry = live_registry(state, plan, module) if runner is None else None
                    execute(inputs, (tuple(units), info), modules=[module['name']], params=params,
                        read_policy=plan['raw_read_policy'], out=module['cache_dir'], annotate=False,
                        progress=_Progress(job, lock, module['name'], i, count), cancel=job['_cancel'],
                        cores=plan['workers'], window_jobs=1 if registry else 0,
                        **({'registry': registry} if registry else {}),
                        continue_run=existing, extend=existing)
                    _write_read_filter_provenance(module['cache_dir'], plan, job.get('job_id', ''))
                    if plan['scope'] == 'view':
                        tmp = _plan_file(module['cache_dir']).with_suffix('.tmp')
                        tmp.write_text(json.dumps(dict(units=[u.to_json() for u in units]), sort_keys=True))
                        os.replace(tmp, _plan_file(module['cache_dir']))
                    with lock:
                        job['computed_units'] += computing
                if job.get('_disposed'):
                    raise ScanCancelled()
                if (Path(module['cache_dir']) / 'manifest.json').is_file():
                    if planned is None:   # reused from the cache: this submission's policy is recorded too
                        _write_read_filter_provenance(module['cache_dir'], plan, job.get('job_id', ''))
                    scan = open_scan(state, module['cache_dir'], source='cache',
                                     label=f"Browser scan · {module['name']}", generation=born)
                    with lock:
                        job['scans'].append(scan.scan_id)
                elif planned is None:
                    # Covered entirely by an opened external scan: no local cache directory, so the receipt goes to
                    # the browser's scan cache root (Codex r2 M6: it survived only in the in-memory job history).
                    from .planning import cache_root
                    root = cache_root()
                    (root / 'external_reuse').mkdir(parents=True, exist_ok=True)
                    _write_read_filter_provenance(root / 'external_reuse', {**plan, 'browser_read_policy': {
                        **(plan.get('browser_read_policy') or {}), 'module': module['name'],
                        'coverage_source': 'opened scan', 'coverage': (plan.get('coverage') or {}).get(module['name'])}},
                        job.get('job_id', ''))
            with lock:
                if job['_cancel'].is_set():
                    raise ScanCancelled()
                job['status'] = 'complete'
                job['message'] = 'Done'
                finish_progress(job)
        except (ScanCancelled, KeyboardInterrupt):
            with lock:
                job['status'] = 'cancelled'
                job['message'] = 'Cancelled'
        except BaseException as error:   # noqa: BLE001 - the job records every failure
            with lock:
                job['status'] = 'cancelled' if job['_cancel'].is_set() else 'error'
                job['message'] = 'Cancelled' if job['_cancel'].is_set() else str(error) or type(error).__name__
                if job['status'] == 'error':
                    job['error'] = job['message']
        finally:
            with lock:
                job['finished_at'] = time.time()

    job['_future'] = _EXECUTOR.submit(contextvars.copy_context().run, worker)
    return _summary(job)


def dispose_session(state) -> None:
    """A session is being imported: cancel this workspace's scans in progress (their results never register) and
    close its open scans. The imported session reopens its own (the hub restores them by path)."""
    from .registry import _refresh_layers
    jobs, lock = _session(state)
    with lock:
        for job in jobs.values():
            if job['status'] in ('queued', 'running', 'cancelling'):
                job['_cancel'].set()
                job['_disposed'] = True
                job['status'] = 'cancelling'
                job['message'] = 'Cancelled: another session was opened'
    from .registry import new_generation
    new_generation(state)   # closes the scans; anything opened for the previous session no longer registers
    _refresh_layers(state)
    try:
        from services.hub.assoc import dispose_session as dispose_assoc
        dispose_assoc(state)   # the hub's association runs of the previous session
    except Exception:   # pragma: no cover - never fail an import on it
        pass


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
            job['message'] = 'Cancelling after the current unit'
        return _summary(job)


def wait(state, job_id: str, timeout: Optional[float] = None) -> dict:
    """Block until a job finishes (tests and scripts)."""
    jobs, lock = _session(state)
    with lock:
        future = jobs[job_id].get('_future')
    if future is not None:
        future.result(timeout=timeout)
    return get_job(state, job_id)
