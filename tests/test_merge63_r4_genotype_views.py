"""Merge audit 63 Codex 321 r3 #7: Compare's genotype groups read each compared dataset on its own panel view with
Spanning reads only (views per dataset), never one shared view; Spanning off, the request's view."""
from services import variant_genotype as vg
from services.signal_evidence import read_filters_for_request


def _windows(monkeypatch, body):
    seen = {}

    def fake(state, b, ds, refs, policy):
        seen[ds] = (b["start"], b["end"])
        return {"groups": [], "n_reads": 0, "assignments": {}}
    monkeypatch.setattr(vg, "_states_groups", fake)
    import services.variants_endpoint as ve
    monkeypatch.setattr(ve, "alleles_payload", lambda state, b: fake(state, b, b["dataset_id"], None, None))
    monkeypatch.setattr(vg, "_dataset_kind", lambda state, ds: "native")
    vg.genotype_sync(object(), body)
    return seen


def test_each_dataset_is_grouped_on_its_own_view(monkeypatch):
    ref = {"kind": "sv", "chrom": "chr1", "dataset_id": "a", "sv": {"t": "I", "ref": 15000, "len": 400}}
    body = {"chrom": "chr1", "start": 10000, "end": 20000, "datasets": ["a", "b"], "refs": [ref],
            "views": {"a": [14000, 16000], "b": [12000, 18000]}}
    with read_filters_for_request(spanning=True):
        on = _windows(monkeypatch, body)
    assert on == {"a": (14000, 16000), "b": (12000, 18000)}
    assert _windows(monkeypatch, body) == {"a": (10000, 20000), "b": (10000, 20000)}


def test_compare_passes_its_views_to_the_genotype_engine(monkeypatch):
    from services import variant_genotype
    from services import variant_quant as vq
    from services.variant_policy import EvidencePolicy
    sent = {}

    def fake(state, req, graph_table=None):
        sent.update(req)
        return {"datasets": []}
    monkeypatch.setattr(variant_genotype, "genotype_sync", fake)
    body = {"ref": {"chrom": "chr1"}, "views": {"a": [14000, 16000]},
            "genotype": {"refs": [{"kind": "snp"}], "chrom": "chr1", "start": 10000, "end": 20000}}
    vq._genotype(None, body, ["a"], EvidencePolicy(), (10000, 20000), subject=(15000, 15001))
    assert sent["views"] == {"a": [14000, 16000]}


def test_a_dataset_view_away_from_the_variants_is_said_not_raised(tmp_path):
    """Real engine (the SNP/SV fixture): a dataset whose own view does not hold the selected variants is grouped on
    that view: no groups and a note saying so, never an error; its full view groups as before."""
    import variant_golden_builders as vb
    from test_variants_compare import INS
    st = vb.snp_sv_state(tmp_path)
    snp_id = vb.snp_sv_ids()[0]
    pos = int(snp_id.split(":")[0])
    a, b = vb.snp_sv_alleles()[pos]
    refs = [{"kind": "snp", "id": snp_id, "snp": {"id": snp_id, "pos": pos, "kind": "snv", "alleles": [a, b], "alt": b, "length": 1}},
            {"kind": "sv", "id": "I:14000:400", "dataset_id": "snpsv", "sv": dict(INS)}]
    body = {"chrom": "chrSV", "start": 0, "end": 30000, "datasets": ["snpsv"], "refs": refs}
    with read_filters_for_request(spanning=True):
        full = vg.genotype_sync(st, dict(body, views={"snpsv": [0, 30000]}))
        away = vg.genotype_sync(st, dict(body, views={"snpsv": [25000, 26000]}))
    assert full["datasets"][0]["groups"]
    d = away["datasets"][0]
    assert d["groups"] == [] and any("not in this view" in n for n in d["notes"])


def test_compare_without_a_genotype_view_still_groups_on_each_datasets_view(monkeypatch):
    """Codex 321 r4 #3: a headless Compare sending views and genotype refs with no genotype region: the groups are
    judged on each dataset's view (Spanning stays on), never on the subject's window with Spanning off."""
    from services import variant_genotype
    from services import variant_quant as vq
    from services.signal_evidence import request_spanning
    from services.variant_policy import EvidencePolicy
    sent = {}

    def fake(state, req, graph_table=None):
        sent.update(req, judged=request_spanning())
        return {"datasets": []}
    monkeypatch.setattr(variant_genotype, "genotype_sync", fake)
    body = {"ref": {"chrom": "chr1"}, "views": {"a": [14000, 16000]}, "genotype": {"refs": [{"kind": "snp"}]}}
    with read_filters_for_request(spanning=True):
        vq._genotype(None, body, ["a"], EvidencePolicy(), (10000, 20000), subject=(15000, 15001))
    assert sent["views"] == {"a": [14000, 16000]} and sent["judged"] is True


def test_a_dataset_without_a_view_is_not_judged(tmp_path):
    """Codex 321 r4 #3: with a views map, a dataset it gives no view is grouped without Spanning (as measured)."""
    import variant_golden_builders as vb
    from test_variants_compare import INS
    st = vb.snp_sv_state(tmp_path)
    snp_id = vb.snp_sv_ids()[0]
    pos = int(snp_id.split(":")[0])
    a, b = vb.snp_sv_alleles()[pos]
    refs = [{"kind": "snp", "id": snp_id, "snp": {"id": snp_id, "pos": pos, "kind": "snv", "alleles": [a, b], "alt": b, "length": 1}},
            {"kind": "sv", "id": "I:14000:400", "dataset_id": "snpsv", "sv": dict(INS)}]
    body = {"chrom": "chrSV", "start": 0, "end": 30000, "datasets": ["snpsv"], "refs": refs}
    off = vg.genotype_sync(st, body)["datasets"][0]
    with read_filters_for_request(spanning=True):
        wide = vg.genotype_sync(st, body)["datasets"][0]                         # judged on [0, 30000): no read spans
        missing = vg.genotype_sync(st, dict(body, views={"other": [0, 10]}))["datasets"][0]
    assert off["n_reads"] > wide["n_reads"]
    assert missing["n_reads"] == off["n_reads"] and missing["groups"] == off["groups"]
