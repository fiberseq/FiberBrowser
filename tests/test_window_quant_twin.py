"""Quantify a window: services/window_quant.py (the headless twin) gives the browser engine's table.

tests/fixtures/window_quant/golden.json is written by the TypeScript engine (frontend .../windowQuant/
pythonTwinGolden.test.ts) from input.json (real meta-locus inputs on the demo BAM, plus synthetic shares). Here the
Python side computes the same cases: every value, interval, enrichment, comparison, n, member count, method, test and
the TSV must match (numbers to 1e-9 relative; TSV text exactly).
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from services import window_quant as wq
from services.meta_locus_numbers import compute_from_inputs

FIX = Path(__file__).resolve().parent / "fixtures" / "window_quant"
INPUT = json.loads((FIX / "input.json").read_text())
GOLDEN = json.loads((FIX / "golden.json").read_text())
CASES = {c["name"]: c for c in INPUT["cases"]}


def reads(ids):
    return [INPUT["reads"][i] for i in ids]


def run_case(c: dict) -> tuple[dict, str | None]:
    if c["kind"] == "engine":
        spec = wq.normalize_spec(c["spec"])
        ms = [({**m["def"]}, {"units": m["units"]}) for m in c["measures"]]
        return wq.compute_quant(spec, ms, c["groups"], c["assignments"], c["boundsBp"], c["seed"]), None
    inp = {k: c[k] for k in ("spec", "view", "bounds", "measures", "has_tf", "panels", "cluster_panels", "visible",
                             "comparison", "y_baseline", "view_bins", "assignments")}
    inp["spec"] = wq.normalize_spec(c["spec"])
    inp["pools"] = [{**p, "pool": None if p["pool"] is None else {**p["pool"], "reads": reads(p["pool"]["reads"])}}
                    for p in c["pools"]]
    for key in ("fresh", "marks", "size_reads"):
        inp[key] = [(ds, reads(ids)) for ds, ids in c[key]]
    if c.get("windows"):
        from types import SimpleNamespace
        from services.meta_locus_numbers import compute_windows, window_specs
        inp["_metaview"] = SimpleNamespace(flank=c["flank"])
        out = compute_windows(inp, window_specs(c["windows"]))
        return out["result"], out["readSource"]
    if c.get("hits"):
        # Bounds 'hits' (compute_hits): every hit its own bounds over the view's reads, merged into read-hit units.
        inp["hits"] = {"hits": c["hits"], "total": len(c["hits"]), "noSpan": 0}
        inp["hit_reads"] = None
    out = compute_from_inputs(inp)
    return out["result"], out["readSource"]


def close(a, b, path=""):
    if isinstance(b, dict):
        assert isinstance(a, dict) and set(a) >= {k for k, v in b.items() if v is not None}, f"{path}: keys {sorted(b)} vs {sorted(a or {})}"
        for k, v in b.items():
            close(a.get(k), v, f"{path}.{k}")
    elif isinstance(b, list):
        assert isinstance(a, list) and len(a) == len(b), f"{path}: length {len(a or [])} vs {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            close(x, y, f"{path}[{i}]")
    elif isinstance(b, float) or (isinstance(b, int) and not isinstance(b, bool) and isinstance(a, float)):
        assert a is not None and math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-12), f"{path}: {a} vs {b}"
    else:
        assert a == b, f"{path}: {a!r} vs {b!r}"


def jsonish(v):
    return json.loads(json.dumps(v, default=float, allow_nan=True).replace("NaN", "null"))


@pytest.mark.parametrize("name", sorted(GOLDEN))
def test_python_twin_matches_the_browser_engine(name):
    result, read_source = run_case(CASES[name])
    want = GOLDEN[name]
    got = jsonish(result)
    # The TypeScript result leaves undefined keys out (color, note, resamplesUsed when unused): compare what it has.
    close(got, want["result"], name)
    assert read_source == want["readSource"]
    assert wq.quant_tsv(result, []) == want["tsv"]


def test_the_cases_exercise_both_read_sources_and_every_unit_kind():
    seen = {(GOLDEN[n]["readSource"], m.get("units")) for n in GOLDEN for m in GOLDEN[n]["result"]["measures"]}
    assert ("panel", "curve") in seen and ("panel", "exact") in seen and ("fetch", "exact") in seen
    assert any(m["kind"] == "share" for n in GOLDEN for m in GOLDEN[n]["result"]["measures"])
    assert any(t for n in GOLDEN for t in GOLDEN[n]["result"]["tests"].values())


def test_statistics_ports_match_known_values():
    lo, hi = wq.wilson_interval(7, 20)
    assert math.isclose(lo, 0.18119, abs_tol=1e-4) and math.isclose(hi, 0.56715, abs_tol=1e-4)
    assert math.isclose(wq.chi_square_sf(3.841458820694124, 1), 0.05, rel_tol=1e-9)
    assert wq.benjamini_hochberg([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.04, 0.04])
    assert wq._fmt(0.000012345678) == "0.0000123457" and wq._fmt(1234567) == "1234570" and wq._fmt(None) == "NA"


def test_unsupported_measures_are_refused_with_a_message():
    with pytest.raises(ValueError, match="Find classes run in the browser"):
        wq.check_measures(["fp:class:3"])
    with pytest.raises(ValueError, match="Unknown measure"):
        wq.check_measures(["bogus"])


# ---------------------------------------------------------------- selected hits (HUB_32 P6)

ONE_HIT_CASES = sorted(n for n, c in CASES.items() if c["kind"] != "engine" and not c.get("windows") and not c.get("hits")
                       and c["bounds"]["kind"] == "window" and c["spec"].get("baseline") not in ("flank", "dataset"))


@pytest.mark.parametrize("name", ONE_HIT_CASES)
def test_one_selected_hit_equals_that_window_exactly(name):
    """The golden rule: bounds 'hits' with one hit gives the plain window's result (3.1.1 / 3.1.2) exactly."""
    c = CASES[name]
    hit = {"id": "h", "label": "h", "chrom": c["view"]["chrom"], "from": c["bounds"]["from"], "to": c["bounds"]["to"]}
    result, read_source = run_case({**c, "spec": {**c["spec"], "bounds": "hits"}, "hits": [hit], "view_bins": False})
    assert result["hits"] == [hit]
    plain = {k: v for k, v in result.items() if k != "hits"}
    close(jsonish(plain), GOLDEN[name]["result"], name)
    assert read_source == GOLDEN[name]["readSource"]
    assert wq.quant_tsv(result, []) == GOLDEN[name]["tsv"]


def test_one_hit_cases_cover_curve_exact_and_fresh():
    assert len(ONE_HIT_CASES) >= 6 and {"curve_clusters_raw", "exact_area_clusters_datasets", "fresh_layers"} <= set(ONE_HIT_CASES)


def test_three_hit_cases_are_in_the_golden():
    names = {n for n in GOLDEN if n.startswith("hits_three")}
    assert {"hits_three_curve", "hits_three_curve_union_sum", "hits_three_exact", "hits_three_fresh"} <= names
    assert all(len(GOLDEN[n]["result"]["hits"]) == 3 for n in names)


def test_union_intervals_merge_overlaps_order_stable():
    h = lambda i, c, a, b: {"id": i, "label": i, "chrom": c, "from": a, "to": b}  # noqa: E731
    assert wq.union_intervals([h("a", "c", 0, 100), h("x", "d", 50, 60), h("b", "c", 50, 150)]) == [h("a", "c", 0, 150), h("x", "d", 50, 60)]
    assert wq.union_intervals([h("a", "c", 0, 10), h("b", "c", 20, 30), h("m", "c", 5, 25)]) == [h("a", "c", 0, 30)]
    apart = [h("a", "c", 0, 10), h("b", "c", 10, 20), h("z", "c", 40, 50)]
    assert wq.union_intervals(apart) == apart and wq.measured_hits(apart, False) == apart


@pytest.mark.parametrize("name", ["hits_overlap_union_exact", "hits_three_curve_union_sum"])
def test_union_over_overlapping_hits_equals_the_merged_window(name):
    """Union counts a base once: two overlapping hits are measured as their merged interval, that window exactly."""
    c = CASES[name]
    h1, _h2, h3 = c["hits"]
    assert h1["to"] > h3["from"] and h3["to"] > h1["from"]
    result, read_source = run_case({**c, "hits": [h1, h3]})
    win, win_source = run_case({**c, "hits": None, "spec": {**c["spec"], "bounds": "window"},
                                "bounds": {"from": h1["from"], "to": h3["to"], "kind": "window", "windowMissing": False}})
    plain = {k: v for k, v in result.items() if k != "hits"}
    close(jsonish(plain), jsonish(win), name)
    assert read_source == win_source


def test_merge_hit_data_pairs_and_union_for_shares():
    parts = [{"fp:a": {"units": {wq.unit_key("ds", "r1"): [1, 1, 0, 0, 1, 1], wq.unit_key("ds", "r2"): [0, 1, 0, 0, 0, 1]}}},
             {"fp:a": {"units": {wq.unit_key("ds", "r1"): [0, 1, 0, 0, 0, 1], wq.unit_key("ds", "r3"): [1, 1, 0, 0, 1, 1]}}}]
    pairs = wq.merge_hit_data(parts, False, True, {"fp:a": "share"})["fp:a"]["units"]
    assert len(pairs) == 4 and all(wq.HIT_SEP in k for k in pairs)
    union = wq.merge_hit_data(parts, True, True, {"fp:a": "share"})["fp:a"]["units"]
    assert union[wq.unit_key("ds", "r1")] == [1, 1, 0, 0, 1, 1] and len(union) == 3
    g = {"id": "c", "match": [{"dataset": "ds", "panelKey": "p", "cluster": 2}]}
    assert wq.is_member(g, "ds", "r1" + wq.HIT_SEP + "1", {"p": {"r1": 2}})


def test_selection_hits_order_dedupe_span_and_cap():
    refs = [{"kind": "fp-class", "source": "run", "id": "c1", "chrom": "chr1", "start": 10, "end": 50, "label": "C1"},
            {"kind": "fp-class", "source": "run", "id": "c1", "chrom": "chr1", "start": 10, "end": 50},
            {"chrom": "chr1", "start": 5, "end": 5}, {"id": "x"},
            {"chrom": "chr2", "start": 100, "end": 140, "id": "b"}, {"chrom": "chr2", "from": 200, "to": 210, "id": "c"}]
    sel = wq.selection_hits(refs, 2)
    assert [h["id"] for h in sel["hits"]] == ["fp-class|run|c1|", "b"] and sel["total"] == 3 and sel["noSpan"] == 2
    assert sel["hits"][0]["label"] == "C1"


# ---------------------------------------------------------------- Quantify by selection (HUB_32 P5)
SEL_INPUT = json.loads((FIX / "selection_input.json").read_text())
SEL_GOLDEN = json.loads((FIX / "selection_golden.json").read_text())
COMBOS = {c["name"]: c for c in json.loads((FIX.parent / "class_combinations" / "input.json").read_text())["combinations"]}
SEL_COLOURS = ["#2563eb", "#dc2626", "#059669"]


def run_selection_case(c: dict) -> dict:
    from services import window_quant_selection as ws
    combo = COMBOS[c["combo"]]
    datasets = [{"id": d, "label": f"Sample {d}", "color": SEL_COLOURS[i % 3]} for i, d in enumerate(combo["datasets"])]
    return ws.quantify_selection(combo["refs"], combo["states"], datasets, c["spec"], group_by=c["groupBy"],
                                 not_covered=c["notCovered"], max_k=c["maxK"], measures=c["measures"],
                                 **({"hits": c["hits"]} if c.get("hits") else {}))


@pytest.mark.parametrize("name", sorted(SEL_GOLDEN))
def test_selection_twin_matches_the_browser_engine(name):
    case = next(c for c in SEL_INPUT["cases"] if c["name"] == name)
    out = run_selection_case(case)
    want = SEL_GOLDEN[name]
    close(jsonish(out["result"]), want["result"], name)
    assert out["groups"] == want["groups"] and out["counts"] == want["counts"]
    assert out["measures"] == want["measures"] and out["plan"] == want["plan"]
    assert wq.quant_tsv(out["result"], []) == want["tsv"]


def test_a_measure_loaded_once_counts_only_at_hits_on_its_chromosome():
    """spreadOnce (hits.ts): a class's span overlaps a hit only on the same chromosome; same numbers elsewhere: none."""
    from services import window_quant_selection as ws
    hits = [{"id": "1", "label": "1", "chrom": "chr1", "from": 100, "to": 200},
            {"id": "2", "label": "2", "chrom": "chr2", "from": 100, "to": 200}]
    data = {"units": {wq.unit_key("ds", "r1"): [1, 1, 0, 0, 1, 1], wq.unit_key("ds", "r2"): [0, 1, 0, 0, 0, 1]}}
    d = ws.selection_measure_defs(cc_columns([{"kind": "fp-class", "source": "run", "id": "a", "datasetId": "ds",
                                               "chrom": "chr1", "start": 120, "end": 180}]))[0]
    assert d["span"] == [120, 180] and d["spanChrom"] == "chr1" and wq.loaded_once(d)
    assert wq.spread_once(d, data, hits) == [data, None]
    parts = [{d["id"]: x} if x else {} for x in wq.spread_once(d, data, hits)]
    assert len(wq.merge_hit_data(parts, False, True, {d["id"]: "share"})[d["id"]]["units"]) == 2


def cc_columns(refs):
    from services import class_combinations as cc
    return cc.class_columns(refs)


def test_selection_carrier_shares_equal_the_combinations_rows():
    """The default grouping (first class, carriers vs non-carriers): a class's share in a group is the Combinations rows'
    count with both over the rows with the grouped class (same states, same denominator), to 1e-12."""
    from services import class_combinations as cc
    combo = COMBOS["fp_two_datasets_geometry_matched"]
    out = run_selection_case(next(c for c in SEL_INPUT["cases"] if c["name"] == "first_class_carriers_two_datasets"))
    stats = cc.combinations(combo["refs"], combo["states"], None, datasets=combo["datasets"], density_match="off")
    for ds in combo["datasets"]:
        for state in ("1", "0"):
            rows = [r for r in stats["rows"] if r["key"][0] == state]
            n = sum(r["perDataset"][ds]["count"] for r in rows)
            k = sum(r["perDataset"][ds]["count"] for r in rows if r["key"][1] == "1")
            cell = next(x for x in out["result"]["cells"] if x["group"] == f"sel:{state}|{ds}" and x["measure"] == out["measures"][0])
            assert cell["n"] == n and cell["k"] == k and math.isclose(cell["value"], k / n, abs_tol=1e-12)


def test_selection_refusals_name_what_to_do():
    from services import window_quant_selection as ws
    combo = COMBOS["fp_two_datasets_geometry_matched"]
    ds = [{"id": "dsA", "label": "A"}, {"id": "dsB", "label": "B"}]
    with pytest.raises(ValueError, match="combinations take up to 2"):
        ws.quantify_selection(combo["refs"], combo["states"], ds, max_k=2)
    with pytest.raises(ValueError, match="no classes selected"):
        ws.quantify_selection([], {"features": [], "by_dataset": {}}, ds)
    with pytest.raises(ValueError, match="Layer measures by selection"):
        ws.quantify_selection(combo["refs"], combo["states"], ds, measures=["layer:nuc"])
    with pytest.raises(ValueError, match="every selected class is grouped on"):
        ws.quantify_selection(combo["refs"], combo["states"], ds, group_by=["*"])
    assert wq.normalize_spec({"comparison": "selection", "selection_group_by": "FP003"})["selectionGroupBy"] == ["FP003"]
    assert "selectionGroupBy" not in wq.normalize_spec({"comparison": "clusters"})


# ---------------------------------------------------------------- saved windows (useWindowQuant effectiveWindows + multi)

DISPATCH = json.loads((FIX / "window_dispatch.json").read_text())["cases"]


@pytest.mark.parametrize("c", DISPATCH, ids=[c["name"] for c in DISPATCH])
def test_saved_windows_dispatch_like_the_browser(c):
    named = wq.normalize_named_windows(c["windows"])
    wins = wq.effective_windows(named, c["measureIds"], c["bounds"])
    assert [{"id": w["id"], "measures": w["measures"], "stat": w["stat"]} for w in wins] == c["expect"]["windows"]
    assert wq.windows_multi(wins, named) is c["expect"]["multi"]


# ---------------------------------------------------------------- saved selection (restoreHubOnly precedence)

HUB_SELECTION = json.loads((FIX / "hub_selection.json").read_text())["cases"]


@pytest.mark.parametrize("c", HUB_SELECTION, ids=[c["name"] for c in HUB_SELECTION])
def test_saved_selection_restores_like_the_browser(c):
    """The hits bounds 'hits' replays: a 3.2 export's hub-only hits (featureHub.selectedFeatures), a 3.1.0 hub-only
    selection (featureHub.selected), a 3.0 top-level list, as the browser's import restores them."""
    hits = wq.selection_hits(wq.saved_selection(c["frontend"]))["hits"]
    assert [[h["chrom"], h["from"], h["to"]] for h in hits] == c["spans"]
