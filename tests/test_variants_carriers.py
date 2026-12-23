"""The carrier façade, ``POST /api/variants/carriers`` (FiberBrowser 3.2.1 Variants; services/variant_carriers.py).

Goldens (tests/fixtures/variants/carriers_golden.json) were recorded on the unchanged 3.2.0 code paths (b4bb4c0fe)
before the façade existed; here the façade must reproduce them exactly, per source:

- native: the synthetic SV BAM's clusters through ``/api/sv/split`` under three policies;
- lifted: the synthetic live-lift fixture's insertion and deletion through ``difference_reads``;
- HG002 (skipped without the e2e environment: FIBERBROWSER_TEST_GRAPH_HELPER, _GRAPH_HPRC_PACKAGE, _LIFT_BAM,
  _LIFT_MAP, _LIFT_NATIVE): the heterozygous 310 bp insertion's graph carriers, native SV tiers and lift difference.

Also: one status vocabulary, the policy reaching each source (and not applying where a source has no tiers), the
cache, refusals, and the lifted/graph parts refused for public visitors and remote viewers.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

import variant_golden_builders as vb
from services import variant_carriers as vc

# Synthetic records without footprint calls (they test variant rules, not Min footprints): analyses read every record,
# as at "All reads, including uncalled" (3.1.3; tests/test_min_footprints_analyses.py tests the default itself).
pytestmark = pytest.mark.usefixtures("analyses_with_all_reads")

GOLDEN = json.loads((Path(__file__).resolve().parent / "fixtures" / "variants" / "carriers_golden.json").read_text())
POLICIES = {"default": None, "confirmed_only": {"includePutative": False},
            "all_tiers": {"includePutative": True, "includeConflicting": True, "includeAmbiguous": True}}


@pytest.fixture(autouse=True)
def _fresh_cache():
    vc.clear_cache()
    yield
    vc.clear_cache()


def _native_counts(out):
    """The split's [carriers, reference, not informative] from the façade's statuses."""
    c = out["counts"]
    return [c["carrier"], c["non_carrier"], c["not_covering"] + c["conflicting"] + c["ambiguous"] + c["other_allele"]]


# ── native (synthetic SV BAM) ───────────────────────────────────────────────

@pytest.fixture(scope="module")
def native(tmp_path_factory):
    return vb.native_sv_state(tmp_path_factory.mktemp("v0native"))


def _native_body(c, policy=None, **extra):
    g = GOLDEN["native_synthetic"]
    body = dict(source="native", dataset_id="sv", chrom=g["region"]["chrom"], start=g["region"]["start"],
                end=g["region"]["end"], t=c["t"], ref=c["ref"], len=c["len"], **extra)
    if c["t"] == "D":
        body["ref_end"] = c["end"]
    if policy is not None:
        body["policy"] = policy
    return body


def test_native_carriers_follow_min_footprints_at_the_browser_default(native, analyses_at_browser_default):
    """The module's default-path check (3.1.3): at the browser's default the synthetic records, which carry no
    footprint calls, are hidden as the read track hides them, so the carrier split reads none of them; the carrier
    cache does not serve the all-reads answer (its key carries the read filters)."""
    from services.signal_evidence import analysis_min_footprints_default, hide_uncalled_for_request
    c = GOLDEN["native_synthetic"]["clusters"][0]
    hidden = vc.carriers_sync(native, _native_body(c))
    with analysis_min_footprints_default(0), hide_uncalled_for_request(False):
        shown = vc.carriers_sync(native, _native_body(c))
    assert len(shown["reads"]) > 0 and len(hidden["reads"]) < len(shown["reads"])


def test_the_carrier_cache_key_carries_the_min_footprints_threshold_and_spanning():
    """Same uncalled rule, another threshold (or Spanning reads only): another cache key, so a carrier split read
    under 5 is never served at 10 (the old key had the uncalled rule and the read policy only)."""
    from services.signal_evidence import (analysis_min_footprints_default, hide_uncalled_for_request,
                                          min_footprints_for_request, read_filters_for_request)
    with hide_uncalled_for_request(True), analysis_min_footprints_default(5):
        with min_footprints_for_request(5):
            k5 = vc._request_key()
        with min_footprints_for_request(10):
            k10 = vc._request_key()
        with min_footprints_for_request(5), read_filters_for_request(spanning=True):
            k5s = vc._request_key()
    assert len({k5, k10, k5s}) == 3


def test_native_reproduces_the_recorded_split_counts_under_each_policy(native):
    g = GOLDEN["native_synthetic"]
    assert len(g["clusters"]) == 2
    for c in g["clusters"]:
        cid = f"{c['t']}:{c['ref']}:{c['len']}"
        for name, policy in POLICIES.items():
            out = vc.carriers_sync(native, _native_body(c, policy))
            want = g["splits"][cid][name]
            assert out["source"] == "native" and out["rule"] == "sv_events"
            assert out["raw"]["counts"] == want["counts"], (cid, name)
            assert out["raw"]["evidence_counts"] == want["evidence_counts"], (cid, name)
            assert out["raw"]["carriers_by"] == want["carriers_by"], (cid, name)
            assert _native_counts(out) == want["counts"], (cid, name)
            assert sum(out["tiers"].values()) == out["counts"]["carrier"]
            assert len(out["reads"]) == sum(want["counts"])
            assert {r["status"] for r in out["reads"]} <= set(vc.STATUSES)


def test_native_response_shape_and_variant_key(native):
    c = next(c for c in GOLDEN["native_synthetic"]["clusters"] if c["t"] == "I")
    out = vc.carriers_sync(native, _native_body(c))
    assert set(out) >= {"source", "rule", "variant", "policy", "policy_applies", "counts", "tiers", "datasets", "raw", "notes",
                        "statuses", "cached", "reads"}
    assert out["variant"]["variantKey"] == f"chrSV|ins|{c['ref']}|{vb_bucket(c['len'])}"
    assert out["policy"] == {"includePutative": True, "includeConflicting": False, "includeAmbiguous": False,
                             "includeDuplicates": False, "includeQcFail": False}
    assert out["datasets"][0]["dataset_id"] == "sv" and out["datasets"][0]["counts"] == out["counts"]
    assert all(out["policy_applies"].values())


def vb_bucket(n):
    from services.variant_identity import length_bucket
    return length_bucket(n)


def test_native_cache_is_per_policy_and_counts_only_on_request(native):
    c = GOLDEN["native_synthetic"]["clusters"][0]
    a = vc.carriers_sync(native, _native_body(c))
    b = vc.carriers_sync(native, _native_body(c))
    assert (a["cached"], b["cached"]) == (False, True) and a["counts"] == b["counts"]
    other = vc.carriers_sync(native, _native_body(c, {"includePutative": False}))
    assert other["cached"] is False
    lean = vc.carriers_sync(native, dict(_native_body(c), include_reads=False))
    assert "reads" not in lean and lean["cached"] is True and lean["counts"] == a["counts"]


def test_the_cache_follows_the_state_reads_and_the_server_cache_clear(native):
    c = GOLDEN["native_synthetic"]["clusters"][0]
    assert vc.carriers_sync(native, _native_body(c))["cached"] is False
    assert vc.carriers_sync(native, _native_body(c))["cached"] is True
    before = native.quality_filters
    native.set_quality_filters([{"layer": "*", "quality_name": "nq", "min_value": 1}])
    try:
        assert vc.carriers_sync(native, _native_body(c))["cached"] is False   # other reads: never a stale answer
    finally:
        native.set_quality_filters(before)
    from services.signal_evidence import read_policy_for_request
    with read_policy_for_request(include_duplicates=True):
        assert vc.carriers_sync(native, _native_body(c))["cached"] is False
    assert vc.carriers_sync(native, _native_body(c))["cached"] is True
    from services.read_auxiliary_endpoint import clear_cache_payload
    clear_cache_payload(native)
    assert vc.carriers_sync(native, _native_body(c))["cached"] is False


def test_native_refusals_keep_the_split_messages(native):
    c = GOLDEN["native_synthetic"]["clusters"][0]
    for body, status in ((dict(_native_body(c), t="X"), 400), (dict(_native_body(c), dataset_id="nope"), 404),
                         (dict(_native_body(c), policy={"includePutative": "no"}), 422),
                         (dict(_native_body(c), source="other"), 422), (dict(_native_body(c), start=None), 422)):
        with pytest.raises(vc.CarrierFacadeError) as err:
            vc.carriers_sync(native, body)
        assert err.value.status == status, body


def test_native_status_mapping():
    assert vc.native_status(0, {"level": "putative"}) == ("carrier", "putative", False)
    assert vc.native_status(1, None) == ("non_carrier", None, False)
    assert vc.native_status(2, {"level": "conflicting"}) == ("conflicting", None, False)
    assert vc.native_status(2, {"level": "ambiguous"}) == ("ambiguous", None, False)
    assert vc.native_status(2, {"level": "putative"}) == ("not_covering", "putative", True)
    assert vc.native_status(2, {"kind": "other"}) == ("other_allele", None, False)
    assert vc.native_status(2, None) == ("not_covering", None, False)


# ── lifted (synthetic live-lift fixture) ────────────────────────────────────

@pytest.fixture
def lifted(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    state, ds = vb.lift_evidence(tmp_path)
    try:
        yield state, ds
    finally:
        state.fasta.close()


def _lift_summary(out):
    by = {}
    for r in out["reads"]:
        hap = by.setdefault(r["hap"], {})
        hap[r["raw"]] = hap.get(r["raw"], 0) + 1
    return by


def test_lifted_reproduces_the_recorded_difference_reads(lifted):
    state, ds = lifted
    g = GOLDEN["lift_synthetic"]
    ins = vc.carriers_sync(state, dict(source="lifted", dataset_id="lift", hide_uncalled=False, **g["insertion"]["request"]))
    assert ins["rule"] == "lift_difference_reads"
    assert ins["raw"]["summary"] == g["insertion"]["summary"] == _lift_summary(ins)
    assert ins["counts"]["carrier"] == g["insertion"]["summary"]["MAT"]["hg002"]
    assert ins["counts"]["not_covering"] == g["insertion"]["summary"]["MAT"]["partial"]
    assert ins["variant"]["kind"] == "ins" and ins["policy_applies"]["includePutative"] is False
    dele = vc.carriers_sync(state, dict(source="lifted", dataset_id="lift", hide_uncalled=False, **g["deletion"]["request"]))
    assert dele["raw"]["summary"] == g["deletion"]["summary"]
    assert dele["counts"]["carrier"] == g["deletion"]["summary"]["MAT"]["deleted"]
    assert dele["variant"]["kind"] == "del" and dele["variant"]["alias"]["id"] == g["deletion"]["request"]["item_id"]
    # the source is inferred from a lifted dataset; tiers do not apply, so a tier policy changes nothing
    again = vc.carriers_sync(state, dict(dataset_id="lift", hide_uncalled=False, policy={"includePutative": False},
                                         **g["insertion"]["request"]))
    assert again["source"] == "lifted" and again["counts"] == ins["counts"]


def test_lift_status_mapping():
    m = vc.lift_status
    assert m({"allele": "hg002"}) == ("carrier", "confirmed")
    assert m({"allele": "deleted", "carries_deletion": True}) == ("carrier", "confirmed")
    assert [m({"allele": a})[0] for a in ("no_insertion", "grch38", "same_as_grch38", "partial", "no_coverage", "unknown",
                                          "other", "deleted")] == [
        "non_carrier", "non_carrier", "non_carrier", "not_covering", "not_covering", "ambiguous", "other_allele", "other_allele"]


def test_lifted_refusals(lifted, monkeypatch):
    state, ds = lifted
    g = GOLDEN["lift_synthetic"]["insertion"]["request"]
    with pytest.raises(vc.CarrierFacadeError) as err:
        vc.carriers_sync(state, dict(source="lifted", dataset_id="lift", **dict(g, chrom="chrNope")))
    assert err.value.status == 404
    with pytest.raises(vc.CarrierFacadeError) as err:
        vc.carriers_sync(state, dict(source="lifted", dataset_id="lift", **dict(g, end=g["pos"] + 60_000)))
    assert err.value.status == 422
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "0")
    with pytest.raises(vc.CarrierFacadeError) as err:
        vc.carriers_sync(state, dict(source="lifted", dataset_id="lift", **g))
    assert err.value.status == 409


def test_lifted_and_graph_sources_are_host_only(monkeypatch, lifted):
    state, ds = lifted
    from services import runtime
    monkeypatch.setattr(runtime, "get_public_mode", lambda: True)
    for body in (dict(source="lifted", dataset_id="lift", **GOLDEN["lift_synthetic"]["insertion"]["request"]),
                 dict(source="graph", registration_id="x", feature="ins:t:1-2:abcdef")):
        with pytest.raises(vc.CarrierFacadeError) as err:
            vc.carriers_sync(state, body)
        assert err.value.status == 403 and "public FiberBrowser server" in str(err.value)
    assert vc.host_only_refusal("native") is None


# ── routes ──────────────────────────────────────────────────────────────────

def test_route_answers_and_refuses_with_its_status(client, tmp_path):
    from sv_fixtures import write_sv_bam
    bam = write_sv_bam(tmp_path / "sv.bam")
    added = client.post("/api/datasets/add", json={"path": str(bam), "label": "sv"})
    assert added.status_code == 200 and added.json()["success"], added.text
    ds = added.json()["dataset"]["id"]
    try:
        c = next(c for c in GOLDEN["native_synthetic"]["clusters"] if c["t"] == "I")
        r = client.post("/api/variants/carriers", json=dict(_native_body(c), dataset_id=ds))
        assert r.status_code == 200, r.text
        assert r.json()["raw"]["counts"] == GOLDEN["native_synthetic"]["splits"][f"I:{c['ref']}:{c['len']}"]["default"]["counts"]
        r = client.post("/api/variants/carriers", json=dict(_native_body(c), dataset_id=ds, t="Q"))
        assert r.status_code == 400 and r.json()["detail"]
        assert client.post("/api/variants/carriers", content=b"[]").status_code == 422
        r = client.post("/api/variants/carriers", json={"source": "graph", "registration_id": "x", "feature": "ins:t:1-2"})
        assert r.status_code in (404, 409, 503), r.text   # no package registered here (or no helper): refused, never 500
    finally:
        client.delete(f"/api/datasets/{ds}")


# ── HG002 demo slice (the e2e environment) ──────────────────────────────────

@pytest.fixture(scope="module")
def hg002(tmp_path_factory):
    env = vb.hg002_env()
    if env is None:
        pytest.skip("Set FIBERBROWSER_TEST_GRAPH_HELPER, _GRAPH_HPRC_PACKAGE, _LIFT_BAM, _LIFT_MAP and _LIFT_NATIVE "
                    "(the e2e environment) for the HG002 goldens")
    from services.graph_panel import analysis, service
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FIBERBROWSER_GRAPH_HELPER", env["helper"])
        mp.setenv("FIBERBROWSER_GRAPH_REGISTRY", str(tmp_path_factory.mktemp("graph") / "registry.json"))
        mp.delenv("FIBERBROWSER_GRAPH_PACKAGES", raising=False)
        mp.setenv("FIBERBROWSER_LIVE_LIFT", "1")
        service.reset_for_tests()
        analysis.clear_caches()
        import plugins
        before = plugins._context
        st = vb.hg002_state(env)
        try:
            yield st, env
        finally:
            plugins._context = before   # the session's app keeps its own analysis context
            service.reset_for_tests()
            analysis.clear_caches()


def _hg002_run(st, env, fn):
    from services.graph_panel import service

    async def main():
        try:
            reg = await vb.hg002_registration(env["hprc"])
            return await fn(reg)
        finally:
            await service.shutdown()
    return asyncio.run(main())


def test_hg002_heterozygous_310_bp_insertion_every_source_reproduces_its_recorded_counts(hg002):
    st, env = hg002
    from services.graph_panel import carriers as gcar
    h = GOLDEN["hg002"]

    async def go(reg):
        feats = await gcar.list_features(reg, vb.HG002_TARGET, *vb.HG002_WINDOW, min_bp=300)
        het = vb.pick_het_insertion(feats)
        base = {"registration_id": reg.id, "revisions": reg.revisions}
        graph = await vc.carriers(st, dict(base, source="graph", feature=het["id"]))
        j = het["hi"]
        cl = h["native"]["clusters"][0]
        natives = {}
        for name, policy in POLICIES.items():
            natives[name] = await vc.carriers(st, dict(source="native", dataset_id="native", chrom="chr3", start=j - 2000,
                                                       end=j + 2000, t="I", ref=j + cl["ref_offset"], len=cl["len"],
                                                       **({"policy": policy} if policy else {})))
        lift = h["lift"][0]
        from services.lift.differences import differences_for_region
        items = differences_for_region(st, st.datasets["lifted"], "chr3", j - 2000, j + 2000)["items"]
        item = next(i for i in items if i["kind"] == lift["kind"] and i["t_start"] == j + lift["t_offset"]
                    and i["alt_bp"] == lift["alt_bp"] and i["hap_label"] == lift["hap_label"])
        lifted = await vc.carriers(st, dict(source="lifted", dataset_id="lifted", chrom="chr3", pos=item["t_start"],
                                            end=item["t_end"], item_id=item["id"]))
        return het, graph, natives, lifted
    het, graph, natives, lifted = _hg002_run(st, env, go)
    assert het["bp"] == h["bp"] == 310 and het["lo"] == het["hi"] - 1
    # graph: the same counts per path, and in total, as /api/graph/carriers on 3.2.0
    names = {"carrier": "carrier", "non-carrier": "non_carrier", "not covering": "not_covering"}
    assert graph["raw"]["counts"] == h["graph"]["counts"]
    assert {names[k]: v for k, v in h["graph"]["counts"].items()} == {k: graph["counts"][k] for k in names.values()}
    got_obs = [{k: o[k] for k in ("dataset", "binding", "path_status", "counts")} for o in graph["raw"]["observations"]]
    canon = lambda x: json.dumps(x, sort_keys=True)  # noqa: E731
    assert sorted(got_obs, key=canon) == sorted(h["graph"]["observations"], key=canon)
    for o in h["graph"]["observations"]:
        if o["dataset"] == "native":
            d = next(d for d in graph["datasets"] if d["dataset_id"] == "native")
            assert d["counts"]["carrier"] == o["counts"]["carrier"] and d["counts"]["non_carrier"] == o["counts"]["non-carrier"]
    # native SV tiers: the split under each policy
    for s in h["native"]["splits"]:
        out = natives[s["policy"]]
        assert out["raw"]["counts"] == s["counts"] and out["raw"]["evidence_counts"] == s["evidence_counts"], s["policy"]
        assert _native_counts(out) == s["counts"]
    assert natives["default"]["tiers"] == {"confirmed": 40, "putative": 3}
    assert natives["confirmed_only"]["tiers"] == {"confirmed": 40}
    # lift difference
    assert lifted["raw"]["summary"] == h["lift"][0]["summary"]
    assert lifted["counts"]["carrier"] == h["lift"][0]["summary"]["MAT"]["hg002"]
    assert lifted["counts"]["non_carrier"] == h["lift"][0]["summary"]["PAT"]["no_insertion"]
    # one variant: the three sources' records are one variant by the identity layer
    from services.variant_identity import group_variants
    recs = [dict(source=s, chrom=o["variant"]["chrom"], kind=o["variant"]["kind"], start=o["variant"]["start"],
                 end=o["variant"]["end"], length=o["variant"]["length"], id=s, dataset=s)
            for s, o in (("sv", natives["default"]), ("diff", lifted), ("graph", graph))]
    [group] = group_variants(recs)
    assert group["matched"] and len(group["records"]) == 3


# ── the displayed cohort: every summary is the cohort's (Codex audit 63 G5 #2) ──

def _zero(d) -> bool:
    if isinstance(d, dict):
        return all(_zero(v) for v in d.values())
    if isinstance(d, list):
        return all(_zero(v) for v in d)
    return not isinstance(d, (int, float)) or isinstance(d, bool) or d == 0


@pytest.mark.parametrize("scope", ["empty_subset", "all_hidden"])
def test_g5_2_native_summaries_are_the_cohorts(native, scope):
    c = next(c for c in GOLDEN["native_synthetic"]["clusters"] if c["t"] == "I")
    every = vc.carriers_sync(native, _native_body(c))
    names = [r["id"] for r in every["reads"]]
    assert names
    body = _native_body(c, read_ids=[]) if scope == "empty_subset" else _native_body(c, hidden_read_ids=names)
    out = vc.carriers_sync(native, body)
    assert _zero(out["counts"]) and out["reads"] == []
    assert _zero(out["raw"]["counts"]) and _zero(out["raw"]["evidence_counts"]), out["raw"]


@pytest.mark.parametrize("scope", ["empty_subset", "all_hidden"])
def test_g5_2_lifted_summaries_are_the_cohorts(lifted, scope):
    state, ds = lifted
    g = GOLDEN["lift_synthetic"]
    every = vc.carriers_sync(state, dict(source="lifted", dataset_id="lift", hide_uncalled=False, **g["insertion"]["request"]))
    names = sorted({r["read"] for r in every["reads"]})
    assert names
    extra = {"read_ids": []} if scope == "empty_subset" else {"hidden_read_ids": names}
    out = vc.carriers_sync(state, dict(source="lifted", dataset_id="lift", hide_uncalled=False, **extra, **g["insertion"]["request"]))
    assert _zero(out["counts"]) and out["reads"] == [] and _zero(out["raw"]["summary"])
    # a record named by its record key is that record: kept by an include of its key, as by its QNAME
    one = every["reads"][0]
    from services.lift.cohort import record_key
    keyed = vc.carriers_sync(state, dict(source="lifted", dataset_id="lift", hide_uncalled=False,
                                         read_ids=[str(record_key(one["id"]) or one["id"])], **g["insertion"]["request"]))
    assert [r["read"] for r in keyed["reads"]] == [one["read"]]


def test_g5_14_native_carriers_judge_spanning_on_the_callers_view_only(native, monkeypatch):
    """Codex audit 63 G5 #14: the façade never judged Spanning reads only, even when its caller had the panel view;
    a window with no view (padding) still never judges it."""
    import services.signal_evidence as se
    monkeypatch.setattr(se, "request_spanning", lambda: True)
    c = next(c for c in GOLDEN["native_synthetic"]["clusters"] if c["t"] == "I")
    body = _native_body(c)
    every = vc.carriers_sync(native, body)
    assert every["reads"]
    # (a view no molecule spans: nobody is read)
    lo = int(body["start"])
    narrow = vc.carriers_sync(native, dict(body, view=[max(0, lo - 10_000_000), lo + 10_000_000]))
    assert narrow["reads"] == [] and _zero(narrow["counts"])
    # no view: as before, never judged
    assert len(vc.carriers_sync(native, body)["reads"]) == len(every["reads"])


def test_g8_7_a_graph_alias_counts_with_the_requests_spanning_reads_only(monkeypatch):
    """Codex audit 63 G8 #7: the graph façade read options.spanning only (default off) under Spanning reads only."""
    import asyncio
    from types import SimpleNamespace
    from services import signal_evidence as se
    from services.graph_panel import carriers as gcar, service
    import routers.graph_panel as rgp
    seen = []

    async def ready():
        return SimpleNamespace(available=True)
    monkeypatch.setattr(service, "ensure_ready", ready)
    monkeypatch.setattr(rgp, "_registration", lambda rid: SimpleNamespace(id=rid, revisions={}))
    monkeypatch.setattr(rgp, "_checked", lambda body, reg: None)

    def record(opts):
        seen.append(dict(opts or {}))
        raise gcar.CarrierError("stop")
    monkeypatch.setattr(gcar, "normalize_options", record)
    body = {"source": "graph", "registration_id": "r", "feature": "ins:t:1-2"}
    for spanning, options in ((True, None), (True, {"spanning": False}), (None, None)):
        token = se._spanning.set(spanning)
        try:
            with pytest.raises(vc.CarrierFacadeError):
                asyncio.run(vc._graph(SimpleNamespace(datasets={}), dict(body, **({"options": options} if options is not None else {})),
                                      vc.EvidencePolicy(), True))
        finally:
            se._spanning.reset(token)
    assert [o.get("spanning") for o in seen] == [True, False, None]
