"""Merge audit 63 Codex 32 r3 #9 (as 3.2.1 M2 #7 / G5 #14): the insertion list (and the seek) and the lens read the
lens's reads: the duplicate / QC-fail toggles and, with Spanning reads only, the molecules spanning the panel view."""
import pysam
import pytest

from services.signal_evidence import read_filters_for_request

REF = "ACGT" * 300


def _bam(path, reads):
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chr3", "LN": 1200}]}
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for name, start, cigar, seq, flag in reads:
            a = pysam.AlignedSegment()
            a.query_name, a.reference_id, a.reference_start, a.mapping_quality = name, 0, start, 60
            a.cigarstring, a.query_sequence, a.flag = cigar, seq, flag
            a.query_qualities = pysam.qualitystring_to_array("I" * len(seq))
            out.write(a)
    pysam.index(str(path))


@pytest.fixture
def state(tmp_path):
    from state.browser_state import BrowserState
    span = REF[0:500] + "T" * 100 + REF[500:1000]
    short = REF[300:500] + "T" * 100 + REF[500:700]
    _bam(tmp_path / "s.bam", [("a", 0, "500M100I500M", span, 0), ("b", 0, "500M100I500M", span, 0),
                              ("dup", 0, "500M100I500M", span, 0x400), ("qc", 0, "500M100I500M", span, 0x200),
                              ("short", 300, "200M100I200M", short, 0)])
    st = BrowserState(None, None, None, None)
    st.add_dataset("S", str(tmp_path / "s.bam"), label="S")
    return st


def _carriers(payload):
    return payload["clusters"][0]["carriers"] if payload.get("clusters") else 0


@pytest.mark.usefixtures("analyses_with_all_reads")
def test_the_list_follows_the_toggles_and_spanning(state):
    from services.insertion_lens import insertion_clusters_payload
    kw = dict(chrom="chr3", start=100, end=900, dataset_id="S", min_len=50)
    assert _carriers(insertion_clusters_payload(state, **kw)) == 3
    assert _carriers(insertion_clusters_payload(state, include_duplicates=True, include_qcfail=True, **kw)) == 5
    with read_filters_for_request(spanning=True):
        assert _carriers(insertion_clusters_payload(state, view=(100, 900), **kw)) == 2
        assert _carriers(insertion_clusters_payload(state, **kw)) == 3            # no view: nothing judged
    assert _carriers(insertion_clusters_payload(state, hidden_reads=("a",), **kw)) == 2


@pytest.mark.usefixtures("analyses_with_all_reads")
def test_the_lens_follows_spanning_on_the_view(state):
    from services.insertion_lens import insertion_lens_payload
    kw = dict(chrom="chr3", pos=500, dataset_id="S", ref=500, length=100, consensus=False)

    def carriers(p):
        return {r["id"] for r in (p.get("carriers") or [])} if p.get("success") else set()
    both = carriers(insertion_lens_payload(state, **kw))
    assert both == {"a", "b", "short"}, both
    with read_filters_for_request(spanning=True):
        assert carriers(insertion_lens_payload(state, view=(100, 900), **kw)) == {"a", "b"}
    assert carriers(insertion_lens_payload(state, **kw)) == both          # never the Spanning answer from the cache


def test_the_route_takes_the_toggles_and_view(client, tmp_path):
    span = REF[0:500] + "T" * 100 + REF[500:1000]
    _bam(tmp_path / "r.bam", [("a", 0, "500M100I500M", span, 0), ("dup", 0, "500M100I500M", span, 0x400)])
    d = client.post("/api/datasets/add", json={"path": str(tmp_path / "r.bam"), "label": "r"}).json()["dataset"]
    try:
        q = {"chrom": "chr3", "start": 100, "end": 900, "dataset_id": d["id"], "min_len": 50, "min_footprints": -1}
        one = client.get("/api/insertions/clusters", params=q).json()
        two = client.get("/api/insertions/clusters", params={**q, "include_duplicates": "true"}).json()
        assert (_carriers(one), _carriers(two)) == (1, 2)
        wide = client.get("/api/insertions/clusters", params={**q, "spanning": "true", "view_start": 0, "view_end": 1200}).json()
        assert wide["clusters"] == []
    finally:
        client.delete(f"/api/datasets/{d['id']}")
