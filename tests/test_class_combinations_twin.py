"""The Python twins of the hub's Combinations tab and the Footprints class table match the browser engines.

tests/fixtures/class_combinations/golden.json is written by the browser engines
(browser/frontend/src/features/classSelect/pythonTwinGolden.test.ts) from input.json; this test computes the same
cases with browser/services/class_combinations.py and class_table.py and compares.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from services import class_combinations as cc
from services import class_table as ct

FIX = Path(__file__).resolve().parent / "fixtures" / "class_combinations"
INPUT = json.loads((FIX / "input.json").read_text(encoding="utf-8"))
GOLDEN = json.loads((FIX / "golden.json").read_text(encoding="utf-8"))


def same(a, b, where="$"):
    """Exact structure and strings; floats to 1e-12 relative (the engines do the same IEEE operations)."""
    if isinstance(b, float) or isinstance(a, float):
        assert isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool), f"{where}: {a!r} != {b!r}"
        assert math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-15), f"{where}: {a!r} != {b!r}"
    elif isinstance(b, dict):
        assert isinstance(a, dict) and sorted(a) == sorted(b), f"{where}: keys {sorted(a) if isinstance(a, dict) else a!r} != {sorted(b)}"
        for k in b:
            same(a[k], b[k], f"{where}.{k}")
    elif isinstance(b, list):
        assert isinstance(a, list) and len(a) == len(b), f"{where}: length {len(a) if isinstance(a, list) else a!r} != {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            same(x, y, f"{where}[{i}]")
    else:
        assert a == b and type(a) is type(b), f"{where}: {a!r} != {b!r}"


def _combo(c):
    columns = cc.class_columns(c["refs"])
    folded = cc.fold_states(c["states"], c["refs"], columns)
    on = cc.wants_density_match(columns, c["densityMatch"], len(c["datasets"]))
    opts = c["opts"]
    stats = cc.combo_stats(folded, [col["short"] for col in columns], c["datasets"],
                           c["density"] if on and len(c["datasets"]) > 1 else None,
                           opts.get("bins", 5), opts.get("minPerBin", 5))
    cols = [{**{k: v for k, v in col.items() if k != "refs"}, "refs": len(col["refs"])} for col in columns]
    return dict(columns=cols, folded=folded, densityOn=on, stats=json.loads(json.dumps(stats)))


@pytest.mark.parametrize("case", INPUT["combinations"], ids=lambda c: c["name"])
def test_combinations_match_the_browser(case):
    same(_combo(case), GOLDEN["combinations"][case["name"]], case["name"])


@pytest.mark.parametrize("case", INPUT["tables"], ids=lambda c: c["name"])
def test_class_table_matches_the_browser(case):
    cat, labels = case["catalog"], case["labels"]
    channels = ct.recaller_channels(cat, labels)
    rows = ct.recaller_class_rows(cat)
    out = dict(
        channels=channels, rows=rows, names=[ct.class_label(r["family"]) for r in rows],
        flags=[ct.discrepancy_flags(r, channels) for r in rows],
        pooled=[{ds: ct.pooled_prevalence(r, [ch["key"] for ch in channels if ch["datasetId"] == ds], "molecules")
                 for ds in r["datasets"]} for r in rows],
        pooledEqual=[ct.pooled_prevalence(r, [ch["key"] for ch in channels], "equal") for r in rows],
        tsv=ct.format_recaller_table_tsv(rows, channels, lambda r: ct.class_label(r["family"]), case["notes"]),
    )
    golden = GOLDEN["tables"][case["name"]]
    assert out["tsv"] == golden["tsv"]          # byte for byte, as the panel's Export TSV writes it
    same(json.loads(json.dumps(out)), golden, case["name"])


def test_small_pieces_match_the_browser():
    values = [3.5, 1, 9, 2.25, 7, 7, 4.125, 11, 0.5, 6]
    items = [dict(dataset="dsA" if i % 2 else "dsB", density=d) for i, d in enumerate(values)]
    out = dict(
        quantileEdges=[cc.quantile_edges(values, 5), cc.quantile_edges(values, 3), cc.quantile_edges([4], 4)],
        densityMatchedShare=[cc.density_matched_share(items, lambda i: i % 3 == 0, ["dsA", "dsB"], 2, 2),
                             cc.density_matched_share(items, lambda i: True, ["dsA", "dsB"], 5, 5),
                             cc.density_matched_share([], lambda i: True, ["dsA"], 5, 5)],
        comboLabel=[cc.combo_label("1.0", ["FP3", "G1", "N1 V2"]), cc.combo_label("01", ["FP3", "FP3′"])],
        kCap=[cc.k_cap_message(6, 6), cc.k_cap_message(7, 6)],
        classLabel=[ct.class_label(v) for v in ("class_025", "cr_25", "F0004", "class A", 7, "", "Class   B")],
    )
    same(out, GOLDEN["pieces"])


def test_the_end_to_end_helper_adds_the_not_covered_group_and_refuses_too_many_classes():
    case = next(c for c in INPUT["combinations"] if c["name"] == "fp_two_datasets_geometry_matched")
    out = cc.combinations(case["refs"], case["states"], case["density"], datasets=case["datasets"])
    golden = GOLDEN["combinations"][case["name"]]["stats"]
    same(json.loads(json.dumps({k: out[k] for k in golden})), golden)
    nc = out["notCoveredGroup"]
    assert nc["label"] == "Not covered" and nc["total"] == sum(out["byDataset"][d]["notCovered"] for d in out["datasets"])
    assert "notCoveredGroup" not in cc.combinations(case["refs"], case["states"], None, not_covered="exclude")
    with pytest.raises(ValueError, match="combinations take up to 2"):
        cc.combinations(case["refs"], case["states"], max_k=2)
    # density matching off: the same counts, no matched shares
    off = cc.combinations(case["refs"], case["states"], case["density"], density_match="off")
    assert off["matched"] is False and [r["key"] for r in off["rows"]] == [r["key"] for r in out["rows"]]


def test_js_number_strings():
    assert [ct.js_string(v) for v in (1.0, 0.5, 1e-7, 1e21, 1.5e16, 2.5e-5, True, None, 3)] == \
        ["1", "0.5", "1e-7", "1e+21", "15000000000000000", "0.000025", "true", "null", "3"]
    assert ct.to_fixed(12.25, 1) == "12.3" and ct.to_fixed(0.25, 1) == "0.3" and ct.js_round(2.5) == 3 and ct.js_round(-2.5) == -2
