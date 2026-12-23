"""Merge audit 63 Codex 321 r1 #11: a Variants body's Min footprints is the request's for the SV paths too (the SV
list used the request threshold while the SNP scan used the body's)."""
import pytest

from tests.test_hide_uncalled_paths import CHROM, added, files  # noqa: F401  (fixtures)

pytestmark = pytest.mark.usefixtures("analyses_at_min_footprints_0")


def test_sv_list_takes_the_body_threshold(client, added):  # noqa: F811
    body = dict(dataset_id=added, chrom=CHROM, start=2900, end=3700, min_len=50)
    low = client.post("/api/variants/svs", json=body).json()
    assert low["n_reads"] > 0
    high = client.post("/api/variants/svs", json=dict(body, min_footprints=30))
    assert high.status_code == 200, high.text
    assert high.json()["n_reads"] == 0          # every called read has 2 footprint calls


def test_sv_only_grouping_key_names_its_read_set(client, added):  # noqa: F811
    """Codex 321 r1 #12: SV-only grouping's scan_key carries the identity a SNP scan's does (Hide read here)."""
    view = dict(dataset_id=added, chrom=CHROM, start=2900, end=3700)
    sv = client.post("/api/variants/svs", json=dict(view, min_len=50)).json()["clusters"][0]
    body = dict(view, svs=[{"t": sv["t"], "ref": sv["ref"], "len": sv["len"], "name": "sv"}])
    a = client.post("/api/variants/alleles", json=body)
    assert a.status_code == 200, a.text
    names = sorted(a.json()["assignments"])
    b = client.post("/api/variants/alleles", json=dict(body, hidden_read_ids=names[:1])).json()
    assert names[0] not in b["assignments"]
    assert a.json()["scan_key"] != b["scan_key"]


def test_a_body_threshold_overrides_an_all_reads_query(client, added):  # noqa: F811
    """Codex 321 r2 #10: ?min_footprints=-1 with a body threshold 30: the SV list uses 30, uncalled reads hidden."""
    body = dict(dataset_id=added, chrom=CHROM, start=2900, end=3700, min_len=50, min_footprints=30)
    r = client.post("/api/variants/svs", params={"min_footprints": "-1"}, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["n_reads"] == 0
