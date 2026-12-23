"""Merge audit 63 Codex 321 r3 #4, #5, #6 (BrowserClient parity): with Spanning reads only, each dataset is judged on its
own published panel view (variants_state.dataset_views, as datasetPanelView): Compare's views per dataset, lifted
carrier requests and the lifted lens's frozen inspection; the native insertion lens also sends Hide read."""
from test_variants_compare import Recorder as QRecorder
from test_variants_parity import Recorder as LRecorder

VIEWS = {"sv": {"chrom": "chrSV", "start": 14000, "end": 16000}, "sv2": {"chrom": "chrSV", "start": 11000, "end": 19000},
         "ins": {"chrom": "chrT", "start": 14000, "end": 16000}}


class Q(QRecorder):
    def _browser_variants_state(self):
        return {"dataset_views": VIEWS}

    def _variants_region(self, region):
        return ("chrSV", 0, 30000)

    def _browser_pool(self, ds, kind):
        return (None, [])


def test_compare_sends_each_datasets_own_view():
    c = Q()
    c.quantify_variant({"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"}, datasets=["sv", "sv2"])
    assert c.calls[-1][1]["views"] == {"sv": [14000, 16000], "sv2": [11000, 19000]}


class L(LRecorder):
    def get_browser_settings(self):
        return {"spanning_only": True}

    def _browser_variants_state(self):
        return {"dataset_views": VIEWS}

    def _browser_hidden_reads(self, datasets):
        return {d: ["c1"] for d in datasets}


def test_the_native_lens_sends_its_datasets_view_and_hide_read():
    import json
    c = L()
    c.insertion_lens({"chrom": "chrT", "pos": 15000, "dataset": "ins"})
    p = c.sent("GET", "/api/insertions/lens")[-1]
    assert (p["view_start"], p["view_end"]) == (14000, 16000)
    assert json.loads(p["hidden_reads"]) == ["c1"]


def test_the_lifted_lens_freezes_its_cohort_on_the_view():
    c = L()
    c.insertion_lens({"kind": "var-diff", "dataset": "ins", "chrom": "chrT",
                      "target": {"target_id": "t", "target_type": "geometry", "chrom": "chrT", "ref_start": 15000,
                                 "ref_end": 15000, "alt_bp": 100}})
    assert c.sent("POST", "/api/differences/inspect")[-1]["view"] == [14000, 16000]


def test_lifted_carrier_status_sends_the_datasets_view():
    c = L()
    c.carrier_status({"kind": "var-diff", "dataset": "ins", "chrom": "chrT",
                      "target": {"target_id": "t", "target_type": "geometry", "chrom": "chrT", "ref_start": 15000,
                                 "ref_end": 15000, "alt_bp": 100}})
    assert c.sent("POST", "/api/variants/carriers")[-1]["view"] == [14000, 16000]


def test_find_variants_leaves_out_a_dataset_shown_on_another_view():
    """Codex 321 r3 #11 / r4 #1 #2 #6: with Spanning on, pooled Find from the browser's region reads only the datasets
    shown on that region (one population per row); one shown elsewhere is left out and named."""
    c = L()
    c._variants_region = lambda region: ("chrSV", 14000, 16000) if region is None else region
    out = c.find_variants(kinds="svs", datasets=["sv", "sv2"], as_dataframe=False)
    body = c.sent("POST", "/api/variants/find")[-1]
    assert body["datasets"] == ["sv"] and "views" not in body
    assert out["other_view"] == ["sv2"]
    c.find_variants(("chrSV", 0, 30000), kinds="svs", datasets=["sv", "sv2"], as_dataframe=False)
    assert c.sent("POST", "/api/variants/find")[-1]["datasets"] == ["sv", "sv2"]   # an explicit region: every dataset
