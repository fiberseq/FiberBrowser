"""A hub scan reads the reads the view shows (3.1.3): the browser passes its read filters (Min footprints, the uncalled
rule, footprint quality, signal and quality filters) in the scan's read policy wherever the installed FiberHMM's read
policy takes them (feature-detected; FiberHMM 3.3.1 takes them all), so they are in the scan key and the manifest, and
the plan names the ones it cannot apply."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

pytest.importorskip('fiberhmm.scan')

from scan_fixtures import multi_locus_daf_bam  # noqa: E402

CONTIG, LENGTH = 'chrT', 140_000
KEYS = ('min_footprints', 'uncalled', 'min_fp_quality', 'signal', 'quality', 'max_terminal_gap')


def _supported():
    from fiberhmm.scan.reads import DEFAULT_READ_POLICY
    return {k for k in KEYS if k in DEFAULT_READ_POLICY['filters']}


@pytest.fixture
def st(tmp_path, monkeypatch):
    from models.domain import Dataset
    monkeypatch.setenv('FIBERBROWSER_SCAN_CACHE_DIR', str(tmp_path / 'cache'))
    bam = multi_locus_daf_bam(tmp_path / 'a.bam', seed=3, contig=CONTIG, length=LENGTH)
    state = NS(datasets={}, chroms=[NS(name=CONTIG, size=LENGTH)], performance={'effective': 'standard'})
    ds = Dataset('ds0', bam, label='DS0')
    state.datasets[ds.id] = ds
    return state


def _request(st):
    return dict(datasets=sorted(st.datasets), scope='view', chrom=CONTIG, start=40_000, end=60_000, modules=['fp'],
                workers=1)


def test_the_plan_passes_the_filters_this_fiberhmm_takes_and_names_the_others(st):
    from services.scan import planning
    from services.signal_evidence import min_footprints_for_request
    supported = _supported()
    with min_footprints_for_request('7'):
        plan = planning.build_plan(st, _request(st))
    filters = plan['raw_read_policy'].get('filters') or {}
    if 'min_footprints' in supported:
        assert filters['min_footprints'] == 7 and filters['uncalled'] == 'exclude'
        assert plan['read_policy']['filters']['min_footprints'] == 7
    else:
        assert 'min_footprints' not in filters
    note = planning.plan_note(plan)
    if {'min_footprints', 'uncalled'} <= supported:
        assert not note or 'Min footprints' not in note
    else:
        assert note and 'Min footprints' in note


@pytest.mark.skipif('min_footprints' not in _supported(), reason='needs FiberHMM 3.3.1 or later (read_policy.filters.min_footprints)')
def test_a_view_scan_records_the_filters_in_its_manifest_and_key(st):
    from services.scan import jobs, planning
    from services.scan.registry import list_scans
    from services.signal_evidence import min_footprints_for_request, read_filters_for_request
    with min_footprints_for_request('6'), read_filters_for_request(120, None):
        plan = planning.build_plan(st, _request(st))
        assert planning.plan_note(plan) is None          # every filter applies: no "Not applied to this scan"
        job = jobs.submit(st, _request(st))
    done = jobs.wait(st, job['job_id'], timeout=900)
    assert done['status'] == 'complete', done
    scan = next(s for s in list_scans(st) if s.source == 'cache' and 'fp' in (s.manifest.get('modules') or {}))
    filters = scan.manifest['read_policy']['filters']
    assert (filters['min_footprints'], filters['uncalled'], filters['min_fp_quality']) == (6, 'exclude', 120)
    # Another threshold is another scan (its own cache directory).
    with min_footprints_for_request('0'):
        other = planning.build_plan(st, _request(st))
    assert other['modules'][0]['cache_dir'] != plan['modules'][0]['cache_dir']


@pytest.mark.skipif('min_footprints' not in _supported(), reason='needs FiberHMM 3.3.1 or later (read_policy.filters.min_footprints)')
def test_the_default_view_scans_its_own_reads_and_all_reads_keeps_the_cli_key(st):
    """At the browser default (Min footprints 5, uncalled hidden) the scan's policy says so, so a FiberHMM CLI scan at
    FiberHMM's defaults (every read) is not reused for it; at All reads nothing is added, and the key is the CLI's."""
    from services.scan import planning
    from services.signal_evidence import hide_uncalled_for_request, max_terminal_gap_for_request, min_footprints_for_request
    plan = planning.build_plan(st, _request(st))
    filters = plan['raw_read_policy']['filters']
    assert (filters['min_footprints'], filters['uncalled']) == (5, 'exclude')
    if 'max_terminal_gap' in _supported():
        assert filters['max_terminal_gap'] == 500     # FiberBrowser 3.1.4: Hide terminal gaps is on by default
    # Every read: All reads and Hide terminal gaps off (FiberHMM's defaults)
    with min_footprints_for_request('0'), hide_uncalled_for_request(False), max_terminal_gap_for_request(0):
        every = planning.build_plan(st, _request(st))
    # (audit 63 B-L2) nothing is added: no empty filters object, and the command line needs no parameter file
    assert 'filters' not in every['raw_read_policy']
    assert '--parameters' not in every['cli']['args']


# ---------------------------------------------------------------- audit 63 (B-H1, B-H3, C-12): one read policy
def test_spanning_reads_only_refuses_a_scan_unless_the_request_opts_in(st):
    """B-H1: FiberHMM's scan has no spanning filter, so with Spanning reads only on a scan would read partial reads
    the view hides: refused, unless ``allow_overlapping_reads`` (then the provenance says spanning was not applied)."""
    from services.scan import planning
    from services.signal_evidence import read_filters_for_request
    with read_filters_for_request(None, 'true'):
        with pytest.raises(planning.ScanPlanError, match='Spanning reads only'):
            planning.build_plan(st, _request(st))
        plan = planning.build_plan(st, {**_request(st), 'allow_overlapping_reads': True})
    assert plan['browser_read_policy']['spanning_not_applied'] is True
    assert plan['browser_read_policy']['policy']['spanning'] is True
    plan = planning.build_plan(st, _request(st))
    assert plan['browser_read_policy']['spanning_not_applied'] is False


@pytest.mark.skipif('min_footprints' not in _supported(), reason='needs FiberHMM 3.3.1 or later (read_policy.filters.min_footprints)')
def test_the_browser_filters_win_over_a_parameter_file_and_the_conflict_is_reported(st):
    """B-H3 (owner decision 1): a parameter file's read filters never override the toolbar's; the conflict is in the
    plan's provenance; ``parameter_file_filters_win`` lets the file win."""
    from services.scan import planning
    params = {'read_policy': {'filters': {'min_footprints': 0, 'duplicates': 'include'}}}
    plan = planning.build_plan(st, {**_request(st), 'parameters': params})
    filters = plan['raw_read_policy']['filters']
    assert filters['min_footprints'] == 5 and 'duplicates' not in filters
    assert {c['key'] for c in plan['read_filter_conflicts']} == {'min_footprints', 'duplicates'}
    assert all(c['used'] == 'browser' for c in plan['read_filter_conflicts'])
    assert plan['read_policy']['filters']['duplicates'] == 'exclude'
    won = planning.build_plan(st, {**_request(st), 'parameters': params, 'parameter_file_filters_win': True})
    assert won['raw_read_policy']['filters']['min_footprints'] == 0
    assert won['raw_read_policy']['filters']['duplicates'] == 'include'
    assert all(c['used'] == 'file' for c in won['read_filter_conflicts'])
    assert won['browser_read_policy']['filters_source'] == 'file'
    # a file value equal to the browser's is no conflict
    same = planning.build_plan(st, {**_request(st), 'parameters': {'read_policy': {'filters': {'min_footprints': 5}}}})
    assert same['read_filter_conflicts'] == []


@pytest.mark.skipif(not set(KEYS[:5]) <= _supported(), reason='needs FiberHMM 3.3.1 or later (every browser scan filter)')
@pytest.mark.parametrize('change', ['min_footprints', 'all_reads', 'min_fp_quality', 'signal', 'quality', 'duplicates',
                                    'qcfail'])
def test_each_filter_alone_changes_the_scan_key(st, change):
    """C-12: each read filter, changed alone, gives another scan (cache directory)."""
    from contextlib import ExitStack
    from services.scan import planning
    from services.read_quality_filters import quality_filters_for_request
    from services.signal_evidence import (hide_uncalled_for_request, min_footprints_for_request,
                                          read_filters_for_request, signal_filters_for_request)
    base = planning.build_plan(st, _request(st))['modules'][0]['cache_dir']
    request = _request(st)
    with ExitStack() as stack:
        if change == 'min_footprints':
            stack.enter_context(min_footprints_for_request('7'))
        elif change == 'all_reads':
            stack.enter_context(min_footprints_for_request('-1'))
            stack.enter_context(hide_uncalled_for_request(False))
        elif change == 'min_fp_quality':
            stack.enter_context(read_filters_for_request(100, None))
        elif change == 'signal':
            stack.enter_context(signal_filters_for_request({'hideBackground': True}))
        elif change == 'quality':
            stack.enter_context(quality_filters_for_request([{'layer': 'nuc', 'quality_name': 'nq', 'min_value': 50}]))
        elif change == 'duplicates':
            request['include_duplicates'] = True
        else:
            request['include_qcfail'] = True
        other = planning.build_plan(st, request)['modules'][0]['cache_dir']
    assert other != base


def test_a_filter_this_fiberhmm_cannot_apply_refuses_the_scan_unless_allowed(st, monkeypatch):
    """B-H3: an older FiberHMM without the 3.3.1 filters no longer scans other reads with a warning: refused, unless
    ``allow_unapplied_filters`` (then the plan's note names them)."""
    from services.scan import planning
    monkeypatch.setattr(planning, 'scan_filter_supported', lambda key: False)
    with pytest.raises(planning.ScanPlanError, match='cannot apply the read filters'):
        planning.build_plan(st, _request(st))
    plan = planning.build_plan(st, {**_request(st), 'allow_unapplied_filters': True})
    assert 'Min footprints' in planning.plan_note(plan)
    assert plan['browser_read_policy']['not_applied']


@pytest.mark.skipif(not set(KEYS[:5]) <= _supported(), reason='needs FiberHMM 3.3.1 or later (every browser scan filter)')
def test_all_reads_alone_changes_the_scan_key(st):
    """Codex r1 L2: Min 0 and Min -1 (uncalled reads shown) differ by the uncalled rule alone."""
    from services.scan import planning
    from services.signal_evidence import hide_uncalled_for_request, min_footprints_for_request
    with min_footprints_for_request('0'):
        called = planning.build_plan(st, _request(st))['modules'][0]['cache_dir']
    with min_footprints_for_request('-1'), hide_uncalled_for_request(False):
        every = planning.build_plan(st, _request(st))['modules'][0]['cache_dir']
    assert called != every


@pytest.mark.parametrize('key', ['allow_overlapping_reads', 'parameter_file_filters_win', 'allow_unapplied_filters'])
def test_scan_opt_ins_are_strict_booleans(st, key):
    """Codex r1 M7: "false" was read as yes."""
    from services.scan import planning
    with pytest.raises(planning.ScanPlanError, match='must be true or false'):
        planning.build_plan(st, {**_request(st), key: 'false'})
    planning.build_plan(st, {**_request(st), key: False})


def test_alignment_kinds_and_peaks_membership_follow_the_browser(st):
    """Codex r1 H4: a file's secondary / MAPQ filters and the Peaks module's own duplicate and QC-fail settings are
    read-membership controls too: the browser's win (reported), Show duplicates reaches Peaks without a file."""
    from services.scan import planning
    params = {'read_policy': {'filters': {'secondary': 'include', 'min_mapq': 40}},
              'peaks': {'include_duplicates': True, 'include_chimeras': True}}
    req = {**_request(st), 'modules': ['peaks'], 'parameters': params}
    plan = planning.build_plan(st, req)
    keys = {c['key'] for c in plan['read_filter_conflicts']}
    assert {'secondary', 'min_mapq', 'peaks.include_duplicates', 'peaks.include_chimeras'} <= keys
    effective = plan['read_policy']['filters']                         # the resolved policy the scan runs
    assert effective['secondary'] == 'exclude' and effective['min_mapq'] == 0
    settings = plan['modules'][0]['settings']
    assert settings['include_duplicates'] is False and settings['include_chimeras'] is False
    shown = planning.build_plan(st, {**_request(st), 'modules': ['peaks'], 'include_duplicates': True})
    assert shown['modules'][0]['settings']['include_duplicates'] is True
    won = planning.build_plan(st, {**req, 'parameter_file_filters_win': True})
    assert won['modules'][0]['settings']['include_duplicates'] is True


def test_module_mapq_and_supplementary_follow_the_browser(st):
    """Codex r2 H3: fp / nfr input MAPQ and the shared supplementary filter are read membership too."""
    from services.scan import planning
    params = {'read_policy': {'filters': {'supplementary': 'exclude'}},
              'fp': {'input': {'minimum_mapq': 40}}, 'nfr': {'input': {'minimum_mapq': 40}}}
    plan = planning.build_plan(st, {**_request(st), 'modules': ['fp', 'nfr'], 'parameters': params})
    keys = {c['key'] for c in plan['read_filter_conflicts']}
    assert {'supplementary', 'fp.input.minimum_mapq', 'nfr.input.minimum_mapq'} <= keys
    assert plan['read_policy']['filters']['supplementary'] == 'include'
    for module in ('fp', 'nfr'):
        assert 'minimum_mapq' not in ((plan['parameters'].get(module) or {}).get('input') or {})


def test_file_win_reaches_peaks_and_contradictions_are_refused(st):
    """Codex r2 H4: with the file's filters winning, Peaks follows the shared decision; a contradicting module value
    is refused."""
    from services.scan import planning
    shared = {'read_policy': {'filters': {'duplicates': 'include'}}}
    plan = planning.build_plan(st, {**_request(st), 'modules': ['peaks'], 'parameters': shared,
                                    'parameter_file_filters_win': True})
    assert plan['read_policy']['filters']['duplicates'] == 'include'
    assert plan['modules'][0]['settings']['include_duplicates'] is True
    with pytest.raises(planning.ScanPlanError, match='make them agree'):
        planning.build_plan(st, {**_request(st), 'modules': ['peaks'], 'parameter_file_filters_win': True,
                                 'parameters': {**shared, 'peaks': {'include_duplicates': False}}})


@pytest.mark.parametrize('body', [{'include_duplicates': 'false'}, {'include_qcfail': 'false'},
                                  {'include_duplicates': 1}, {'parameters': {'peaks': 'bad'}}])
def test_malformed_switches_and_module_groups_are_plan_errors(st, body):
    """Codex r2 M9 (a string switch read as true), L2 (a malformed Peaks group was a server error)."""
    from services.scan import planning
    with pytest.raises(planning.ScanPlanError):
        planning.build_plan(st, {**_request(st), 'modules': ['peaks'], **body})


@pytest.mark.skipif('quality' not in _supported(), reason='needs FiberHMM 3.3.1')
def test_planning_reads_one_frozen_policy(st, monkeypatch):
    """Codex r2 M6: a server quality change during planning reaches neither the key nor the provenance."""
    from services.scan import planning
    st.quality_filters = [dict(layer='nuc', quality_name='nq', min_value=200, enabled=True)]
    real = planning.scan_engine

    def change_midway():
        st.quality_filters = [dict(layer='nuc', quality_name='nq', min_value=50, enabled=True)]
        return real()
    monkeypatch.setattr(planning, 'scan_engine', change_midway)
    plan = planning.build_plan(st, _request(st))
    assert [q['min_value'] for q in plan['read_policy']['filters']['quality']] == [200]
    assert [q['min_value'] for q in plan['browser_read_policy']['policy']['quality_filters']] == [200]


def test_scan_hands_over_every_ordered_quality_rule(monkeypatch):
    """Codex r5 M1: the scan's quality filter is every ordered rule (canonical thresholds), not a refusal."""
    from types import SimpleNamespace
    from services.scan import planning
    monkeypatch.setattr("services.read_quality_filters.active_quality_filters", lambda state: [
        dict(layer='nuc', quality_name='nq', min_value=50.0), dict(layer='*', quality_name='nq', min_value=190)])
    monkeypatch.setattr("services.signal_evidence.active_signal_filters", lambda state: {})
    quality = [v for k, _l, v, _a in planning.browser_scan_filters(SimpleNamespace(datasets={})) if k == 'quality'][0]
    assert quality == [dict(layer='nuc', quality_name='nq', min_value=50), dict(layer='*', quality_name='nq', min_value=190)]
