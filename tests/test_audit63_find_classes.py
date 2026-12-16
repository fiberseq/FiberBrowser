"""Audit 63 B-H8, B-M11, B-H4: Find classes reads exactly the reads the view shows (a scratch input whenever the
loader would read others), a region the filters leave empty is an empty result, and the record predicates agree
with the read track on footprint quality."""
from __future__ import annotations

from array import array

import pysam
import pytest

from audit63_fixtures import CHROM, VIEW, display_names, names, state_for, write_bam
from services.read_policy import ReadPolicy

POLICIES = {
    'default': ReadPolicy(),
    'min0': ReadPolicy(min_footprints=0),
    'all_reads': ReadPolicy(hide_uncalled=False, min_footprints=0),
    'all_reads_hidden_dups': ReadPolicy(hide_uncalled=False, min_footprints=0, include_duplicates=False),
    'shown_dups_qcfail': ReadPolicy(include_duplicates=True, include_qcfail=True),
    'quality': ReadPolicy(min_fp_quality=200),
    'quality_all_reads': ReadPolicy(hide_uncalled=False, min_footprints=0, min_fp_quality=200),
    'spanning': ReadPolicy(spanning=True),
    'signal': ReadPolicy(signal=(True, False, False, False)),
}


@pytest.fixture(scope='module')
def bam(tmp_path_factory):
    return write_bam(tmp_path_factory.mktemp('a63') / 'p.bam')


def _input_names(bam, policy):
    from services.signal_bam_input import filtered_bam_inputs
    region = dict(chrom=CHROM, start=VIEW[0], end=VIEW[1])
    with policy.applied(), filtered_bam_inputs([dict(dataset_id='p', paths=[bam])], region) as (inputs, _r):
        path = inputs[0]['paths'][0]
        with pysam.AlignmentFile(path) as f:
            return {r.query_name for r in f.fetch(CHROM)}, path


@pytest.mark.parametrize('name', sorted(POLICIES))
def test_find_classes_input_is_the_reads_the_view_shows(bam, name):
    policy = POLICIES[name]
    got, _path = _input_names(bam, policy)
    assert got == display_names(state_for(bam), policy)


def test_the_original_bam_goes_to_fiberhmm_only_when_its_loader_reads_the_same_records(bam):
    from services.signal_bam_input import loader_matches_display
    every = ReadPolicy(hide_uncalled=False, min_footprints=0, include_duplicates=True, include_qcfail=True,
                       max_terminal_gap=0)
    assert loader_matches_display(every)
    # Hide terminal gaps on (the default, Max gap 500): FiberHMM's loader keeps the reads it hides (audit 63 B-3).
    assert not loader_matches_display(ReadPolicy(hide_uncalled=False, min_footprints=0, include_duplicates=True,
                                                 include_qcfail=True))
    # All reads with duplicates / QC-fail hidden (the toolbar's default) took the fast path before audit 63.
    assert not loader_matches_display(POLICIES['all_reads'])
    got, path = _input_names(bam, POLICIES['all_reads'])
    assert path != bam and not names('dup') & got and not names('qcf') & got
    for flag in ('spanning',):
        assert not loader_matches_display(ReadPolicy(hide_uncalled=False, min_footprints=0, include_duplicates=True,
                                                     include_qcfail=True, **{flag: True}))


def test_the_scratch_input_keeps_records_whole_and_the_engine_gates_their_calls(bam, tmp_path):
    """Codex r1 H1: a scratch record is the file's record byte for byte (its SHA-256 is its identity: the class
    overlay projects back onto the original), and the footprint-quality gate reaches the engine as its record gate,
    which drops the low-quality calls after hashing."""
    pytest.importorskip('fiberhmm.scan.read_filters')
    import hashlib
    from array import array
    from services.signal_bam_input import filtered_bam_inputs, load_signal_bam_payload
    header = {'HD': {'VN': '1.6', 'SO': 'coordinate'}, 'SQ': [{'SN': CHROM, 'LN': 20_000}]}
    mixed = str(tmp_path / 'mixed.bam')
    with pysam.AlignmentFile(mixed, 'wb', header=header) as out:
        read = pysam.AlignedSegment(out.header)
        read.query_name, read.reference_id, read.reference_start, read.mapping_quality = 'm', 0, 900, 60
        read.query_sequence, read.cigarstring = 'ACGT' * 600, '2400M'
        read.set_tag('ns', array('I', [20 + 300 * k for k in range(7)]))
        read.set_tag('nl', array('I', [120] * 7))
        read.set_tag('nq', array('B', [10] + [220] * 6))       # six of seven calls pass quality 200
        out.write(read)
    pysam.index(mixed)
    with pysam.AlignmentFile(mixed) as f:
        original = hashlib.sha256(next(f.fetch(CHROM)).to_string().encode()).hexdigest()
    region = dict(chrom=CHROM, start=VIEW[0], end=VIEW[1])
    policy = ReadPolicy(min_footprints=5, min_fp_quality=200)
    with filtered_bam_inputs([dict(dataset_id='m', paths=[mixed])], region, policy) as (inputs, _r):
        with pysam.AlignmentFile(inputs[0]['paths'][0]) as f:
            record = next(f.fetch(CHROM))
        assert hashlib.sha256(record.to_string().encode()).hexdigest() == original
    seen = {}

    def loader(inputs, region, options, progress, record_gate=None):
        path = inputs[0]['paths'][0]
        with pysam.AlignmentFile(path) as f:
            r = next(f.fetch(CHROM))
        seen['sha'] = hashlib.sha256(r.to_string().encode()).hexdigest()
        record_gate.transform(r, path)
        seen['nq'] = list(r.get_tag('nq'))
        return {'input_files': []}
    load_signal_bam_payload(loader, [dict(dataset_id='m', paths=[mixed])], region, {}, None, policy)
    assert seen['sha'] == original and seen['nq'] == [220] * 6


def test_the_servers_layer_quality_filters_are_in_the_runs_policy():
    """Codex r1 H2: the policy is captured with the state, so the server's layer-quality filters are in it."""
    from types import SimpleNamespace as NS
    state = NS(quality_filters=[dict(layer='nuc', quality_name='nq', min_value=190, enabled=True)], datasets={},
               dataset_order=[])
    assert ReadPolicy.capture(state).quality


def test_a_region_the_filters_leave_empty_is_an_empty_result(bam):
    """B-M11 (owner decision 2): no read passes → EmptyCohortError (the job finishes 'empty'), with the counts by
    reason: a signal-hidden read is not reported as hidden by Min footprints."""
    from services.signal_bam_input import EmptyCohortError
    policy = ReadPolicy(min_footprints=50, signal=(True, False, False, False))
    with pytest.raises(EmptyCohortError, match='No reads pass the current filters') as caught:
        _input_names(bam, policy)
    counts = caught.value.counts
    assert counts['policy'] == 6 and counts['uncalled'] == 3 and counts['fewer'] > 0


def test_an_empty_find_classes_job_finishes_empty_not_failed(bam):
    """B-M11: the job ends with status 'empty' and the counts (the panel shows it in neutral words), not 'error'."""
    import time
    from types import SimpleNamespace as NS
    from services import consensus_workflow as cw
    from services.signal_bam_input import EmptyCohortError

    def loader(*_a, **_k):
        raise EmptyCohortError('No reads pass the current filters in this region (3 without footprint calls).',
                               dict(uncalled=3))
    ds = NS(data_type='bam', label='P', family_scan_chemistry='ddda', paths=[bam], path=bam)
    state = NS(get_dataset=lambda _: ds, datasets={'p': ds})
    summary = cw.submit(state, dict(dataset_ids=['p'], chrom=CHROM, start=VIEW[0], end=VIEW[1]), payload_loader=loader)
    jobs, _lock = cw._session(state)
    for _ in range(400):
        job = jobs[summary['job_id']]
        if job['status'] not in ('queued', 'running'):
            break
        time.sleep(0.05)
    assert job['status'] == 'empty', job.get('message')
    assert job['empty_counts'] == {'uncalled': 3} and 'No reads pass' in job['message']


# ---------------------------------------------------------------- B-H4
def _record(nq, n=5, ma=None):
    header = pysam.AlignmentHeader.from_dict({'HD': {'VN': '1.6'}, 'SQ': [{'SN': 'c', 'LN': 5000}]})
    r = pysam.AlignedSegment(header)
    r.query_name, r.reference_id, r.reference_start = 'a', 0, 0
    r.query_sequence = 'A' * 100
    r.cigarstring = '100M'
    r.set_tag('ns', array('I', list(range(2, 12 * n, 12))))
    r.set_tag('nl', array('I', [8] * n))
    r.set_tag('nq', array('B', nq))
    return r


def test_footprint_quality_comes_before_the_threshold_shortcut():
    """B-H4 case 1-2: every call below the quality minimum: the read track drops the record at Min 0 and at All
    reads; the record predicate now does too."""
    from services.bam_tags import record_passes_call_rule
    r = _record([10] * 5)
    assert not record_passes_call_rule(r, True, 0, 200)
    assert not record_passes_call_rule(r, False, None, 200)
    assert record_passes_call_rule(r, False, None, 0)
    assert record_passes_call_rule(_record([220] * 5), False, None, 200)


def test_a_short_quality_array_counts_as_the_loader_counts():
    """B-H4 case 3: nq shorter than the calls: a call without a quality byte stays, one below the minimum goes."""
    from services.bam_tags import record_footprint_count
    assert record_footprint_count(_record([10, 220, 220, 220]), 200) == 4


def test_an_input_the_filters_empty_is_skipped_in_a_mixed_run(bam):
    """Codex r1 M3: one empty BAM in a mixed run adds no reads (its counts are kept) instead of failing the run."""
    import contextvars
    from services.signal_bam_input import EmptyCohortError, collect_empty_inputs, load_signal_region_evidence
    policy = ReadPolicy(min_footprints=50)

    def run():
        counts = collect_empty_inputs()
        got = load_signal_region_evidence(lambda *a, **k: ['read'], bam, CHROM, VIEW[0], VIEW[1], policy)
        return got, counts
    got, counts = contextvars.copy_context().run(run)
    assert got == [] and counts['fewer'] > 0
    with pytest.raises(EmptyCohortError):     # outside a run that collects them, it is the run's empty result
        contextvars.copy_context().run(lambda: load_signal_region_evidence(lambda *a, **k: [], bam, CHROM, VIEW[0],
                                                                           VIEW[1], policy))


def test_calls_below_footprint_quality_are_counted_as_quality_not_fewer(bam):
    """Codex r1 M4: at All reads, a read hidden only by Min footprint quality is not 'fewer than Min footprints'."""
    from services.signal_bam_input import record_exclusion
    policy = ReadPolicy(hide_uncalled=False, min_footprints=0, min_fp_quality=200)
    with pysam.AlignmentFile(bam) as f:
        reasons = {r.query_name: record_exclusion(r, None, None, policy) for r in f.fetch(CHROM)}
    assert {reasons[n] for n in names('lowq')} == {'quality'}
    assert {reasons[n] for n in names('good')} == {None}


def test_nq_rules_reach_the_engine_in_the_display_order():
    """Codex r5 M1 (replacing r1 M2's effective list and r4 H3's refusal): FiberHMM 3.3.1 keeps the rules' order and
    takes the first nuc nq rule for the nucleosome calls, as the read track does, so every ordered rule is handed
    over, thresholds in its canonical form (Codex r5 M3: 190, not 190.0)."""
    from services.read_policy import fiberhmm_effective_quality_filters
    a = [dict(layer='nuc', quality_name='nq', min_value=200.0), dict(layer='*', quality_name='nq', min_value=50)]
    assert fiberhmm_effective_quality_filters(a) == [dict(layer='nuc', quality_name='nq', min_value=200),
                                                     dict(layer='*', quality_name='nq', min_value=50)]
    assert [f['layer'] for f in fiberhmm_effective_quality_filters(list(reversed(a)))] == ['*', 'nuc']
    read_filters = pytest.importorskip("fiberhmm.scan.read_filters")
    for rules in (a, list(reversed(a))):
        mine = fiberhmm_effective_quality_filters(rules)
        assert read_filters.normalize_filters({'quality': mine})['quality'] == mine   # FiberHMM keeps the order


def test_the_workflow_hands_the_loader_the_policy_with_the_servers_quality_filters(bam, monkeypatch):
    """Codex r1 H2 at the workflow: load_payload passes ReadPolicy.capture(state) (the server's layer-quality
    filters in it) to the input gate."""
    pytest.importorskip('fiberhmm.inference.consensus.bam')
    import services.signal_bam_input as sbi
    from services import consensus_workflow as cw
    seen = {}
    monkeypatch.setattr(sbi, 'load_signal_bam_payload',
                        lambda loader, datasets, region, options, progress, policy=None: seen.update(policy=policy) or {})
    monkeypatch.setattr(cw, 'dataset_consensus_chemistry', lambda ds: 'hia5', raising=False)
    st = state_for(bam)
    st.quality_filters = [dict(layer='nuc', quality_name='nq', min_value=190, enabled=True)]
    cw.load_payload(st, dict(dataset_ids=['p'], chrom=CHROM, start=VIEW[0], end=VIEW[1]), {}, None)
    assert seen['policy'] is not None and seen['policy'].quality


def test_layer_nq_rule_follows_the_display_order_at_admission(tmp_path):
    """Codex r3 H1 (replacing the r2 H7 floor): Min footprints counts calls at Min footprint quality; the nuc nq layer
    rule then transforms the admitted row without a recount or removal."""
    from services.signal_bam_input import record_exclusion
    rec = _record([10, 10, 10, 220, 220])
    rule = ReadPolicy(hide_uncalled=True, min_footprints=3, quality=(('nuc', 'nq', 190),))
    assert record_exclusion(rec, {}, None, rule) is None        # five calls admitted; two survive the layer rule
    assert record_exclusion(_record([220, 10], n=2), {}, None,
                            ReadPolicy(hide_uncalled=True, min_footprints=2, quality=(('nuc', 'nq', 190),))) is None
    # A row the layer rule empties of footprint calls stays: its accessible intervals are still drawn (Codex r4 H1).
    assert record_exclusion(_record([10], n=1), {}, None,
                            ReadPolicy(hide_uncalled=True, min_footprints=1, quality=(('nuc', 'nq', 190),))) is None
    assert record_exclusion(_record([10, 10], n=2), {}, None,
                            ReadPolicy(hide_uncalled=True, min_footprints=2, quality=(('nuc', 'nq', 190),))) is None
    later = ReadPolicy(hide_uncalled=True, min_footprints=3, quality=(('nuc', 'nq', 5), ('*', 'nq', 190)))
    assert later.footprint_floor == 5          # the first rule decides the footprints, as on the read track


def test_every_ordered_layer_rule_is_in_the_policy_identity():
    """Codex r3 H2: a later wildcard rule changes named layers on the display, so it changes the policy key."""
    from services.read_policy import _quality_tuple
    one = [dict(layer='nuc', quality_name='nq', min_value=50)]
    two = one + [dict(layer='*', quality_name='nq', min_value=190)]
    a, b = ReadPolicy(quality=_quality_tuple(one)), ReadPolicy(quality=_quality_tuple(two))
    assert a.key() != b.key()   # (FiberHMM cannot take b: refused, test below)


def test_the_engine_gate_for_selected_inputs_only_transforms():
    """Codex r2 H6: admission is the browser's; the engine's gate keeps every handed-over record."""
    from services.signal_bam_input import _TransformOnly
    calls = []
    inner = type('G', (), dict(transforms=True, keeps=lambda self, r: False,
                               transform=lambda self, r, p=None: calls.append(r)))()
    gate = _TransformOnly(inner)
    assert gate.keeps('r') and gate.transforms
    gate.transform('r', 'p')
    assert calls == ['r']


def test_the_policy_is_frozen_at_submission_not_when_the_worker_starts(bam, monkeypatch):
    """Codex r2 H5: a quality-filter change while the job is queued does not reach its loader."""
    pytest.importorskip('fiberhmm.inference.consensus.workflow')
    from services import consensus_workflow as cw
    held = []
    monkeypatch.setattr(cw, '_EXECUTOR', type('E', (), dict(submit=lambda self, fn, *a: held.append((fn, a))))())
    seen = {}

    def loader(state, request, options, progress):
        seen['quality'] = ReadPolicy.capture(state).quality
        raise ValueError('stop here')
    st = state_for(bam)
    st.quality_filters = [dict(layer='nuc', quality_name='nq', min_value=200, enabled=True)]
    cw.submit(st, dict(dataset_ids=['p'], chrom=CHROM, start=VIEW[0], end=VIEW[1]), payload_loader=loader)
    st.quality_filters = [dict(layer='nuc', quality_name='nq', min_value=50, enabled=True)]
    fn, args = held[0]
    fn(*args)
    assert seen['quality'] == (('nuc', 'nq', 200),)


def test_a_pooled_window_the_filters_empty_is_skipped_not_the_whole_run():
    """Codex r2 H10: the first window's EmptyCohortError ended the run before the second window loaded."""
    from services.signal_bam_input import EmptyCohortError, collect_empty_inputs, load_windows_skipping_empty

    def load_one(row):
        if row == 'a':
            raise EmptyCohortError('empty', dict(fewer=4))
        return {'row': row}
    import contextvars

    def run():   # in its own context: the sink must not outlive the test
        sink = collect_empty_inputs()
        rows, payloads = load_windows_skipping_empty(['a', 'b'], load_one)
        assert rows == ['b'] and payloads == [{'row': 'b'}] and sink.get('fewer') == 4
        with pytest.raises(EmptyCohortError) as empty:
            load_windows_skipping_empty(['a', 'a'], load_one)
        assert empty.value.counts == {'fewer': 8}
    contextvars.copy_context().run(run)


def test_a_later_wildcard_rule_reaches_fiberhmm_whole():
    """Codex r5 M1: a later '*' nq rule after the nucleosome rule is handed over (not refused, not dropped): the
    nucleosome calls keep the first rule, the other layers get both, in FiberHMM as on the read track."""
    from services.read_policy import _quality_tuple
    first = dict(layer='nuc', quality_name='nq', min_value=50)
    wild = dict(layer='*', quality_name='nq', min_value=190)
    policy = ReadPolicy(quality=_quality_tuple([first, wild]))
    assert [f['layer'] for f in policy.fiberhmm_quality_filters] == ['nuc', '*']
    assert policy.footprint_floor == 50
    from types import SimpleNamespace
    from services.nuc.inputs import browser_read_policy
    pytest.importorskip("fiberhmm.scan.reads")
    got = browser_read_policy(SimpleNamespace(datasets={}), signal={}, quality_filters=[first, wild])
    assert [q['layer'] for q in got['filters']['quality']] == ['nuc', '*']
