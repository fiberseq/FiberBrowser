"""Merge audit 63 Codex 32 r3 #5 (M2 half): with Spanning reads only, M2's decoded molecules are the records spanning
the browser's view (the run's states_view), as the read track and the state paths keep them."""
from types import SimpleNamespace as NS

import pysam

from services.feature_states import states_view
from services.signal_evidence import read_filters_for_request


def _bam(path):
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chrS", "LN": 20_000}]}
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for name, start, n in (("wide", 1000, 9000), ("narrow", 3000, 3000)):
            a = pysam.AlignedSegment()
            a.query_name, a.reference_id, a.reference_start, a.mapping_quality = name, 0, start, 60
            a.cigarstring, a.query_sequence = f"{n}M", "A" * n
            out.write(a)
    pysam.index(str(path))
    return str(path)


def test_m2_decodes_only_records_spanning_the_view(tmp_path, monkeypatch):
    from services.hub import assoc_inputs as ai
    import services.nuc.inputs as ni
    import fiberhmm.nuc.records as rec
    path = _bam(tmp_path / "m.bam")
    state = NS(datasets={"d": NS(id="d", data_type="bam", paths=[path], label="d")}, chrom_aliases={})
    monkeypatch.setattr(ni, "nuc_source", lambda st, ds: NS(paths=[path], browser_id=ds))
    monkeypatch.setattr(ni, "browser_read_policy", lambda st, **k: {"filters": {}})
    monkeypatch.setattr(ni, "iter_policy_records", lambda bam, name, a, b, f: ((r, "", 0) for r in bam.fetch(name, a, b)))
    monkeypatch.setattr(ai, "calibration_for", lambda *a, **k: None)
    monkeypatch.setattr(ai, "canon_chrom", lambda st, c: c)
    monkeypatch.setattr(rec, "DecodeContext", lambda header, params: None)
    monkeypatch.setattr(rec, "decode_record", lambda read, ctx: (NS(name=read.query_name, ref_start=read.reference_start,
                                                                     meta={}, chrom=None), None))

    def names():
        return sorted(m.name for m in ai.decoded_molecules(state, ["d"], [("chrS", 0, 12_000)])["d"][0])
    view = dict(chrom="chrS", start=2000, end=9500)
    assert names() == ["narrow", "wide"]
    with states_view(view):
        assert names() == ["narrow", "wide"]                     # Spanning off: every read
        with read_filters_for_request(spanning=True):
            assert names() == ["wide"]
