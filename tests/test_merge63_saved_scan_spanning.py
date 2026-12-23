"""Merge audit 63 Codex 321 r2 #17 (blocking, saved-scan half): a saved scan's states keep only the reads the read
track shows, Spanning reads only included: with the browser's view given (feature_states.states_view) and Spanning
on, a read that does not span the view is hidden (scan/states.hidden_names, restrict_to_shown).

Fixture: two 8 kb reads on chrT [0, 8000)."""
from types import SimpleNamespace

import pysam

from services.feature_states import states_view
from services.scan.states import hidden_names, restrict_to_shown
from services.signal_evidence import read_filters_for_request
from test_audit63_max_gap_and_lift_count import FIXTURE, _policy


def _state():
    return SimpleNamespace(datasets={"d": SimpleNamespace(paths=[FIXTURE], data_type="bam")})


def test_spanning_view_hides_reads_that_do_not_span_it():
    with pysam.AlignmentFile(FIXTURE) as bam:
        names = {r.query_name for r in bam.fetch()}
    st, pol = _state(), _policy()
    with read_filters_for_request(spanning=True):
        with states_view({"chrom": "chrT", "start": 100, "end": 7000}):
            assert hidden_names(st, "d", "chrT", 0, 8000, pol) == set()
        with states_view({"chrom": "T", "start": 0, "end": 9000}):     # (chromosome aliases match)
            assert hidden_names(st, "d", "chrT", 0, 8000, pol) == names
            found = {("d", n): "1" for n in names}
            assert restrict_to_shown(st, found, "chrT", 0, 8000) == {}
        assert hidden_names(st, "d", "chrT", 0, 8000, pol) == set()          # no view: nothing to span
    with states_view({"chrom": "chrT", "start": 0, "end": 9000}):
        assert hidden_names(st, "d", "chrT", 0, 8000, pol) == set()          # Spanning off
