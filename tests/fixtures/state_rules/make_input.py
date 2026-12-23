"""Writes input.json for the state-rules golden (synthetic reads, anchors, rule sets, anchor tables).

    python tests/fixtures/state_rules/make_input.py
    cd browser/frontend && FIBERBROWSER_WRITE_STATE_GOLDEN=1 npx vitest run src/features/stateRules/pythonTwinGolden.test.ts

The rules are illustrative test cases (round windows), not tuned to any data. A minus-strand anchor with the plus-strand
reads mirrored must give the same states; half-integer centres sit on window edges; reads stop short of windows.
"""
import json
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent
rng = random.Random(20261122)
P = 10_000          # plus anchor base
M = 30_000          # minus anchor base (mirror of P)


def read(ds, rid, start, end, calls):
    return {"dataset": ds, "id": rid, "start": start, "end": end, "calls": calls}


def random_read(ds, rid, centre):
    start = centre - rng.choice([300, 800, 1500, 2500])
    end = centre + rng.choice([200, 900, 1600, 2600])
    calls = {"tf": [], "nuc": [], "msp": []}
    x = start + rng.randint(0, 40)
    while x < end - 10:
        kind = rng.choice(["tf", "tf", "nuc", "msp"])
        size = rng.randint(8, 70) if kind == "tf" else (rng.randint(110, 190) if kind == "nuc" else rng.randint(20, 300))
        e = min(end, x + size)
        calls[kind].append([x, e])
        x = e + rng.randint(1, 60)
    if rng.random() < 0.3:
        calls["custom_layer"] = [[centre - 20, centre + 21]]
    return read(ds, rid, start, end, calls)


def mirror(r, rid):
    """The read mirrored from the plus anchor P onto the minus anchor M: [s, e) -> [M + P + 1 - e, M + P + 1 - s)."""
    f = lambda s, e: [M + P + 1 - e, M + P + 1 - s]  # noqa: E731
    return read(r["dataset"], rid, f(r["start"], r["end"])[0], f(r["start"], r["end"])[1],
                {k: sorted(f(s, e) for s, e in v) for k, v in r["calls"].items()})


reads = []
for i in range(60):
    reads.append(random_read("dsA" if i % 3 else "dsB", f"r{i:03d}", P))
mirrored = [mirror(r, r["id"] + "m") for r in reads]
# Hand-made edges: a call whose centre is exactly on a window edge (half-integer), a read ending inside a window.
edge = [
    read("dsA", "edge1", P - 2000, P + 2000, {"tf": [[P - 101, P - 98], [P + 99, P + 102]], "nuc": [[P - 160, P - 40]]}),
    read("dsA", "edge2", P - 2000, P + 2000, {"tf": [[P - 100, P - 99], [P + 49, P + 50]], "nuc": []}),
    read("dsB", "short", P - 50, P + 60, {"tf": [[P - 10, P + 10]]}),
    read("dsB", "nocalls", P - 3000, P + 3000, {}),
]
reads += edge
mirrored += [mirror(r, r["id"] + "m") for r in edge]

anchors_plus = [
    {"id": "geneA_tss", "kind": "tss", "chrom": "chrT", "pos": P, "strand": "+", "label": "geneA TSS", "gene": "geneA"},
    {"id": "siteB", "kind": "site", "chrom": "chrT", "pos": P + 700, "strand": ".", "label": "site B", "gene": None},
    {"id": "other_chrom", "kind": "site", "chrom": "chrU", "pos": 5, "strand": "+", "label": "elsewhere", "gene": None},
]
anchors_minus = [{"id": "geneA_tss_m", "kind": "tss", "chrom": "chrT", "pos": M, "strand": "-", "label": "geneA TSS (mirror)", "gene": "geneA"}]

rule_sets = {
    "every_test": {
        "name": "Every test",
        "states": [
            {"id": "bound", "label": "Bound", "targetLayers": ["tf"], "sizeMin": 10, "sizeMax": 60, "window": {"from": -110, "to": 110}},
            {"id": "span_one", "label": "Spanned", "targetLayers": ["nuc"], "window": {"from": -20, "to": 20}, "test": "span"},
            {"id": "centred", "label": "Centred", "targetLayers": ["tf", "custom_layer"], "window": {"from": -110, "to": 50}, "test": "centre", "minCalls": 2},
            {"id": "free", "label": "Free", "targetLayers": ["nuc"], "sizeMin": 110, "window": {"from": -150, "to": 50}, "negate": True},
            {"id": "dense", "label": "Dense", "targetLayers": [], "sizeMin": 5, "window": {"from": 210, "to": 1210}, "test": "none",
             "density": {"from": 210, "to": 1210, "minPerKb": 3.5, "maxPerKb": 9}},
            {"id": "dense_bound", "label": "Dense and bound", "targetLayers": ["fire"], "window": {"from": 0, "to": 400},
             "dependsOn": {"state": "dense"}, "requireSpan": {"from": -500, "to": 1600}},
            {"id": "not_dense", "label": "Open if not dense", "targetLayers": ["msp"], "window": {"from": -350, "to": 350}, "test": "overlap",
             "dependsOn": {"state": "dense", "value": "0"}, "dependencyMiss": ".", "coverage": "overlap"},
            {"id": "off", "label": "Disabled", "enabled": False},
        ],
    },
    "defaults_only": {"states": [{}, {"label": "Second one"}]},
    # Overlap coverage with an explicit required span: the span is still covered whole (the short read is '.').
    "require_span_overlap": {
        "name": "Required span with overlap coverage",
        "states": [
            {"id": "near", "label": "Near", "targetLayers": ["tf"], "window": {"from": -60, "to": 60}, "coverage": "overlap",
             "requireSpan": {"from": -100, "to": 100}},
            {"id": "near_any", "label": "Near (no span)", "targetLayers": ["tf"], "window": {"from": -60, "to": 60}, "coverage": "overlap"},
        ],
    },
}

normaliser_cases = [
    None, [], {"name": "  spaced   name  ", "states": "nope"},
    {"states": [{"id": "Dup", "colour": "#ABCDEF"}, {"id": "dup"}, {"id": "dup"}, {"label": "9 lives!"}, {"id": "___"}, 5, None]},
    {"states": [{"id": "a", "dependsOn": {"state": "b"}}, {"id": "b", "dependsOn": {"state": "a", "value": "0"}},
                {"id": "c", "dependsOn": {"state": "c"}}, {"id": "d", "dependsOn": {"state": " A "}}]},
    {"states": [{"sizeMin": -5, "sizeMax": 3.5, "window": {"from": 10, "to": 10}, "test": "center", "minCalls": 0.4,
                 "negate": "yes", "density": {"minPerKb": -1, "maxPerKb": 0}, "requireSpan": {"from": 2.5},
                 "coverage": "everything", "targetLayers": ["tf", "tf", "bad layer!", 7, "nuc", "a", "b", "c", "d", "e", "f", "g"]},
                {"source": "any", "sizeMin": 20, "sizeMax": 10, "window": {"from": -3e9, "to": 2.5}},
                {"source": "nuc", "density": {"from": 5, "to": 1, "minPerKb": 2.25, "maxPerKb": 1}, "enabled": 0},
                {"label": "x" * 100, "id": "y" * 50}]},
    {"name": "x" * 200, "states": [{"id": f"s{i}"} for i in range(40)]},
]

anchor_tables = [
    {"name": "bed_centre", "text": "track name=x\nchrT\t100\t201\tpeak1\t0\t+\nchrT\t500\t510\t.\t0\t-\nchrT\t9\t9\tbad\nchrU\t7\t20\n", "opts": {}},
    {"name": "bed_start", "text": "chrT\t100\t201\tp1\t0\t+\nchrT\t500\t510\tp2\t0\t-\n", "opts": {"bedAnchor": "start"}},
    {"name": "tss_tes_table", "text": "name\tchrom\tstrand\ttss\ttes\ngeneA\tchrT\t+\t1000\t2500\ngeneB\tchrT\t-\t9000\t\n\tchrT\t+\t\t\n", "opts": {}},
    {"name": "pos_kind_table", "text": "#comment\nchrom\tpos\tstrand\tkind\tname\nchrT\t5\t-\ttes\tg1\nchrT\t5\t-\ttes\tg1\nchrT\tx\t+\tsite\tg2\n", "opts": {}},
]

genes = [
    {"id": "t1", "name": "geneA", "chrom": "chrT", "start": 1000, "end": 5000, "strand": "+"},
    {"id": "t2", "name": "geneA", "chrom": "chrT", "start": 900, "end": 4000, "strand": "+"},
    {"id": "t3", "name": "geneB", "chrom": "chrT", "start": 8000, "end": 9001, "strand": "-"},
    {"id": "t4", "name": None, "chrom": "chrT", "start": 8000, "end": 9001, "strand": "-"},
    {"id": "", "name": "", "chrom": "chrT", "start": 1, "end": 2, "strand": "+"},
    {"id": "t6", "name": "empty", "chrom": "chrT", "start": 5, "end": 5, "strand": "+"},
]

out = {
    "chrom": "chrT",
    "reads": reads,
    "mirrored": mirrored,
    "anchors_plus": anchors_plus,
    "anchors_minus": anchors_minus,
    "datasets": ["dsB"],
    "rule_sets": rule_sets,
    "normaliser_cases": normaliser_cases,
    "anchor_tables": anchor_tables,
    "genes": genes,
    "joint": [["geneA_tss", "siteB"]],
}
(HERE / "input.json").write_text(json.dumps(out, indent=None, separators=(",", ":")) + "\n", encoding="utf-8")
print("wrote", HERE / "input.json", len(reads), "reads")
