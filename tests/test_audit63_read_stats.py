"""Audit 63 B-H12: Read Stats lists only reads the read track shows (spanning, Min footprints after quality)."""
import pytest

from audit63_fixtures import CHROM, VIEW, names, state_for, write_bam


@pytest.fixture
def state(tmp_path):
    return state_for(write_bam(tmp_path / 'p.bam'))


def _stats(state, ids, spanning=False, **policy):
    from models.requests import ReadStatsRequest
    from services.read_stats import compute_read_stats
    req = ReadStatsRequest(read_ids_by_dataset={'p': sorted(ids)}, **policy)
    out = compute_read_stats(state, CHROM, VIEW[0], VIEW[1], spanning, req)
    return {r['read_id'] for r in out['per_read']}


def test_a_selected_read_that_does_not_span_is_not_listed_under_spanning_reads_only(state):
    assert names('part') <= _stats(state, names('part') | names('good'), spanning=False)
    got = _stats(state, names('part') | names('good'), spanning=True)
    assert got == names('good')


def test_min_footprints_counts_calls_after_footprint_quality(state):
    # lowq reads have eight calls of quality 10: at quality 200 they have none, so Min footprints 5 hides them.
    ids = names('lowq') | names('good')
    assert _stats(state, ids, min_footprints=5) == ids
    assert _stats(state, ids, min_footprints=5, min_fp_quality=200) == names('good')


def test_a_hidden_record_in_one_library_does_not_hide_the_shown_one_in_another(tmp_path):
    """Codex r2 H8: under Spanning reads only, a partial record of 'r' in library A no longer drops the spanning 'r'
    of library B (the result depended on file order)."""
    from models.domain import Dataset
    from models.requests import ReadStatsRequest
    from services.read_stats import compute_read_stats
    a = write_bam(tmp_path / 'a.bam', only='part', rename={'part_0': 'r'})
    b = write_bam(tmp_path / 'b.bam', only='good', rename={'good_0': 'r'})
    for paths in ([a, b], [b, a]):
        st = state_for(a)
        ds = Dataset('p', paths, 'p', data_type='bam')
        ds.available_layers = {'footprint': True, 'nuc': True}
        st.datasets['p'] = ds
        req = ReadStatsRequest(read_ids_by_dataset={'p': ['r']}, min_footprints=0, hide_uncalled=False)
        out = compute_read_stats(st, CHROM, VIEW[0], VIEW[1], True, req)
        assert [r['read_id'] for r in out['per_read']] == ['r'], paths


def test_min_0_with_footprint_quality_does_not_rebuild_a_dropped_row(state):
    """Codex r2 H8: at Min 0 with quality 200, a read whose calls are all below it has no row on the read track."""
    got = _stats(state, names('lowq') | names('good'), min_footprints=0, min_fp_quality=200)
    assert not names('lowq') & got


def test_a_body_without_the_threshold_takes_the_requests(state):
    """Codex r2 H1/L3: Read Stats with Min footprints only in the query (the Python client's policy) hides the
    reads the read track hides, by membership."""
    from models.requests import ReadStatsRequest
    from services.read_policy import ReadPolicy
    from services.read_stats import compute_read_stats
    ids = names('few') | names('good')
    with ReadPolicy(hide_uncalled=True, min_footprints=5).applied(state):
        out = compute_read_stats(state, CHROM, VIEW[0], VIEW[1], False, ReadStatsRequest(read_ids_by_dataset={'p': sorted(ids)}))
    assert {r['read_id'] for r in out['per_read']} == names('good')
    with ReadPolicy(hide_uncalled=True, min_footprints=0).applied(state):
        out = compute_read_stats(state, CHROM, VIEW[0], VIEW[1], False, ReadStatsRequest(read_ids_by_dataset={'p': sorted(ids)}))
    assert {r['read_id'] for r in out['per_read']} == ids
