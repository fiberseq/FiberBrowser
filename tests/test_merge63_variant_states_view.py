"""Merge audit 63 Codex 321 r1 #8: native SNP / SV states judge Spanning reads only on the hub's displayed view
(feature_states.states_view, which selection, Combinations, Differential and association set) when no request scope
gives one; Genotype's own request view still wins."""
from __future__ import annotations


def test_the_hub_view_reaches_native_variant_states():
    from services.feature_states import states_view
    from services.variant_states import _displayed_view, request_scope
    assert _displayed_view("chr1") is None
    with states_view({"chrom": "chr1", "start": 100, "end": 900}):
        assert _displayed_view("chr1") == (100, 900)
        assert _displayed_view("1") == (100, 900)          # an aliased chromosome
        assert _displayed_view("chr2") is None
        with request_scope(view=(200, 300)):
            assert _displayed_view("chr1") == (200, 300)   # Genotype's own view wins
