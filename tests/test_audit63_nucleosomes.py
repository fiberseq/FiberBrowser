"""Audit 63 B-H6: the Nucleosomes panel reads the reads the view shows — the signal filters, the layer-quality filters
and Spanning reads only included — in its records, its job key and its calibration identity."""
from __future__ import annotations

import pysam
import pytest

pytest.importorskip('fiberhmm.scan')

from audit63_fixtures import CHROM, VIEW, names, state_for, write_bam  # noqa: E402


def _supported(key):
    from services.scan.planning import scan_filter_supported
    return scan_filter_supported(key)


@pytest.fixture
def st(tmp_path):
    return state_for(write_bam(tmp_path / 'p.bam'))


def _kept(st, policy):
    from services.nuc.inputs import iter_policy_records
    path = st.datasets['p'].path
    with pysam.AlignmentFile(path) as bam:
        return {r.query_name for r, _sha, _occ in iter_policy_records(bam, CHROM, *VIEW, policy['filters'])}


@pytest.mark.skipif(not _supported('signal'), reason='needs FiberHMM 3.3.1 (read_policy.filters.signal)')
def test_hide_background_reaches_the_nucleosome_records(st):
    from services.nuc.inputs import browser_read_policy
    from services.signal_evidence import signal_filters_for_request
    with signal_filters_for_request({'hideBackground': True}):
        policy = browser_read_policy(st)
    assert policy['filters']['signal'] == {'hideBackground': True}
    kept = _kept(st, policy)
    assert names('good') <= kept and not names('bg') & kept
    assert names('bg') <= _kept(st, browser_read_policy(st))


def test_the_job_key_follows_the_signal_and_quality_filters():
    from services.nuc import jobs
    plan = dict(sources=[], views={}, source_regions={}, settings_hash='s', include_duplicates=False)
    base = jobs._plan_key(plan)
    assert jobs._plan_key({**plan, 'signal': {'hideBackground': True}}) != base
    assert jobs._plan_key({**plan, 'quality': [{'layer': 'nuc', 'quality_name': 'nq', 'min_value': 50}]}) != base


def test_the_plan_captures_the_request_signal_and_quality(st):
    from services.nuc import jobs
    from services.read_quality_filters import quality_filters_for_request
    from services.signal_evidence import signal_filters_for_request
    with signal_filters_for_request({'requireDetectable': True}), \
            quality_filters_for_request([{'layer': 'nuc', 'quality_name': 'nq', 'min_value': 50}]):
        plan = jobs.plan_request(st, dict(datasets=['p'], chrom=CHROM, start=VIEW[0], end=VIEW[1]))
    assert plan['signal'] == {'requireDetectable': True}
    assert plan['quality'] == [{'layer': 'nuc', 'quality_name': 'nq', 'min_value': 50}]


@pytest.mark.skipif(not _supported('uncalled'), reason='needs FiberHMM 3.3.1')
def test_the_calibration_identity_keeps_the_uncalled_rule_and_the_signal_filters():
    from services.nuc.calibration import calibration_filters
    assert calibration_filters({'duplicates': 'exclude', 'uncalled': 'exclude'}) == \
        {'duplicates': 'exclude', 'uncalled': 'exclude'}
    assert calibration_filters({'uncalled': 'include', 'signal': {}, 'quality': []}) == {}
    assert calibration_filters({'signal': {'hideBackground': True}}) == {'signal': {'hideBackground': True}}


def test_spanning_reads_only_narrows_the_panel_cohort():
    from services.nuc.regularity import resolve_cohort
    from services.signal_evidence import read_filters_for_request
    assert resolve_cohort(None) == 'overlapping'
    with read_filters_for_request(None, 'true'):
        assert resolve_cohort(None) == 'spanning'
        assert resolve_cohort('overlapping') == 'spanning'      # the panel can narrow, never widen
    assert resolve_cohort('spanning') == 'spanning'


@pytest.mark.skipif(not _supported('quality'), reason='needs FiberHMM 3.3.1')
def test_the_reference_reads_records_through_the_quality_gates(st, tmp_path):
    """A kept mixed-quality record reaches the reference with only its calls at Min footprint quality (Codex r1 L1:
    the old test could pass with the transform removed)."""
    from array import array
    from services.nuc.inputs import browser_read_policy
    from services.nuc.reference import admit_filter
    from services.signal_evidence import read_filters_for_request
    header = {'HD': {'VN': '1.6', 'SO': 'coordinate'}, 'SQ': [{'SN': CHROM, 'LN': 20_000}]}
    mixed = str(tmp_path / 'mixed.bam')
    with pysam.AlignmentFile(mixed, 'wb', header=header) as out:
        read = pysam.AlignedSegment(out.header)
        read.query_name, read.reference_id, read.reference_start, read.mapping_quality = 'm', 0, 900, 60
        read.query_sequence, read.cigarstring = 'ACGT' * 600, '2400M'
        read.set_tag('ns', array('I', [20 + 300 * k for k in range(7)]))
        read.set_tag('nl', array('I', [120] * 7))
        read.set_tag('nq', array('B', [10, 220, 220, 220, 220, 220, 220]))
        out.write(read)
    pysam.index(mixed)
    with read_filters_for_request(200, None):
        policy = browser_read_policy(st, min_footprints=0, hide_uncalled=False)
    admit = admit_filter(policy['filters'], [mixed])
    with pysam.AlignmentFile(mixed) as bam:
        rec = next(bam.fetch(CHROM))
    assert admit(rec)
    assert list(rec.get_tag('ns')) == [20 + 300 * k for k in range(1, 7)] and list(rec.get_tag('nq')) == [220] * 6


def test_spanning_is_in_the_nucleosome_job_key():
    """Codex r1 H6: Spanning reads only is captured in the plan and its key."""
    from services.nuc.jobs import _plan_key
    from types import SimpleNamespace as NS
    plan = dict(sources=[NS(browser_id='p')], views={'p': [(CHROM, 0, 10)]}, source_regions={}, settings_hash='h',
                include_duplicates=False)
    assert _plan_key({**plan, 'spanning': True}) != _plan_key({**plan, 'spanning': False})


def test_call_transforms_are_in_the_output_configuration():
    """Codex r1 H7: outputs decoded under quality gates are another configuration; none: the scan's, unchanged."""
    from types import SimpleNamespace as NS
    from services.nuc.inputs import output_config
    cal = NS(settings_hash='h', digest='d')
    assert output_config(cal, {'filters': {}}) == ('h', 'd')
    assert output_config(cal, {'filters': {'min_fp_quality': 200}}) != ('h', 'd')
    assert output_config(cal, {'filters': {'quality': [{'layer': 'nuc', 'quality_name': 'nq', 'min_value': 50}]}}) \
        != output_config(cal, {'filters': {'min_fp_quality': 200}})


def test_a_calibration_the_filters_leave_empty_is_recognised():
    """Codex r1 M5: FiberHMM's no-records calibration error is an empty result, other errors stay errors."""
    from services.nuc.jobs import filtered_empty
    assert filtered_empty(ValueError('nuc: no records passing the read policy for p in the reference'))
    assert not filtered_empty(ValueError('nuc: bad calibration'))


def test_the_reference_refuses_quality_filters_without_the_gate(monkeypatch):
    """Codex r1 M10: without FiberHMM's record gate, no filter is fine and a quality filter is refused."""
    import fiberhmm.scan.reads as reads
    from services.nuc.reference import admit_filter
    monkeypatch.delattr(reads, 'record_gate', raising=False)
    admit_filter({})
    with pytest.raises(ValueError, match='footprint-quality'):
        admit_filter({'min_fp_quality': 200})


def test_a_real_analyse_the_filters_leave_empty_finishes_with_a_neutral_empty_result(tmp_path, monkeypatch):
    """Codex r1 M5 on a real compute: with Min footprints above every read's calls, FiberHMM's calibration finds no
    record; the job completes, the dataset's result is empty with neutral words, nothing is an error."""
    pytest.importorskip('fiberhmm.scan.modules.nuc')
    from types import SimpleNamespace as NS
    from models.domain import Dataset
    from state.browser_state import BrowserState
    from nuc_fixtures import chromatin_bam
    from services.nuc import jobs
    from services.nuc.regularity import clear_references
    from services.nuc.store import STORE
    from services.signal_evidence import analysis_min_footprints_default
    monkeypatch.setenv('FIBERBROWSER_SCAN_CACHE_DIR', str(tmp_path / 'cache'))
    STORE.clear(); clear_references()
    bam = chromatin_bam(tmp_path / 'chromatin.bam', contig='chrR', length=70_000)
    st = BrowserState(None)
    ds = Dataset('ds0', bam, label='Synthetic'); ds.available_layers = {'footprint': True}
    st.datasets = {'ds0': ds}; st.chroms = [NS(name='chrR', size=70_000)]
    with analysis_min_footprints_default(100_000):
        job = jobs.submit(st, dict(datasets=['ds0'], chrom='chrR', start=20_000, end=45_000,
                                   parameters={'calibration': 'self', 'calibration_population': 300}, workers=1))
    done = jobs.wait(st, job['job_id'], 240)
    try:
        assert done['status'] == 'complete', done
        assert done['results']['ds0']['empty'] is True
        assert done['message'] == 'No reads pass the current filters'
        assert not STORE.rows_of(st.datasets['ds0'].paths[0])
    finally:
        STORE.clear(); clear_references()


def test_stored_outputs_are_used_only_under_the_requested_call_transforms():
    """Codex r3 H10: ungated outputs never answer a quality-gated request, nor gated ones an ungated request."""
    from services.nuc.inputs import call_transform_tag
    from services.nuc.observations import outputs_match_transforms
    gated = {'filters': {'min_fp_quality': 0, 'quality': [{'layer': 'nuc', 'quality_name': 'nq', 'min_value': 190}]}}
    tag = call_transform_tag(gated)
    assert tag
    assert not outputs_match_transforms(('S', 'C'), gated)
    assert outputs_match_transforms(('S' + tag, 'C'), gated)
    assert outputs_match_transforms(('S', 'C'), {'filters': {}})
    assert not outputs_match_transforms(('S' + tag, 'C'), {'filters': {}})


def test_anchor_records_keep_min_footprints_on_the_source_record(tmp_path):
    """Codex r4 H2: Min footprints is decided on the source record (as the read track and FiberHMM's gate do), not
    recounted after the layer rule transforms the calls."""
    from array import array
    import pysam
    pytest.importorskip("fiberhmm.scan.reads")
    from services.nuc.inputs import iter_policy_records
    header = pysam.AlignmentHeader.from_dict({'HD': {'VN': '1.6', 'SO': 'coordinate'}, 'SQ': [{'SN': 'c', 'LN': 5000}]})
    r = pysam.AlignedSegment(header)
    r.query_name, r.reference_id, r.reference_start = 'a', 0, 0
    r.query_sequence, r.cigarstring = 'A' * 500, '500M'
    r.set_tag('ns', array('I', [50, 300]))
    r.set_tag('nl', array('I', [120, 120]))
    r.set_tag('nq', array('B', [220, 10]))
    path = str(tmp_path / 'a.bam')
    with pysam.AlignmentFile(path, 'wb', header=header) as out:
        out.write(r)
    pysam.index(path)
    quality = [dict(layer='nuc', quality_name='nq', min_value=190)]
    for threshold in (1, 2):
        filters = {'uncalled': 'exclude', 'min_footprints': threshold, 'min_fp_quality': 0, 'quality': quality}
        with pysam.AlignmentFile(path, 'rb') as bam:
            got = list(iter_policy_records(bam, 'c', 0, 500, filters))
        assert len(got) == 1, threshold


def test_loaded_scan_rows_answer_only_under_their_call_transforms(monkeypatch):
    """Codex r4 H4: a bound scan made without quality gates does not answer a request with Min footprint quality 190
    (nor do an annotated BAM's own tags); the same request without transforms takes it."""
    from types import SimpleNamespace
    from services.nuc import loaded
    key = ('/x.bam', 'sha', 0)
    scan = SimpleNamespace(manifest={'modules': {'nuc': {}}, 'read_policy': {'filters': {}}},
                           datasets_of_browser=lambda b: True)
    monkeypatch.setattr('services.scan.registry.list_scans', lambda state: [scan])
    monkeypatch.setattr(loaded, 'scan_rows', lambda *a: {key: 'row'})
    monkeypatch.setattr(loaded, 'real', lambda p: p)
    annotated = []
    monkeypatch.setattr(loaded, '_annotated', lambda *a: annotated.append(a) or {})
    source = SimpleNamespace(browser_id='d')
    gated = {'filters': {'min_fp_quality': 190}}
    assert loaded.loaded_rows(None, source, [('c', 0, 10)], [key], gated) == {}
    assert annotated == []
    assert loaded.loaded_rows(None, source, [('c', 0, 10)], [key], {'filters': {}}) == {key: 'row'}


def test_nucleosome_routes_take_query_toggles_and_annotated_rows_their_population():
    """Codex r6 M2: an absent body switch is the request's captured policy (query), not False. Codex r6 H1: an
    annotated BAM's own outputs (FiberHMM's default read policy) answer only a request at that population."""
    from services.nuc.jobs import request_toggle
    from services.nuc.loaded import _default_population
    from services.read_policy import ReadPolicy
    with ReadPolicy(include_duplicates=True, include_qcfail=True).applied():
        assert request_toggle({}, 'include_duplicates') and request_toggle({}, 'include_qcfail')
        assert not request_toggle({'include_duplicates': False}, 'include_duplicates')
    assert not request_toggle({}, 'include_duplicates')
    assert not request_toggle({'include_duplicates': 'false'}, 'include_duplicates')   # (Codex r7 M2)
    pytest.importorskip("fiberhmm.scan.reads")
    from fiberhmm.scan.reads import DEFAULT_READ_POLICY
    assert _default_population({'filters': dict(DEFAULT_READ_POLICY['filters'])})
    assert not _default_population({'filters': {**DEFAULT_READ_POLICY['filters'], 'uncalled': 'exclude', 'min_footprints': 5}})


def test_a_hub_geometry_replay_keeps_the_query_toggles(monkeypatch):
    """Codex r7 M2: replaying a geometry whose request body omits the switches uses the request's captured policy, as
    the direct geometry route does (it read them as False)."""
    from services.nuc import nucgeo as G
    from services.read_policy import ReadPolicy
    seen = {}
    monkeypatch.setattr(G, '_ensure_analysed', lambda state, request: None)
    monkeypatch.setattr(G, 'geometry_analysis', lambda *a, **k: seen.update(k) or {})
    with ReadPolicy(include_duplicates=True, include_qcfail=True).applied():
        with pytest.raises(Exception):
            G.geometry_record_states(None, {'observations': [{'datasetId': 'p'}]}, 'g1')
    assert seen['include_duplicates'] is True and seen['include_qcfail'] is True


def test_lifted_records_are_not_checked_against_padded_fetch_regions(monkeypatch):
    """Codex r7 H4: a live-lift dataset's regions are padded fetch regions, not the view, so the records endpoint does
    not apply Spanning reads only to them (a covering read was rejected; lifted spanning stays with the lifted work)."""
    from types import SimpleNamespace
    from services.nuc import inputs as I, jobs as J, live as L, observations as O
    from services.read_policy import ReadPolicy
    rec = L.Rec(path='/x.bam', sha='s', occ=0, qname='q', strand=None, supplementary=False, molwins=((0, 110),),
                blocks=((49_995, 50_105),))
    lifted = I.NucSource('d', 'd', 'lifted', ('/x.bam',), ('cid',), None)
    monkeypatch.setattr(O, 'nuc_source', lambda state, d: lifted)
    monkeypatch.setattr(L, 'source_regions', lambda *a, **k: [('src', 30_000, 70_100)])
    monkeypatch.setattr(L, 'view_records', lambda *a, **k: [rec])
    monkeypatch.setattr(I, 'browser_read_policy', lambda *a, **k: {'filters': {}})
    monkeypatch.setattr(J, 'active_config', lambda *a, **k: None)
    with ReadPolicy(spanning=True).applied(SimpleNamespace(datasets={})):
        got = O.record_rows(SimpleNamespace(datasets={}), 'd', 'chr1', 50_000, 50_100)
    assert [r['qname'] for r in got['records']] == ['q']
