"""Variants › Compare (FiberBrowser 3.2.1, V6): ``POST /api/variants/quantify`` (services/variant_quant.py) and
``BrowserClient.quantify_variant``.

Synthetic (tests/sv_fixtures.py's SV BAM; the live-lift difference fixture):

- the units source: carriers and non-carriers are the carrier façade's (the SV split's evidence tiers), so Compare
  counts what Find, Genotype and the hub count; an insertion's carriers are measured on their own inserted bases (the
  lens's alt-allele axis: the bound is each read's insert), non-carriers at the junction; a deletion's groups on the
  shared sequence next to the breakpoints, its interior refused with the reason; a lift difference through its
  molecule calls and the difference lens;
- genotype group × dataset from the one genotype engine (services/variant_genotype.py);
- graph deletions and replacements refused: "carriers vs non-carriers on graph bounds: insertions only in this release";
- the browser-vs-headless twin: tests/fixtures/window_quant/variant_input.json holds a native SV's units, groups and
  assignments as the server gives them; frontend/src/features/windowQuant/variantTwinGolden.test.ts computes the table
  with the browser's engine (computeQuant) and writes variant_golden.json; the Python twin must equal it here;
- the client: the request quantify_variant sends, its refusals, the docs row and the defaults the card shares.

Rebuild the input with FIBERBROWSER_WRITE_VARIANT_INPUT=1 (then the golden with the vitest file's
FIBERBROWSER_WRITE_QUANT_GOLDEN=1).
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

import variant_golden_builders as vb
from services import variant_carriers as vc
from services import variant_quant as vq
from services import window_quant as wq

ROOT = Path(__file__).resolve().parents[1]
INPUT = ROOT / "tests" / "fixtures" / "window_quant" / "variant_input.json"
GOLDEN = ROOT / "tests" / "fixtures" / "window_quant" / "variant_golden.json"
INS = {"t": "I", "ref": 14000, "len": 400}
DEL = {"t": "D", "ref": 10000, "len": 1503, "end": 11503}
MEASURES = ["graph:opening", "layer:nuc", "layer:fire", "size:band"]


@pytest.fixture(autouse=True)
def _fresh_cache():
    vc.clear_cache()
    yield
    vc.clear_cache()


@pytest.fixture(scope="module")
def native(tmp_path_factory):
    return vb.native_sv_state(tmp_path_factory.mktemp("v6native"))


def _q(state, sv, **extra):
    body = {"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "sv", "sv": sv}, "measures": MEASURES}
    body.update(extra)
    return vq.quantify_sync(state, body)


def _facade(state, sv):
    body = dict(source="native", dataset_id="sv", chrom="chrSV", start=8000, end=16000, t=sv["t"], ref=sv["ref"], len=sv["len"])
    if sv["t"] == "D":
        body["ref_end"] = sv["end"]
    return vc.carriers_sync(state, body)


# ── the units source ────────────────────────────────────────────────────────

def test_an_insertions_carriers_and_non_carriers_are_the_facades_and_carriers_sit_on_their_own_insert(native):
    out = _q(native, INS)
    fac = _facade(native, INS)
    ob = out["observations"][0]
    assert out["counts"]["carrier"] + ob["clipped"] + ob["unmatched"] == fac["counts"]["carrier"] + fac["counts"]["non_carrier"] - out["counts"]["non-carrier"]
    assert out["counts"]["carrier"] + ob["clipped"] == fac["counts"]["carrier"] and ob["unmatched"] == 0
    assert out["counts"]["non-carrier"] == fac["counts"]["non_carrier"]
    assert out["counts"]["not covering"] == 0
    assert [g["id"] for g in out["groups"]] == ["gc:sv:carrier", "gc:sv:non-carrier"]
    assert out["observations"][0]["rule"] == "sv_events"
    assert out["observations"][0]["words"] == {"carrier": "interior", "non-carrier": "junction ± 150 bp"}
    # Each carrier's bound is its own inserted bases (the alt-allele axis); boundsBp the longest carrier allele.
    assert out["variant"]["kind"] == "insertion" and 300 <= out["variant"]["bp"] <= 500
    assert out["boundsBp"] == out["variant"]["bp"]
    assert out["parts"] == ["interior", "site", "junction", "flanks"]
    # Units for every measured read, keyed <dataset>\u0001<read>; names map back to the panel's read names.
    carriers = {aid for aid, c in out["assignments"]["graph-carriers|sv"].items() if c == 1}
    assert len(carriers) == out["counts"]["carrier"]
    assert all(wq.unit_key("sv", a) in out["data"]["layer:nuc"]["units"] for a in carriers)
    assert set(out["read_names"]["sv"].values()) <= {r["id"] for r in fac["reads"]}
    # The lens frame: each carrier's covered bp on its interior is its own insert, whatever its length.
    lens_len = {r["aid"]: r["len"] for r in out["reads"] if r["status"] == "carrier"}
    assert len(set(lens_len.values())) > 1
    for aid, n in lens_len.items():
        assert out["data"]["layer:nuc"]["units"][wq.unit_key("sv", aid)][1] == n, aid
    # The profile spans left flank, interior, right flank; non-carriers have no interior values.
    prof = out["profile"]
    assert [b["seg"] for b in prof["bins"]].count("interior") == 20
    nuc_non = next(s for s in prof["series"] if s["measure"] == "layer:nuc" and s["group"] == "gc:sv:non-carrier")
    assert all(v is None for v, b in zip(nuc_non["values"], prof["bins"]) if b["seg"] == "interior")


def test_a_dataset_that_cannot_be_compared_is_a_note_and_conflict_options_reach_the_rule(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    st = vb.native_sv_state(tmp_path / "a")
    st.add_dataset("other", st.datasets["sv"].paths[0] if getattr(st.datasets["sv"], "paths", None) else st.datasets["sv"].path, label="other")
    seen = {}
    real_statuses, real_lens = vq._native_statuses, vq._native_lens

    def spy(state, ds, chrom, sv, policy, region, conflict_options=None):
        seen["co"] = conflict_options
        return real_statuses(state, ds, chrom, sv, policy, region, conflict_options)

    def lens(state, ds, *a, **k):
        if ds == "other":
            raise vq.QuantError("the insertion lens found no reads here", 409, "lens")
        return real_lens(state, ds, *a, **k)
    monkeypatch.setattr(vq, "_native_statuses", spy)
    monkeypatch.setattr(vq, "_native_lens", lens)
    out = _q(st, INS, datasets=["sv", "other"], conflict_options={"min_conflict_fraction": 0.4})
    assert seen["co"] == {"min_conflict_fraction": 0.4}
    assert [o["dataset"] for o in out["observations"]] == ["sv"] and out["counts"]["carrier"] > 0
    assert any(n.startswith("other: not compared here") for n in out["notes"])
    with pytest.raises(vq.QuantError) as e:   # nothing could be compared: refused with the reason
        _q(st, INS, datasets=["other"])
    assert e.value.status == 409 and "no reads" in str(e.value)


def test_the_evidence_policy_reaches_the_carriers(native):
    a = _q(native, INS)
    b = _q(native, INS, policy={"includePutative": False})
    assert b["policy"]["includePutative"] is False
    assert b["counts"]["carrier"] <= a["counts"]["carrier"]


def test_a_deletion_is_measured_on_the_shared_sequence_and_its_interior_refused(native):
    out = _q(native, DEL, options={"part": "junction"})
    fac = _facade(native, DEL)
    assert out["counts"]["carrier"] == fac["counts"]["carrier"] and out["counts"]["non-carrier"] == fac["counts"]["non_carrier"]
    assert out["parts"] == ["junction", "flanks"]
    assert out["observations"][0]["words"]["carrier"] == "junction (150 bp outside each breakpoint)"
    assert out["boundsBp"] == 300
    for part in ("interior", "site"):
        with pytest.raises(vq.QuantError) as e:
            _q(native, DEL, options={"part": part})
        assert e.value.code == "deletion_interior" and "no inserted sequence" in str(e.value)
    # Flanks: both groups on F bp outside each breakpoint.
    fl = _q(native, DEL, options={"part": "flanks"})
    assert fl["boundsBp"] == 1000


def test_comparisons_pooled_and_by_dataset(native):
    pooled = _q(native, INS, comparison="carriers")
    assert [g["id"] for g in pooled["groups"]] == ["gc:all:carrier", "gc:all:non-carrier"]
    ds = _q(native, INS, comparison="datasets")
    assert [g["id"] for g in ds["groups"]] == ["ds:sv"]
    with pytest.raises(vq.QuantError):
        _q(native, INS, comparison="haplotype-datasets")
    with pytest.raises(vq.QuantError) as e:
        _q(native, INS, comparison="genotype-datasets")
    assert "genotype.refs" in str(e.value)


def test_genotype_groups_come_from_the_one_genotype_engine(tmp_path):
    from services.variant_genotype import genotype_sync
    st = vb.snp_sv_state(tmp_path)
    snp_id = vb.snp_sv_ids()[0]
    pos = int(snp_id.split(":")[0])
    a, b = vb.snp_sv_alleles()[pos]
    refs = [{"kind": "snp", "id": snp_id, "snp": {"id": snp_id, "pos": pos, "kind": "snv", "alleles": [a, b], "alt": b, "length": 1}},
            {"kind": "sv", "id": "I:14000:400", "dataset_id": "snpsv", "sv": dict(INS)}]
    out = vq.quantify_sync(st, {"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "snpsv", "sv": dict(INS)},
                                "comparison": "genotype-datasets", "genotype": {"refs": refs}, "measures": ["layer:nuc"], "compute": True})
    eng = genotype_sync(st, {"chrom": "chrSV", "start": 0, "end": 30000, "datasets": ["snpsv"], "refs": refs})
    labels = {g["label"] for g in eng["datasets"][0]["groups"]}
    assert out["groups"], out["notes"]
    assert all(g["id"].startswith("gg:snpsv:") for g in out["groups"])
    assert {g["title"].split(" · ", 1)[1] for g in out["groups"]} <= labels
    # Each group's reads are the engine's group members among the measured reads.
    ga = out["assignments"]["variant-genotype|snpsv"]
    names = out["read_names"]["snpsv"]
    assign = eng["datasets"][0]["assignments"]
    assert all(assign.get(names[aid]) == g for aid, g in ga.items())
    assert out["result"]["cells"]


def test_a_lift_difference_reads_its_molecule_calls_and_the_difference_lens(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    from live_lift_fixtures import TARGET
    from services.lift import differences as diff
    st, ds = vb.lift_evidence(tmp_path)
    item = next(i for i in diff.differences_for_region(st, ds, TARGET, 1000, 20000)["items"] if i["kind"] == "insertion")
    target = {"target_id": item["id"], "revision": 1, "target_type": "geometry", "chrom": TARGET, "ref_start": item["t_start"],
              "ref_end": item["t_end"], "alt_bp": item["alt_bp"]}
    out = vq.quantify_sync(st, {"ref": {"kind": "difference", "chrom": TARGET, "dataset_id": "lift", "target": target}, "compute": True})
    assert out["observations"][0]["rule"] == "lift_difference_reads"
    # The façade's lifted source (Find's and Genotype's count) decides the groups.
    fac = vc.carriers_sync(st, dict(source="lifted", dataset_id="lift", chrom=TARGET, pos=item["t_start"], end=item["t_end"], item_id=item["id"]))
    assert out["counts"]["carrier"] == fac["counts"]["carrier"] == 3 and out["variant"]["bp"] == 100
    assert sorted(out["read_names"]["lift"].values()) == sorted(r["read"] for r in fac["reads"] if r["status"] == "carrier")
    # A Find row's alias (the difference's id, the merged row's span): read back as the difference's own geometry.
    shifted = dict(target, ref_start=item["t_start"] - 7, ref_end=item["t_end"] + 3, alt_bp=0)
    again = vq.quantify_sync(st, {"ref": {"kind": "difference", "chrom": TARGET, "dataset_id": "lift", "target": shifted}})
    assert again["counts"] == out["counts"] and again["variant"]["position"] == item["t_start"]
    assert any("No non-carriers are present" in n for n in out["notes"])
    assert out["noComparison"] is True and out["spec"]["test"] == "off"   # carriers only: no test of equal shares
    # A lifted deletion: measured on its aligned dataset (a note), its interior refused.
    dl = next(i for i in diff.differences_for_region(st, ds, TARGET, 1000, 20000)["items"] if i["kind"] == "deletion")
    dt = {"target_id": dl["id"], "revision": 1, "target_type": "geometry", "chrom": TARGET, "ref_start": dl["t_start"],
          "ref_end": dl["t_end"], "alt_bp": 0}
    with pytest.raises(vq.QuantError) as e:
        vq.quantify_sync(st, {"ref": {"kind": "difference", "chrom": TARGET, "dataset_id": "lift", "target": dt}})
    assert e.value.code == "deletion_interior"


def test_genotype_groups_of_a_lifted_dataset_join_on_record_keys(tmp_path, monkeypatch):
    """Codex r2 HIGH 6: Genotype keys a lifted dataset's reads by their versioned record keys (``lift-record:v1
    [...]``); Compare's genotype × dataset must join its measured reads to those keys (the record identities the
    façade and the lens carry), never by bare read names, so a lifted dataset with genotype groups is compared."""
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    from live_lift_fixtures import TARGET
    from services.lift import differences as diff
    from services.lift.cohort import record_key
    from services.variant_genotype import genotype_sync
    st, ds = vb.lift_evidence(tmp_path)
    item = next(i for i in diff.differences_for_region(st, ds, TARGET, 1000, 20000)["items"] if i["kind"] == "insertion")
    target = {"target_id": item["id"], "revision": 1, "target_type": "geometry", "chrom": TARGET, "ref_start": item["t_start"],
              "ref_end": item["t_end"], "alt_bp": item["alt_bp"]}
    hit = dict(setId="browser:lift", hitId=f"diff:{item['id']}", typeId="var.diff", chrom=TARGET, start=item["t_start"],
               end=item["t_end"], anchor=item["t_start"], stateSpec=dict(kind="difference", target=target), datasets=["lift"])
    refs = [dict(kind="difference", id=item["id"], hit=hit)]
    eng = genotype_sync(st, dict(chrom=TARGET, start=1000, end=20000, datasets=["lift"], refs=refs, include_reads=True))
    [entry] = eng["datasets"]
    assign = entry["assignments"]
    # The engine's keys are record keys, not read names.
    assert assign and all(record_key(k) == k for k in assign), sorted(assign)[:3]
    plus = {g["id"] for g in entry["groups"] if g["kind"] == "combo" and g["alleles"] == ["+"]}
    assert plus
    out = vq.quantify_sync(st, {"ref": {"kind": "difference", "chrom": TARGET, "dataset_id": "lift", "target": target},
                                "comparison": "genotype-datasets", "genotype": {"refs": refs}, "measures": ["layer:nuc"], "compute": True})
    # The lifted dataset's measured carriers fall in the engine's "+" group.
    assert out["groups"], out["notes"]
    assert all(g["id"].startswith("gg:lift:") for g in out["groups"])
    ga = out["assignments"].get("variant-genotype|lift") or {}
    carriers = [x for x in out["reads"] if x["status"] == "carrier"]
    assert carriers and len(ga) == len({x["aid"] for x in carriers})
    assert set(ga.values()) <= plus
    # Each measured read is joined by its own record keys: the engine's group of those keys.
    for x in carriers:
        keys = x.get("records") or []
        assert keys and all(record_key(k) == k for k in keys)
        assert {assign[k] for k in keys if k in assign} == {ga[x["aid"]]}


def test_graph_deletions_and_replacements_are_refused_and_insertions_sent_to_graph_bounds(native):
    with pytest.raises(vq.QuantError) as e:
        vq.quantify_sync(native, {"ref": {"kind": "graph", "chrom": "chr3", "start": 100, "end": 400}})
    assert str(e.value) == "carriers vs non-carriers on graph bounds: insertions only in this release"
    assert str(e.value) == vq.GRAPH_REFUSAL
    with pytest.raises(vq.QuantError) as e:
        vq.quantify_sync(native, {"ref": {"kind": "graph-bubble", "chrom": "chr3", "start": 100, "end": 100}})
    assert e.value.code == "graph_route" and "/api/graph/quantify" in str(e.value)


def test_requests_are_checked(native):
    for body, word in (({"ref": {"kind": "sv", "chrom": "chrSV", "sv": INS}}, "datasets"),
                       ({"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "sv", "sv": {"t": "X"}}}, "ref.sv"),
                       ({"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "sv", "sv": INS}, "options": {"flank": -1}}, "flank"),
                       ({"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "sv", "sv": INS}, "options": {"max_carriers": 0}}, "max_carriers"),
                       ({"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "sv", "sv": INS}, "measures": ["fam:x"]}, "fam:x"),
                       ({"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "nope", "sv": INS}}, "not loaded")):
        with pytest.raises(vq.QuantError) as e:
            vq.quantify_sync(native, body)
        assert word in str(e.value), (body, str(e.value))
    with pytest.raises(vq.QuantError) as e:
        _q(native, INS, compute=True, spec={"stat": "sum"})
    assert "the mean" in str(e.value)


def test_the_route_answers_and_refuses_with_its_status(native):
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from routers.variants import router
    from state.dependencies import get_state
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_state] = lambda: native
    with TestClient(app) as c:
        r = c.post("/api/variants/quantify", json={"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "sv", "sv": INS}, "compute": True})
        assert r.status_code == 200, r.text
        assert r.json()["result"]["cells"] and r.json()["tsv"].startswith("#")
        r = c.post("/api/variants/quantify", json={"ref": {"kind": "graph", "chrom": "chr3", "start": 1, "end": 9}})
        assert r.status_code == 422 and r.json()["detail"] == vq.GRAPH_REFUSAL and r.json()["code"] == "graph_not_insertion"


# ── the browser-vs-headless twin ────────────────────────────────────────────

CASES = (("insertion_interior_carriers_datasets", INS, {"part": "interior"}, "carriers-datasets", {}),
         ("insertion_junction_bootstrap", INS, {"part": "junction"}, "carriers-datasets", {"ci": "bootstrap", "resamples": 200, "seed": 7}),
         ("insertion_site_pooled", INS, {"part": "site"}, "carriers", {}),
         ("deletion_junction_carriers_datasets", DEL, {"part": "junction"}, "carriers-datasets", {}),
         ("deletion_flanks_datasets", DEL, {"part": "flanks"}, "datasets", {}))


def _case(state, name, sv, options, comparison, spec):
    out = _q(state, sv, options=options, comparison=comparison)
    return {"name": name, "comparison": comparison, "spec": wq.normalize_spec(spec), "defs": out["measures"],
            "units": {k: v["units"] for k, v in out["data"].items()}, "groups": out["groups"], "assignments": out["assignments"],
            "boundsBp": out["boundsBp"], "noComparison": out["noComparison"]}


def test_the_native_sv_twin_input_is_what_the_server_gives(native):
    cases = [_case(native, *c) for c in CASES]
    if os.environ.get("FIBERBROWSER_WRITE_VARIANT_INPUT"):
        INPUT.write_text(json.dumps({"cases": cases}, indent=1))
    saved = json.loads(INPUT.read_text())["cases"]
    assert [c["name"] for c in saved] == [c["name"] for c in cases]
    for got, want in zip(json.loads(json.dumps(cases)), saved):
        assert got["groups"] == want["groups"] and got["assignments"] == want["assignments"], got["name"]
        assert got["boundsBp"] == want["boundsBp"] and got["defs"] == want["defs"], got["name"]
        _close(got["units"], want["units"], got["name"])


def test_the_python_twin_equals_the_browser_engines_golden():
    data = json.loads(INPUT.read_text())
    golden = json.loads(GOLDEN.read_text())
    assert set(golden) == {c["name"] for c in data["cases"]}
    for case in data["cases"]:
        spec = wq.normalize_spec(case["spec"])
        spec["stat"] = "mean"
        if case["noComparison"]:
            spec["test"] = "off"
        measures = [(d, {"units": case["units"][d["id"]]}) for d in case["defs"]]
        result = wq.compute_quant(spec, measures, case["groups"], case["assignments"], case["boundsBp"],
                                  spec["bootSeed"] if spec["bootSeed"] is not None else spec["seed"])
        got = json.loads(json.dumps({"result": result, "tsv": wq.quant_tsv(result, [])}, default=float), parse_constant=lambda c: None)
        _close(got, golden[case["name"]], case["name"])


def _close(a, b, where):
    if isinstance(a, dict):
        for k in set(a) | set(b):
            _close(a.get(k), b.get(k), f"{where}.{k}")
    elif isinstance(a, list):
        assert len(a) == len(b), where
        for i, (x, y) in enumerate(zip(a, b)):
            _close(x, y, f"{where}[{i}]")
    elif isinstance(a, float) or isinstance(b, float):
        assert a is not None and b is not None, (where, a, b)
        assert abs(a - b) <= 1e-9 * max(1.0, abs(b)), (where, a, b)
    else:
        assert a == b, (where, a, b)


# ── the client ──────────────────────────────────────────────────────────────

from browser_client import BrowserClient  # noqa: E402


class Recorder(BrowserClient):
    def __init__(self):
        self.url = "http://test"
        self.calls = []

    def get_browser_settings(self):
        return {"spanning_only": True}

    def _add_read_policy_params(self, params, include_quality=True, **values):
        return params

    def _post_json_or_raise(self, path, body, timeout=1800):
        self.calls.append((path, body))
        return {"tsv": "#x", "result": {"cells": []}}


GREF = {"kind": "sv", "id": "I:14000:400", "dataset_id": "sv", "chrom": "chrSV", "sv": {"t": "I", "ref": 14000, "len": 400}}


def test_quantify_variant_sends_the_cards_request():
    c = Recorder()
    c.quantify_variant({"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"}, part="junction",
                       measures=["layer:nuc"], seed=3, junction=200, max_carriers=50)
    path, body = c.calls[-1]
    assert path == "/api/variants/quantify?spanning=true"     # the browser's Spanning reads only, on the URL too
    assert body["ref"] == {"kind": "sv", "chrom": "chrSV", "dataset_id": "sv", "sv": {"t": "I", "ref": 14000, "len": 400}, "id": "I:14000:400"}
    assert body["options"] == {"part": "junction", "junction": 200, "max_carriers": 50, "spanning": True}
    assert body["comparison"] == "carriers-datasets" and body["datasets"] == ["sv"] and body["compute"] is True
    assert body["measures"] == ["layer:nuc"] and body["spec"]["seed"] == 3
    # quantify_window(bounds={'variant': ...}) is the same request
    c.quantify_window(bounds={"variant": {"ref": {"kind": "sv", "id": "D:10000:1503", "chrom": "chrSV", "dataset_id": "sv", "end": 11503},
                                          "part": "flanks", "spanning": False}}, comparison="datasets")
    _p, body = c.calls[-1]
    assert body["ref"]["sv"] == {"t": "D", "ref": 10000, "len": 1503, "end": 11503}
    assert body["options"] == {"part": "flanks", "spanning": False} and body["comparison"] == "datasets"
    # a lift difference, genotype refs and the policy
    c.quantify_variant({"dataset": "lift", "chrom": "chrT", "ref_start": 6010, "ref_end": 6010, "alt_bp": 100, "id": "d1"},
                       comparison="genotype-datasets", genotype_refs=[GREF], policy={"includePutative": False})
    _p, body = c.calls[-1]
    assert body["ref"]["kind"] == "difference" and body["ref"]["target"]["alt_bp"] == 100 and body["ref"]["dataset_id"] == "lift"
    # (Codex r2 HIGH 7: the policy sent is the full effective one, as the browser's Compare sends it.)
    # The card sends Genotype's source, partial and min fraction with the refs (the panel's, else the defaults).
    assert {k: body["genotype"][k] for k in ("refs", "source", "partial", "min_fraction")} == {
        "refs": [GREF], "source": "selected", "partial": False, "min_fraction": 0.02}
    assert body["policy"] == {**BrowserClient.VARIANT_POLICY_DEFAULTS, "includePutative": False}


def test_quantify_variant_genotype_options_follow_the_card():
    c = Recorder()
    c.quantify_variant({"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"}, comparison="genotype-datasets",
                       genotype_refs=[GREF], genotype_partial=True, genotype_min_fraction=0.1)
    _p, body = c.calls[-1]
    # (no browser view here: Genotype's request without its view, the server reading the subject's window)
    assert {k: body["genotype"][k] for k in ("source", "partial", "min_fraction")} == {"source": "selected", "partial": True, "min_fraction": 0.1}
    assert "genotype_partial" not in body["options"] and "genotype_min_fraction" not in body["options"]
    ts = (Path(__file__).resolve().parents[1] / "browser/frontend/src/features/variants/compare/CompareTab.tsx").read_text()
    # Codex audit 63 D-12: the card sends Genotype's own body (genotypeBody: view, read scope, SNP filters, phasing)
    assert "const genotype = settings.comparison === 'genotype-datasets' && !genotypeWhy ? genotypeBody({" in ts
    assert "options: opts, refs: selectedSource ? inputs.map(i => engineRef(i)) : [], policy, params: state.params, readIds: scope.readIds })" in ts


def test_quantify_variant_refusals():
    c = Recorder()
    with pytest.raises(NotImplementedError) as e:
        c.quantify_variant({"kind": "graph-bubble", "id": "g", "source": "browser:graph:x", "chrom": "chr3", "start": 10, "end": 50})
    assert str(e.value) == vq.GRAPH_REFUSAL == BrowserClient.VARIANT_QUANT_GRAPH_REFUSAL
    with pytest.raises(ValueError, match="graph bounds"):
        c.quantify_variant({"kind": "graph-bubble", "id": "g", "source": "browser:graph:x", "chrom": "chr3", "start": 10, "end": 10})
    with pytest.raises(ValueError, match="SNP"):
        c.quantify_variant({"kind": "var-snp", "id": "snp:ds:chr1:5:snv:A/G", "chrom": "chr1", "pos": 5})
    with pytest.raises(ValueError, match="Unknown option"):
        c.quantify_variant({"chrom": "chrSV", "pos": 1, "len": 400, "t": "I", "dataset": "sv"}, native_window=5)
    with pytest.raises(ValueError, match="type and length"):
        c.quantify_variant({"chrom": "chrSV", "pos": 1, "dataset": "sv"})
    assert c.calls == []


def test_the_card_and_the_server_share_every_default():
    ts = (ROOT / "browser/frontend/src/features/variants/compare/compareModel.ts").read_text(encoding="utf-8")
    block = ts.split("export const DEFAULT_VARIANT_QUANT_SETTINGS: VariantQuantSettings = Object.freeze({", 1)[1].split("})", 1)[0]
    pairs = dict(re.findall(r"(\w+): ('[^']*'|[\d.]+|true|false)", block))
    for k, v in vq.DEFAULTS.items():
        if k in ("spanning", "part") or k not in pairs:
            continue
        raw = pairs[k]
        got = raw.strip("'") if raw.startswith("'") else float(raw)
        assert got == (v if isinstance(v, str) else float(v)), k
    assert {"max_carriers", "max_reference", "flank", "junction", "margin", "opening_bp"} <= set(pairs)
    assert pairs["part"].strip("'") == vq.DEFAULTS["part"] and pairs["comparison"].strip("'") == vq.COMPARISONS[0]
    assert set(BrowserClient.VARIANT_QUANT_OPTIONS) == set(vq.DEFAULTS)


def test_a_lifted_reads_records_give_one_genotype_group():
    """genotype_group_of (Codex r2 HIGH 6): a read's record identities in one group give it; an informative record wins
    over a not-informative one (a partial record of the same read); records in two informative groups give none (the
    hub's record_states gives '.'); a native read joins by its name, then without a split-row suffix."""
    g = {"r:a1": 0, "r:a2": 0, "r:b1": 0, "r:b2": 3, "r:c1": 0, "r:c2": 1, "n1": 1}
    ni = {3}
    assert vq.genotype_group_of(g, "a", ["r:a1", "r:a2"], ni) == 0
    assert vq.genotype_group_of(g, "b", ["r:b1", "r:b2"], ni) == 0
    assert vq.genotype_group_of(g, "b", ["r:b2"], ni) == 3
    assert vq.genotype_group_of(g, "c", ["r:c1", "r:c2"], ni) is None
    assert vq.genotype_group_of(g, "c", ["r:zz"], ni) is None
    # (a native read by its exact name: n1_2 is another read, Codex audit 63 D-23)
    assert vq.genotype_group_of(g, "n1", None, ni) == 1 and vq.genotype_group_of(g, "n1_2", None, ni) is None


def test_d23_a_read_name_with_a_digit_suffix_is_another_read():
    """Codex audit 63 D-23: genotype_group_of({"molecule": 3}, "molecule_17") returned group 3: molecule_17 is not
    molecule. Only an explicit original QNAME the row carries joins another name."""
    from services.variant_quant import _named, genotype_group_of
    assert genotype_group_of({"molecule": 3}, "molecule_17") is None
    assert genotype_group_of({"molecule_17": 4, "molecule": 3}, "molecule_17") == 4
    assert _named({"molecule": ("carrier", "confirmed")}, "molecule_17") is None
    assert _named({"molecule": ("carrier", "confirmed")}, "molecule_17", "molecule") == "molecule"


def test_d12_quantify_variant_sends_genotypes_own_request(monkeypatch):
    """Codex audit 63 D-12: Compare's genotype groups are Genotype's: its view (not the subject's padded window), its
    SNP filters (a MAPQ of 60 stays 60), its read scope and phasing."""
    c = Recorder()
    monkeypatch.setattr(Recorder, "get_region", lambda self: {"chrom": "chrSV", "start": 13000, "end": 15000}, raising=False)
    monkeypatch.setattr(Recorder, "_browser_variants_state", lambda self: {"params": {"min_mapq": 60}}, raising=False)
    monkeypatch.setattr(Recorder, "_browser_read_scope", lambda self, ds, chrom, single=False: ["r1", "r2"] if ds == "sv" else None, raising=False)
    snp = {"kind": "snp", "id": "14100:snv:A/G", "label": "A>G", "dataset_id": "sv", "chrom": "chrSV",
           "snp": {"id": "14100:snv:A/G"}}
    c.quantify_variant({"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"}, comparison="genotype-datasets",
                       genotype_refs=[snp])
    _p, body = c.calls[-1]
    g = body["genotype"]
    assert (g["chrom"], g["start"], g["end"]) == ("chrSV", 13000, 15000)
    assert g["params"]["min_mapq"] == 60 and g["read_ids"] == {"sv": ["r1", "r2"]} and "auto_phase" in g
    assert "datasets" not in g


def test_d12_the_server_reads_genotypes_view_and_refuses_another_chromosome(monkeypatch):
    seen = {}

    def fake(state, req, graph_table=None):
        seen.update(req=req, table=graph_table)
        return {"datasets": [{"dataset_id": "sv", "notes": ["refused here"], "groups": [], "assignments": {}}], "notes": ["n"]}
    import services.variant_genotype as vg
    monkeypatch.setattr(vg, "genotype_sync", fake)
    from services.variant_policy import parse_policy
    body = {"ref": {"chrom": "chrSV"}, "genotype": {"refs": [{"kind": "sv"}], "chrom": "chrSV", "start": 13000, "end": 15000,
                                                     "params": {"min_mapq": 60}, "read_ids": {"sv": []}, "auto_phase": False}}
    per, out = vq._genotype(None, body, ["sv"], parse_policy({}), (0, 99999), {"g": 1})
    assert (seen["req"]["start"], seen["req"]["end"]) == (13000, 15000)
    assert seen["req"]["params"] == {"min_mapq": 60} and seen["req"]["read_ids"] == {"sv": []} and seen["table"] == {"g": 1}
    assert vq._genotype_notes(out) == ["n", "sv: refused here"]
    with pytest.raises(vq.QuantError, match="read on chr2"):
        vq._genotype(None, dict(body, genotype=dict(body["genotype"], chrom="chr2")), ["sv"], parse_policy({}), (0, 1))


def test_m1_4_the_engine_refuses_a_variant_of_another_chromosome():
    import services.variant_genotype as vg
    with pytest.raises(vg.GenotypeError, match="chr1"):
        vg.genotype_sync(None, {"chrom": "chr2", "start": 0, "end": 200, "datasets": ["a"],
                                "refs": [{"kind": "snp", "id": "5:snv:A/G", "chrom": "chr1", "snp": {"id": "5:snv:A/G"}}]})


def test_d12_genotype_view_away_from_the_variant_is_refused_with_where(monkeypatch):
    import services.variant_genotype as vg
    monkeypatch.setattr(vg, "genotype_sync", lambda *a, **k: {"datasets": [], "notes": []})
    from services.variant_policy import parse_policy
    body = {"ref": {"chrom": "chrSV"}, "genotype": {"refs": [{"kind": "sv"}], "chrom": "chrSV", "start": 0, "end": 5000}}
    with pytest.raises(vq.QuantError, match="go there"):
        vq._genotype(None, body, ["sv"], parse_policy({}), (0, 1), None, (14000, 14000))
    vq._genotype(None, body, ["sv"], parse_policy({}), (0, 1), None, (4000, 4000))


def test_d12_quantify_prefetches_graph_carriers_for_the_genotype_engine(monkeypatch):
    """The reproduced failure: Compare's genotype ran without the graph prefetch Genotype's route does, so every
    graph state was not informative. The async route now reads them first and hands them to the engine."""
    import asyncio
    import services.variant_states as vs
    import services.variant_carriers as vc
    got = {}

    async def prefetch(state, hits, policy):
        got["hits"] = hits
        return {"table": 1}
    monkeypatch.setattr(vs, "prefetch_graph", prefetch)
    monkeypatch.setattr(vc, "host_only_refusal", lambda kind: None)
    monkeypatch.setattr(vq, "quantify_sync", lambda state, body, table=None: {"table": table})
    hit = {"setId": "browser:graph:r", "hitId": "b1", "typeId": "graph.bubble", "stateSpec": {"kind": "graph"}}
    body = {"comparison": "genotype-datasets", "genotype": {"refs": [{"kind": "graph", "id": "b1", "hit": hit}]}}
    out = asyncio.run(vq.quantify(None, body))
    assert out == {"table": {"table": 1}} and got["hits"] == [hit]


def test_d19_a_hidden_read_is_never_measured_and_counts_follow():
    ev = {"observations": [{"dataset": "A", "counts": {vq.CARRIER: 2, vq.NON_CARRIER: 1, vq.NOT_COVERING: 0}}],
          "reads": [{"dataset": "A", "id": "c1", "aid": "c1", "status": vq.CARRIER},
                    {"dataset": "A", "id": "c2", "aid": "c2", "status": vq.CARRIER},
                    {"dataset": "A", "id": "n1", "aid": "n1", "status": vq.NON_CARRIER}],
          "rows": {("A", "c1"): 1, ("A", "c2"): 2, ("A", "n1"): 3}, "notes": []}
    out = vq.without_hidden(ev, {"A": ["c2"], "B": ["n1"]})
    assert [r["id"] for r in out["reads"]] == ["c1", "n1"] and set(out["rows"]) == {("A", "c1"), ("A", "n1")}
    assert out["observations"][0]["counts"][vq.CARRIER] == 1
    assert vq.without_hidden(ev, None) is ev


def test_d19_quantify_variant_sends_the_browsers_hidden_reads(monkeypatch):
    c = Recorder()
    monkeypatch.setattr(Recorder, "get_feature_selection", lambda self: {"hidden_reads": {"sv": ["r9", "r1"], "other": ["x"]}},
                        raising=False)
    c.quantify_variant({"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"})
    _p, body = c.calls[-1]
    assert body["hidden_reads"] == {"sv": ["r1", "r9"]}


def test_g3_13_the_displayed_reads_are_scoped_before_classification_and_the_lens_caps(native):
    """Codex audit 63 G3 #13: the panel's read subset and the hidden reads applied only at the join, after the lens had
    sampled its capped carriers from every read: a hidden or out-of-subset read took a sampled slot and the kept ones
    were never measured. Now both scope the façade's statuses and the lens's records first."""
    full = _q(native, INS)
    carriers = sorted(r["id"] for r in full["reads"] if r["status"] == vq.CARRIER)
    non = sorted(r["id"] for r in full["reads"] if r["status"] == vq.NON_CARRIER)
    assert len(carriers) >= 4 and non
    keep = carriers[:2] + non[:1]
    # Caps of one carrier: sampled from the displayed reads only, so the one measured carrier is a kept one.
    capped = dict(max_carriers=1, max_reference=1)
    out = _q(native, INS, options=capped, read_ids={"sv": keep})
    got = {r["id"] for r in out["reads"]}
    assert got and got <= set(keep), got
    assert out["counts"][vq.CARRIER] + out["observations"][0]["clipped"] <= 2
    # An empty subset is nothing, never every read.
    empty = _q(native, INS, read_ids={"sv": []})
    assert not empty["reads"]
    # Hidden reads: never sampled, so the capped lens measures another carrier.
    hidden = _q(native, INS, options=capped, hidden_reads={"sv": carriers[:-1]})
    assert {r["id"] for r in hidden["reads"] if r["status"] == vq.CARRIER} <= {carriers[-1]}
    assert not ({r["id"] for r in hidden["reads"]} & set(carriers[:-1]))


def test_g3_15_one_dataset_genotype_reads_the_cohort_genotype_groups_alone(monkeypatch):
    """Codex audit 63 G3 #15: a one-dataset Genotype groups its SV combo panel's reads (a split panel's source), which
    the per-dataset read_scope did not publish; the notebook reads genotype_read_scope for it, read_scope for a pool."""
    c = Recorder()
    st = {"read_scope": {"sv": {"read_ids": ["split"], "chrom": "chrSV"}},
          "genotype_read_scope": {"sv": {"read_ids": ["src1", "src2"], "chrom": "chrSV"}}}
    monkeypatch.setattr(Recorder, "_browser_variants_state", lambda self: st, raising=False)
    assert c._browser_read_scope("sv", "chrSV", True) == ["src1", "src2"]
    assert c._browser_read_scope("sv", "chrSV") == ["split"]


def test_g3_11_hp_informative_and_haplotype_sources_need_no_selected_refs(monkeypatch):
    """Codex audit 63 G3 #11: Compare's genotype comparison refused HP, informative SNPs and haplotype grouping (which
    Genotype runs without selected variants) for lack of refs; "selected" still needs them."""
    import services.variant_genotype as vg
    from services.variant_policy import parse_policy
    seen = []
    monkeypatch.setattr(vg, "genotype_sync", lambda state, req, table=None: seen.append(req) or {"datasets": []})
    body = {"ref": {"kind": "sv", "chrom": "chrSV"}}
    for source in ("hp", "informative", "haplotype"):
        vq._genotype(None, dict(body, genotype={"source": source, "refs": []}), ["sv"], parse_policy(None), (0, 10))
        assert seen[-1]["source"] == source
    with pytest.raises(vq.QuantError, match="send genotype.refs"):
        vq._genotype(None, dict(body, genotype={"source": "selected", "refs": []}), ["sv"], parse_policy(None), (0, 10))


def test_g3_12_python_compare_takes_engine_refs_with_and_without_a_view_and_one_conflict_policy(monkeypatch):
    """Codex audit 63 G3 #12: an engine-form SNP ref raised "Not a variant ref" (the D-12 test masked it); without a
    view the request lost its SNP filters, read scope and phasing; a Compare conflict override differed from the
    nested genotype's (which wins on the server)."""
    snp = {"kind": "snp", "snp": {"id": "14100:snv:A/G"}}
    sv = {"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"}
    st = {"params": {"min_mapq": 60}, "conflict_options": {"browser": 1},
          "read_scope": {"sv": {"read_ids": ["r1"], "chrom": "chrSV"}}}
    monkeypatch.setattr(Recorder, "_browser_variants_state", lambda self: st, raising=False)
    monkeypatch.setattr(Recorder, "get_feature_selection", lambda self: {}, raising=False)
    # with a view
    c = Recorder()
    monkeypatch.setattr(Recorder, "get_region", lambda self: {"chrom": "chrSV", "start": 13000, "end": 15000}, raising=False)
    c.quantify_variant(sv, comparison="genotype-datasets", genotype_refs=[snp], conflict_options={"mine": 2})
    _p, body = c.calls[-1]
    g = body["genotype"]
    assert g["refs"] == [snp] and g["start"] == 13000
    assert g["conflict_options"] == body["conflict_options"] == {"mine": 2}
    # without a view: the same request, its view left to the server
    def no_view(self):
        raise RuntimeError("no browser")
    monkeypatch.setattr(Recorder, "get_region", no_view, raising=False)
    c.quantify_variant(sv, comparison="genotype-datasets", genotype_refs=[snp])
    _p, body = c.calls[-1]
    g = body["genotype"]
    assert "chrom" not in g and "start" not in g
    assert g["refs"] == [snp] and g["params"]["min_mapq"] == 60 and g["read_ids"] == {"sv": ["r1"]} and "auto_phase" in g


def test_g3_13_python_compare_sends_the_displayed_reads_in_every_comparison(monkeypatch):
    """Codex audit 63 G3 #13 (follow-up): the read scope went only inside the genotype request, so a carriers
    comparison under Keep only measured every read."""
    c = Recorder()
    monkeypatch.setattr(Recorder, "_browser_variants_state",
                        lambda self: {"read_scope": {"sv": {"read_ids": ["r1"], "chrom": "chrSV"}}}, raising=False)
    monkeypatch.setattr(Recorder, "get_feature_selection", lambda self: {}, raising=False)
    c.quantify_variant({"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"})
    _p, body = c.calls[-1]
    assert body["comparison"] == "carriers-datasets" and body["read_ids"] == {"sv": ["r1"]}


@pytest.mark.parametrize("bad", ["x", "5:snv:A", "5:snv:AA/G", "q:snv:A/G", "5:dup:A/G", "5:ins:ref/+x"])
def test_d27_a_malformed_snp_id_is_a_request_error_on_every_route(native, bad):
    """Audit 63 D-27: a malformed SNP id raised a plain ValueError (HTTP 500)."""
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from routers.variants import router
    from state.dependencies import get_state
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_state] = lambda: native
    with TestClient(app, raise_server_exceptions=False) as c:
        reqs = [("/api/variants/alleles", {"dataset_id": "sv", "chrom": "chrSV", "start": 13000, "end": 15000, "snps": [bad]}),
                ("/api/variants/alleles", {"dataset_id": "sv", "chrom": "chrSV", "start": 13000, "end": 15000, "snps": [bad],
                                           "svs": [INS]}),
                ("/api/variants/genotype", {"chrom": "chrSV", "start": 13000, "end": 15000, "datasets": ["sv"],
                                            "refs": [{"kind": "snp", "snp": {"id": bad}}]}),
                ("/api/variants/quantify", {"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "sv", "sv": INS},
                                            "comparison": "genotype-datasets",
                                            "genotype": {"refs": [{"kind": "snp", "snp": {"id": bad}}]}})]
        for path, body in reqs:
            r = c.post(path, json=body)
            assert 400 <= r.status_code < 500, (path, r.status_code, r.text[:300])


def test_g4_7_a_genotype_comparison_without_a_view_never_judges_spanning_on_its_fetch_window(tmp_path, monkeypatch):
    """Codex audit 63 G4 #7: with no genotype view, the nested genotype read the subject's padded fetch window as if it
    were the displayed view, so Spanning reads only dropped reads that span the variant but not the padding."""
    from services.signal_evidence import read_filters_for_request
    st = vb.snp_sv_state(tmp_path)
    snp_id = vb.snp_sv_ids()[0]
    pos = int(snp_id.split(":")[0])
    a, b = vb.snp_sv_alleles()[pos]
    refs = [{"kind": "snp", "id": snp_id, "snp": {"id": snp_id, "pos": pos, "kind": "snv", "alleles": [a, b], "alt": b, "length": 1}}]
    body = {"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "snpsv", "sv": dict(INS)},
            "comparison": "genotype-datasets", "genotype": {"refs": refs}, "measures": ["layer:nuc"], "compute": True}

    def grouped():
        vc.clear_cache()
        return set(vq.quantify_sync(st, json.loads(json.dumps(body)))["assignments"].get("variant-genotype|snpsv", {}))
    plain = grouped()
    assert plain
    with read_filters_for_request(spanning=True):
        assert grouped() == plain
    # (the window really is wider than the reads: judging Spanning on it would empty the groups)
    import contextlib
    import services.signal_evidence as se
    monkeypatch.setattr(se, "no_spanning_judgement", contextlib.nullcontext)
    with read_filters_for_request(spanning=True):
        assert grouped() != plain


def test_g4_3_hidden_reads_and_compare_scope_reach_every_genotype_engine(tmp_path):
    """Codex audit 63 G4 #3: Genotype had no hidden-read input, and Compare's top-level read scope and hidden reads never
    reached its nested genotype, so a hidden or out-of-scope read could still decide the groups."""
    from services.variant_genotype import genotype_sync
    st = vb.snp_sv_state(tmp_path)
    snp_id = vb.snp_sv_ids()[0]
    pos = int(snp_id.split(":")[0])
    a, b = vb.snp_sv_alleles()[pos]
    refs = [{"kind": "snp", "id": snp_id, "snp": {"id": snp_id, "pos": pos, "kind": "snv", "alleles": [a, b], "alt": b, "length": 1}}]
    base = {"chrom": "chrSV", "start": 0, "end": 30000, "datasets": ["snpsv"], "refs": refs}
    full = genotype_sync(st, dict(base))["datasets"][0]
    names = sorted(full["assignments"])
    assert len(names) >= 3
    hide = names[:2]
    for source in ("selected", "hp", "informative"):
        vc.clear_cache()
        out = genotype_sync(st, dict(base, source=source, hidden_reads={"snpsv": hide}))["datasets"][0]
        assert not set(hide) & set(out.get("assignments") or {}), source
    hid = genotype_sync(st, dict(base, hidden_reads={"snpsv": hide}))["datasets"][0]
    assert hid["n_reads"] == full["n_reads"] - 2
    bad = genotype_sync(st, dict(base, hidden_reads={"snpsv": "r1"}))["datasets"][0]
    assert bad["engine"] is None and "hidden_reads" in " ".join(bad["notes"])
    # Compare: the top-level scope and hidden reads are the nested genotype's
    body = {"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "snpsv", "sv": dict(INS)},
            "comparison": "genotype-datasets", "genotype": {"refs": refs, "chrom": "chrSV", "start": 0, "end": 30000},
            "measures": ["layer:nuc"], "compute": True}
    captured = {}
    import services.variant_genotype as vqm
    real = vqm.genotype_sync

    def spy(state, req, table=None):
        captured.update(req)
        return real(state, req, table)
    try:
        vqm.genotype_sync = spy
        vq.quantify_sync(st, dict(body, read_ids={"snpsv": names[2:]}, hidden_reads={"snpsv": [names[2]]}))
    finally:
        vqm.genotype_sync = real
    assert captured["read_ids"] == {"snpsv": names[2:]} and captured["hidden_reads"] == {"snpsv": [names[2]]}


def test_g4_2_lifted_compare_scopes_each_record_before_folding_a_reads_records(monkeypatch):
    """Codex audit 63 G4 #2: two records of QNAME r (A non-carrier, B carrier) were folded into one carrier status before
    the scope was applied, so including A gave a carrier and excluding B or including A's full identity lost both."""
    from services.lift.cohort import _encode_identity, record_key
    from services import variant_carriers as vcar
    ida = _encode_identity(["m1", "r", "A", "path1", "0"])
    idb = _encode_identity(["m1", "r", "B", "path1", "1"])
    assert record_key(ida) and record_key(ida) != record_key(idb)
    monkeypatch.setattr(vcar, "_lifted", lambda *a, **k: {"reads": [
        {"id": ida, "read": "r", "status": "non_carrier"}, {"id": idb, "read": "r", "status": "carrier"}]})
    target = {"ref_start": 100, "ref_end": 100}

    def run(include=None, exclude=None):
        rec: dict = {}
        out = vq._lifted_statuses(None, "lift", "chr1", target, None, rec, include, exclude)
        return {k: v[0] for k, v in out.items()}, rec
    assert run()[0] == {"r": "carrier"}
    assert run(include=[record_key(ida)]) == ({"r": "non_carrier"}, {"r": [record_key(ida)]})
    assert run(exclude=[record_key(idb)])[0] == {"r": "non_carrier"}
    assert run(include=[ida])[0] == {"r": "non_carrier"}
    assert run(include=["r"])[0] == {"r": "carrier"}          # the read by its name: both records
    assert run(exclude=["r"])[0] == {}


def test_g4_5_find_and_carriers_read_each_datasets_displayed_reads(native):
    """Codex audit 63 G4 #5: Find, and Inspect's carrier requests, read the whole dataset behind a Keep only (an empty one
    was refilled), and a scoped carrier answer must never be served to an unscoped request."""
    import asyncio
    from services import variant_find as vf
    body = dict(chrom="chrSV", start=1000, end=20000, datasets=["sv"], hide_uncalled=False, kinds=["svs"])
    full = asyncio.run(vf.find(native, dict(body)))
    assert full["rows"]
    empty = asyncio.run(vf.find(native, dict(body, read_ids={"sv": []})))
    assert empty["rows"] == []
    # the carrier facade: a read subset and hidden reads, each its own cache entry
    c = dict(source="native", dataset_id="sv", chrom="chrSV", start=1000, end=20000, **INS)
    c["len"] = c.pop("len")
    every = vc.carriers_sync(native, dict(c))
    carriers = sorted(r["id"] for r in every["reads"] if r["status"] == "carrier")
    assert len(carriers) >= 2
    keep = vc.carriers_sync(native, dict(c, read_ids=carriers[:1]))
    assert sorted(r["id"] for r in keep["reads"]) == carriers[:1]
    hid = vc.carriers_sync(native, dict(c, hidden_read_ids=carriers[:1]))
    assert carriers[0] not in {r["id"] for r in hid["reads"]}
    assert vc.carriers_sync(native, dict(c))["reads"] == every["reads"]
    import pytest as _p
    with _p.raises(vc.CarrierFacadeError):
        vc.carriers_sync(native, dict(c, read_ids="r1"))


def test_g4_6_python_compare_and_find_read_a_panel_genomes_own_view(monkeypatch):
    """Codex audit 63 G4 #6: Python Compare built its nested genotype on the main view (chr1) for a subject on a panel's
    own reference (view chr2:10-300), and Find defaulted to the main pool and view."""
    st = {"dataset_genomes": {"d": "asm"}, "pools": {"": {"find": ["m"], "genotype": ["m"]},
                                                   "asm": {"find": ["d"], "genotype": ["d"], "view": {"chrom": "chr2", "start": 10, "end": 300}}},
          "find_scope": {"dataset": "d", "genome": "asm", "chrom": "chr2", "start": 10, "end": 300},
          "read_scope": {"d": {"read_ids": [], "chrom": "chr2"}}}
    monkeypatch.setattr(Recorder, "_browser_variants_state", lambda self: st, raising=False)
    monkeypatch.setattr(Recorder, "get_feature_selection", lambda self: {}, raising=False)
    monkeypatch.setattr(Recorder, "get_region", lambda self: {"chrom": "chr1", "start": 0, "end": 1000}, raising=False)
    c = Recorder()
    snp = {"kind": "snp", "snp": {"id": "100:snv:A/G"}}
    c.quantify_variant({"chrom": "chr2", "pos": 100, "len": 400, "t": "I", "dataset": "d"}, comparison="genotype-datasets",
                       genotype_refs=[snp])
    path, body = c.calls[-1]
    g = body["genotype"]
    assert (g["chrom"], g["start"], g["end"]) == ("chr2", 10, 300) and g["read_ids"] == {"d": []}
    assert "panel_genome=asm" in path
    c.calls.clear()
    try:
        c.find_variants(scan=False, as_dataframe=False)
    except Exception:  # noqa: BLE001 - the recorder's reply is not a Find reply; the request is what is tested
        pass
    path, body = next((p, b) for p, b in c.calls if str(p).startswith("/api/variants/find"))
    assert "panel_genome=asm" in path and body["datasets"] == ["d"] and (body["chrom"], body["start"], body["end"]) == ("chr2", 10, 300)
    assert body["read_ids"] == {"d": []}


def test_g4_13_python_hp_genotype_comparison_needs_no_refs(monkeypatch):
    """Codex audit 63 G4 #13: quantify_variant(comparison="genotype-datasets", genotype_source="hp") sent no genotype
    object (refs omitted), so the server refused it; HP / informative / haplotype sources need no selected variants."""
    monkeypatch.setattr(Recorder, "_browser_variants_state", lambda self: {}, raising=False)
    monkeypatch.setattr(Recorder, "get_feature_selection", lambda self: {}, raising=False)
    monkeypatch.setattr(Recorder, "get_region", lambda self: {"chrom": "chrSV", "start": 13000, "end": 15000}, raising=False)
    c = Recorder()
    c.quantify_variant({"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"}, comparison="genotype-datasets",
                       genotype_source="hp")
    _p, body = c.calls[-1]
    assert body["genotype"]["source"] == "hp" and body["genotype"]["refs"] == []


def test_g5_17_the_genotype_sources_own_pool_is_honoured(tmp_path, monkeypatch):
    """Codex audit 63 G5 #17: Compare submitted every compared dataset to a source that cannot group them; the nested
    genotype's datasets (genotypeSourcePool) are the ones grouped, and none groupable is a refusal."""
    st = vb.snp_sv_state(tmp_path)
    seen = {}
    import services.variant_genotype as vg
    real = vg.genotype_sync

    def spy(state, req, *a, **k):
        seen["datasets"] = list(req["datasets"])
        return real(state, req, *a, **k)
    monkeypatch.setattr(vg, "genotype_sync", spy)
    monkeypatch.setattr(vq, "genotype_sync", spy, raising=False)
    body = {"ref": {"kind": "sv", "chrom": "chrSV", "dataset_id": "snpsv", "sv": dict(INS)}, "comparison": "genotype-datasets",
            "measures": ["layer:nuc"], "compute": True}
    vq.quantify_sync(st, dict(body, genotype={"source": "hp", "refs": [], "datasets": ["snpsv"]}))
    assert seen["datasets"] == ["snpsv"]
    with pytest.raises(vq.QuantError) as e:
        vq.quantify_sync(st, dict(body, genotype={"source": "hp", "refs": [], "datasets": []}))
    assert e.value.code == "genotype_source"


def test_g5_17_python_hp_comparison_sends_the_sources_pool(monkeypatch):
    monkeypatch.setattr(Recorder, "_browser_variants_state", lambda self: {}, raising=False)
    monkeypatch.setattr(Recorder, "get_feature_selection", lambda self: {}, raising=False)
    monkeypatch.setattr(Recorder, "get_region", lambda self: {"chrom": "chrSV", "start": 13000, "end": 15000}, raising=False)
    monkeypatch.setattr(Recorder, "get_datasets", lambda self: [{"id": "sv", "data_type": "bam"}, {"id": "lift", "data_type": "bam_livelift"}],
                        raising=False)
    c = Recorder()
    c.quantify_variant({"chrom": "chrSV", "pos": 14000, "len": 400, "t": "I", "dataset": "sv"}, comparison="genotype-datasets",
                       genotype_source="hp", datasets=["sv", "lift"])
    _p, body = c.calls[-1]
    assert body["genotype"]["datasets"] == ["sv"]
