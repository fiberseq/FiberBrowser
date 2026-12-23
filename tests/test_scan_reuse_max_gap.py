"""CLI scan reuse across Max gap (owner, 15 Dec: option A).

A view scan at Max gap G reuses an opened scan made without Max gap (FiberHMM's default) when, for every unit in
scope (the view's units and their grid neighbours), FiberHMM's manifest records that the largest terminal gap among
the records it kept is <= G, measured at the view's Min footprint quality. Then no record differs, so neither does a
row. Otherwise the view scans as before: an older manifest without the record is never reused at Max gap on.
The reason (reused, or why not) is in the plan, the job, the HTTP plan and the scan's provenance.

Needs FiberHMM with ``fiberhmm.scan`` and the ``max_terminal_gap`` read filter (3.3.2).
"""
from __future__ import annotations

import io
import json
import shutil
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pysam = pytest.importorskip('pysam')
pytest.importorskip('fiberhmm.scan')

from scan_fixtures import multi_locus_daf_bam

CONTIG, LENGTH = 'chrT', 140_000
pytestmark = pytest.mark.usefixtures("analyses_with_all_reads")


@pytest.fixture(scope='module')
def bams(tmp_path_factory):
    from services.scan.planning import scan_filter_supported
    if not scan_filter_supported('max_terminal_gap'):
        pytest.skip('needs FiberHMM 3.3.2 (max_terminal_gap)')
    d = tmp_path_factory.mktemp('reuse')
    return (multi_locus_daf_bam(d / 'a.bam', seed=3, contig=CONTIG, length=LENGTH),
            multi_locus_daf_bam(d / 'b.bam', seed=11, contig=CONTIG, length=LENGTH))


def _canonical(paths):
    from services.scan.identity import content_id
    return sorted(paths, key=content_id)


@pytest.fixture(scope='module')
def cli_default(bams, tmp_path_factory):
    """fiberhmm-scan at FiberHMM's defaults (no Max gap), fp only, the whole contig."""
    from fiberhmm.scan.cli import main
    out = tmp_path_factory.mktemp('cli') / 'default'
    argv = [x for p in _canonical(bams) for x in ('--bam', str(p))] + \
        ['--genome', '--contigs', CONTIG, '--modules', 'fp', '--no-annotate', '--cores', '2', '-o', str(out)]
    with redirect_stdout(io.StringIO()):
        assert main(argv) == 0
    return out


def _unit_ids(scan_dir: Path):
    from services.scan.tables import iter_rows
    return [r['unit_id'] for r in iter_rows(scan_dir / 'units.tsv.bgz')]


def _with_gaps(cli_default, tmp_path, gaps=None, floor=0, *, name='scan'):
    """A copy of the CLI scan whose manifest records ``gaps`` ({unit_id: bp}; a callable of the unit id; None: no
    record, as FiberHMM before the field) at Min footprint quality ``floor``."""
    d = tmp_path / name
    shutil.copytree(cli_default, d)
    m = json.loads((d / 'manifest.json').read_text())
    if gaps is None:      # as an older FiberHMM wrote it (3.3.2 writes the record)
        for key in ('max_terminal_gap_seen', 'max_terminal_gap_seen_min_fp_quality', 'max_terminal_gap_seen_calibration'):
            m.get('units', {}).pop(key, None)
        (d / 'manifest.json').write_text(json.dumps(m))
    else:
        ids = _unit_ids(d)
        m.setdefault('units', {})['max_terminal_gap_seen'] = {u: (gaps(u) if callable(gaps) else gaps.get(u, 0)) for u in ids}
        m['units']['max_terminal_gap_seen_min_fp_quality'] = floor
        (d / 'manifest.json').write_text(json.dumps(m))
    return d


def _state(bams):
    from models.domain import Dataset
    st = NS(datasets={}, chroms=[NS(name=CONTIG, size=LENGTH)], performance={'effective': 'standard'})
    for i, p in enumerate(bams):
        ds = Dataset(f'ds{i}', p, label=f'DS{i}')
        st.datasets[ds.id] = ds
    return st


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv('FIBERBROWSER_SCAN_CACHE_DIR', str(tmp_path / 'cache'))
    return tmp_path / 'cache'


@contextmanager
def _view(max_gap=500):
    from services.signal_evidence import max_terminal_gap_for_request
    with max_terminal_gap_for_request(max_gap):
        yield


def _request(st, start=20_000, end=60_000):
    return dict(datasets=sorted(st.datasets), scope='view', chrom=CONTIG, start=start, end=end, modules=['fp'],
                parameters={})


def _plan(st, **kw):
    from services.scan import planning
    return planning.build_plan(st, _request(st, **kw))


def test_a_view_at_max_gap_reuses_a_default_scan_whose_kept_gaps_are_within_it(bams, cli_default, cache, tmp_path):
    from services.scan import jobs, registry
    st = _state(bams)
    d = _with_gaps(cli_default, tmp_path, lambda u: 120)
    scan = registry.open_scan(st, d)
    with _view(500):
        plan = _plan(st)
        cov = plan['coverage']['fp']
        assert cov['to_compute'] == [] and len(cov['precomputed']) == len(plan['units'])
        reuse = cov['reuse']
        assert reuse['scan_id'] == scan.scan_id and reuse['rule'] == 'max_terminal_gap'
        assert reuse['max_gap'] == 500 and reuse['largest_gap'] == 120 and reuse['min_fp_quality'] == 0
        assert 'reused' in reuse['text'] and '500 bp' in reuse['text'] and '120 bp' in reuse['text']
        calls = []
        job = jobs.submit(st, _request(st), runner=lambda *a, **k: calls.append(a))
        done = jobs.wait(st, job['job_id'], timeout=600)
    assert done['status'] == 'complete' and calls == [] and done['computed_units'] == 0
    assert done['coverage']['fp']['reuse'] == reuse['text']
    # The receipt of a view the opened scan covered records the reason (provenance).
    from services.scan.planning import cache_root
    receipt = json.loads((cache_root() / 'external_reuse' / 'browser_read_policy.json').read_text())
    assert receipt['coverage']['reuse']['text'] == reuse['text']


def test_one_view_unit_with_a_larger_gap_means_a_new_scan(bams, cli_default, cache, tmp_path):
    """A unit's value folds in its two neighbours (FiberHMM), so one view unit over Max gap is enough to scan again."""
    from services.scan import registry
    st = _state(bams)
    with _view(500):
        probe = _plan(st)
    unit = probe['units'][-1]['unit_id']
    d = _with_gaps(cli_default, tmp_path, lambda u: 900 if u == unit else 10)
    registry.open_scan(st, d)
    with _view(500):
        cov = _plan(st)['coverage']['fp']
    assert cov['precomputed'] == {} and cov['to_compute'] and 'reuse' not in cov
    (why,) = cov['not_reused']
    assert unit in why['reason'] and '900 bp' in why['reason'] and '500 bp' in why['reason']
    with _view(1000):    # a wider Max gap keeps that record: reused
        cov = _plan(st)['coverage']['fp']
    assert cov['to_compute'] == [] and cov['reuse']['largest_gap'] == 900


def test_an_older_manifest_without_the_record_is_not_reused_at_max_gap_on(bams, cli_default, cache, tmp_path):
    from services.scan import registry
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, None))
    with _view(500):
        cov = _plan(st)['coverage']['fp']
    assert cov['precomputed'] == {} and 'reuse' not in cov
    assert 'records no terminal gaps' in cov['not_reused'][0]['reason']
    with _view(0):       # Max gap off: the same read policy as the scan, reused as before (no equivalence needed)
        cov = _plan(st)['coverage']['fp']
    assert cov['to_compute'] == [] and 'reuse' not in cov and not cov.get('not_reused')


def test_a_unit_without_a_record_is_not_reused(bams, cli_default, cache, tmp_path):
    from services.scan import registry
    st = _state(bams)
    with _view(500):
        probe = _plan(st)
    hole = probe['units'][0]['unit_id']
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: None if u == hole else 0))
    with _view(500):
        cov = _plan(st)['coverage']['fp']
    assert cov['precomputed'] == {} and hole in cov['not_reused'][0]['reason']


def test_the_quality_floor_must_match(bams, cli_default, cache, tmp_path):
    from services.scan import registry
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: 0, floor=30))
    with _view(500):
        cov = _plan(st)['coverage']['fp']
    assert cov['precomputed'] == {} and 'Min footprint quality 30' in cov['not_reused'][0]['reason']


def _at_gap(cli_default, tmp_path, gap, name):
    d = _with_gaps(cli_default, tmp_path, lambda u: 150, name=name)
    m = json.loads((d / 'manifest.json').read_text())
    m['read_policy'].setdefault('filters', {})['max_terminal_gap'] = gap
    (d / 'manifest.json').write_text(json.dumps(m))
    return d


def test_a_scan_made_at_another_max_gap_is_never_reused_at_a_different_one(bams, cli_default, cache, tmp_path):
    """Narrower: it left out reads the view keeps. Wider: the peaks rows still follow the scan's own Max gap (Codex
    sr-r1 H1). Only a scan made without Max gap is reused at another; at its own Max gap it is an exact match."""
    from services.scan import registry
    for gap, view in ((300, 500), (1000, 500), (300, 200)):
        st = _state(bams)
        registry.open_scan(st, _at_gap(cli_default, tmp_path, gap, f'g{gap}_{view}'))
        with _view(view):
            cov = _plan(st)['coverage']['fp']
        assert cov['precomputed'] == {} and 'reuse' not in cov, (gap, view)
        assert f'Max gap {gap} bp' in cov['not_reused'][0]['reason']
    st = _state(bams)
    registry.open_scan(st, _at_gap(cli_default, tmp_path, 1000, 'g1000_1000'))
    with _view(1000):
        cov = _plan(st)['coverage']['fp']
    assert cov['to_compute'] == [] and 'reuse' not in cov      # exact


def test_an_exact_match_is_preferred_to_a_scan_made_without_max_gap(bams, cli_default, cache, tmp_path):
    """Codex sr-r1 M1: the scan without Max gap was opened first; the exact one at 500 still covers the view."""
    from services.scan import registry
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: 10, name='off'))
    exact = _at_gap(cli_default, tmp_path, 500, 'exact')
    m = json.loads((exact / 'manifest.json').read_text())
    m['scan_id'] = m.get('scan_id', 'x') + '_exact'
    (exact / 'manifest.json').write_text(json.dumps(m))
    registry.open_scan(st, exact)
    with _view(500):
        cov = _plan(st)['coverage']['fp']
    assert cov['to_compute'] == [] and 'reuse' not in cov
    assert set(cov['precomputed'].values()) == {m['scan_id']}


def test_bed_units_are_not_reused_across_max_gap(bams, cli_default, cache, tmp_path):
    """Codex sr-r1 H4: FiberHMM measures a unit's gaps over its span; nuc reads past a BED unit's end."""
    from services.scan import planning, registry
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: 10))
    with _view(500):
        plan = _plan(st)
    assert all(u['mode'] == 'grid' for u in plan['units'])
    scan = registry.list_scans(st)[0]
    mplan = next(m for m in plan['modules'] if m['name'] == 'fp')
    assert planning._scan_matches(scan, plan, mplan) == 'max_gap'
    plan['units'][0] = dict(plan['units'][0], mode='bed')
    match = planning._scan_matches(scan, plan, mplan)
    assert match == ('not_grid',)


def test_the_http_plan_and_the_dialog_text_carry_the_reason(bams, cli_default, cache, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers.scan import router
    from services.scan import planning, registry
    from state.dependencies import get_state
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: 42))
    with _view(500):
        plan = _plan(st)
    monkeypatch.setattr(planning, 'build_plan', lambda state, request: plan)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_state] = lambda: st
    body = TestClient(app).post('/api/scan/plan', json=_request(st)).json()
    fp = body['coverage']['fp']
    assert fp['reuse'] == plan['coverage']['fp']['reuse']['text'] and fp['notReused'] == []
    assert fp['precomputed'] == len(plan['units'])


def test_at_the_browsers_default_filters_a_default_scan_is_not_reused_and_the_plan_says_why(
        bams, cli_default, cache, tmp_path, analyses_at_browser_default):
    """At the browser's defaults (Min footprints 5, uncalled reads hidden, Max gap 500) the read policy differs from
    FiberHMM's defaults in more than Max gap: the scan is never reused, and the plan names the settings."""
    from services.scan import registry
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: 0))
    with _view(500):
        cov = _plan(st)['coverage']['fp']
    assert cov['precomputed'] == {} and 'reuse' not in cov
    (why,) = cov['not_reused']
    assert 'another read policy' in why['reason'] and 'filters.min_footprints' in why['reason']
    assert 'filters.max_terminal_gap' in why['reason']
    assert '"fiberhmm-scan --parameters browser_defaults"' in why['reason']      # the preset that matches defaults


def test_off_the_defaults_the_reason_points_at_the_command_line(bams, cli_default, cache, tmp_path,
                                                                  analyses_at_browser_default):
    from services.scan import registry
    from services.signal_evidence import analysis_min_footprints_default
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: 0))
    with _view(500), analysis_min_footprints_default(3):
        (why,) = _plan(st)['coverage']['fp']['not_reused']
    assert 'browser_defaults' not in why['reason'] and 'command line below' in why['reason']


def test_the_browsers_default_view_scans_with_the_preset_read_policy(bams, cache, analyses_at_browser_default):
    """Drift: a view at the browser's defaults (Min footprints 5, uncalled reads hidden, Max gap 500) scans with
    exactly the read policy of FiberHMM's browser_defaults preset, so a CLI scan made with the preset is reused."""
    from fiberhmm.scan.reads import resolve_read_policy
    from services.scan import planning
    st = _state(bams)
    with _view(500):
        plan = _plan(st)
    assert plan['read_policy'] == resolve_read_policy({'filters': planning.browser_default_scan_filters()})
    assert planning._is_browser_default_policy(plan['read_policy'])
    preset = _fiberhmm_preset()
    if preset is None:
        pytest.skip('this FiberHMM ships no browser_defaults preset')
    assert resolve_read_policy(preset.get('read_policy') or {}) == plan['read_policy']
    # Module settings: the preset sets none the default view does not (peaks follows Max gap 500: its default).
    assert {k: v for k, v in preset.items() if k != 'read_policy'} == plan['parameters']


def _fiberhmm_preset():
    """FiberHMM's browser_defaults --parameters preset as a dict, None when this FiberHMM has none."""
    try:
        from fiberhmm.scan.presets import load_preset
    except ImportError:
        return None
    try:
        return load_preset('browser_defaults')
    except (KeyError, FileNotFoundError, ValueError):
        return None


def test_a_live_lift_plan_never_reuses_across_max_gap(bams, cli_default, cache, tmp_path):
    from services.scan import planning, registry
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: 0))
    with _view(500):
        plan = _plan(st)
        assert plan['coverage']['fp'].get('reuse')
        plan['datasets'] = [dict(d, live_lift=True) for d in plan['datasets']]
        cov = planning.coverage(st, plan)['fp']
    assert cov['precomputed'] == {} and 'live-lift' in cov['not_reused'][0]['reason']


def test_peaks_settings_follow_max_gap_so_only_500_can_match_a_default_scan(bams, cache):
    """The peaks module's own terminal-gap cutoff follows Max gap (Codex r11 H1), so its settings hash is FiberHMM's
    default only at 500: a peaks scan made at defaults can match a view only there."""
    from fiberhmm.scan.identity import settings_hash
    from fiberhmm.scan.runner import resolve_modules
    st = _state(bams)
    default = settings_hash(resolve_modules(['peaks'], {}, {})[0][2])
    hashes = {}
    for gap in (0, 300, 500, 700):
        with _view(gap):
            from services.scan import planning
            plan = planning.build_plan(st, dict(_request(st), modules=['peaks']))
        hashes[gap] = plan['modules'][0]['settings_hash']
    assert hashes[500] == default and all(hashes[g] != default for g in (0, 300, 700))


def test_python_client_plans_with_its_max_gap_through_the_real_request_path(bams, cli_default, cache, tmp_path):
    """Headless / Python parity: BrowserClient.plan_scan sends the client's read policy (Max gap included) as the
    browser does; the server's request middleware applies it, and the reason comes back."""
    import sys
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers.scan import router
    from services.scan import registry
    from services.signal_evidence import SignalFilterMiddleware
    from state.dependencies import get_state
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from browser_client import BrowserClient, _install_read_policy
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: 77))
    app = FastAPI()
    app.add_middleware(SignalFilterMiddleware)
    app.include_router(router)
    app.dependency_overrides[get_state] = lambda: st
    client = BrowserClient.__new__(BrowserClient)      # (no server to connect to: the app runs in-process)
    client.url = 'http://testserver'
    session = _install_read_policy(TestClient(app), client)
    client._http_session = lambda: session
    client.set_read_policy(hide_uncalled=False, min_footprints=-1, max_terminal_gap=500)
    plan = client.plan_scan(sorted(st.datasets), ['fp'], CONTIG, 20_000, 60_000)
    fp = plan['coverage']['fp']
    assert fp['toCompute'] == 0 and '500 bp' in fp['reuse'] and '77 bp' in fp['reuse']
    assert plan['readPolicy']['filters']['max_terminal_gap'] == 500
    client.set_read_policy(max_terminal_gap=50)
    fp = client.plan_scan(sorted(st.datasets), ['fp'], CONTIG, 20_000, 60_000)['coverage']['fp']
    assert fp['toCompute'] and not fp['reuse'] and '77 bp' in fp['notReused'][0]
    # A per-call filter wins over the client's policy for that call only (Codex sr-r1 M3: it went to the body,
    # which the server's read filters ignore).
    client.set_read_policy(max_terminal_gap=500)
    fp = client.plan_scan(sorted(st.datasets), ['fp'], CONTIG, 20_000, 60_000, max_terminal_gap=50)['coverage']['fp']
    assert fp['toCompute'] and not fp['reuse'] and '77 bp' in fp['notReused'][0]
    assert client.get_read_policy()['max_terminal_gap'] == 500
    fp = client.plan_scan(sorted(st.datasets), ['fp'], CONTIG, 20_000, 60_000)['coverage']['fp']
    assert fp['toCompute'] == 0 and fp['reuse']
    # 3.1.4 merge Codex #2: a client policy with Spanning on, and a call's explicit spanning=False, plans (the URL says
    # false; the server does not refuse it); without it the client's Spanning is refused, as before.
    client.set_read_policy(spanning=True)
    fp = client.plan_scan(sorted(st.datasets), ['fp'], CONTIG, 20_000, 60_000, spanning=False)['coverage']['fp']
    assert fp['toCompute'] == 0 and fp['reuse']
    with pytest.raises(Exception, match='[Ss]panning'):
        client.plan_scan(sorted(st.datasets), ['fp'], CONTIG, 20_000, 60_000)


def test_every_receipt_records_the_reuse_decision(bams, cli_default, cache, tmp_path):
    """Codex sr-r1 M4: a view the opened scan does not cover writes its own receipt; it says why."""
    from services.scan import jobs, registry
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: 245))
    with _view(100):
        plan = _plan(st)
        why = plan['coverage']['fp']['not_reused'][0]['reason']
        # (the runner stands in for FiberHMM: it makes the scan directory, where the receipt goes)
        job = jobs.submit(st, _request(st), runner=lambda *a, out=None, **k: Path(out).mkdir(parents=True, exist_ok=True))
        done = jobs.wait(st, job['job_id'], timeout=600)
    assert done['status'] == 'complete', done
    receipt = json.loads((Path(next(m for m in plan['modules'] if m['name'] == 'fp')['cache_dir'])
                          / 'browser_read_policy.json').read_text())
    assert receipt['scan_reuse']['fp']['not_reused'] == [why] and receipt['scan_reuse']['fp']['reuse'] is None


def test_a_module_calibration_value_must_be_within_max_gap_too(bams, cli_default, cache, tmp_path):
    """FiberHMM records the same measure over a module's own calibration regions (nuc, data-wide); Max gap must keep
    those records too, and a calibration recorded as null is never reused."""
    from services.scan import registry
    for value, gap, reused in ((900, 500, False), (900, 1000, True), (None, 1000, False)):
        st = _state(bams)
        d = _with_gaps(cli_default, tmp_path, lambda u: 10, name=f'cal_{value}_{gap}')
        m = json.loads((d / 'manifest.json').read_text())
        m['units']['max_terminal_gap_seen_calibration'] = {'fp': value}
        (d / 'manifest.json').write_text(json.dumps(m))
        registry.open_scan(st, d)
        with _view(gap):
            cov = _plan(st)['coverage']['fp']
        assert bool(cov.get('reuse')) is reused, (value, gap, cov)
        if not reused:
            assert 'calibration' in cov['not_reused'][0]['reason']
        else:
            assert cov['reuse']['largest_gap'] == 900


def test_the_record_fiberhmm_writes_is_read(bams, cli_default, cache, tmp_path):
    """FiberHMM 3.3.2's own manifest record (no fabricated values): reused at a Max gap at least every view unit's
    value, with the largest of them reported."""
    from services.scan import registry
    m = json.loads((cli_default / 'manifest.json').read_text())
    seen = (m.get('units') or {}).get('max_terminal_gap_seen')
    if seen is None:
        pytest.skip('this FiberHMM records no terminal gaps')
    st = _state(bams)
    registry.open_scan(st, cli_default)
    with _view(500):
        plan = _plan(st)
    values = [seen.get(u['unit_id']) for u in plan['units']]
    cov = plan['coverage']['fp']
    if any(v is None for v in values) or max(values) > 500:
        assert cov['precomputed'] == {} and cov['not_reused'], (values, cov)
    else:
        assert cov['reuse']['largest_gap'] == max(values) and cov['to_compute'] == []


def test_nuc_is_reused_across_max_gap_never_only_on_the_same_read_policy(bams, cli_default, cache, tmp_path):
    """Final audit #4: nuc's recurrence calls are FDR-corrected over every window the scan tested, so reads Max gap
    leaves out elsewhere change calls here. A scan made without Max gap is not reused for nuc at Max gap on, with the
    reason; fp, from the same scan, still is."""
    from services.scan import planning, registry
    st = _state(bams)
    registry.open_scan(st, _with_gaps(cli_default, tmp_path, lambda u: 10))
    with _view(500):
        plan = _plan(st)
    scan = registry.list_scans(st)[0]
    nuc = next((m for m in plan['modules'] if m['name'] == 'nuc'), None)
    fp = next(m for m in plan['modules'] if m['name'] == 'fp')
    assert planning._scan_matches(scan, plan, fp) == 'max_gap'
    if nuc is None:   # (the default plan has no nuc: the same scan, judged as nuc)
        nuc = dict(fp, name='nuc')
        scan.manifest.setdefault('modules', {})['nuc'] = dict(scan.manifest['modules']['fp'])
    assert planning._scan_matches(scan, plan, nuc) == ('nuc_fdr',)


def test_python_client_sends_explicit_off_values_of_a_call(bams, cli_default, cache, tmp_path):
    """Final audit #8: min_fp_quality=0 (or no signal filters) given to one call is sent, not replaced by the
    client's own min_fp_quality=30."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from browser_client import BrowserClient
    client = BrowserClient.__new__(BrowserClient)
    client.url = 'http://testserver'
    client.set_read_policy(min_fp_quality=30, signal_filters={'hideBackground': True}, include_duplicates=True)
    body, params = client._scan_request(['a'], ['fp'], region=(CONTIG, 0, 100), min_fp_quality=0, signal_filters={},
                                        include_duplicates=False, max_terminal_gap=500)
    url, params, body = client._with_read_policy('http://testserver/api/scan/jobs', params, body)
    # (3.2's hub request spells numbers as ints until the request is sent; the values are what matter)
    assert str(params['min_fp_quality']) == '0' and params['include_duplicates'] == 'false'
    assert not any(json.loads(params['signal_filters']).values()) and str(params['max_terminal_gap']) == '500'   # (no filter on; 3.2 spells all four)
    assert client.get_read_policy()['min_fp_quality'] == 30


def test_the_published_scan_signature_and_an_explicit_spanning_off(tmp_path):
    """3.1.4 merge Codex #2: plan_scan / start_scan keep 3.1.4's positional and chrom/start/end forms on 3.2's API, a
    call's Max gap goes on the URL, and an explicit spanning=False is sent over a client policy with Spanning on."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from browser_client import BrowserClient
    sent = []

    class C(BrowserClient):
        def __init__(self):
            self.url = 'http://testserver'

        def _hub_request(self, method, path, body=None, params=None, **kw):
            sent.append((path, body, dict(params or {})))
            return {"job_id": "j"}
    c = C()
    c.set_read_policy(spanning=True, max_terminal_gap=500)
    c.plan_scan(['a'], ['fp'], CONTIG, 0, 100, max_terminal_gap=50, spanning=False)
    c.plan_scan(['a'], ['fp'], chrom=CONTIG, start=0, end=100)
    c.start_scan(['a'], ['fp'], CONTIG, 0, 100)
    (p1, b1, q1), (p2, b2, _q2), (p3, b3, _q3) = sent
    assert (b1["chrom"], b1["start"], b1["end"]) == (CONTIG, 0, 100) == (b2["chrom"], b2["start"], b2["end"])
    assert str(q1["max_terminal_gap"]) == "50" and q1["spanning"] == "false" and "max_terminal_gap" not in b1
    assert p3 == "/api/scan/jobs" and b3["chrom"] == CONTIG
