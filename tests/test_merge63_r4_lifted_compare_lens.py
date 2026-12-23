"""Merge audit 63 Codex 321 r3 #13: lifted Compare's lens freezes its cohort on the dataset's view (Spanning reads
only), so the reference reads it samples are spanning ones, never sampled before Spanning drops them."""
import pytest

from services import variant_quant as vq
from services.differences import workspace
from services.variant_policy import EvidencePolicy


def test_the_lifted_lens_inspects_on_the_view(monkeypatch):
    seen = {}

    def inspect(state, dataset, **kw):
        seen.update(kw)
        return {"status": "stop", "reason": "seen"}
    monkeypatch.setattr(workspace, "inspect", inspect)
    with pytest.raises(vq.QuantError):
        vq._lifted_lens(None, None, "chr1", {"ref_start": 100, "ref_end": 100}, {"max_reference": 10, "flank": 0, "junction": 0, "margin": 0}, EvidencePolicy(),
                        view=(50, 150))
    assert seen["view"] == (50, 150)
