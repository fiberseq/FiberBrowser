"""Merge audit 63 Codex 321 r2 #4 (its repro): workspace.inspect on the two-read fixture with a 100 bp reference / 75 bp
alternate replacement. The read track shows both reads at Max gap 500 and 0 and none at 200; the frozen calls hold
exactly those molecules, and their data revision names the Max gap they were made under."""
import pytest

from services.differences.workspace import inspect
from services.signal_evidence import max_terminal_gap_for_request
from test_merge63_max_gap_32 import GAPS, _state

TARGET = dict(target_id="replacement", revision=1, target_type="geometry", chrom="chrT",
              ref_start=3300, ref_end=3400, alt_bp=75)


def _inspect(st, ds, gap):
    with max_terminal_gap_for_request(gap):
        return inspect(st, st.datasets[ds], chrom="chrT", start=3000, end=3700, target=dict(TARGET))


@pytest.mark.parametrize("gap, n", GAPS)
def test_replacement_calls_hold_the_reads_the_track_shows(tmp_path, gap, n):
    st, ds = _state(tmp_path)
    assert len(_inspect(st, ds, gap)["targets"][0]["calls_by_molecule"]) == n


def test_frozen_calls_name_their_max_gap(tmp_path):
    st, ds = _state(tmp_path)
    revisions = {_inspect(st, ds, gap)["scope"]["data_revision"] for gap, _n in GAPS}
    assert len(revisions) == 3
