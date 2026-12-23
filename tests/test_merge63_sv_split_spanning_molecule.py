"""Merge audit 63 Codex 321 r1 #13: Spanning reads only in an SV split judges each molecule by its own eligible
primary per source file: a spanning duplicate in file A never makes file B's non-spanning primary of the same QNAME
eligible."""
from services import sv_endpoint


def test_a_duplicate_in_another_file_does_not_make_a_read_span(monkeypatch):
    base = dict(sv=[], qcfail=False, uncalled=False, fp_calls=9, fp_quals=None, supplementary=False, file_chrom="chrQ")
    entries = [
        dict(base, id="q", _key=("A.bam", 0), reference_start=0, reference_end=5000, duplicate=True),
        dict(base, id="q", _key=("B.bam", 0), reference_start=1500, reference_end=2500, duplicate=False),
        dict(base, id="s", _key=("B.bam", 1), reference_start=0, reference_end=5000, duplicate=False),
    ]
    seen = []
    monkeypatch.setattr(sv_endpoint, "scan_view", lambda *a, **k: entries)
    monkeypatch.setattr("services.query_params.resolve_dataset_id", lambda state, d: d)

    def classify(items, **kw):
        seen.extend(c for c, _ in items)
        return {}
    monkeypatch.setattr(sv_endpoint, "classify_compact", classify)
    sv_endpoint.sv_split_payload(object(), dataset_id="d", chrom="chrQ", start=1000, end=4000, t="D", ref=2000, length=100,
                                 include_duplicates=False, hide_uncalled=False, spanning=(1000, 4000))
    assert sorted((c["_key"][0], c["id"]) for c in seen) == [("B.bam", "s")]
