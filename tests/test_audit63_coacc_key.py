"""Audit 63 B-H5: the co-accessibility matrix cache (and its in-flight join) is keyed by the whole read policy."""
from types import SimpleNamespace as NS

import pytest

from services.read_policy import ReadPolicy


@pytest.mark.parametrize('change', [dict(min_fp_quality=200), dict(include_duplicates=True), dict(include_qcfail=True),
                                    dict(min_footprints=0), dict(hide_uncalled=False, min_footprints=0),
                                    dict(signal=(True, False, False, False)), dict(spanning=True)])
def test_one_changed_filter_gives_another_matrix_key(change):
    from services.coaccessibility_endpoint import _coacc_matrix_cache_key
    from services.analysis_query import AnalysisReadQuery
    state = NS(datasets={}, dataset_order=['d'], translate_chrom=str, quality_filters=[])
    scope = NS(query=AnalysisReadQuery(chrom='c', start=0, end=100, dataset_ids=['d']), bin_size=10)

    def key(policy):
        with policy.applied(state):
            return _coacc_matrix_cache_key(state, scope, 'raw', 1, 'accessibility', None)
    assert key(ReadPolicy(**change)) != key(ReadPolicy())
