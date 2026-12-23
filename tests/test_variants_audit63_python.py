"""Audit 63 track D, the Python group: D-8 (one effective read-filter snapshot for every Variants request of a call,
tested through the public methods), D-21 (Find's cell choice shared with the UI), D-24 (headless split refusal /
acknowledgement) and D-25 (an unresolved replacement selection)."""
from __future__ import annotations

import json
from urllib.parse import parse_qs

import pytest

import snp_fixtures as sf
from browser_client import BrowserClient
from test_variants_parity import FIND_REPLY, Recorder2  # noqa: F401  (Recorder2: the 3.2.1 recording client)


def _q(path: str) -> dict:
    return {k: v[-1] for k, v in parse_qs(path.partition("?")[2]).items()}


FILTER_KEYS = set(BrowserClient.VARIANT_READ_FILTER_KEYS)


def _filters(path: str) -> dict:
    return {k: v for k, v in _q(path).items() if k in FILTER_KEYS}


BROWSER_QUERY = {"min_footprints": "10", "min_fp_quality": "150", "spanning": "true",
                 "signal_filters": json.dumps({"requireDetectable": True})}


def _posts(c, prefix):
    return [p for m, p, *_ in c.calls if m == "POST" and p.partition("?")[0] == prefix]


# ── D-8: one read snapshot ───────────────────────────────────────────────────────────────────────────────────────


def test_scan_and_find_carry_the_browsers_read_filters_identically():
    """Browser Min footprints 10, footprint quality 150, Spanning, Require detectable: the scan Find runs first and the
    merge carry exactly the same read filters (they were dropped from the scan, and the merge had only some)."""
    c = Recorder2(snapshot={"variants_state": {"read_query": BROWSER_QUERY}})
    c.find_variants(("chrT", 1, 9), datasets=["ins"])
    [scan] = _posts(c, "/api/variants/snps")
    [find] = _posts(c, "/api/variants/find")
    assert _filters(scan) == _filters(find) == BROWSER_QUERY
    # the direct public scan is the same scan
    c.scan_snps("ins", ("chrT", 1, 9))
    assert _filters(_posts(c, "/api/variants/snps")[-1]) == BROWSER_QUERY


def test_the_clients_read_policy_and_the_call_override_the_browser_in_one_snapshot():
    c = Recorder2(snapshot={"variants_state": {"read_query": BROWSER_QUERY}})
    c.set_read_policy(min_fp_quality=0, hide_uncalled=False, include_duplicates=True)
    c.find_variants(("chrT", 1, 9), datasets=["ins"])
    scan, find = _posts(c, "/api/variants/snps")[-1], _posts(c, "/api/variants/find")[-1]
    # hide_uncalled=False over the browser's Min footprints 10 is "All reads, including uncalled": -1 for every request
    # (Codex m2 #1: not 10 for the SNP scan and every read for SV evidence)
    want = {"min_footprints": "-1", "spanning": "true", "signal_filters": BROWSER_QUERY["signal_filters"],
            "hide_uncalled": "false", "include_duplicates": "true"}
    assert _filters(scan) == _filters(find) == want
    assert c.sent("POST", "/api/variants/snps")[-1]["include_duplicates"] is True
    assert "hide_uncalled" not in c.sent("POST", "/api/variants/snps")[-1]   # one place: the URL
    # a call's own read filters win; -1 ("All reads, including uncalled") is kept and shows uncalled reads
    c.find_variants(("chrT", 1, 9), datasets=["ins"], read_filters={"min_footprints": -1, "spanning": False})
    scan, find = _posts(c, "/api/variants/snps")[-1], _posts(c, "/api/variants/find")[-1]
    assert _filters(scan) == _filters(find)
    assert _filters(find)["min_footprints"] == "-1" and _filters(find)["hide_uncalled"] == "false"
    assert "spanning" not in _filters(find)
    with pytest.raises(ValueError, match="Unknown read filter"):
        c.find_variants(("chrT", 1, 9), read_filters={"min_reads": 3})


def test_set_read_policy_quality_reaches_the_scan_too():
    """The audit's case: set_read_policy(min_fp_quality=150) then Find; the scan posted without quality."""
    c = Recorder2()
    c.set_read_policy(min_fp_quality=150)
    c.find_variants(("chrT", 1, 9), datasets=["ins"])
    assert _filters(_posts(c, "/api/variants/snps")[-1]) == _filters(_posts(c, "/api/variants/find")[-1]) == {
        "min_fp_quality": "150"}


def test_hide_uncalled_false_gives_scan_and_find_the_same_threshold():
    """The audit's case: hide_uncalled=False went in the scan's body (threshold 5) and Find's query (threshold 0)."""
    c = Recorder2()
    c.set_read_policy(hide_uncalled=False)
    c.find_variants(("chrT", 1, 9), datasets=["ins"])
    assert _filters(_posts(c, "/api/variants/snps")[-1]) == _filters(_posts(c, "/api/variants/find")[-1]) == {
        "min_footprints": "-1", "hide_uncalled": "false"}
    assert "hide_uncalled" not in c.sent("POST", "/api/variants/snps")[-1]


def test_without_a_read_query_the_synced_read_filters_are_used():
    """An older tab (no variants_state.read_query): the synced read filters, as the toolbar shows them."""
    c = Recorder2(snapshot={"min_footprints": -1, "min_fp_quality": 40, "show_qc_fail_reads": True, "spanning_only": True})
    c.scan_snps("ins", ("chrT", 1, 9))
    assert _filters(_posts(c, "/api/variants/snps")[-1]) == {"min_footprints": "-1", "hide_uncalled": "false",
                                                            "min_fp_quality": "40", "include_qcfail": "true",
                                                            "spanning": "true"}
    assert c.sent("POST", "/api/variants/snps")[-1]["include_qcfail"] is True
    # the browser's default threshold (5) is not sent, as the browser does not send it
    d = Recorder2(snapshot={"min_footprints": 5})
    d.scan_snps("ins", ("chrT", 1, 9))
    assert _filters(_posts(d, "/api/variants/snps")[-1]) == {}


def test_every_variants_method_carries_the_same_snapshot():
    c = Recorder2(snapshot={"variants_state": {"read_query": BROWSER_QUERY}})
    sv = {"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT", "label": "INS"}
    c.inspect_variant(sv)
    c.carrier_status(sv)
    c.genotype_groups([sv], region="chrT:7000-11000")
    c.variant_linkage({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"}, region=("chrT", 1, 9))
    c.insertion_lens({"chrom": "chrT", "pos": 15000, "dataset": "ins"})
    c.open_alt_allele(sv, enable_preview=True)
    paths = [p for m, p, *_ in c.calls if m == "POST" and p.partition("?")[0].startswith(
        ("/api/variants/", "/api/alt_allele/"))]
    assert {p.partition("?")[0] for p in paths} >= {"/api/variants/find", "/api/variants/carriers",
                                                   "/api/variants/genotype", "/api/variants/sv_linkage",
                                                   "/api/alt_allele/open"}
    for p in paths:
        assert _filters(p) == BROWSER_QUERY, p
    lens = c.sent("GET", "/api/insertions/lens")[-1]
    assert {k: v for k, v in lens.items() if k in FILTER_KEYS and k not in ("include_duplicates", "include_qcfail")} == BROWSER_QUERY


def test_quantify_variant_takes_min_footprints_minus_one():
    """quantify_variant(..., min_footprints=-1) raised an unknown-option error; quantify_window took it."""
    c = Recorder2(snapshot={"variants_state": {"read_query": {"min_fp_quality": "60"}}})
    c.quantify_variant({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"}, min_footprints=-1)
    [p] = _posts(c, "/api/variants/quantify")
    assert _filters(p) == {"min_fp_quality": "60", "min_footprints": "-1", "hide_uncalled": "false"}
    c.quantify_variant({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"},
                       read_filters={"spanning": True})
    p = _posts(c, "/api/variants/quantify")[-1]
    assert _filters(p) == {"min_fp_quality": "60", "spanning": "true"}
    assert c.sent("POST", "/api/variants/quantify")[-1]["options"]["spanning"] is True


# ── D-8 end to end: the server peeks exactly the scan Python ran ───────────────────────────────────────────────────


class _Live(BrowserClient):
    """BrowserClient on the in-process app (the real routes and SignalFilterMiddleware), with a browser snapshot."""

    def __init__(self, tc, snapshot=None):
        self.url, self.tc, self.snapshot = "http://test", tc, snapshot or {}

    def get_browser_settings(self):
        return self.snapshot

    def get_datasets(self):
        return self.tc.get("/api/datasets").json().get("datasets") or []

    def _post_json_or_raise(self, path, body, timeout=1800):
        r = self.tc.post(path, json=body)
        assert r.status_code == 200, r.text
        return r.json()


@pytest.mark.parametrize("policy, snapshot", [
    ({"hide_uncalled": False}, {}),
    ({"min_fp_quality": 150}, {}),
    ({}, {"variants_state": {"read_query": {"min_footprints": "0", "spanning": "true"}}}),
])
def test_find_reads_the_scan_python_just_ran(client, tmp_path, monkeypatch, policy, snapshot):
    import services.variants_endpoint as ve
    monkeypatch.setattr(ve, "_reference", lambda state, chrom, s, e: __import__("services.snp_scan", fromlist=["x"]).encode(
        sf.reference_sequence()[s:e]))
    ve.clear_cache()
    bam = sf.write_snp_bam(tmp_path / "snp.bam")
    r = client.post("/api/datasets/add", json={"path": str(bam), "label": "snp"})
    assert r.status_code == 200 and r.json()["success"], r.text
    ds = r.json()["dataset"]["id"]
    try:
        b = _Live(client, snapshot)
        if policy:
            b.set_read_policy(**policy)
        out = b.find_variants((sf.CHROM, *sf.VIEW), datasets=[ds], kinds=["snps"], as_dataframe=False)
        src = next(d for d in out["datasets"] if d.get("dataset_id", d.get("id")) == ds)["sources"]["snp"]
        assert src["status"] == "cached", src
    finally:
        client.delete(f"/api/datasets/{ds}")
        ve.clear_cache()


# ── D-21: Find's cell choice is the UI's ─────────────────────────────────────────────────────────────────────────

GOLDEN = json.loads((__import__("pathlib").Path(__file__).resolve().parent / "fixtures" / "variants"
                     / "variant_identity_golden.json").read_text())


@pytest.mark.parametrize("case", GOLDEN["cell_order"]["cases"], ids=lambda c: c["name"])
def test_find_cell_choice_matches_the_shared_golden(case):
    got = BrowserClient._find_cell(case["cell"], case["row"], case["pool_kind"])
    want = case["expect"]
    assert {k: v for k, v in got.items() if k != "share"} == {k: v for k, v in want.items() if k != "share"}
    assert (got["share"] is None) == (want["share"] is None)
    if want["share"] is not None:
        assert got["share"] == pytest.approx(want["share"])


def test_find_frame_names_the_source_and_statistic():
    """The audit's case: a SNP/graph cell with SNP 7/20 and graph 2/15 showed 2/15 in Python, 7/20 in the panel, and
    called the SNP's minor-allele count ``carriers``."""
    reply = {"datasets": [{"dataset_id": "a", "kind": "native"}],
             "rows": [{"variantKey": "k", "kind": "ins", "chrom": "chr1", "start": 100, "end": 100, "length": 1,
                       "seen_as": ["snp", "graph"], "findKinds": ["indels"], "aliases": [],
                       "cells": {"a": {"snp": {"carriers": 7, "n": 20, "maf": 0.35}, "graph": {"carriers": 2, "n": 15}}}}]}
    df = Recorder2()._find_frame(reply)
    r = df.iloc[0]
    assert (r["a.source"], r["a.stat"], r["a.minor"], r["a.n"], r["a.share"], r["a.status"]) == (
        "snp", "minor_allele", 7, 20, 0.35, "counted")
    assert r["a.carriers"] is None


# ── D-24: Group / Split report what the tab did ─────────────────────────────────────────────────────────────────────

from test_variants_parity import TabRecorder  # noqa: E402

SV = {"chrom": "chrT", "pos": 15000, "len": 2000, "dataset": "ins"}


def test_split_without_a_tab_is_refused_before_anything_is_queued():
    """BrowserClient.headless() with no tab reported two opened panels indefinitely."""
    c = Recorder2()                     # no Variants state synced: no tab
    for call in (lambda: c.split_by_genotype([SV], region="chrT:7000-11000"),
                 lambda: c.group_by_genotype([SV], region="chrT:7000-11000")):
        with pytest.raises(RuntimeError, match="no browser tab is connected"):
            call()
    assert not c.ops()


def test_a_tab_that_does_not_answer_leaves_the_split_queued_with_nothing_opened():
    c = Recorder2(snapshot={"variants_state": {"tab": "find"}})      # a tab synced once, then gone
    out = c.split_by_genotype([SV], region="chrT:7000-11000", wait=0)
    assert out["status"] == "queued" and out["opened"] == [] and out["panels"] == 0 and out["panel_ids"] == []
    assert out["requested"] == ["+|G", "-|A", "+|A"] and "Queued" in out["op_message"]
    assert c.ops()[-1]["op_id"]


def test_a_tab_refusal_is_raised_not_reported_as_success():
    c = TabRecorder(refuse="That would open 18 panels; at most 16 at a time.")
    with pytest.raises(RuntimeError, match="refused it: That would open 18 panels"):
        c.split_by_genotype([SV], region="chrT:7000-11000")
    with pytest.raises(RuntimeError, match="refused it"):
        c.group_by_genotype([SV], region="chrT:7000-11000")


# ── D-25: a scanned SNP is selected as a complete FeatureRef ────────────────────────────────────────────────────────

def test_select_variants_sends_a_scanned_snp_as_a_complete_feature_ref():
    """A scan run from Python (Auto off) is the server's, not the tab's: a bare hub hit could not resolve, and the
    previous selection stayed. The ref now carries its hub hit and state spec, as Find's rowRef makes it."""
    c = Recorder2()
    row = {"id": "99:ins:ref/+1:T", "pos": 99, "kind": "ins", "length": 1, "alleles": ["ref", "+1"], "alt": "+1",
           "dataset_id": "ins", "chrom": "chrT", "scan_key": "k9"}
    c.select_variants([row])
    item = c.sent("POST", "/api/jupyter/settings")[-1]["feature_selection"]["refs"][0]
    assert item["kind"] == "var-snp" and item["source"] == "browser:snp:ins:k9" and item["id"] == "snp:ins:chrT:99:ins:ref/+1:T"
    hit = item["hub_hit"]
    assert (hit["setId"], hit["hitId"], hit["typeId"], hit["start"], hit["anchor"]) == (item["source"], item["id"], "var.snp", 99, 99)
    assert hit["stateSpec"] == {"kind": "snp", "alleles": ["ref", "+1"], "variantKind": "ins", "length": 1, "alt": "+1",
                                "inserted": "T"}


# ── Codex m2 #1, #2, #9: one resolution of the read filters ─────────────────────────────────────────────────────


@pytest.mark.parametrize("policy, call, want", [
    # the browser at Min footprints 10; the client's policy shows uncalled reads: all reads (-1), not 10 and all
    ({"hide_uncalled": False}, {}, {"min_footprints": "-1", "hide_uncalled": "false"}),
    # ... and a call's own threshold wins over the policy (hiding uncalled reads again)
    ({"hide_uncalled": False}, {"min_footprints": 0}, {"min_footprints": "0"}),
    # (5 is the server's default, sent explicitly so the policy's All reads is not filled on the URL: merge audit 63
    # Codex 321 r1 #5)
    ({"hide_uncalled": False}, {"min_footprints": 5}, {"min_footprints": "5"}),
    # hide_uncalled=True over a positive threshold keeps it
    ({"hide_uncalled": True}, {}, {"min_footprints": "10"}),
    # a call naming quality None leaves the policy's quality (None: not given)
    ({"min_fp_quality": 150}, {"min_fp_quality": None}, {"min_footprints": "10", "min_fp_quality": "150"}),
])
def test_m2_1_min_footprints_and_uncalled_reads_are_one_setting(policy, call, want):
    c = Recorder2(snapshot={"variants_state": {"read_query": {"min_footprints": "10"}}})
    c.set_read_policy(**policy)
    c.find_variants(("chrT", 1, 9), datasets=["ins"], read_filters=call)
    scan, find = _posts(c, "/api/variants/snps")[-1], _posts(c, "/api/variants/find")[-1]
    assert _filters(scan) == _filters(find) == want


def test_m2_2_an_evidence_policy_naming_duplicates_reaches_the_scan_too():
    c = Recorder2()
    c.find_variants(("chrT", 1, 9), datasets=["ins"], policy={"include_duplicates": True, "includeQcFail": True})
    scan, find = _posts(c, "/api/variants/snps")[-1], _posts(c, "/api/variants/find")[-1]
    assert _filters(scan) == _filters(find) == {"include_duplicates": "true", "include_qcfail": "true"}
    body = c.sent("POST", "/api/variants/find")[-1]
    assert body["policy"]["includeDuplicates"] is True and body["policy"]["includeQcFail"] is True
    assert body["snp_params"]["include_duplicates"] is True and body["snp_params"]["include_qcfail"] is True
    assert c.sent("POST", "/api/variants/snps")[-1]["include_duplicates"] is True


@pytest.mark.parametrize("bad, match", [
    ({"spanning": "maybe"}, "spanning must be True or False"),
    ({"include_duplicates": 2}, "include_duplicates must be True or False"),
    ({"signal_filters": {"require_everything": True}}, "Unknown signal filter"),
    ({"signal_filters": ["requireDetectable"]}, "signal_filters must be a dict"),
    ({"min_footprints": "many"}, "min_footprints must be an integer"),
    ({"min_footprints": True}, "min_footprints must be an integer"),
])
def test_m2_9_ineffective_read_filters_are_refused(bad, match):
    with pytest.raises(ValueError, match=match):
        Recorder2().find_variants(("chrT", 1, 9), datasets=["ins"], read_filters=bad)


def test_m2_9_string_false_is_false_and_snake_case_signal_filters_reach_the_server():
    c = Recorder2(snapshot={"variants_state": {"read_query": {"spanning": "true"}}})
    c.find_variants(("chrT", 1, 9), datasets=["ins"], read_filters={"spanning": "false",
                                                                     "signal_filters": {"require_detectable": True}})
    q = _filters(_posts(c, "/api/variants/find")[-1])
    assert "spanning" not in q
    assert json.loads(q["signal_filters"]) == {"hideBackground": False, "excludeUnscored": False, "requireDetectable": True,
                                               "requireStructure": False}


def test_m2_4_a_reused_scans_params_never_override_the_read_snapshot():
    """genotype_groups(params=<a scan's returned params>, read_filters={"min_footprints": -1}): the nested params said
    hidden, threshold 5, and won over the URL's all reads on the server; the read fields now come from the snapshot."""
    c = Recorder2()
    scan_params = {**BrowserClient.VARIANT_SNP_DEFAULTS, "include_duplicates": False, "include_qcfail": False,
                   "hide_uncalled": True, "min_footprints": 5, "min_fp_quality": 0, "spanning": False}
    try:
        c.genotype_groups([{"kind": "var-snp", "id": "snp:ins:chrT:99:snv:A/G", "chrom": "chrT", "dataset_id": "ins"}],
                          region=("chrT", 1, 200), params=scan_params, read_filters={"min_footprints": -1})
    except Exception:  # noqa: BLE001 - the recorder's reply is not a genotype result; the request is what is tested
        pass
    body = c.sent("POST", "/api/variants/genotype")[-1]
    assert not set(body["params"]) & set(BrowserClient.SNP_READ_FIELDS)
    assert _filters(_posts(c, "/api/variants/genotype")[-1]) == {"min_footprints": "-1", "hide_uncalled": "false"}


def test_m2_5_inspect_looks_up_the_scan_made_with_duplicates_shown():
    c = Recorder2(snapshot={"variants_state": {"read_query": {"include_duplicates": "true", "include_qcfail": "true"}}})
    c.inspect_variant({"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT"}, graph=False)
    find = c.sent("POST", "/api/variants/find")[-1]
    assert find["snp_params"]["include_duplicates"] is True and find["snp_params"]["include_qcfail"] is True
    assert find["policy"]["includeDuplicates"] is True


# ── Codex m2 #10, #11, #12: what Group / Split report ──────────────────────────────────────────────────────────────


class _EmptyComboTab(TabRecorder):
    """A tab that opens panels only for groups holding reads (variantsParity.ts: its acknowledgement names them)."""

    def _post_json_or_raise(self, path, body, timeout=1800):
        reply = Recorder2._post_json_or_raise(self, path, body, timeout)
        if path.startswith("/api/variants/genotype"):
            reply["table"] = [dict(r, counts={"ins": 0}) if r["key"] == "+|A" else r for r in reply["table"]]
        return reply


def test_m2_10_an_empty_group_is_never_ranked_counted_or_reported_opened():
    c = _EmptyComboTab()
    out = c.split_by_genotype([SV], region="chrT:7000-11000")
    assert c.ops()[-1]["group_keys"] == ["+|G", "-|A"]       # the empty +|A is not asked for
    assert out["opened"] == ["+|G", "-|A"] and out["panels"] == 2

    class Partial(TabRecorder):                               # the tab opened one of the two groups asked
        def _post(self, endpoint, data=None, params=None):
            out = super()._post(endpoint, data, params)
            ack = (self.snapshot["variants_state"]["ops"] or [None])[-1]
            if ack and ack.get("action") == "split":
                ack.update(group_keys=["+|G"], panel_ids=["p0"])
            return out
    out = Partial().split_by_genotype([SV], region="chrT:7000-11000", groups=["+|G", "-|A"])
    assert out["opened"] == ["+|G"] and out["panel_ids"] == ["p0"] and out["requested"] == ["+|G", "-|A"]


def test_m2_11_every_outcome_carries_its_op_id_and_a_queued_op_can_be_looked_up_later():
    c = Recorder2(snapshot={"variants_state": {"tab": "find"}})
    out = c.split_by_genotype([SV], region="chrT:7000-11000", wait=0)
    assert out["status"] == "queued" and out["op_id"] == c.ops()[-1]["op_id"]
    assert c.genotype_op_status(out["op_id"]) == {"op_id": out["op_id"], "status": "unknown"}
    c.snapshot["variants_state"]["ops"] = [{"op_id": out["op_id"], "action": "split", "ok": True, "message": None,
                                           "panel_ids": ["p0"], "group_keys": ["+|G"]}]
    assert c.genotype_op_status(out["op_id"])["status"] == "applied"
    t = TabRecorder()
    assert t.group_by_genotype([SV], region="chrT:7000-11000")["op_id"] == t.ops()[-1]["op_id"]


def test_m2_12_no_informative_read_is_a_neutral_outcome_for_split_too():
    class Empty(TabRecorder):
        def _post_json_or_raise(self, path, body, timeout=1800):
            reply = Recorder2._post_json_or_raise(self, path, body, timeout)
            if path.startswith("/api/variants/genotype"):
                reply["datasets"] = [dict(d, engine=None, groups=[], notes=["No read covers these variants here."])
                                     for d in reply["datasets"]]
            return reply
    e = Empty()
    out = e.split_by_genotype([SV], region="chrT:7000-11000")
    assert out["status"] == "no_informative_reads" and out["opened"] == [] and out["panel_ids"] == []
    assert out["op_message"] == "No read covers these variants here." and not e.ops()


def test_m2_6_the_selected_panels_read_subset_is_inherited_by_scan_and_genotype_not_by_find():
    """Keep only 2 of the reads in panel A: the browser's selected-panel scan and Genotype read those; Python read all."""
    scope = {"ins": {"read_ids": ["r1", "r2"], "chrom": "chrT"}, "other": {"read_ids": [], "chrom": "chr9"}}
    c = Recorder2(snapshot={"variants_state": {"tab": "find", "read_scope": scope}})
    c.scan_snps("ins", ("chrT", 1, 9))
    assert c.sent("POST", "/api/variants/snps")[-1]["read_ids"] == ["r1", "r2"]
    c.scan_snps("ins", ("chrT", 1, 9), read_ids=["r9"])                       # the call's own win
    assert c.sent("POST", "/api/variants/snps")[-1]["read_ids"] == ["r9"]
    c.scan_snps("other", ("chrT", 1, 9))                                       # its Keep only is on another chromosome:
    assert c.sent("POST", "/api/variants/snps")[-1]["read_ids"] == []         # still its read set (G7 #5)
    try:
        c.genotype_groups([{"kind": "var-snp", "id": "snp:ins:chrT:5:snv:A/G", "chrom": "chrT", "dataset_id": "ins"}],
                          region=("chrT", 1, 200))
    except Exception:  # noqa: BLE001 - the recorder's reply is not this request's; the request is what is tested
        pass
    assert c.sent("POST", "/api/variants/genotype")[-1]["read_ids"] == {"ins": ["r1", "r2"]}
    n = len(c.sent("POST", "/api/variants/snps"))
    c.find_variants(("chrT", 1, 9), datasets=["ins"])
    # Find reads each pooled dataset's displayed reads too, as FindTab's readIds (Codex audit 63 G4 #5 superseded m2 #6's
    # "Find stays pooled": a Keep only with no reads must not be refilled from the whole dataset)
    assert all(b.get("read_ids") == ["r1", "r2"] for b in c.sent("POST", "/api/variants/snps")[n:])
    assert c.sent("POST", "/api/variants/find")[-1]["read_ids"] == {"ins": ["r1", "r2"]}


# ── Codex m2 #13: a selection replacement is acknowledged before Genotype reads the selection ─────────────────────


class _SelectionTab(Recorder2):
    """A tab that applies each feature_selection change and acknowledges it (selectionParity.ts lastOp)."""

    def __init__(self, answer=True, **kw):
        super().__init__(snapshot={"variants_state": {"tab": "genotype"}, "hub": {"selection": {"refs": [], "op": None}}}, **kw)
        self.answer = answer

    def _post(self, endpoint, data=None, params=None):
        out = super()._post(endpoint, data, params)
        sel = (data or {}).get("feature_selection") if endpoint == "/api/jupyter/settings" else None
        if self.answer and isinstance(sel, dict) and sel.get("op_id"):
            self.snapshot["hub"]["selection"] = {"refs": sel.get("refs") or [], "op": {"op_id": sel["op_id"],
                                                 "selected": len(sel.get("refs") or []), "unresolved": 0}}
        return out


ROW = {"id": "99:snv:A/G", "pos": 99, "kind": "snv", "length": 1, "alleles": ["A", "G"], "alt": "G", "dataset_id": "ins",
       "chrom": "chrT", "scan_key": "k9"}


def test_m2_13_select_variants_reports_what_the_tab_applied():
    c = _SelectionTab()
    out = c.select_variants([ROW])
    assert out["status"] == "applied" and out["selected"] == 1 and out["unresolved"] == 0
    assert c.sent("POST", "/api/jupyter/settings")[-1]["feature_selection"]["op_id"] == out["op_id"]


def test_m2_13_genotype_refuses_to_read_a_selection_the_tab_has_not_applied():
    c = _SelectionTab(answer=False)
    c.GENOTYPE_OP_WAIT = 0
    assert c.select_variants([ROW], wait=0)["status"] == "queued"
    with pytest.raises(RuntimeError, match="has not applied the last select_variants"):
        c.genotype_groups(region=("chrT", 1, 200))
    assert not c.sent("POST", "/api/variants/genotype")
    # ... explicit refs never wait for the selection
    try:
        c.genotype_groups([{"kind": "var-snp", "id": "snp:ins:chrT:99:snv:A/G", "chrom": "chrT", "dataset_id": "ins"}],
                          region=("chrT", 1, 200))
    except Exception:  # noqa: BLE001 - the recorder's reply is not this request's
        pass
    assert c.sent("POST", "/api/variants/genotype")


def test_m2_13_the_server_keeps_the_latest_changes_id_through_merged_ops():
    from services.jupyter_endpoint import merge_pending_settings
    a = merge_pending_settings({}, {"feature_selection": {"mode": "replace", "refs": [{"kind": "sv"}], "op_id": "a"}})
    b = merge_pending_settings(a, {"feature_selection": {"mode": "add", "refs": [{"kind": "var-snp"}], "op_id": "b"}})
    assert b["feature_selection"]["op_id"] == "b" and len(b["feature_selection"]["ops"]) == 2


def test_d13_an_insertion_classified_replacement_keeps_its_span_in_python():
    """Codex audit 63 D-13: Python's Inspect carriers sent ref_end for deletions only, and its selection item dropped
    the shape (inspectModel.ts / selectionParity.ts twins)."""
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    c.get_region = lambda: {}
    shape = {"end": 2000, "ref_len": 1000, "alt_len": 1100}
    ref = {"kind": "sv", "source": "aligned", "id": "I:1000:100", "dataset_id": "aligned", "chrom": "chrT",
           "start": 1000, "end": 2000, "svShape": shape}
    v = c._variant_ref(ref)
    assert c._sv_ref_end(v) == 2000
    info = {"kind": "ins", "start": 1000, "end": 1000, "length": 100}
    [req] = c._carrier_requests(None, v, info, False)
    assert req["body"]["ref_end"] == 2000 and req["body"]["t"] == "I"
    # a geometry-free focus, and the row's alias of the same dataset knowing its span: the alias's request
    bare = c._variant_ref({k: x for k, x in ref.items() if k != "svShape"})
    row = {"chrom": "chrT", "start": 1000, "end": 2000,
           "aliases": [{"source": "sv", "dataset": "aligned", "t": "I", "ref": 1000, "len": 100, "end": 2000,
                        "ref_len": 1000, "alt_len": 1100}]}
    reqs = c._carrier_requests(row, bare, info, False)
    assert len(reqs) == 1 and reqs[0]["body"]["ref_end"] == 2000
    item = c._variant_selection_item({"chrom": "chrT", "pos": 1000, "len": 100, "t": "I", "dataset": "aligned",
                                      "sv_shape": shape}, None)
    assert item["sv_shape"] == shape


def test_d14_python_takes_the_browsers_pool_on_the_refs_reference():
    """Codex audit 63 D-14: Python's selected Genotype defaulted to the refs' own datasets and Inspect's Find to
    every dataset; the tab pools each reference's datasets apart."""
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    state = {"dataset_genomes": {"main": None, "main2": None, "own": "asm2"},
             "pools": {"": {"find": ["main", "main2"], "genotype": ["main", "main2"]}, "asm2": {"find": ["own"], "genotype": ["own"]}}}
    c._browser_variants_state = lambda: state
    assert c._browser_pool("own", "find") == ("asm2", ["own"])
    assert c._browser_pool("main", "genotype") == (None, ["main", "main2"])
    c._browser_variants_state = lambda: {}
    assert c._browser_pool("own", "find") == (None, None)


def test_d13_quantify_variant_sends_an_insertion_classified_replacements_shape(monkeypatch):
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    ref = {"kind": "sv", "source": "aligned", "id": "I:1000:100", "dataset_id": "aligned", "chrom": "chrT",
           "start": 1000, "end": 2000, "svShape": {"end": 2000, "ref_len": 1000, "alt_len": 1100}}
    q = c._variant_quant_ref(ref)
    assert q["sv"] == {"t": "I", "ref": 1000, "len": 100, "end": 2000, "ref_len": 1000, "alt_len": 1100}
    import services.variant_quant as vq
    import services.variant_carriers as vc
    sent = {}

    def fake(state, body, policy, include):
        sent.update(body)
        return {"datasets": [], "reads": []}
    monkeypatch.setattr(vc, "_native", fake)
    try:
        vq._native_statuses(None, "aligned", "chrT", vq.sv_of(vq.parse_ref(q)), None, (0, 3000))
    except Exception:  # noqa: BLE001 - only the request body matters here
        pass
    # the server keeps ref_end for it (it has ref_len)
    assert sent.get("ref_end") == 2000


def test_d17_a_var_snp_ref_keeps_its_ids_chromosome_and_dataset_and_its_kind():
    """Codex audit 63 D-17 / G3 #16: Python dropped the chromosome a 'snp:A:chr3:…' id names (the engine ref carried
    none), and took every var-snp focus as a one-base SNV."""
    c = BrowserClient.__new__(BrowserClient)
    ref = {"kind": "var-snp", "source": "browser:snp:A:k", "id": "snp:A:chr3:99:ins:ref/+3:TTT"}
    v = c._variant_ref(ref)
    assert v["chrom"] == "chr3" and v["dataset"] == "A"
    assert c._focus_info(v) == {"kind": "ins", "start": 100, "end": 100, "length": 3}
    assert c._focus_info(c._variant_ref({**ref, "id": "snp:A:chr3:99:del:ref/-4"}))["end"] == 103
    eng = c._genotype_ref(ref)
    assert eng["chrom"] == "chr3" and eng["dataset_id"] == "A"
    with pytest.raises(ValueError, match="two chromosomes"):
        c._variant_ref({**ref, "chrom": "chr1"})


def test_g3_20_select_variants_marks_its_change_and_finds_its_ack_among_recent_ones():
    c = _SelectionTab(answer=False)
    out = c.select_variants([], wait=0)
    sent = c.sent("POST", "/api/jupyter/settings")[-1]["feature_selection"]
    assert sent["variants"] is True and sent["refs"] == []
    # another notebook changed it since: this one's ack is among the tab's recent ones
    c.snapshot["hub"]["selection"] = {"refs": [], "op": {"op_id": "other"},
                                      "ops": [{"op_id": out["op_id"], "selected": 0, "unresolved": 0}, {"op_id": "other"}]}
    assert c._selection_ack(out["op_id"])["selected"] == 0


def test_g3_20_a_queued_change_with_no_tab_still_blocks_genotype_on_the_selection():
    c = _SelectionTab(answer=False)
    c.snapshot = {}
    c.GENOTYPE_OP_WAIT = 0
    assert c.select_variants([ROW], wait=0)["status"] == "queued"
    assert c._pending_selection


def test_g3_20_merged_ops_keep_the_variant_mark():
    from services.jupyter_endpoint import merge_pending_settings
    a = merge_pending_settings({}, {"feature_selection": {"mode": "replace", "refs": [], "op_id": "a", "variants": True}})
    b = merge_pending_settings(a, {"feature_selection": {"mode": "add", "refs": [{"kind": "sv"}], "op_id": "b"}})
    assert b["feature_selection"]["ops"][0]["variants"] is True


def test_g3_3_python_genotype_ref_sends_a_pooled_rows_per_dataset_rules():
    c = BrowserClient.__new__(BrowserClient)
    pooled = {"setId": "browser:variants-find", "stateSpec": {"kind": "sv", "byDataset": {"A": {"kind": "sv"}, "L": {"kind": "difference"}}},
              "datasets": ["A", "L"]}
    eng = c._genotype_ref({"kind": "sv", "source": "A", "id": "I:1000:100", "dataset_id": "A", "chrom": "chr3",
                           "pooled_hit": pooled})
    assert eng["kind"] == "sv" and eng["hit"] == pooled
    plain = c._genotype_ref({"kind": "sv", "source": "A", "id": "I:1000:100", "dataset_id": "A", "chrom": "chr3"})
    assert "hit" not in plain


def test_g3_7_python_takes_a_raw_find_hit_and_a_forwarded_difference_ref():
    c = BrowserClient.__new__(BrowserClient)
    diff_hit = {"setId": "browser:variants-find", "hitId": "chr1|ins|1000|50", "typeId": "var.diff", "chrom": "chr1",
                "start": 1000, "end": 1000, "datasets": ["L"],
                "stateSpec": {"kind": "difference", "byDataset": {"L": {"kind": "difference", "item_id": "MAT:7",
                                                                        "target": {"target_id": "MAT:7", "chrom": "chr1",
                                                                                   "ref_start": 1000, "ref_end": 1000,
                                                                                   "alt_bp": 50}}}}}
    eng = c._genotype_ref({"set_id": "browser:variants-find", "hit_id": diff_hit["hitId"], "hit": diff_hit})
    assert eng["kind"] == "difference" and eng["hit"]["setId"] == "browser:variants-find"
    sv_hit = dict(diff_hit, typeId="var.sv", stateSpec={"kind": "sv", "t": "I", "length": 50, "byDataset": {}})
    assert c._genotype_ref(sv_hit)["sv"] == {"t": "I", "ref": 1000, "len": 50}
    # a forwarded Find difference ref: its target is its dataset's spec's
    v = c._variant_ref({"kind": "var-diff", "source": "browser:diff:L", "id": diff_hit["hitId"], "chrom": "chr1",
                        "hub_hit": diff_hit})
    assert v["target"]["target_id"] == "MAT:7" and v["dataset"] == "L"


def test_g3_14_python_genotype_reads_its_pools_reference_and_view_and_empty_pools_stay_empty():
    """Codex audit 63 G3 #14: Python Genotype discarded its pool's genome (posting on the main one, in the main view);
    an explicit empty pool fell back to other datasets; Find and Compare defaulted to datasets the panel never pools."""
    vs = {"dataset_genomes": {"main": None, "own": "asm2"},
          "pools": {"": {"find": ["main"], "genotype": ["main"]},
                    "asm2": {"find": ["own"], "genotype": ["own"], "view": {"chrom": "chr1", "start": 500, "end": 1500}}}}
    c = Recorder2(snapshot={"variants_state": vs})
    c.get_region = lambda: {"chrom": "chr9", "start": 0, "end": 10}
    sv = {"kind": "sv", "id": "I:1000:100", "dataset_id": "own", "chrom": "chr1", "sv": {"t": "I", "ref": 1000, "len": 100}}
    c.genotype_groups([sv], source="selected", as_dataframe=False)
    path, body = [(p, b) for m, p, b in c.calls if m == "POST" and p.startswith("/api/variants/genotype")][-1]
    assert "panel_genome=asm2" in path and "_panel_genome" not in body
    assert (body["chrom"], body["start"], body["end"]) == ("chr1", 500, 1500) and body["datasets"] == ["own"]
    # an explicit empty pool stays empty
    vs["pools"]["asm2"]["genotype"] = []
    c.genotype_groups([sv], source="selected", as_dataframe=False)
    body = [b for m, p, b in c.calls if m == "POST" and p.startswith("/api/variants/genotype")][-1]
    assert body["datasets"] == []
    # Find: the browser's Find pool, not every loaded dataset
    c.find_variants(("chr1", 0, 2000), scan=False)
    body = [b for m, p, b in c.calls if m == "POST" and p.startswith("/api/variants/find")][-1]
    assert body["datasets"] == ["main"]
    # Compare: the subject's dataset, then Find's pool on its reference (compareDatasets)
    vs["pools"]["asm2"]["find"] = ["own2", "own"]
    c.get_feature_selection = lambda: {}
    c.quantify_variant({"chrom": "chr1", "pos": 1000, "len": 100, "t": "I", "dataset": "own"})
    path, body = [(p, b) for m, p, b in c.calls if m == "POST" and p.startswith("/api/variants/quantify")][-1]
    assert body["datasets"] == ["own", "own2"] and "panel_genome=asm2" in path


def test_m2_7_the_insertion_lens_sends_the_view_only_with_spanning_reads_only():
    """Audit 63 M2 #7: the lens reads the molecules spanning the panel's view with Spanning reads only; Python sends the
    browser's view then (as InsertionLensPanel does), and never without Spanning or on another chromosome."""
    on = Recorder2(snapshot={"variants_state": {"read_query": {"spanning": "true"}}})
    on.get_region = lambda: {"chrom": "chrT", "start": 14000, "end": 16000}
    on.insertion_lens({"chrom": "chrT", "pos": 15000, "dataset": "ins"})
    sent = on.sent("GET", "/api/insertions/lens")[-1]
    assert (int(sent["view_start"]), int(sent["view_end"])) == (14000, 16000)
    off = Recorder2(snapshot={"variants_state": {"read_query": {}}})
    off.get_region = lambda: {"chrom": "chrT", "start": 14000, "end": 16000}
    off.insertion_lens({"chrom": "chrT", "pos": 15000, "dataset": "ins"})
    assert "view_start" not in off.sent("GET", "/api/insertions/lens")[-1]
    other = Recorder2(snapshot={"variants_state": {"read_query": {"spanning": "true"}}})
    other.get_region = lambda: {"chrom": "chr9", "start": 14000, "end": 16000}
    other.insertion_lens({"chrom": "chrT", "pos": 15000, "dataset": "ins"})
    assert "view_start" not in other.sent("GET", "/api/insertions/lens")[-1]


def test_g4_3_genotype_groups_sends_the_browsers_hidden_reads(monkeypatch):
    """Codex audit 63 G4 #3: Python Genotype grouped reads hidden with Hide read (the browser now sends them)."""
    c = Recorder2(snapshot={"variants_state": {"read_query": {}}})
    monkeypatch.setattr(Recorder2, "get_feature_selection", lambda self: {"hidden_reads": {"ins": ["r9", "r1"], "other": ["x"]}},
                        raising=False)
    c.genotype_groups([{"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT", "label": "INS"}],
                      datasets=["ins"], region=("chrT", 7000, 11000))
    assert c.sent("POST", "/api/variants/genotype")[-1]["hidden_reads"] == {"ins": ["r1", "r9"]}


def test_g4_14_notebook_sync_follows_hide_read():
    """Codex audit 63 G4 #14: Hide read changed the notebook's hidden_reads without re-syncing (the polling hook did
    not subscribe to the read-actions store)."""
    from test_variants_parity import FRONT
    src = (FRONT / "hooks/useJupyterPolling.ts").read_text(encoding="utf-8")
    assert "const excludedReads = useReadActionsStore(s => s.excludedReadIds);" in src
    assert "metaLocusKey, splitReads, excludedReads]);" in src


def test_g4_11_channel_only_ticks_are_genotype_inputs_in_python():
    """Codex audit 63 G4 #11: SNPs ticked only in the SNP channel were Genotype inputs in the browser but absent from
    the notebook's default refs."""
    c = Recorder2(snapshot={"variants_state": {"read_query": {}, "snp_ticks": [{"id": "5:snv:A/G", "chroms": ["chrT"], "datasets": []},
                                                                               {"id": "7:snv:C/T", "chroms": ["chrT"], "datasets": []}],
                                               "find_scope": {"dataset": "ins", "chrom": "chrT", "start": 1, "end": 200}}})
    c.get_feature_selection = lambda: {"refs": [{"kind": "var-snp", "source": "s", "id": "snp:ins:chrT:7:snv:C/T", "dataset_id": "ins"}]}
    c._selection_settled = lambda *a, **k: None
    try:
        c.genotype_groups(datasets=["ins"], region=("chrT", 1, 200))
    except Exception:  # noqa: BLE001 - the recorder's reply; the request is what is tested
        pass
    refs = c.sent("POST", "/api/variants/genotype")[-1]["refs"]
    ids = sorted(r.get("snp", {}).get("id") or r.get("id") for r in refs)
    assert ids == ["5:snv:A/G", "7:snv:C/T"], refs

    # a tick on another chromosome is skipped (the tab reads the asked chromosome's ticks), never sent to be refused
    c.snapshot["variants_state"]["snp_ticks"].append({"id": "9:snv:G/T", "chroms": ["chrOther"], "datasets": []})
    try:
        c.genotype_groups(datasets=["ins"], region=("chrT", 1, 200))
    except Exception:  # noqa: BLE001
        pass
    assert len(c.sent("POST", "/api/variants/genotype")) == 2
    refs = c.sent("POST", "/api/variants/genotype")[-1]["refs"]
    assert sorted(r.get("snp", {}).get("id") or r.get("id") for r in refs) == ["5:snv:A/G", "7:snv:C/T"]
    assert not any("_channel_tick" in r for r in refs)


def test_g4_9_find_hits_from_the_selection_summary_and_small_legacy_specs():
    """Codex audit 63 G4 #9: get_feature_selection()['hits'] (no stateSpec) raised 'Not a variant hub hit'; a legacy
    Find hit of a 1 bp insertion (one SV spec, no byDataset) passed decoding and was read by the SV engine."""
    from browser_client import BrowserClient
    from services.sv_events import SV_EVIDENCE_FLOOR
    from services import variant_genotype as vg
    assert BrowserClient.SV_EVIDENCE_FLOOR_BP == SV_EVIDENCE_FLOOR
    full = {"setId": "browser:variants-find", "hitId": "chr1|ins|500|400", "typeId": "var.sv", "chrom": "chr1", "start": 500,
            "end": 500, "datasets": ["A"], "stateSpec": {"kind": "sv", "t": "I", "length": 400}}
    c = BrowserClient.__new__(BrowserClient)
    c.get_feature_selection = lambda: {"refs": [{"kind": "sv", "source": "A", "id": "I:500:400", "hub_hit": full}]}
    summary = {"set_id": "browser:variants-find", "hit_id": "chr1|ins|500|400", "type_id": "var.sv", "label": None,
               "chrom": "chr1", "start": 500, "end": 500, "has_states": True}
    ref = c._genotype_ref(summary)
    assert ref["kind"] == "sv" and ref["sv"] == {"t": "I", "ref": 500, "len": 400} and ref["dataset_id"] == "A"
    # a freshly ticked pooled row, as snakeRef publishes it (pooled_hit, no hub_hit)
    c.get_feature_selection = lambda: {"refs": [{"kind": "sv", "source": "A", "id": "I:500:400", "dataset_id": "A", "chrom": "chr1",
                                                 "pooled_hit": full}]}
    assert c._genotype_ref(summary)["sv"]["len"] == 400
    c.get_feature_selection = lambda: {"refs": []}
    with pytest.raises(ValueError, match="selection summary"):
        c._genotype_ref(summary)
    small = dict(full, stateSpec={"kind": "sv", "t": "I", "length": 1})
    with pytest.raises(ValueError, match="below the SV rule"):
        c._genotype_ref({"set_id": "browser:variants-find", "hit": small})
    with pytest.raises(vg.GenotypeError, match="below the SV rule"):
        vg.parse_refs([{"kind": "sv", "id": "I:500:1", "label": "x", "chrom": "chr1", "dataset_id": "A",
                        "sv": {"t": "I", "ref": 500, "len": 1}, "hit": small}])


def test_m1_18_python_compare_of_a_snp_aliased_lift_insertion_takes_the_lift_target():
    """Codex audit 63 M1 #18: a Find row seen as a SNP call and a lift difference was refused as a SNP by Compare."""
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    target = {"target_id": "MAT:7", "revision": 1, "target_type": "geometry", "chrom": "chr3", "ref_start": 200, "ref_end": 200, "alt_bp": 1}
    pooled = {"setId": "browser:variants-find", "hitId": "chr3|ins|200|1|+T", "chrom": "chr3", "start": 199, "end": 200,
              "datasets": ["A", "L"], "stateSpec": {"kind": "snp", "byDataset": {
                  "A": {"kind": "snp", "snpId": "199:ins:ref/+1:T"},
                  "L": {"kind": "difference", "item_id": "MAT:7", "target": target}}}}
    ref = {"kind": "var-snp", "source": "browser:snp:A:k", "id": "snp:A:chr3:199:ins:ref/+1:T", "chrom": "chr3",
           "dataset_id": "A", "pooled_hit": pooled}
    out = c._variant_quant_ref(ref)
    assert out["kind"] == "difference" and out["dataset_id"] == "L" and out["target"] == target
    with pytest.raises(ValueError, match="Compare takes SVs"):
        c._variant_quant_ref({k: v for k, v in ref.items() if k != "pooled_hit"})


def test_g5_1_python_find_and_its_scans_carry_the_hidden_reads():
    """Codex audit 63 G5 #1: Python Find had no hidden-read input; its scans and the merge must read the same cohort."""
    c = Recorder2(snapshot={"variants_state": {"read_query": {}}})
    c.get_feature_selection = lambda: {"hidden_reads": {"ins": ["r2", "r1"], "other": ["z"]}}
    c.find_variants(("chrT", 1, 9), datasets=["ins"])
    scan, find = _posts(c, "/api/variants/snps")[-1], _posts(c, "/api/variants/find")[-1]
    scan_body = next(b for m, p, b, *_ in c.calls if m == "POST" and p == scan)
    find_body = next(b for m, p, b, *_ in c.calls if m == "POST" and p == find)
    assert scan_body["hidden_read_ids"] == ["r1", "r2"]
    assert find_body["hidden_reads"] == {"ins": ["r1", "r2"]}


@pytest.mark.parametrize("field", ["hub_hit", "hubHit", "pooled_hit", "pooledHit"])
def test_g5_10_a_saved_below_floor_find_row_is_refused_in_every_field(field):
    """Codex audit 63 G5 #10: a saved I:500:1 SV with its legacy Find hit under hub_hit / pooled_hit lost the hit and
    became an ordinary 1 bp SV."""
    c = BrowserClient.__new__(BrowserClient)
    legacy = {"setId": "browser:variants-find", "hitId": "find:x", "chrom": "chrT", "start": 500, "datasets": ["A"],
              "stateSpec": {"kind": "sv", "t": "I", "length": 1}}
    with pytest.raises(ValueError, match="below the SV rule"):
        c._genotype_ref({"kind": "sv", "id": "I:500:1", "dataset": "A", "chrom": "chrT", field: legacy})
    # a saved row at or over the floor keeps its hit (the server reads it by the ref's own rule)
    ok = dict(legacy, stateSpec={"kind": "sv", "t": "I", "length": 40})
    out = c._genotype_ref({"kind": "sv", "id": "I:500:40", "dataset": "A", "chrom": "chrT", field: ok})
    assert out["hit"]["hitId"] == "find:x"


def test_g5_10_the_server_refuses_the_hit_the_clients_now_send():
    from services.variant_genotype import GenotypeError, parse_refs
    legacy = {"setId": "browser:variants-find", "hitId": "find:x", "stateSpec": {"kind": "sv", "t": "I", "length": 1}}
    with pytest.raises(GenotypeError, match="below the SV rule"):
        parse_refs([{"kind": "sv", "id": "I:500:1", "dataset_id": "A", "sv": {"t": "I", "ref": 500, "len": 1}, "hit": legacy}])


def test_g5_13_named_find_datasets_keep_their_reference_view_and_subset():
    """Codex audit 63 G5 #13: find_variants(datasets=['d']) read the main chr1 view with no panel genome or subset,
    while find_variants() read d's chr2 scope on 'asm' with its subset."""
    state = {"read_query": {}, "find_scope": {"chrom": "chr2", "start": 10, "end": 300, "genome": "asm"},
             "dataset_genomes": {"d": "asm"}, "pools": {"asm": {"find": ["d"], "view": {"chrom": "chr2", "start": 10, "end": 300}}},
             "read_scope": {"d": {"read_ids": [], "chrom": "chr2"}}}
    for kw in ({}, {"datasets": ["d"]}):
        c = Recorder2(snapshot={"variants_state": state})
        c.find_variants(scan=False, **kw)
        [path] = _posts(c, "/api/variants/find")
        body = next(b for m, p, b, *_ in c.calls if m == "POST" and p == path)
        assert (body["chrom"], body["start"], body["end"]) == ("chr2", 10, 300), kw
        assert _q(path).get("panel_genome") == "asm", kw
        assert body["read_ids"] == {"d": []}, kw


def test_g5_13_python_compare_defaults_keep_each_datasets_alias():
    """Codex audit 63 G5 #13: Compare's default datasets were bare ids, so a lifted pool member lost its lift target
    (and was skipped) and a native one its own SV cluster."""
    target = {"target_id": "MAT:7", "revision": 1, "target_type": "geometry", "chrom": "chrT", "ref_start": 1000, "ref_end": 1000, "alt_bp": 40}
    pooled = {"setId": "browser:variants-find", "hitId": "find:r", "chrom": "chrT", "start": 1000, "end": 1000, "datasets": ["A", "B", "L"],
              "stateSpec": {"kind": "sv", "byDataset": {"A": {"kind": "sv", "t": "I", "length": 40, "start": 1000},
                                                        "B": {"kind": "sv", "t": "I", "length": 42, "start": 1003},
                                                        "L": {"kind": "difference", "item_id": "MAT:7", "target": target}}}}
    c = Recorder2(snapshot={"variants_state": {"read_query": {}, "dataset_genomes": {}, "pools": {"": {"find": ["A", "B", "L"]}}}})
    try:
        c.quantify_variant({"kind": "sv", "id": "I:1000:40", "dataset_id": "A", "chrom": "chrT", "pooled_hit": pooled})
    except Exception:  # noqa: BLE001 - only the request matters
        pass
    body = next(b for m, p, b, *_ in reversed(c.calls) if m == "POST" and isinstance(b, dict) and "datasets" in b and "ref" in b)
    assert body["datasets"] == ["A", {"dataset_id": "B", "sv": {"t": "I", "ref": 1003, "len": 42}},
                                {"dataset_id": "L", "target": target}]
    # named datasets get the same aliases; a dict the caller gives is kept (G7 #10)
    try:
        c.quantify_variant({"kind": "sv", "id": "I:1000:40", "dataset_id": "A", "chrom": "chrT", "pooled_hit": pooled},
                           datasets=["A", "B", {"dataset_id": "L", "target": dict(target, target_id="MINE")}])
    except Exception:  # noqa: BLE001 - only the request matters
        pass
    body = next(b for m, p, b, *_ in reversed(c.calls) if m == "POST" and isinstance(b, dict) and "datasets" in b and "ref" in b)
    assert body["datasets"] == ["A", {"dataset_id": "B", "sv": {"t": "I", "ref": 1003, "len": 42}},
                                {"dataset_id": "L", "target": dict(target, target_id="MINE")}]
    # a find_variants row's aliases are read the same way
    row = {"variantKey": "k", "chrom": "chrT", "start": 1000, "end": 1000,
           "aliases": [{"source": "sv", "dataset": "B", "t": "I", "ref": 1003, "len": 42}, {"source": "diff", "dataset": "L", "target": target}]}
    assert c._compare_aliases(row) == {"B": {"sv": {"t": "I", "ref": 1003, "len": 42}}, "L": {"target": target}}


def test_g5_22_python_compare_of_a_snp_resolves_a_handed_off_hit_too():
    """Codex audit 63 G5 #22: Python's SNP → comparable-alias resolution read only pooled_hit."""
    c = BrowserClient.__new__(BrowserClient)
    target = {"target_id": "MAT:7", "revision": 1, "target_type": "geometry", "chrom": "chr3", "ref_start": 200, "ref_end": 200, "alt_bp": 1}
    hub = {"setId": "browser:variants-find", "hitId": "h", "chrom": "chr3", "stateSpec": {"kind": "snp", "byDataset": {
        "A": {"kind": "snp", "snpId": "199:ins:ref/+1:T"}, "L": {"kind": "difference", "item_id": "MAT:7", "target": target}}}}
    ref = {"kind": "var-snp", "source": "browser:snp:A:k", "id": "snp:A:chr3:199:ins:ref/+1:T", "chrom": "chr3", "hub_hit": hub}
    out = c._variant_quant_ref(ref)
    assert out["kind"] == "difference" and out["dataset_id"] == "L" and out["target"] == target


def test_g5_14_python_inspect_sends_each_datasets_displayed_view():
    """Codex audit 63 G5 #14: Inspect's padded Find lookup is a search window; Spanning is judged on each dataset's
    displayed view (when it shows the focus), as useInspectData sends it."""
    state = {"read_query": {}, "dataset_genomes": {}, "pools": {"": {"find": ["ins", "far"]}},
             "dataset_views": {"ins": {"chrom": "chrT", "start": 14000, "end": 18000},
                               "far": {"chrT": None, "chrom": "chrT", "start": 0, "end": 100}}}
    c = Recorder2(snapshot={"variants_state": state})
    c.inspect_variant({"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT"}, graph=False)
    find = c.sent("POST", "/api/variants/find")[-1]
    assert find["views"] == {"ins": [14000, 18000], "far": None}


def test_g5_21_python_find_takes_the_insertion_options_for_its_scans_and_merge():
    """Codex audit 63 G5 #21: find_variants refused inserted_min_fraction / unknown_read_bases as unknown filters."""
    c = Recorder2(snapshot={"variants_state": {"read_query": {}}})
    c.find_variants(("chrT", 1, 9), datasets=["ins"], filters={"unknown_read_bases": "other", "inserted_min_fraction": 0.8})
    scan = next(b for m, p, b, *_ in c.calls if m == "POST" and p.startswith("/api/variants/snps"))
    find = next(b for m, p, b, *_ in c.calls if m == "POST" and p.startswith("/api/variants/find"))
    assert scan["unknown_read_bases"] == "other" and scan["inserted_min_fraction"] == 0.8
    assert find["snp_params"]["unknown_read_bases"] == "other" and find["snp_params"]["inserted_min_fraction"] == 0.8


def test_g5_12_a_tick_is_one_genotype_input_in_python_as_in_the_tab():
    """Codex audit 63 G5 #12 / G6 #10: a channel tick is one input per id and chromosome (the tab's genotypeInputs);
    an insertion id without bases ticked in two datasets is one column, read in each dataset."""
    c = Recorder2(snapshot={"variants_state": {"read_query": {}, "snp_ticks": [{"id": "99:ins:ref/+1", "chroms": ["chrT"], "datasets": ["A", "B"]}],
                                               "find_scope": {"dataset": "A", "chrom": "chrT", "start": 1, "end": 200}}})
    c.get_feature_selection = lambda: {"refs": []}
    c._selection_settled = lambda *a, **k: None
    try:
        c.genotype_groups(datasets=["A", "B"], region=("chrT", 1, 200))
    except Exception:  # noqa: BLE001 - the request is what is tested
        pass
    refs = c.sent("POST", "/api/variants/genotype")[-1]["refs"]
    assert [r.get("dataset_id") for r in refs] == ["A"], refs

    # an ordinary SNP id is one call whatever datasets a saved tick names (one column, as the tab)
    c.snapshot["variants_state"]["snp_ticks"] = [{"id": "5:snv:A/G", "chroms": ["chrT"], "datasets": ["A", "B"]},
                                                 {"id": "7:ins:ref/+1:T", "chroms": ["chrT"], "datasets": ["A", "B"]}]
    try:
        c.genotype_groups(datasets=["A", "B"], region=("chrT", 1, 200))
    except Exception:  # noqa: BLE001
        pass
    refs = c.sent("POST", "/api/variants/genotype")[-1]["refs"]
    assert len(refs) == 2, refs


def test_g6_13_python_linkage_and_carrier_status_read_the_displayed_cohort():
    """Codex audit 63 G6 #13: variant_linkage sent no subset nor hidden reads; carrier_status no displayed view."""
    snap = {"variants_state": {"read_query": {}, "read_scope": {"ins": {"read_ids": [], "chrom": "chrT"}},
                               "dataset_views": {"ins": {"chrom": "chrT", "start": 14000, "end": 18000}}}}
    c = Recorder2(snapshot=snap)
    c.get_feature_selection = lambda: {"hidden_reads": {"ins": ["x"]}}
    c.variant_linkage({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"}, region=("chrT", 1, 20000))
    body = c.sent("POST", "/api/variants/sv_linkage")[-1]
    assert (body.get("read_ids"), body.get("hidden_read_ids")) == ([], ["x"])
    try:
        c.carrier_status({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"})
    except Exception:  # noqa: BLE001 - the request is what is tested
        pass
    body = c.sent("POST", "/api/variants/carriers")[-1]
    assert body.get("view") == [14000, 18000] and body.get("hidden_read_ids") == ["x"], body
    # no region: the dataset's own panel view, never the main view (G7 #8)
    c.get_region = lambda: {"chrom": "chrT", "start": 14500, "end": 17500}
    c.variant_linkage({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"})
    body = c.sent("POST", "/api/variants/sv_linkage")[-1]
    assert (body["chrom"], body["start"], body["end"]) == ("chrT", 14000, 18000), body


def test_g6_11_python_find_of_a_named_dataset_reads_its_own_panel_view():
    """Codex audit 63 G6 #11: find_variants(datasets=["B"]) read Find's scope (A's view, chr1) instead of B's (chr2)."""
    c = Recorder2(snapshot={"variants_state": {"read_query": {},
                                               "find_scope": {"dataset": "A", "chrom": "chr1", "start": 1, "end": 500, "genome": None},
                                               "dataset_views": {"B": {"chrom": "chr2", "start": 10, "end": 900}},
                                               "read_scope": {"B": {"read_ids": [], "chrom": "chr2"}}}},
                  datasets=[{"id": "A", "data_type": "bam"}, {"id": "B", "data_type": "bam"}])
    c.get_feature_selection = lambda: {}
    c.find_variants(datasets=["B"], scan=False)
    body = c.sent("POST", "/api/variants/find")[-1]
    assert (body["chrom"], body["start"], body["end"]) == ("chr2", 10, 900), body
    assert body.get("read_ids") == {"B": []}, body


def test_g6_12_python_compare_aliases_prefer_the_pooled_hit_over_compact_aliases():
    """Codex audit 63 G6 #12: a browser selection's compact aliases hid the pooled hit's per-dataset geometry."""
    from browser_client import BrowserClient
    target = {"target_id": "d9", "revision": 2, "target_type": "geometry", "chrom": "chrT", "ref_start": 103, "ref_end": 103, "alt_bp": 41}
    raw = {"kind": "sv", "id": "I:100:40", "chrom": "chrT", "start": 100, "end": 100,
           "aliases": [{"dataset": "A", "source": "sv", "t": "I", "ref": 100, "len": 40},
                       {"datasetId": "B", "dataset": "B", "scan_key": "s-B", "id": "I:102:42"},
                       {"dataset": "L", "source": "diff", "id": "d9"}],
           "pooled_hit": {"setId": "browser:variants-find", "hitId": "find:x", "stateSpec": {"byDataset": {
               "B": {"kind": "sv", "t": "I", "start": 102, "length": 42}, "L": {"kind": "difference", "target": target}}}}}
    out = BrowserClient._compare_aliases(BrowserClient.__new__(BrowserClient), raw)
    assert out["A"] == {"sv": {"t": "I", "ref": 100, "len": 40}}
    assert out["B"] == {"sv": {"t": "I", "ref": 102, "len": 42}}
    assert out["L"] == {"target": target}


def test_g6_18_python_compare_takes_a_find_variants_row():
    """Codex audit 63 G6 #18: an ordinary Find row (kind 'ins') was refused before its aliases were read."""
    from browser_client import BrowserClient
    target = {"target_id": "MAT:7", "revision": 1, "target_type": "geometry", "chrom": "chr1", "ref_start": 200, "ref_end": 200, "alt_bp": 1}
    row = {"variantKey": "chr1|ins|200|1|+T", "kind": "ins", "chrom": "chr1", "start": 200, "end": 200, "length": 1,
           "aliases": [{"source": "snp", "id": "199:ins:ref/+1:T", "dataset": "ds1"}, {"source": "diff", "id": "MAT:7", "dataset": "L", "target": target}]}
    out = BrowserClient._variant_quant_ref(BrowserClient.__new__(BrowserClient), row)
    assert (out["kind"], out["dataset_id"], out["target"]) == ("difference", "L", target)


def test_g7_11_a_compact_lift_alias_fills_a_dataset_the_pooled_hit_does_not_cover():
    from browser_client import BrowserClient
    raw = {"kind": "sv", "id": "I:100:40", "chrom": "chrT", "start": 100, "end": 100, "variantKey": "chrT|ins|100|40",
           "aliases": [{"dataset": "A", "source": "sv", "t": "I", "ref": 100, "len": 40}, {"dataset": "L", "source": "diff", "id": "d9"}],
           "pooled_hit": {"setId": "browser:variants-find", "hitId": "find:x", "stateSpec": {"byDataset": {
               "A": {"kind": "sv", "t": "I", "start": 100, "length": 40}, "B": {"kind": "sv", "t": "I", "start": 102, "length": 42}}}}}
    out = BrowserClient._compare_aliases(BrowserClient.__new__(BrowserClient), raw)
    assert set(out) == {"A", "B", "L"} and out["L"]["target"]["target_id"] == "d9"


def test_g7_13_python_compare_of_a_mixed_sv_lift_row_takes_its_native_sv_first():
    from browser_client import BrowserClient
    target = {"target_id": "MAT:7", "revision": 1, "target_type": "geometry", "chrom": "chr1", "ref_start": 1003, "ref_end": 1003, "alt_bp": 101}
    row = {"variantKey": "chr1|ins|1000|100", "kind": "ins", "chrom": "chr1", "start": 1000, "end": 1000, "length": 100,
           "aliases": [{"source": "sv", "dataset": "A", "t": "I", "ref": 1000, "len": 100}, {"source": "diff", "id": "MAT:7", "dataset": "L", "target": target}]}
    out = BrowserClient._variant_quant_ref(BrowserClient.__new__(BrowserClient), row)
    assert (out["kind"], out["dataset_id"], out["sv"]["ref"]) == ("sv", "A", 1000)


def test_g7_14_python_genotype_sends_one_input_per_snp_id_and_chromosome():
    c = Recorder2(snapshot={"variants_state": {"read_query": {}, "snp_ticks": [{"id": "99:ins:ref/+1", "chroms": ["chrT"], "datasets": ["A"]}],
                                               "find_scope": {"dataset": "A", "chrom": "chrT", "start": 1, "end": 200}}})
    c.get_feature_selection = lambda: {"refs": [
        {"kind": "var-snp", "source": "s", "id": "snp:A:chrT:99:ins:ref/+1", "dataset_id": "A", "chrom": "chrT"},
        {"kind": "var-snp", "source": "s", "id": "snp:B:chrT:99:ins:ref/+1", "dataset_id": "B", "chrom": "chrT"}]}
    c._selection_settled = lambda *a, **k: None
    try:
        c.genotype_groups(datasets=["A", "B"], region=("chrT", 1, 200))
    except Exception:  # noqa: BLE001 - the request is what is tested
        pass
    refs = c.sent("POST", "/api/variants/genotype")[-1]["refs"]
    assert len(refs) == 1, refs
    # a replayed selection (refs given) too (G8 #11); the request counted, never the one before (G9 #13)
    n = len(c.sent("POST", "/api/variants/genotype"))
    try:
        c.genotype_groups(c.get_feature_selection()["refs"], datasets=["A", "B"], region=("chrT", 1, 200))
    except Exception:  # noqa: BLE001 - the request is what is tested
        pass
    assert len(c.sent("POST", "/api/variants/genotype")) == n + 1
    assert len(c.sent("POST", "/api/variants/genotype")[-1]["refs"]) == 1


def test_g9_4_12_python_genotype_dedupes_after_conversion_and_pools_every_inputs_dataset():
    """Codex audit 63 G9 #4 / #12: one SNP given from A and B (as var-snp refs, or as scan_snps() rows) is one input,
    and with no datasets named both A and B are pooled."""
    c = Recorder2(snapshot={"variants_state": {"read_query": {}, "find_scope": {"dataset": "A", "chrom": "chrT", "start": 1, "end": 200}}})
    c._selection_settled = lambda *a, **k: None
    refs = [{"kind": "var-snp", "source": "s", "id": "snp:A:chrT:99:snv:A/G", "dataset_id": "A", "chrom": "chrT"},
            {"kind": "var-snp", "source": "s", "id": "snp:B:chrT:99:snv:A/G", "dataset_id": "B", "chrom": "chrT"}]
    rows = [{"id": "99:snv:A/G", "pos": 99, "alleles": ["A", "G"], "kind": "snv", "dataset": d, "chrom": "chrT", "scan_key": f"k{d}"}
            for d in ("A", "B")]
    for given in (refs, rows):
        n = len(c.sent("POST", "/api/variants/genotype"))
        try:
            c.genotype_groups(given, region=("chrT", 1, 200))
        except Exception:  # noqa: BLE001 - the request is what is tested
            pass
        assert len(c.sent("POST", "/api/variants/genotype")) == n + 1, given
        body = c.sent("POST", "/api/variants/genotype")[-1]
        assert [r["id"] for r in body["refs"]] == ["99:snv:A/G"], body["refs"]
        assert sorted(body["datasets"]) == ["A", "B"], body["datasets"]


def test_g7_9_python_find_reads_a_named_datasets_own_view_without_a_find_scope():
    st = {"read_query": {}, "find_scope": None, "dataset_views": {"L": {"chrom": "chr2", "start": 100, "end": 500}},
          "read_scope": {"L": {"read_ids": [], "chrom": "chr2"}}, "dataset_genomes": {"L": "hg38", "A": None},
          "pools": {"hg38": {"find": ["L"]}, "": {"find": ["A"]}}}
    c = Recorder2(snapshot={"variants_state": st})
    try:
        c.find_variants(datasets=["L"], scan=False)
    except Exception:  # noqa: BLE001 - the request is what is tested
        pass
    body = c.sent("POST", "/api/variants/find")[-1]
    assert (body["chrom"], body["start"], body["end"], body["read_ids"]) == ("chr2", 100, 500, {"L": []})
    with pytest.raises(ValueError, match="different references"):
        c.find_variants(datasets=["L", "A"], scan=False)


def test_g7_7_python_carrier_status_of_a_graph_alias_sends_every_datasets_cohort():
    c = Recorder2(snapshot={"variants_state": {"read_query": {}, "read_scope": {"N": {"read_ids": [], "chrom": "chr3"}}}},
                  datasets=[{"id": "N", "data_type": "bam"}, {"id": "M", "data_type": "bam"}])
    c.get_feature_selection = lambda: {"hidden_reads": {"M": ["hx"]}}
    try:
        c.carrier_status({"kind": "graph-bubble", "id": "g", "source": 'browser:graph:reg1:{"a":1}:chr3', "chrom": "chr3", "start": 10, "end": 10})
    except Exception:  # noqa: BLE001 - the request is what is tested
        pass
    body = c.sent("POST", "/api/variants/carriers")[-1]
    assert (body.get("read_ids"), body.get("hidden_reads")) == ({"N": []}, {"M": ["hx"]}), body


def test_g8_3_a_pooled_replacement_rule_keeps_its_reference_span():
    from browser_client import BrowserClient
    raw = {"kind": "sv", "id": "I:1000:110", "chrom": "chrT", "start": 1000, "end": 1010,
           "pooled_hit": {"setId": "browser:variants-find", "hitId": "find:x", "stateSpec": {"byDataset": {
               "B": {"kind": "sv", "t": "I", "start": 1000, "length": 110, "ref_end": 1010, "end": 1010}}}}}
    out = BrowserClient._compare_aliases(BrowserClient.__new__(BrowserClient), raw)
    assert out["B"]["sv"] == {"t": "I", "ref": 1000, "len": 110, "end": 1010, "ref_len": 10}


def test_after_a_split_find_and_inspect_read_the_selected_split_panels_reads():
    """Batch 4 final cycle: after Split into panels by an SV, the snapshot's read scope of the source dataset is the
    selected split panel's reads (the insert-expanded Carriers' or the Reference's: splitCohort.test.ts); Find and
    Inspect read exactly that set, never the split's whole source, so their counts agree."""
    for reads in (["c1", "c2"], ["r1", "r2", "r3"]):
        c = Recorder2(snapshot={"variants_state": {"tab": "find", "pools": {"": {"find": ["ins"], "genotype": ["ins"]}},
                                                   "read_scope": {"ins": {"read_ids": reads, "chrom": "chrT"}}}})
        c.find_variants(("chrT", 1, 900), datasets=["ins"], scan=False)
        assert c.sent("POST", "/api/variants/find")[-1]["read_ids"] == {"ins": reads}
        n = len(c.sent("POST", "/api/variants/find"))
        try:
            c.inspect_variant({"chrom": "chrT", "pos": 15000, "len": 2000, "t": "I", "dataset": "ins"}, graph=False)
        except Exception:  # noqa: BLE001 - the recorder's reply is not this request's; the requests are what is tested
            pass
        # (Inspect's own Find request, counted: never the one before; G9 #13)
        assert len(c.sent("POST", "/api/variants/find")) == n + 1
        assert c.sent("POST", "/api/variants/find")[-1]["read_ids"] == {"ins": reads}
        native = [b for b in c.sent("POST", "/api/variants/carriers") if b.get("dataset_id") == "ins"]
        assert native and all(b.get("read_ids") == reads for b in native), c.sent("POST", "/api/variants/carriers")


def test_g9_8_python_scan_snps_with_no_dataset_reads_the_first_datasets_displayed_reads():
    """Codex audit 63 G9 #8: scan_snps(region=...) names the first loaded dataset (as the server resolves it) before
    its displayed and hidden reads are looked up."""
    c = Recorder2(snapshot={"variants_state": {"tab": "find", "read_scope": {"ins": {"read_ids": [], "chrom": "chrT"}}}})
    c._browser_hidden_reads = lambda ids: {"ins": ["hx"]} if "ins" in ids else {}
    c.scan_snps(region=("chrT", 1, 9))
    body = c.sent("POST", "/api/variants/snps")[-1]
    assert (body["dataset_id"], body["read_ids"], body["hidden_read_ids"]) == ("ins", [], ["hx"])
