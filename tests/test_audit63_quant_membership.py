"""Audit 63 B-H9: the headless Quantify twin's fresh reads follow each panel's Hide read, as compactReads does."""
from services.meta_locus_numbers import _panel_hidden, _shown_by_some_panel

READS = [{"id": "a"}, {"id": "b"}]


def test_hidden_in_its_only_panel_goes():
    fe = {"excludedReadIds": {"A": ["a"]}}
    hidden = _panel_hidden(fe, [{"key": "A", "datasetId": "D"}])
    assert [r["id"] for r in _shown_by_some_panel(READS, hidden["D"])] == ["b"]


def test_hidden_in_one_of_two_panels_stays():
    fe = {"excludedReadIds": {"A": ["a"]}}
    hidden = _panel_hidden(fe, [{"key": "A", "datasetId": "D"}, {"key": "B", "datasetId": "D"}])
    assert [r["id"] for r in _shown_by_some_panel(READS, hidden["D"])] == ["a", "b"]


def test_analysis_id_matches_too():
    reads = [{"id": "x", "analysis_id": "rec:1"}, {"id": "y"}]
    assert [r["id"] for r in _shown_by_some_panel(reads, [{"rec:1"}])] == ["y"]


def test_strand_and_read_filter_panels_are_sampled_with_their_own_membership(monkeypatch):
    """Audit 63 B-H9 (strand and subset): a CT panel and a panel with a saved read filter are each sampled with their
    own membership (strand, filter_ids before the seeded sample), their hidden reads out; the dataset is the union,
    as compactReads (sources.ts) builds it."""
    import services.read_endpoint as re_
    from services import meta_locus_numbers as mln
    seen = []

    def payload(st, **kw):
        seen.append(kw)
        if kw.get("strand") == "CT":
            return {"reads": [{"id": "ct1"}, {"id": "ct2"}]}
        if kw.get("filter_ids"):
            return {"reads": [{"id": i} for i in kw["filter_ids"].split(",")] + [{"id": "stray"}]}
        return {"reads": [{"id": "any"}]}
    monkeypatch.setattr(re_, "compact_reads_payload_for_request", payload)
    fe = {"filteredReadIds": {"B": ["f1", "f2"]}, "excludedReadIds": {"A": ["ct2"]}}
    panels = [{"key": "A", "datasetId": "D", "strand": "CT"}, {"key": "B", "datasetId": "D"}]
    out = mln._fresh_reads(object(), {"chrom": "chr1", "start": 0, "end": 100}, ["D"], ["nuc"], False, 10, 1, None,
                           _panel_hidden(fe, panels))
    assert sorted(r["id"] for r in out[0][1]) == ["ct1", "f1", "f2"]
    assert any(kw.get("strand") == "CT" for kw in seen) and any(kw.get("filter_ids") == "f1,f2" for kw in seen)
    # unrestricted panels: one request, as before
    seen.clear()
    mln._fresh_reads(object(), {"chrom": "chr1", "start": 0, "end": 100}, ["D"], ["nuc"], False, 10, 1, None,
                     _panel_hidden({}, [{"key": "C", "datasetId": "D"}]))
    assert len(seen) == 1 and "strand" not in seen[0] and "filter_ids" not in seen[0]


def test_the_seeded_order_is_the_browser_twins():
    from services.meta_locus_numbers import _seeded_rank
    assert (_seeded_rank(7, "a"), _seeded_rank(7, "read/1"), _seeded_rank(42, "m64011_190830_220126/1/ccs")) == \
        (1899170701, 1283492670, 1888228458)


def test_hidden_reads_and_a_saved_filter_come_before_the_cap(monkeypatch):
    """Codex r8 H3: hidden reads are asked for on top of the cap and a saved filter is taken whole, then one seeded
    cap (sources.ts compactReads, the same)."""
    import services.read_endpoint as re_
    from services import meta_locus_numbers as mln
    allr = [{"id": f"r{i}"} for i in range(30)]
    seen = []

    def payload(st, **kw):
        seen.append(kw)
        if kw.get("filter_ids"):
            want = kw["filter_ids"].split(",")
            return {"reads": [r for r in allr if r["id"] in want]}
        return {"reads": allr[:int(kw["max_reads"]) or 30]}
    monkeypatch.setattr(re_, "compact_reads_payload_for_request", payload)
    view = {"chrom": "chr1", "start": 0, "end": 100}
    hidden = _panel_hidden({"excludedReadIds": {"A": [f"r{i}" for i in range(5)]}}, [{"key": "A", "datasetId": "D"}])
    got = [r["id"] for r in mln._fresh_reads(object(), view, ["D"], ["nuc"], False, 5, 3, None, hidden)[0][1]]
    assert len(got) == 5 and not set(got) & {f"r{i}" for i in range(5)} and seen[-1]["max_reads"] == 10
    twelve = [f"r{i}" for i in range(10, 22)]
    scoped = _panel_hidden({"filteredReadIds": {"A": twelve}}, [{"key": "A", "datasetId": "D"}])
    got = [r["id"] for r in mln._fresh_reads(object(), view, ["D"], ["nuc"], False, 5, 3, None, scoped)[0][1]]
    assert seen[-1]["max_reads"] == 0 and len(got) == 5 and set(got) <= set(twelve)


def test_a_frozen_split_panel_is_its_saved_reads_within_its_filter():
    """Codex r8 H2: a split panel's saved subset (frontend.splitPanelReads) is its membership, within its filter."""
    fe = {"splitPanelReads": {"A": ["c1", "c2", "c3"]}, "filteredReadIds": {"A": ["c2", "c3", "z"]}}
    got = _panel_hidden(fe, [{"key": "A", "datasetId": "D"}, {"key": "B", "datasetId": "D"}])["D"]
    assert got[0]["filter"] == {"c2", "c3"} and got[1]["filter"] is None
    assert _panel_hidden({"splitPanelReads": {"A": ["c1"]}}, [{"key": "A", "datasetId": "D"}])["D"][0]["filter"] == {"c1"}


def test_a_split_panel_away_with_show_all_reads_here_takes_its_read_filter_alone():
    """Codex r9 H4: away from the split's locus with "Show all reads here" on, the read track draws every read under
    the panel's read filter; at the locus (or without the switch) the split's reads."""
    from services.figure.tracks.reads import panel_read_filter
    fe = {"splitPanelReads": {"A": ["c1"]}, "panels": [{"stateKey": "A", "datasetId": "D", "readSubset": {
        "locus": {"chrom": "chrT", "start": 2000, "end": 3000}, "showAllAway": True, "rule": {}}}]}
    assert panel_read_filter(fe, "A", ("chrT", 2500, 2600)) == {"c1"}
    assert panel_read_filter(fe, "A", ("chrT", 9000, 9100)) is None
    fe["panels"][0]["readSubset"]["showAllAway"] = False
    assert panel_read_filter(fe, "A", ("chrT", 9000, 9100)) == {"c1"}
