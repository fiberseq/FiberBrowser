"""Merge audit 63 Codex 32 r3 #3, #4, #10 (3.2's Variants paths, as 3.2.1 fixed them in G4 #3, G5 #14, G5 #15, M1 #10):
- #3 the SNP scan, allele grouping and SV list leave out the reads hidden with Hide read (body hidden_read_ids), and
  their keys name them;
- #4 bigBed variant layers follow Min footprints' threshold and Spanning per row, and their scan key holds the read
  set (threshold, Spanning, subset, hidden);
- #10 the BAM SV list follows Spanning reads only on the displayed view."""
import pytest

from tests.test_hide_uncalled_paths import CHROM, added, files  # noqa: F401  (fixtures)

pytestmark = pytest.mark.usefixtures("analyses_at_min_footprints_0")

VIEW = dict(chrom=CHROM, start=2900, end=3700)


def _names(client, added, **extra):
    view = dict(VIEW, dataset_id=added)
    sv = client.post("/api/variants/svs", json=dict(view, min_len=50)).json()["clusters"][0]
    body = dict(view, svs=[{"t": sv["t"], "ref": sv["ref"], "len": sv["len"], "name": "sv"}], **extra)
    r = client.post("/api/variants/alleles", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_hidden_reads_leave_grouping_and_the_sv_list(client, added):  # noqa: F811
    every = _names(client, added)
    names = sorted(every["assignments"])
    assert len(names) > 1
    hid = _names(client, added, hidden_read_ids=[names[0]])
    assert names[0] not in hid["assignments"] and set(hid["assignments"]) == set(names[1:])
    assert hid["scan_key"] != every["scan_key"]
    body = dict(VIEW, dataset_id=added, min_len=50)
    n = client.post("/api/variants/svs", json=body).json()["n_reads"]
    assert client.post("/api/variants/svs", json=dict(body, hidden_read_ids=[names[0]])).json()["n_reads"] == n - 1
    bad = client.post("/api/variants/svs", json=dict(body, hidden_read_ids="x"))
    assert bad.status_code >= 400


def test_the_sv_list_follows_spanning_on_its_view(client, added):  # noqa: F811
    body = dict(VIEW, dataset_id=added, min_len=50)
    n = client.post("/api/variants/svs", json=body).json()["n_reads"]
    assert n > 0
    wide = dict(body, view=[0, 10_000_000])
    assert client.post("/api/variants/svs", json=wide).json()["n_reads"] == n                     # Spanning off
    assert client.post("/api/variants/svs", params={"spanning": "true"}, json=wide).json()["n_reads"] == 0


ROWS = [(0, 60, "r\t0\t+\t0\t60\t0\t2\t5,5\t0,30"), (40, 100, "r\t0\t+\t40\t100\t0\t2\t5,5\t0,30"),
        (0, 100, "w\t0\t+\t0\t100\t0\t3\t5,5,5\t0,30,60"), (10, 90, "s\t0\t+\t10\t90\t0\t8\t5,5,5,5,5,5,5,5\t0,9,18,27,36,45,54,63")]


def _layers(monkeypatch):
    import types
    import services.fiberhmm_variant_layers as fvl
    monkeypatch.setattr(fvl, "_entries", lambda path, chrom, a, b: (chrom, ROWS))
    monkeypatch.setattr(fvl, "_lift_of", lambda ds: None)
    monkeypatch.setattr(fvl, "gap_rejected_read_ids", lambda *a, **k: frozenset())
    return fvl, types.SimpleNamespace(id="d", companion_layers={"footprint": ["fp.bb"]}, layer_type="footprint", paths=[])


def test_layer_reads_follow_min_footprints_spanning_and_hide_read(monkeypatch):
    from services.signal_evidence import read_filters_for_request
    fvl, ds = _layers(monkeypatch)
    every = fvl._visible(ds, "chrT", 0, 100, {"min_footprints": 0}, view=True)
    assert all(every(n) for n in "rws")
    three = fvl._visible(ds, "chrT", 0, 100, {"min_footprints": 3}, view=True)
    assert (three("r"), three("w"), three("s")) == (False, True, True)       # (per row: r's 2+2 never summed)
    with read_filters_for_request(spanning=True):
        span = fvl._visible(ds, "chrT", 0, 100, {"min_footprints": 0}, view=True)
        assert (span("r"), span("w"), span("s")) == (False, True, False)
    hid = fvl._visible(ds, "chrT", 0, 100, {"min_footprints": 0, "hidden_read_ids": ["w"]}, view=True)
    assert (hid("w"), hid("s")) == (False, True)


def test_layer_scan_keys_name_the_read_set(monkeypatch):
    from services.signal_evidence import read_filters_for_request
    fvl, ds = _layers(monkeypatch)
    monkeypatch.setattr(fvl, "layer_paths", lambda d, layer: [])
    p = {"min_maf": 0.1, "min_depth": 2}
    keys = {fvl._scan_key(ds, "chrT", 0, 100, dict(p, min_footprints=0)),
            fvl._scan_key(ds, "chrT", 0, 100, dict(p, min_footprints=5)),
            fvl._scan_key(ds, "chrT", 0, 100, dict(p, min_footprints=0), frozenset({"r"})),
            fvl._scan_key(ds, "chrT", 0, 100, dict(p, min_footprints=0), None, frozenset({"w"}))}
    with read_filters_for_request(spanning=True):
        keys.add(fvl._scan_key(ds, "chrT", 0, 100, dict(p, min_footprints=0)))
    assert len(keys) == 5
