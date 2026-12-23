"""Merge audit 63 Codex 321 r2 #5 (blocking): lifted carriers follow Spanning reads only on the displayed view, as the
lifted read track: a lifted read that covers the difference but not the whole view is not counted, and the view is in
the carrier cache key. On the synthetic live-lift fixture, its 6 kb reads span a view inside them and none spans a
view wider than they are."""
import pytest

from services import variant_carriers as vc
from services.signal_evidence import read_filters_for_request
from test_variants_carriers import GOLDEN, _fresh_cache, lifted  # noqa: F401 - fixtures


def _names(out):
    return sorted({r["read"] for r in out["reads"]})


def test_lifted_carriers_judge_spanning_on_the_view(lifted):
    state, _ds = lifted
    req = GOLDEN["lift_synthetic"]["insertion"]["request"]
    body = dict(source="lifted", dataset_id="lift", hide_uncalled=False, **req)
    every = vc.carriers_sync(state, body)
    assert _names(every)
    pos = int(req["pos"])
    with read_filters_for_request(spanning=True):
        narrow = vc.carriers_sync(state, dict(body, view=[pos - 10, pos + 10]))   # [6000, 6020)
        wide = vc.carriers_sync(state, dict(body, view=[0, pos + 100_000]))
    # ("partial" ends at 6010, inside the view [6000, 6020): not a read of it; the 6 kb reads span it)
    assert "partial" in _names(every) and _names(narrow) == [n for n in _names(every) if n != "partial"]
    assert _names(wide) == []
    off = vc.carriers_sync(state, dict(body, view=[0, pos + 100_000]))      # Spanning off: the view judges nothing
    assert _names(off) == _names(every)


def test_hub_lifted_states_read_the_displayed_view(lifted):
    """The hub-state adapter (variant_states.lifted_states) asks the façade with the hub's displayed view."""
    from services.feature_states import states_view
    from services.variant_policy import EvidencePolicy
    from services.variant_states import lifted_states
    from services.signal_evidence import hide_uncalled_for_request
    state, _ds = lifted
    req = GOLDEN["lift_synthetic"]["insertion"]["request"]
    pos = int(req["pos"])
    with hide_uncalled_for_request(False):
        every = lifted_states(state, "lift", req["chrom"], pos, pos, EvidencePolicy())
        with read_filters_for_request(spanning=True), states_view({"chrom": req["chrom"], "start": 0, "end": pos + 100_000}):
            wide = lifted_states(state, "lift", req["chrom"], pos, pos, EvidencePolicy())
    assert every and wide == {}


def test_an_unjudged_spanning_view_is_refused_never_counted_or_cached(lifted, monkeypatch):
    """Codex 321 r3 #1: a Spanning view the lift refuses leaves the inspection unjudged: the façade refuses (no
    count, nothing cached); the same view judged later counts as usual."""
    from services.lift import reads as lift_reads
    from services.lift.live_lift import LiftRefused
    state, _ds = lifted
    req = GOLDEN["lift_synthetic"]["insertion"]["request"]
    body = dict(source="lifted", dataset_id="lift", hide_uncalled=False, **req)
    pos = int(req["pos"])
    view = dict(body, view=[pos - 10, pos + 10])
    real = lift_reads.displayed_lifted_rows

    def refuse(*a, **k):
        raise LiftRefused("too wide")
    monkeypatch.setattr(lift_reads, "displayed_lifted_rows", refuse)
    with read_filters_for_request(spanning=True):
        with pytest.raises(vc.CarrierFacadeError):
            vc.carriers_sync(state, view)
        monkeypatch.setattr(lift_reads, "displayed_lifted_rows", real)
        judged = vc.carriers_sync(state, view)
    assert _names(judged) and "partial" not in _names(judged)
