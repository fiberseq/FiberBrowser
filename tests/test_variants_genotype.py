"""The genotype engine, ``POST /api/variants/genotype`` (FiberBrowser 3.2.1 Variants, V5; services/variant_genotype.py),
and the shared evidence policy in the hub's per-read states (services/variant_states.py, services/hub/provider_states.py).

Goldens (tests/fixtures/variants/genotype_golden.json) were recorded on the unchanged 3.2.0 code paths (b4bb4c0fe):
the SNP split / group, Combinations, the SV combo and SNP + SV combinations (all ``/api/variants/alleles``) and the
hub's ``/api/features/states`` for the same refs. Here:

- the engine reproduces every old path's groups and counts exactly;
- the hub without a policy (a 3.2.0 request) gives exactly 3.2.0's states;
- with the policy, the hub counts what Genotype counts (parity: the same reads in the same patterns), the hub's
  native SV states follow the SV split (putative carriers by the policy; deletions read per molecule) and its SNP states
  the SNP scan's reader;
- the engine's two paths (alleles; per-read states joined per read) agree on the same native refs;
- HG002 (with the e2e environment): the 310 bp insertion's SV combo, its policy tiers in the hub, and the graph split
  by carrier through the engine (the counts /api/graph/carriers gives on 3.2.0).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

import variant_golden_builders as vb
from services import variants_endpoint as ve
from services.feature_states import feature_states
from services.variant_genotype import GenotypeError, _hit_for, genotype, genotype_sync, group_key

# Synthetic records without footprint calls (they test variant rules, not Min footprints): analyses read every record,
# as at "All reads, including uncalled" (3.1.3; tests/test_min_footprints_analyses.py tests the default itself).
pytestmark = pytest.mark.usefixtures("analyses_with_all_reads")

FIX = Path(__file__).resolve().parent / "fixtures" / "variants"
GOLDEN = json.loads((FIX / "genotype_golden.json").read_text())
CARRIERS = json.loads((FIX / "carriers_golden.json").read_text())


def _groups(d):
    return [{"label": g["label"], "kind": g["kind"], "count": g["count"], "alleles": g.get("alleles")} for g in d["groups"]]


def _same(entry, recorded):
    assert _groups(entry) == recorded["groups"]
    for k in ("n_reads", "covering", "placed", "distinct", "threshold"):
        if k in recorded:
            assert entry.get(k) == recorded[k], k
    assert ((entry.get("phase") or {}).get("diploid")) == recorded["phase"]


def _hub(state, hits, policy=None):
    feats = [dict(kind="hub-hit", source=h["setId"], id=h["hitId"], hub_hit=h) for h in hits]
    return feature_states(state, feats, policy)


def _hub_summary(res):
    return {"features": [{"members": f["members"], "evaluated": f["evaluated"]} for f in res["features"]],
            "patterns": {ds: vb.pattern_counts(res["by_dataset"], ds) for ds in res["by_dataset"]}}


@pytest.fixture(autouse=True)
def _fresh():
    ve.clear_cache()
    yield
    ve.clear_cache()


# ── SV synthetic ────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def sv(tmp_path_factory):
    return vb.native_sv_state(tmp_path_factory.mktemp("v5sv"))


def _sv_refs(clusters, dataset="sv"):
    return [dict(kind="sv", id=f"{c['t']}:{c['ref']}:{c['len']}", dataset_id=dataset,
                 sv=dict(t=c["t"], ref=c["ref"], len=c["len"], **({"end": c["end"]} if c.get("end") else {}))) for c in clusters]


def _region(g):
    r = g["region"]
    return dict(chrom=r["chrom"], start=r["start"], end=r["end"])


def test_sv_combo_and_single_sv_groups_reproduce_the_recorded_3_2_0_groups(sv):
    g = GOLDEN["sv_synthetic"]
    clusters = ve.svs_payload(sv, dict(g["region"]))["clusters"]
    assert [dict(t=c["t"], ref=c["ref"], len=c["len"]) for c in clusters] == g["svs"]
    refs = _sv_refs(clusters)
    for name, policy in {"default": None, "confirmed_only": {"includePutative": False}}.items():
        for partial in (False, True):
            res = genotype_sync(sv, dict(_region(g), refs=refs, partial=partial, auto_phase=False,
                                         **({"policy": policy} if policy else {})))
            [entry] = res["datasets"]
            assert entry["engine"] == "alleles" and entry["dataset_id"] == "sv"
            _same(entry, g["combo"][f"{name}/partial={partial}"])
            assert sum(len([1 for v in entry["assignments"].values() if v == grp["id"]]) for grp in entry["groups"]) == entry["n_reads"]
    for ref in refs:
        [entry] = genotype_sync(sv, dict(_region(g), refs=[ref], auto_phase=False))["datasets"]
        _same(entry, g["single"][ref["id"]])


def test_the_hub_without_a_policy_keeps_its_3_2_0_states(sv):
    g = GOLDEN["sv_synthetic"]
    assert _hub_summary(_hub(sv, g["hub_hits"])) == g["hub"]


def test_with_the_policy_the_hub_reads_native_svs_as_the_split_does(sv):
    """The 3.2.0 hub missed the deletion's carriers (its per-record rule saw the reads cut at the deletion); with the
    policy it counts the split's carriers and reference reads."""
    g = GOLDEN["sv_synthetic"]
    res = _hub(sv, g["hub_hits"], {})
    assert res["policy"]["includePutative"] is True
    splits = CARRIERS["native_synthetic"]["splits"]
    for f, hit in zip(res["features"], g["hub_hits"]):
        t, ref, length = hit["hitId"].split(":")[2:]
        carriers, reference, _ni = splits[f"{t}:{ref}:{length}"]["default"]["counts"]
        assert f["members"].get("sv", 0) == carriers
        assert f["evaluated"]["sv"] == carriers + reference


def test_genotype_and_hub_combinations_count_the_same_reads_for_the_same_refs(sv):
    """Parity (design §2.4): the reads in each fully called pattern are the same in Genotype and in the hub's
    per-read states (Combinations, Associate and Quantify by selection read these) under the same policy."""
    g = GOLDEN["sv_synthetic"]
    clusters = ve.svs_payload(sv, dict(g["region"]))["clusters"]
    refs = _sv_refs(clusters)
    for policy in ({}, {"includePutative": False}, {"includePutative": True, "includeConflicting": True, "includeAmbiguous": True}):
        res = genotype_sync(sv, dict(_region(g), refs=refs, policy=policy, min_fraction=0, min_reads=1))
        [entry] = res["datasets"]
        hub = _hub(sv, [_hit_for(r, "sv", g["region"]["chrom"]) for r in refs], policy)
        _assert_parity(entry, hub, "sv")


def _assert_parity(entry, hub, dataset, letters=None):
    """Every read Genotype places in a fully called pattern carries that pattern in the hub's states, and the hub's
    fully called reads are exactly those."""
    by_group = {grp["id"]: grp for grp in entry["groups"]}
    genotype_reads = {}
    for read, gid in entry["assignments"].items():
        grp = by_group[gid]
        if grp["kind"] != "combo" or "?" in grp["alleles"]:
            continue
        genotype_reads[read] = tuple(grp["alleles"])
    hub_rows = {read: chars for read, chars in hub["by_dataset"].get(dataset, {}).items() if "." not in chars}
    assert set(genotype_reads) == set(hub_rows)
    for read, alleles in genotype_reads.items():
        want = "".join(("1" if a in ("+",) else "0" if a in ("-",) else letters[i][a]) for i, a in enumerate(alleles))
        assert hub_rows[read] == want, read


# ── SNPs ────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def snp(tmp_path_factory):
    state, _fasta = vb.snp_state(tmp_path_factory.mktemp("v5snp"))
    return state


def _snp_refs(snps, dataset):
    return [dict(kind="snp", id=s["id"], dataset_id=dataset, snp=dict(id=s["id"], pos=s["pos"], kind=s["kind"],
                                                                     alleles=s["alleles"], alt=s.get("alt"), length=s.get("length") or 1))
            for s in snps]


def test_snp_split_group_combinations_informative_and_hp_reproduce_3_2_0(snp):
    g = GOLDEN["snp_synthetic"]
    snps = ve.snps_payload(snp, dict(g["region"]))["snps"]
    assert [s["id"] for s in snps] == g["ids"]
    refs = _snp_refs(snps, "snp")
    for ref in refs:
        [entry] = genotype_sync(snp, dict(_region(g), refs=[ref]))["datasets"]
        _same(entry, g["single"][ref["id"]])
    for partial in (False, True):
        [entry] = genotype_sync(snp, dict(_region(g), refs=refs, partial=partial))["datasets"]
        _same(entry, g["combo"][f"partial={partial}"])
    [entry] = genotype_sync(snp, dict(_region(g), source="informative", datasets=["snp"], partial=True))["datasets"]
    _same(entry, g["informative"])
    [entry] = genotype_sync(snp, dict(_region(g), source="hp", datasets=["snp"]))["datasets"]
    _same(entry, g["hp"])


def test_snp_hub_states_keep_3_2_0_and_agree_with_genotype_under_the_policy(snp):
    g = GOLDEN["snp_synthetic"]
    snps = ve.snps_payload(snp, dict(g["region"]))["snps"]
    hits = [vb.snp_hit("snp", g["region"]["chrom"], s) for s in snps]
    assert _hub_summary(_hub(snp, hits)) == g["hub"]
    refs = _snp_refs(snps, "snp")
    [entry] = genotype_sync(snp, dict(_region(g), refs=refs, min_fraction=0, min_reads=1))["datasets"]
    letters = [{s["alt"]: "1", **{a: "0" for a in s["alleles"] if a != s["alt"]}} for s in snps]
    _assert_parity(entry, _hub(snp, hits, {}), "snp", letters)


# ── SNPs + SVs ──────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def snpsv(tmp_path_factory):
    return vb.snp_sv_state(tmp_path_factory.mktemp("v5snpsv"))


def _snpsv_refs(state):
    g = GOLDEN["snp_sv_synthetic"]
    clusters = ve.svs_payload(state, dict(g["region"]))["clusters"]
    snps = []
    for sid in g["ids"]:
        pos, _k, pair = sid.split(":", 2)
        a, b = pair.split("/")
        snps.append(dict(id=sid, pos=int(pos), kind="snv", alleles=[a, b], alt=b, length=1))
    return snps, _snp_refs(snps, "snpsv"), _sv_refs(clusters, "snpsv")


def test_snp_and_sv_combinations_reproduce_3_2_0(snpsv):
    g = GOLDEN["snp_sv_synthetic"]
    _snps, snp_refs, sv_refs = _snpsv_refs(snpsv)
    for partial in (False, True):
        [entry] = genotype_sync(snpsv, dict(_region(g), refs=snp_refs + sv_refs, partial=partial, auto_phase=False))["datasets"]
        _same(entry, g["combo"][f"all/partial={partial}"])
    ins = [r for r in sv_refs if r["sv"]["t"] == "I"]
    [entry] = genotype_sync(snpsv, dict(_region(g), refs=snp_refs[:1] + ins, auto_phase=False))["datasets"]
    _same(entry, g["combo"]["snp1+ins"])
    for ref in snp_refs:
        [entry] = genotype_sync(snpsv, dict(_region(g), refs=[ref]))["datasets"]
        _same(entry, g["single"][ref["id"]])


def test_snp_and_sv_hub_parity_and_3_2_0_hub_states(snpsv):
    g = GOLDEN["snp_sv_synthetic"]
    snps, snp_refs, sv_refs = _snpsv_refs(snpsv)
    chrom = g["region"]["chrom"]
    hits = [_hit_for(r, "snpsv", chrom) for r in snp_refs + sv_refs]
    # 3.2.0 hub: SNP states decode supplementary records (3 split reads more than the SNP split counts).
    assert [f["evaluated"] for f in _hub(snpsv, hits)["features"]] == [f["evaluated"] for f in g["hub"]["features"]]
    [entry] = genotype_sync(snpsv, dict(_region(g), refs=snp_refs + sv_refs, min_fraction=0, min_reads=1))["datasets"]
    letters = [{s["alt"]: "1", **{a: "0" for a in s["alleles"] if a != s["alt"]}} for s in snps] + [None, None]
    _assert_parity(entry, _hub(snpsv, hits, {}), "snpsv", letters)


def test_the_engines_two_paths_agree_on_the_same_native_refs(snpsv):
    """A mix with a non-native ref goes through the hub's per-read states joined per read; on native refs it counts
    the same patterns as /api/variants/alleles (only reads outside the variants' windows, not informative, differ)."""
    g = GOLDEN["snp_sv_synthetic"]
    _snps, snp_refs, sv_refs = _snpsv_refs(snpsv)
    chrom = g["region"]["chrom"]
    refs = snp_refs[:1] + [r for r in sv_refs if r["sv"]["t"] == "I"]
    [alleles] = genotype_sync(snpsv, dict(_region(g), refs=refs))["datasets"]
    as_hits = [dict(r, kind="difference", hit=_hit_for(r, "snpsv", chrom)) for r in refs]
    [states] = genotype_sync(snpsv, dict(_region(g), refs=as_hits))["datasets"]
    assert alleles["engine"] == "alleles" and states["engine"] == "states"
    combos = lambda e: sorted(grp["count"] for grp in e["groups"] if grp["kind"] == "combo")  # noqa: E731
    assert combos(alleles) == combos(states) == [4, 4, 5, 6]


# ── pooled datasets, the table and refusals ─────────────────────────────────

def test_pooled_datasets_line_up_in_one_table_and_a_dataset_without_reads_says_why(snpsv):
    g = GOLDEN["snp_sv_synthetic"]
    from types import SimpleNamespace
    snpsv.datasets["notes"] = SimpleNamespace(id="notes", data_type="bigbed", paths=[], available_layers={})
    try:
        _snps, snp_refs, sv_refs = _snpsv_refs(snpsv)
        res = genotype_sync(snpsv, dict(_region(g), refs=snp_refs[:1], datasets=["snpsv", "notes"]))
    finally:
        snpsv.datasets.pop("notes")
    a, b = res["datasets"]
    assert a["engine"] == "alleles" and b["engine"] is None and b["notes"]
    keys = [r["key"] for r in res["table"]]
    assert keys[:2] == [group_key(x) for x in a["groups"] if x["kind"] == "combo"][:2]
    for row in res["table"]:
        assert set(row["counts"]) == {"snpsv"}
        assert row["shares"]["snpsv"] == pytest.approx(row["counts"]["snpsv"] / a["n_reads"])


def test_refusals(sv):
    g = GOLDEN["sv_synthetic"]
    with pytest.raises(GenotypeError):
        genotype_sync(sv, dict(_region(g), refs=[]))
    with pytest.raises(GenotypeError):
        genotype_sync(sv, dict(_region(g), refs=[dict(kind="graph", id="x")]))   # no hit
    with pytest.raises(GenotypeError):
        genotype_sync(sv, dict(_region(g), refs=[dict(kind="sv", id="x", sv=dict(t="X", ref=1, len=1))]))
    with pytest.raises(GenotypeError) as e:
        genotype_sync(sv, dict(_region(g), refs=_sv_refs([dict(t="I", ref=i, len=10) for i in range(5)])))
    assert e.value.status == 413
    with pytest.raises(ValueError):
        genotype_sync(sv, dict(_region(g), refs=_sv_refs([dict(t="I", ref=14000, len=400)]), policy={"bogus": True}))
    # Haplotype groups need a lifted dataset: the native one says why.
    res = genotype_sync(sv, dict(_region(g), source="haplotype", datasets=["sv"]))
    assert res["datasets"][0]["engine"] is None and "lifted" in res["datasets"][0]["notes"][0]


def test_route_and_access(client, tmp_path):
    from sv_fixtures import write_sv_bam
    bam = write_sv_bam(tmp_path / "sv.bam")
    resp = client.post("/api/datasets/add", json={"path": bam, "label": "sv5"})
    assert resp.status_code == 200, resp.text
    ds = resp.json()["dataset"]["id"]
    try:
        g = GOLDEN["sv_synthetic"]
        body = dict(_region(g), refs=_sv_refs([dict(t=s["t"], ref=s["ref"], len=s["len"]) for s in g["svs"]], ds),
                    auto_phase=False)
        r = client.post("/api/variants/genotype", json=body)
        assert r.status_code == 200, r.text
        assert [x["count"] for x in r.json()["datasets"][0]["groups"]] == [x["count"] for x in g["combo"]["default/partial=False"]["groups"]]
        bad = client.post("/api/variants/genotype", json=dict(_region(g), refs=[dict(kind="nope")]))
        assert bad.status_code == 422
        # features/states takes the policy (and refuses a malformed one)
        hits = g["hub_hits"]
        hits = [dict(h, datasets=[ds]) for h in hits]
        feats = [dict(kind="hub-hit", source=h["setId"], id=h["hitId"], hub_hit=h) for h in hits]
        s = client.post("/api/features/states", json={"features": feats, "policy": {"includePutative": True}})
        assert s.status_code == 200, s.text
        assert s.json()["policy"]["includePutative"] is True
        assert client.post("/api/features/states", json={"features": feats, "policy": {"x": 1}}).status_code == 422
    finally:
        client.delete(f"/api/datasets/{ds}")


def test_lifted_and_graph_refs_are_host_only(sv, monkeypatch):
    from services import runtime
    monkeypatch.setattr(runtime, "get_public_mode", lambda: True)
    hit = dict(setId="browser:graph", hitId="g", chrom="chrSV", start=1, end=1, stateSpec=dict(kind="graph"), datasets=["sv"])
    with pytest.raises(GenotypeError) as e:
        asyncio.run(genotype(sv, dict(chrom="chrSV", start=0, end=100, refs=[dict(kind="graph", id="g", hit=hit)])))
    assert e.value.status == 403


# ── lift synthetic: the hub's lifted states, 3.2.0's without a policy, the lift rule's with it ─────────

def test_lift_difference_states_keep_3_2_0_without_a_policy_and_follow_the_lift_rule_with_it(tmp_path):
    """3.2.0's hub read a lifted difference through the difference inspector's molecule calls over the window's
    records, listing a record under both its alignment key and its lift key (here 9 carriers for 3 reads). With the
    policy it reads the live-lift difference reads' allele (/api/lift/difference_reads, the façade's lifted source:
    Find's lifted cells and Inspect's card), one state per record key, and Genotype counts the same."""
    from live_lift_fixtures import TARGET
    from services.lift import differences as diff
    from services.signal_evidence import hide_uncalled_for_request
    from services import variant_carriers as vc
    state, ds = vb.lift_evidence(tmp_path)
    g = GOLDEN["lift_synthetic"]
    lift = CARRIERS["lift_synthetic"]
    want = {"insertion:6010": lift["insertion"]["summary"]["MAT"].get("hg002", 0),
            "deletion:4000": lift["deletion"]["summary"]["MAT"].get("deleted", 0)}
    vc.clear_cache()
    try:
        with hide_uncalled_for_request(False):
            items = diff.differences_for_region(state, ds, TARGET, 1000, 20000)["items"]
            seen = set()
            for it in items:
                key = f"{it['kind']}:{it['t_start']}"
                if key not in g:
                    continue
                seen.add(key)
                spec = dict(kind="difference", target=it.get("target") or dict(
                    target_id=it["id"], revision=1, target_type="geometry", chrom=TARGET, ref_start=it["t_start"],
                    ref_end=it["t_end"], alt_bp=it["alt_bp"]))
                hit = dict(setId="browser:lift", hitId=f"diff:{it['id']}", typeId="var.diff", chrom=TARGET,
                           start=it["t_start"], end=it["t_end"], anchor=it["t_start"], stateSpec=spec, datasets=["lift"])
                assert _hub_summary(_hub(state, [hit])) == g[key], key
                if key not in want:
                    continue
                members = _hub(state, [hit], {})["features"][0]["members"].get("lift", 0)
                assert members == want[key], key
                res = genotype_sync(state, dict(chrom=TARGET, start=1000, end=20000,
                                                refs=[dict(kind="difference", id=it["id"], hit=hit)]))
                [entry] = res["datasets"]
                assert entry["engine"] == "states"
                plus = sum(x["count"] for x in entry["groups"] if x["kind"] == "combo" and x["alleles"] == ["+"])
                assert plus == want[key]
            assert set(want) <= seen
    finally:
        vc.clear_cache()
        state.fasta.close()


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
            plugins._context = before
            service.reset_for_tests()
            analysis.clear_caches()


def test_hg002_insertion_combo_hub_tiers_and_graph_split_by_carrier(hg002):
    st, env = hg002
    from services.graph_panel import carriers as gcar
    from services.graph_panel import service
    h = GOLDEN["hg002"]

    async def go():
        try:
            reg = await vb.hg002_registration(env["hprc"])
            feats = await gcar.list_features(reg, vb.HG002_TARGET, *vb.HG002_WINDOW, min_bp=300)
            het = vb.pick_het_insertion(feats)
            j = het["hi"]
            hit = dict(setId="browser:graph:x", hitId=het["id"], typeId="graph.bubble", chrom="chr3", start=j, end=j,
                       anchor=j, datasets=["lifted", "native"],
                       stateSpec=dict(kind="graph", carriers=dict(registration_id=reg.id, revisions=reg.revisions,
                                                                  feature=het["id"])))
            res = await genotype(st, dict(chrom="chr3", start=j - 2000, end=j + 2000, datasets=["lifted", "native"],
                                          refs=[dict(kind="graph", id=het["id"], label="INS 310", hit=hit)]))
            return het, res
        finally:
            await service.shutdown()
    het, graph = asyncio.run(go())
    j = het["hi"]
    W = h["window"][1]
    ref = dict(kind="sv", id="ins", dataset_id="native", sv=dict(t="I", ref=j + h["ref_offset"], len=h["len"]))
    for name, policy in {"default": None, "confirmed_only": {"includePutative": False}}.items():
        res = genotype_sync(st, dict(chrom="chr3", start=j - W, end=j + W, refs=[ref], auto_phase=False,
                                     **({"policy": policy} if policy else {})))
        [entry] = res["datasets"]
        _same(entry, h["combo"][name])
    hit = vb.sv_hit("native", "chr3", "I", j + h["ref_offset"], h["len"])
    assert _hub_summary(_hub(st, [hit])) == h["hub_native"]
    split = {s["policy"]: s for s in CARRIERS["hg002"]["native"]["splits"]}
    for name, policy in {"default": {}, "confirmed_only": {"includePutative": False}}.items():
        f = _hub(st, [hit], policy)["features"][0]
        assert f["members"]["native"] == split[name]["counts"][0]
        assert f["evaluated"]["native"] - f["members"]["native"] == split[name]["counts"][1]
    # the lifted dataset: an SV ref there reads the lift rule (the façade's lifted counts, recorded on 3.2.0)
    lift = CARRIERS["hg002"]["lift"][0]
    res = genotype_sync(st, dict(chrom="chr3", start=j - W, end=j + W, datasets=["lifted"], min_fraction=0, min_reads=1,
                                 refs=[dict(kind="difference", id="ins", hit=dict(vb.sv_hit("lifted", "chr3", "I", j + lift["t_offset"], h["len"])))]))
    [entry] = res["datasets"]
    count = lambda e, a: sum(x["count"] for x in e["groups"] if x["kind"] == "combo" and x["alleles"] == [a])  # noqa: E731
    assert (count(entry, "+"), count(entry, "-")) == (lift["summary"]["MAT"]["hg002"], lift["summary"]["PAT"]["no_insertion"])
    # the graph split by carrier (3.2.0: /api/graph/carriers) through the one engine
    want = CARRIERS["hg002"]["graph"]["counts"]
    plus = sum(x["count"] for d in graph["datasets"] for x in d["groups"] if x["kind"] == "combo" and x["alleles"] == ["+"])
    minus = sum(x["count"] for d in graph["datasets"] for x in d["groups"] if x["kind"] == "combo" and x["alleles"] == ["-"])
    assert (plus, minus) == (want["carrier"], want["non-carrier"])


def test_a_ref_carrying_the_policy_in_its_state_spec_reads_by_it_everywhere_find_delta_q_included(sv):
    """Codex r1 HIGH 3: Find's Δ / q (/api/plots/differential) read the refs' states without the policy, so they
    tested the 3.2.0 per-record rule (here: no deletion carrier) while the cells showed the split's carriers. The
    front end now puts the policy in every variant ref's stateSpec; every reader of states honours it."""
    from services.differential_run import run_differential
    g = GOLDEN["sv_synthetic"]
    splits = CARRIERS["native_synthetic"]["splits"]
    hits = [dict(h, stateSpec=dict(h["stateSpec"], policy={"includePutative": True})) for h in g["hub_hits"]]
    feats = [dict(kind="hub-hit", source=h["setId"], id=h["hitId"], hub_hit=h) for h in hits]
    res = feature_states(sv, feats)          # no request policy: the refs' own
    for f, hit in zip(res["features"], hits):
        t, ref, length = hit["hitId"].split(":")[2:]
        assert f["members"].get("sv", 0) == splits[f"{t}:{ref}:{length}"]["default"]["counts"][0]
    out = run_differential(sv, dict(features=[dict(key=h["hitId"], label=h["hitId"], refs=[f]) for h, f in zip(hits, feats)],
                                    groups=dict(A=dict(label="A", datasets=["sv"]), B=dict(label="B", datasets=["sv"])),
                                    min_reads=1))
    rows = {r["key"]: r for r in out["rows"]}
    for hit in hits:
        t, ref, length = hit["hitId"].split(":")[2:]
        carriers, reference, _ = splits[f"{t}:{ref}:{length}"]["default"]["counts"]
        assert rows[hit["hitId"]]["fracA"] == pytest.approx(carriers / (carriers + reference))


def test_a_lifted_dataset_is_the_hosts_for_remote_viewers_whatever_the_ref(sv, monkeypatch):
    """An SV or SNP ref (or Haplotype groups) on a lifted dataset reads the host's live-lift maps: that dataset says
    why for a public visitor or remote viewer, the native ones are grouped."""
    from types import SimpleNamespace
    from services import runtime
    g = GOLDEN["sv_synthetic"]
    sv.datasets["lifted"] = SimpleNamespace(id="lifted", data_type="bam_livelift", paths=[], available_layers={})
    monkeypatch.setattr(runtime, "get_public_mode", lambda: True)
    try:
        res = genotype_sync(sv, dict(_region(g), refs=_sv_refs([dict(t=s["t"], ref=s["ref"], len=s["len"]) for s in g["svs"]]),
                                     datasets=["sv", "lifted"], auto_phase=False))
    finally:
        sv.datasets.pop("lifted")
    native, lifted = res["datasets"]
    assert native["engine"] == "alleles" and native["groups"]
    assert lifted["engine"] is None and lifted.get("code") == "host_only"
    assert "disabled on a public FiberBrowser server" in lifted["notes"][0]


# ── Codex round 2 (cx2a): the two engines and the hub read the same reads, in one column order ─────────────────

def _as_states(refs, dataset, chrom):
    """The same native refs read through the per-read states path (a ref with its hub hit goes there)."""
    return [dict(r, kind="difference", hit=_hit_for(r, dataset, chrom)) for r in refs]


def _combo_total(entry):
    return sum(x["count"] for x in entry["groups"] if x["kind"] == "combo")


def test_the_states_engine_and_the_hub_read_snps_with_the_requests_quality_thresholds(snp):
    """r2 HIGH 1: the states engine (and the hub) read SNP alleles with the scan's default thresholds whatever the
    request said: reads below min_mapq were grouped by one engine and not the other."""
    g = GOLDEN["snp_synthetic"]
    chrom = g["region"]["chrom"]
    snps = ve.snps_payload(snp, dict(g["region"]))["snps"]
    refs = _snp_refs(snps[:1], "snp")
    strict = {"min_mapq": 61}                       # every synthetic read is MAPQ 60
    [native] = genotype_sync(snp, dict(_region(g), refs=refs, params=strict))["datasets"]
    [states] = genotype_sync(snp, dict(_region(g), refs=_as_states(refs, "snp", chrom), params=strict))["datasets"]
    assert native["engine"] == "alleles" and states["engine"] == "states"
    assert _combo_total(native) == 0 and _combo_total(states) == 0
    [loose] = genotype_sync(snp, dict(_region(g), refs=_as_states(refs, "snp", chrom), params={"min_mapq": 60}))["datasets"]
    assert _combo_total(loose) > 0
    # the hub: the SNP filters ride in the state descriptor beside the policy
    hit = vb.snp_hit("snp", chrom, snps[0])
    strict_hit = dict(hit, stateSpec=dict(hit["stateSpec"], snp_params=strict))
    assert _hub(snp, [hit], {})["features"][0]["evaluated"]["snp"] > 0
    assert _hub(snp, [strict_hit], {})["features"][0]["evaluated"].get("snp", 0) == 0


def test_the_states_engine_reads_only_the_requests_read_scope(snp):
    g = GOLDEN["snp_synthetic"]
    chrom = g["region"]["chrom"]
    snps = ve.snps_payload(snp, dict(g["region"]))["snps"]
    refs = _snp_refs(snps[:1], "snp")
    [full] = genotype_sync(snp, dict(_region(g), refs=refs))["datasets"]
    some = sorted(full["assignments"])[:5]
    for rs in (refs, _as_states(refs, "snp", chrom)):
        [entry] = genotype_sync(snp, dict(_region(g), refs=rs, read_ids={"snp": some}, min_reads=1, min_fraction=0))["datasets"]
        assert set(entry["assignments"]) <= set(some), entry["engine"]
        assert entry["n_reads"] == len(some), entry["engine"]


def _spy_split(monkeypatch):
    from services import sv_endpoint
    seen = []
    real = sv_endpoint.sv_split_payload

    def spy(state, **kw):
        seen.append(kw)
        return real(state, **kw)
    monkeypatch.setattr(sv_endpoint, "sv_split_payload", spy)
    return seen


def test_the_states_engine_takes_the_requests_sv_conflict_options(sv, monkeypatch):
    """r2 HIGH 1: with clip-conflict classification off, adding a ref that sends Genotype to the states engine
    classified the SV with the default conflict rules."""
    g = GOLDEN["sv_synthetic"]
    seen = _spy_split(monkeypatch)
    refs = _sv_refs([dict(t=s["t"], ref=s["ref"], len=s["len"]) for s in g["svs"]])
    off = {"enabled": False}
    genotype_sync(sv, dict(_region(g), refs=refs, conflict_options=off))
    genotype_sync(sv, dict(_region(g), refs=_as_states(refs, "sv", g["region"]["chrom"]), conflict_options=off))
    assert seen and all(kw.get("conflict_options") == off for kw in seen)


def test_replacement_spans_reach_both_engines(sv, monkeypatch):
    """r2 HIGH 3: an SV ref's explicit end (a replacement's target span) was dropped on the native engine, so a
    reference read ending inside the span was called reference there and '.' in the hub."""
    g = GOLDEN["sv_synthetic"]
    seen = _spy_split(monkeypatch)
    dele = next(s for s in g["svs"] if s["t"] == "D")
    ins = next(s for s in g["svs"] if s["t"] == "I")
    refs = _sv_refs([dict(dele, end=dele["ref"] + dele["len"] + 900), dict(ins, end=ins["ref"] + 50)])
    [native] = genotype_sync(sv, dict(_region(g), refs=refs, min_reads=1, min_fraction=0))["datasets"]
    [states] = genotype_sync(sv, dict(_region(g), refs=_as_states(refs, "sv", g["region"]["chrom"]), min_reads=1,
                                      min_fraction=0))["datasets"]
    ends = {(kw["t"], kw.get("target_end")) for kw in seen}
    assert ends == {("D", dele["ref"] + dele["len"] + 900), ("I", ins["ref"] + 50)}
    by = lambda e: {r: tuple(next(x for x in e["groups"] if x["id"] == gid)["alleles"]) for r, gid in e["assignments"].items()}  # noqa: E731
    full = lambda e: {r: a for r, a in by(e).items() if a and None not in a}  # noqa: E731
    assert full(native) == full(states)


def test_one_column_order_for_both_engines_and_the_table_joins_on_columns_and_alleles(snpsv):
    """r2 HIGH 2: the native engine ordered SNPs by position, the states engine by selection; pooled rows joined on
    bare allele tuples, so one genotype made two rows (and two genotypes could make one)."""
    from services import variant_genotype as vg
    g = GOLDEN["snp_sv_synthetic"]
    chrom = g["region"]["chrom"]
    _snps, snp_refs, sv_refs = _snpsv_refs(snpsv)
    ins = next(r for r in sv_refs if r["sv"]["t"] == "I")
    picked = [ins] + list(reversed(snp_refs))               # the SV, then 15000 before 12500
    want = sorted(r["id"] for r in snp_refs) + [ins["id"]]   # SNPs by position, then the rest in selection order
    res_n = genotype_sync(snpsv, dict(_region(g), refs=picked, min_reads=1, min_fraction=0, auto_phase=False))
    # the same SNPs with the SV read through the per-read states (a ref with its hit): the states engine
    as_hit = _as_states([ins], "snpsv", chrom) + list(reversed(snp_refs))
    res_s = genotype_sync(snpsv, dict(_region(g), refs=as_hit, min_reads=1, min_fraction=0, auto_phase=False))
    [native], [states] = res_n["datasets"], res_s["datasets"]
    assert [c["id"] for c in res_n["columns"]] == [c["id"] for c in res_s["columns"]] == want
    assert [c["id"] for c in native["columns"]] == [c["id"] for c in states["columns"]] == want
    combos = lambda e: {tuple(x["alleles"]): x["count"] for x in e["groups"] if x["kind"] == "combo"}  # noqa: E731
    assert combos(native) == combos(states)
    assert {r["key"] for r in res_n["table"] if r["kind"] == "combo"} == {r["key"] for r in res_s["table"] if r["kind"] == "combo"}
    # the pooled table: one genotype in two datasets whose columns came in two orders is one row; the same letters
    # at other columns are another genotype
    cols = [dict(id="x", name="1", kind="snv"), dict(id="y", name="2", kind="snv")]
    a = dict(dataset_id="a", columns=cols, groups=[dict(id=0, key="G-C", label="1 G · 2 C", alleles=["G", "C"], count=3, kind="combo")])
    b = dict(dataset_id="b", columns=cols[::-1], groups=[dict(id=0, key="C-G", label="2 C · 1 G", alleles=["C", "G"], count=2, kind="combo")])
    c = dict(dataset_id="c", columns=[dict(id="z", name="3", kind="snv"), cols[1]],
             groups=[dict(id=0, key="G-C", label="3 G · 2 C", alleles=["G", "C"], count=4, kind="combo")])
    table = vg._table([vg.align_columns(d, cols) for d in (a, b)] + [c])
    combo_rows = [r for r in table if r["kind"] == "combo"]
    assert sorted((r["counts"] for r in combo_rows), key=str) == sorted([{"a": 3, "b": 2}, {"c": 4}], key=str)


def test_a_malformed_policy_is_a_validation_error_not_a_server_error(client):
    """r2 MED: policy values that were not booleans escaped as a ValueError: HTTP 500."""
    g = GOLDEN["sv_synthetic"]
    body = dict(_region(g), datasets=["nope"], refs=_sv_refs([dict(t="I", ref=14000, len=400)]),
                policy={"includePutative": "yes"})
    r = client.post("/api/variants/genotype", json=body)
    assert r.status_code == 422, (r.status_code, r.text)
    with pytest.raises(GenotypeError) as e:
        genotype_sync(sv_state_stub(), body)
    assert e.value.status == 422


def sv_state_stub():
    from types import SimpleNamespace
    return SimpleNamespace(datasets={})
