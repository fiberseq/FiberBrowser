"""Merge audit 63 Codex 321 r1 #1: FiberHMM bigBed variant layers (var / sv) leave out the reads the compact bigBed
loader rejects for a terminal gap over Max gap (its own decision over the sample's call layers), and the scan key
changes with Max gap. (fiberhmm-extract's single-file rows are their blocks' hull, so a real rejection needs a merged
molecule; the loader's decision is stubbed here to name r00.)"""
from __future__ import annotations

import pytest

from test_fiberhmm_variant_layers import CHROM, _fresh_caches, needs_bigbed, read_set_dataset  # noqa: F401

asked = []


@pytest.fixture
def stub(monkeypatch):
    from services import read_route_helpers as rh

    def fake(paths, chrom, start, end, terminal_gap_rule=None, terminal_gap_rejected_out=None, **_k):
        asked.append(terminal_gap_rule)
        if terminal_gap_rule and terminal_gap_rule < 1_000 and terminal_gap_rejected_out is not None:
            terminal_gap_rejected_out.add("r00")
        return []
    monkeypatch.setattr(rh, "build_direct_bigbed_reads", fake)


def _post(client, url, ds, gap, **body):
    r = client.post(url, params={"max_terminal_gap": gap},
                    json={"dataset_id": ds["id"], "chrom": CHROM, "start": 2_000, "end": 8_000, "min_depth": 1, **body})
    assert r.status_code == 200, r.text
    return r.json()


@needs_bigbed
def test_variant_layers_leave_out_the_loaders_gap_rejected_reads(client, read_set_dataset, stub):
    keys = set()
    for gap, shown in ((0, True), (500, False), (2_000, True)):
        groups = _post(client, "/api/variants/alleles", read_set_dataset, gap, snps=["5000:snv:A/G"])
        assert ("r00" in groups["assignments"]) is shown
        snps = _post(client, "/api/variants/snps", read_set_dataset, gap)
        assert snps["n_reads"] == (20 if shown else 19)
        keys.add(snps["scan_key"])
        svs = _post(client, "/api/variants/svs", read_set_dataset, gap, min_len=50)
        deletion = next(c for c in svs["clusters"] if c["t"] == "D" and c["ref"] == 6_000 and c["len"] == 500)
        assert deletion["support"] == (11 if shown else 10)
    assert len(keys) == 3 and 0 not in asked      # Max gap off: the loader is not asked


def test_outside_a_request_nothing_is_left_out():
    from services.fiberhmm_variant_layers import gap_rejected_read_ids
    assert gap_rejected_read_ids(object(), CHROM, 0, 10) == frozenset()


def test_layer_scan_key_names_signal_filters_and_footprint_quality():
    """Codex 321 r2 #11: the layer scan key differs across signal filters and Min footprint quality."""
    from services import fiberhmm_variant_layers as fvl
    from services.signal_evidence import read_filters_for_request, signal_filters_for_request

    class D:
        id = "L"
        companion_layers = {}
    params = {"min_maf": 0.1, "min_depth": 20, "both_strands": True, "min_bq": 20}
    base = fvl._scan_key(D(), "chr1", 0, 10, params)
    with read_filters_for_request(min_fp_quality=30):
        assert fvl._scan_key(D(), "chr1", 0, 10, params) != base
    with signal_filters_for_request({"requireDetectable": True}):
        assert fvl._scan_key(D(), "chr1", 0, 10, params) != base


def test_gap_rejections_judge_duplicate_and_qcfail_rows_too(monkeypatch):
    """Codex 321 r2 #1: a shown duplicate with a long terminal gap is rejected too (eligibility is the row filters')."""
    from services import fiberhmm_variant_layers as fvl
    from services import read_route_helpers as rh
    seen = {}

    def fake(paths, chrom, start, end, **k):
        seen.update(k)
        return []
    monkeypatch.setattr(rh, "build_direct_bigbed_reads", fake)
    monkeypatch.setattr(fvl, "_call_layer_paths", lambda d: ["/x.bb"])
    monkeypatch.setattr(fvl, "_lift_of", lambda d: None)
    fvl.gap_rejected_read_ids(object(), "chr1", 0, 10, rule=500)
    assert seen["include_duplicates"] is True and seen["include_qcfail"] is True


@needs_bigbed
def test_signal_filters_hide_the_layers_reads_as_the_read_track(client, read_set_dataset):
    """Codex 321 r2 #1 (signal part): with Require detectable signal on, the read track shows none of a bigBed sample's
    reads (its rows carry no signal evidence); the variant layers count none either."""
    import json
    body = {"dataset_id": read_set_dataset["id"], "chrom": CHROM, "start": 2_000, "end": 8_000, "min_depth": 1}
    off = client.post("/api/variants/snps", json=body).json()
    assert off["n_reads"] > 0
    on = client.post("/api/variants/snps", params={"signal_filters": json.dumps({"requireDetectable": True})}, json=body)
    assert on.status_code == 200, on.text
    assert on.json()["n_reads"] == 0
    groups = client.post("/api/variants/alleles", params={"signal_filters": json.dumps({"requireDetectable": True})},
                         json={**body, "snps": ["5000:snv:A/G"]}).json()
    assert groups.get("assignments", {}) == {}
