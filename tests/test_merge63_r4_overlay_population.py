"""Merge audit 63 Codex 321 r3 #8: the bigBed variant-layer overlay (its SV band replaces the panel's summary) counts the
panel's population: the panel's Hide read, and with Spanning reads only the reads spanning the panel's view."""
import pytest

from test_fiberhmm_variant_layers import CHROM, _fresh_caches, dataset, needs_bigbed, sample  # noqa: F401
from lab_fixtures import _lab, lab  # noqa: F401

pytestmark = [pytest.mark.usefixtures("analyses_with_all_reads")]


def _overlay(client, dataset, **params):  # noqa: F811
    r = client.get("/api/fiberhmm_layers/reads", params={"dataset_id": dataset["id"], "chrom": CHROM,
                                                         "start": 3_000, "end": 7_000, **params})
    assert r.status_code == 200, r.text
    return r.json()


def _support(payload):
    return sum(c["support"] for c in (payload.get("sv_summary") or {}).get("clusters", []))


@needs_bigbed
def test_the_overlay_follows_hide_read_and_spanning(client, dataset):  # noqa: F811
    every = _overlay(client, dataset)
    carriers = sorted(n for n, e in every["reads"].items() if e.get("sv"))
    assert carriers and _support(every) > 0
    hid = _overlay(client, dataset, hidden_reads=f'["{carriers[0]}"]')
    assert carriers[0] not in hid["reads"] and _support(hid) == _support(every) - 1
    wide = _overlay(client, dataset, start=0, end=30_000, spanning="true")
    assert wide["reads"] == {} and _support(wide) == 0      # no read spans the whole 30 kb view
    assert client.get("/api/fiberhmm_layers/reads", params={"dataset_id": dataset["id"], "chrom": CHROM, "start": 0,
                                                            "end": 100, "hidden_reads": "x"}).status_code == 422
