"""The Python twin of the state rules engine matches the browser engine.

tests/fixtures/state_rules/golden.json is written by the browser engine
(browser/frontend/src/features/stateRules/pythonTwinGolden.test.ts) from input.json; this test computes the same cases
with browser/services/state_rules.py and compares: states, tables (Wilson intervals), joint states, TSV bytes, the
rule-set normaliser and the anchor parsers.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from services import state_rules as sr

FIX = Path(__file__).resolve().parent / "fixtures" / "state_rules"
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


def _case(raw):
    rules = sr.normalize_rule_set(raw)
    inp = {"chrom": INPUT["chrom"], "reads": INPUT["reads"] + INPUT["mirrored"] + INPUT.get("folded", []),
           "anchors": INPUT["anchors_plus"] + INPUT["anchors_minus"], "datasets": INPUT["datasets"]}
    rows = sr.label_reads(inp, rules)
    table = sr.state_table(rows, inp, rules)
    joint = [sr.joint_states(rows, a, b, inp, rules) for a, b in INPUT["joint"]]
    return json.loads(json.dumps(dict(rules=rules, rows=rows, table=table, joint=joint,
                                      jointLabels=[[[sr.joint_label(r["a"], rules), sr.joint_label(r["b"], rules)] for r in j] for j in joint],
                                      tsv=sr.states_tsv(table, inp, rules))))


@pytest.mark.parametrize("name", sorted(INPUT["rule_sets"]))
def test_states_tables_joint_and_tsv_match_the_browser(name):
    same(_case(INPUT["rule_sets"][name]), GOLDEN["cases"][name], name)


def test_the_tsv_bytes_are_identical():
    for name in INPUT["rule_sets"]:
        assert _case(INPUT["rule_sets"][name])["tsv"] == GOLDEN["cases"][name]["tsv"]


def test_normaliser_matches_the_browser():
    same([sr.normalize_rule_set(c) for c in INPUT["normaliser_cases"]], GOLDEN["normaliser"], "normaliser")


def test_anchor_tables_and_genes_match_the_browser():
    for t in INPUT["anchor_tables"]:
        same(sr.parse_anchor_table(t["text"], (t["opts"] or {}).get("bedAnchor", "centre")), GOLDEN["anchorTables"][t["name"]], t["name"])
    same(sr.anchors_from_genes(INPUT["genes"]), GOLDEN["genes"]["tss"], "genes.tss")
    same(sr.anchors_from_genes(INPUT["genes"], ["tss", "tes", "site"]), GOLDEN["genes"]["both"], "genes.both")


def test_minus_strand_mirror_gives_the_plus_strand_states():
    rules = sr.normalize_rule_set(INPUT["rule_sets"]["every_test"])
    plus = sr.label_reads({"chrom": "chrT", "reads": INPUT["reads"], "anchors": INPUT["anchors_plus"][:1]}, rules)
    minus = sr.label_reads({"chrom": "chrT", "reads": INPUT["mirrored"], "anchors": INPUT["anchors_minus"]}, rules)
    assert [(r["read"][:-1], r["states"]) for r in minus] == [(r["read"], r["states"]) for r in plus]


def test_illustrative_rules_are_the_browser_ones():
    """The built-in example is the same in both languages (schema.ts ILLUSTRATIVE_RULES)."""
    same(sr.ILLUSTRATIVE_RULES, GOLDEN["illustrative"], "illustrative")


def test_precomputed_rules_match_the_browser():
    from services.state_rules_runtime import precomputed_rules
    rules = sr.normalize_rule_set(INPUT["rule_sets"]["every_test"])
    same(precomputed_rules(rules, {"bound": "custom_layer", "span_one": "st_span_one"}), GOLDEN["precomputed"], "precomputed")
