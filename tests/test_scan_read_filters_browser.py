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
KEYS = ('min_footprints', 'uncalled', 'min_fp_quality', 'signal', 'quality')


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
    from services.signal_evidence import hide_uncalled_for_request, min_footprints_for_request
    plan = planning.build_plan(st, _request(st))
    filters = plan['raw_read_policy']['filters']
    assert (filters['min_footprints'], filters['uncalled']) == (5, 'exclude')
    with min_footprints_for_request('0'), hide_uncalled_for_request(False):
        every = planning.build_plan(st, _request(st))
    assert not {'min_footprints', 'uncalled', 'min_fp_quality', 'signal', 'quality'} & set(every['raw_read_policy']['filters'])
