"""State rules: per read x anchor states from a rule set (Find > State rules, HUB_32 P5b).

The Python twin of the browser engine (frontend/src/features/stateRules/schema.ts, engine.ts, anchors.ts), line for
line: the normaliser, the per-read evaluation, the table with Wilson intervals, joint states at two anchors and the
TSV. Pinned to the browser by tests/fixtures/state_rules/golden.json: stateRules/pythonTwinGolden.test.ts writes it
with FIBERBROWSER_WRITE_STATE_GOLDEN=1 and tests/test_state_rules_twin.py holds this module to it.

A rule set is a user file (``*.staterules.json``, schema ``fiberbrowser.state_rules.v1``). Each state is a condition
on a read's calls relative to an anchor, strand-aware: which calls (``targetLayers``, ``sizeMin``, ``sizeMax``: the
per-call fields of a Labeling colour rule, matched the same way), the window ``[from, to)`` relative to the anchor,
the test (overlap, span, centre, none) with ``minCalls`` / ``negate``, an optional density (calls per kb by centre),
an optional required span and an optional dependency on a state listed above it.

Coordinates relative to an anchor at base p: on '+' (or '.') ``[s, e)`` is ``[s - p, e - p)``; on '-' it is
``[p + 1 - e, p + 1 - s)``. States are '1', '0' or '.' (not evaluable).

Input reads (``build_input`` in services/state_rules_runtime.py makes them from the working set) are dicts
``{dataset, id, start, end, calls: {layer: [[s, e], ...]}}`` in absolute 0-based half-open reference coordinates.
"""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional


STATE_RULES_SCHEMA = "fiberbrowser.state_rules.v1"
MAX_STATES = 32
MAX_LAYERS = 8
STATE_PALETTE = ["#0d9488", "#d97706", "#7c3aed", "#dc2626", "#2563eb", "#65a30d", "#db2777", "#475569"]
NON_FOOTPRINT_LAYERS = ["footprint", "msp", "fire", "m6a", "m5c", "deam", "mod"]
DEFAULT_STATE = {
    "targetLayers": ["tf"], "sizeMin": 0, "sizeMax": None, "window": {"from": -50, "to": 50}, "test": "overlap",
    "minCalls": 1, "negate": False, "density": None, "requireSpan": None, "dependsOn": None, "dependencyMiss": "0",
    "coverage": "window", "enabled": True,
}
_LAYER_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,31}")   # fullmatch: "$" would admit a trailing newline (TS: no)
_COLOUR_RE = re.compile(r"#[0-9a-fA-F]{6}")
_RANGE = 1_000_000

# Wilson intervals: the browser's utils/statistics.ts (as services/window_quant.py ports it; standard library only,
# so BrowserClient can load this module by path).
NORMAL_975 = 1.959963984540054


def inverse_normal_cdf(probability: float) -> float:
    eps = 2.220446049250313e-16
    p = max(eps, min(1 - eps, probability))
    if abs(p - 0.975) < 1e-12:
        return NORMAL_975
    a = [-39.69683028665376, 220.9460984245205, -275.9285104469687, 138.357751867269, -30.66479806614716, 2.506628277459239]
    b = [-54.47609879822406, 161.5858368580409, -155.6989798598866, 66.80131188771972, -13.28068155288572]
    c = [-0.007784894002430293, -0.3223964580411365, -2.400758277161838, -2.549732539343734, 4.374664141464968, 2.938163982698783]
    d = [0.007784695709041462, 0.3224671290700398, 2.445134137142996, 3.754408661907416]
    lower = 0.02425
    if p < lower:
        q = math.sqrt(-2 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1)
    if p > 1 - lower:
        return -inverse_normal_cdf(1 - p)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
        (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1)


def wilson_interval(successes: float, total: float, level: float = 0.95) -> tuple:
    n = max(0, math.floor(total))
    k = max(0, min(n, successes))
    if n == 0:
        return 0.0, 0.0
    z = inverse_normal_cdf(0.5 + max(0.01, min(0.9999, level)) / 2)
    p = k / n
    z2 = z * z
    den = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / den
    half = z * math.sqrt((p * (1 - p) + z2 / (4 * n)) / n) / den
    return (0.0 if k == 0 else max(0.0, centre - half)), (1.0 if k == n else min(1.0, centre + half))


def _is_obj(v) -> bool:
    return isinstance(v, dict)


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _int(v, lo, hi, d):
    """Math.floor(clamp(v) + 0.5), as the browser."""
    return int(math.floor(min(hi, max(lo, v)) + 0.5)) if _num(v) else d


def _text(v, mx, d):
    t = re.sub(r"\s+", " ", v.strip()) if isinstance(v, str) else ""
    return t[:mx] if t else d


def state_slug(v, d: str) -> str:
    s = (v if isinstance(v, str) else "").lower()
    s = re.sub(r"[^a-z0-9_]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    if not s:
        s = d
    if not re.match(r"^[a-z]", s):
        s = f"s_{s}"
    return s[:32].rstrip("_")


def _rel_window(v, d):
    if not _is_obj(v):
        return {"from": d["from"], "to": d["to"]}
    f = _int(v.get("from"), -_RANGE, _RANGE, d["from"])
    t = _int(v.get("to"), -_RANGE, _RANGE, d["to"])
    if t <= f:
        t = f + 1
    return {"from": f, "to": t}


def _layers(r) -> List[str]:
    lst = r.get("targetLayers")
    if not isinstance(lst, list):
        src = r.get("source")
        if isinstance(src, str):
            lst = [] if src.strip() == "any" else [src.strip()]
        else:
            return list(DEFAULT_STATE["targetLayers"])
    out: List[str] = []
    for item in lst:
        if isinstance(item, str) and _LAYER_RE.fullmatch(item) and item not in out and len(out) < MAX_LAYERS:
            out.append(item)
    return out


def normalize_state(raw: Any, index: int) -> dict:
    r = raw if _is_obj(raw) else {}
    sid = state_slug(r.get("id") if r.get("id") is not None else r.get("label"), f"state_{index + 1}")
    size_min = _int(r.get("sizeMin"), 0, 100_000, DEFAULT_STATE["sizeMin"])
    size_max = _int(r.get("sizeMax"), 0, 100_000, 0) if _num(r.get("sizeMax")) else None
    if size_max is not None and size_max < size_min:
        size_max = size_min
    window = _rel_window(r.get("window"), DEFAULT_STATE["window"])
    t = "centre" if r.get("test") == "center" else r.get("test")
    density = None
    if _is_obj(r.get("density")):
        dr = r["density"]
        w = _rel_window(dr, window)
        mn = dr.get("minPerKb") if _num(dr.get("minPerKb")) and dr.get("minPerKb") > 0 else 0
        mx = dr.get("maxPerKb") if _num(dr.get("maxPerKb")) and dr.get("maxPerKb") >= 0 else None
        if mx is not None and mx < mn:
            mx = mn
        density = {**w, "minPerKb": mn, "maxPerKb": mx}
    dep_raw = r.get("dependsOn")
    dep = None
    if _is_obj(dep_raw) and isinstance(dep_raw.get("state"), str) and dep_raw["state"].strip():
        dep = {"state": state_slug(dep_raw["state"], "state"), "value": "0" if dep_raw.get("value") == "0" else "1"}
    colour = r.get("colour")
    return {
        "id": sid,
        "label": _text(r.get("label"), 60, sid),
        "colour": colour.lower() if isinstance(colour, str) and _COLOUR_RE.fullmatch(colour) else STATE_PALETTE[index % len(STATE_PALETTE)],
        "targetLayers": _layers(r),
        "sizeMin": size_min,
        "sizeMax": size_max,
        "window": window,
        "test": t if t in ("overlap", "span", "centre", "none") else DEFAULT_STATE["test"],
        "minCalls": _int(r.get("minCalls"), 1, 1000, DEFAULT_STATE["minCalls"]),
        "negate": r.get("negate") is True,
        "density": density,
        "requireSpan": _rel_window(r["requireSpan"], window) if _is_obj(r.get("requireSpan")) else None,
        "dependsOn": dep,
        "dependencyMiss": "." if r.get("dependencyMiss") == "." else "0",
        "coverage": "overlap" if r.get("coverage") == "overlap" else "window",
        "enabled": r.get("enabled") is not False,
    }


def normalize_rule_set(raw: Any) -> dict:
    """normalizeRuleSet (schema.ts): every field defaulted, unique ids, dependencies only on states listed above."""
    r = raw if _is_obj(raw) else {}
    lst = [x for x in r["states"] if _is_obj(x)][:MAX_STATES] if isinstance(r.get("states"), list) else []
    states: List[dict] = []
    seen = set()
    for i, item in enumerate(lst):
        s = normalize_state(item, i)
        sid = s["id"]
        n = 2
        while sid in seen:
            sid = f"{s['id'][:28]}_{n}"
            n += 1
        seen.add(sid)
        if s["dependsOn"] and not any(p["id"] == s["dependsOn"]["state"] for p in states):
            s["dependsOn"] = None
        states.append({**s, "id": sid})
    return {"schema": STATE_RULES_SCHEMA, "name": _text(r.get("name"), 80, "Untitled rules"), "states": states}


ILLUSTRATIVE_RULES = normalize_rule_set({
    "name": "Illustrative example (not tuned)",
    "states": [
        {"id": "promoter_bound", "label": "Promoter-bound", "colour": "#0d9488", "targetLayers": ["tf"], "sizeMin": 10,
         "sizeMax": 60, "window": {"from": -120, "to": 120}, "test": "overlap"},
        {"id": "nf_promoter", "label": "Nucleosome-free promoter", "colour": "#d97706", "targetLayers": ["nuc"],
         "sizeMin": 110, "window": {"from": -150, "to": 50}, "test": "overlap", "negate": True},
        {"id": "body_footprint", "label": "Body footprint", "colour": "#7c3aed", "targetLayers": ["tf"], "sizeMin": 10,
         "sizeMax": 60, "window": {"from": 250, "to": 1250}, "test": "none",
         "density": {"from": 250, "to": 1250, "minPerKb": 4}},
    ],
})


# ------------------------------------------------------------------------------------------------ anchors

def anchor_id(kind: str, chrom: str, pos: int, strand: str) -> str:
    return f"{kind}:{chrom}:{pos}:{strand}"


def normalize_anchor(raw: Any) -> Optional[dict]:
    if not _is_obj(raw):
        return None
    chrom = raw["chrom"].strip() if isinstance(raw.get("chrom"), str) else ""
    pos = int(math.floor(raw["pos"])) if _num(raw.get("pos")) else None
    if not chrom or pos is None or pos < 0:
        return None
    kind = raw.get("kind") if raw.get("kind") in ("tss", "tes") else "site"
    strand = raw.get("strand") if raw.get("strand") in ("+", "-") else "."
    aid = raw["id"].strip()[:120] if isinstance(raw.get("id"), str) and raw["id"].strip() else anchor_id(kind, chrom, pos, strand)
    label = raw["label"].strip()[:80] if isinstance(raw.get("label"), str) and raw["label"].strip() else aid
    gene = raw["gene"].strip() if isinstance(raw.get("gene"), str) and raw["gene"].strip() else None
    return {"id": aid, "kind": kind, "chrom": chrom, "pos": pos, "strand": strand, "label": label, "gene": gene}


def gene_tss(g) -> int:
    return g["end"] - 1 if g.get("strand") == "-" else g["start"]


def gene_tes(g) -> int:
    return g["start"] if g.get("strand") == "-" else g["end"] - 1


def anchors_from_genes(genes, kinds=("tss",)) -> List[dict]:
    """anchorsFromGenes (anchors.ts): one anchor per gene name, strand and kind (the widest span of its transcripts)."""
    by_name: Dict[str, dict] = {}
    for g in genes:
        name = (g.get("name") or g.get("id") or "").strip()
        if not name or not g.get("chrom") or not (g["end"] > g["start"]):
            continue
        key = f"{name}\u0001{g['chrom']}\u0001{'-' if g.get('strand') == '-' else '+'}"
        cur = by_name.get(key)
        if cur is None:
            by_name[key] = {**g, "name": name}
        else:
            by_name[key] = {**cur, "start": min(cur["start"], g["start"]), "end": max(cur["end"], g["end"])}
    out = []
    for g in by_name.values():
        strand = "-" if g.get("strand") == "-" else "+"
        for kind in kinds:
            if kind == "site":
                continue
            gg = {**g, "strand": strand}
            pos = gene_tss(gg) if kind == "tss" else gene_tes(gg)
            out.append({"id": anchor_id(kind, g["chrom"], pos, strand), "kind": kind, "chrom": g["chrom"], "pos": pos,
                        "strand": strand, "label": f"{g['name']} {kind.upper()}", "gene": g["name"]})
    out.sort(key=lambda a: (a["chrom"], a["pos"], a["id"]))
    return out


def _to_number(v):
    try:
        x = float(str(v).strip())
    except (TypeError, ValueError):
        return float("nan")
    return x


def parse_anchor_table(text: str, bed_anchor: str = "centre") -> List[dict]:
    """parseAnchorTable (anchors.ts): BED sites, or a TSV with chrom / pos (or tss) / strand [/ name / kind / tes]."""
    lines = [ln.strip() for ln in re.split(r"\r?\n", text)]
    lines = [ln for ln in lines if ln and not ln.startswith("#") and not ln.startswith("track") and not ln.startswith("browser")]
    if not lines:
        return []
    first = [c.strip().lower() for c in lines[0].split("\t")]
    out: List[dict] = []

    def add(a):
        if a and not any(o["id"] == a["id"] for o in out):
            out.append(a)

    def num_or_none(x):
        return x if math.isfinite(x) else None

    if "chrom" in first and ("pos" in first or "tss" in first):
        col = lambda n: first.index(n) if n in first else -1  # noqa: E731
        pos_col = col("pos") if col("pos") >= 0 else col("tss")
        for line in lines[1:]:
            c = line.split("\t")
            get = lambda i: c[i] if 0 <= i < len(c) else None  # noqa: E731
            pos = num_or_none(_to_number(get(pos_col)))
            strand = (get(col("strand")) if get(col("strand")) is not None else ".").strip()
            name = (get(col("name")) or "").strip() if col("name") >= 0 else ""
            kind_raw = (get(col("kind")) or "").strip().lower() if col("kind") >= 0 else ("tss" if col("tss") >= 0 else "site")
            chrom = (get(col("chrom")) or "").strip()
            kind = kind_raw if kind_raw in ("tss", "tes") else "site"
            label = f"{name} {'' if kind == 'site' else kind.upper()}".strip() if name else None
            add(normalize_anchor({"chrom": chrom, "pos": pos, "strand": strand, "kind": kind, "label": label, "gene": name or None}))
            if col("tes") >= 0 and (get(col("tes")) or "").strip():
                add(normalize_anchor({"chrom": chrom, "pos": num_or_none(_to_number(get(col("tes")))), "strand": strand,
                                      "kind": "tes", "label": f"{name} TES" if name else None, "gene": name or None}))
        return out
    for line in lines:
        c = line.split("\t")
        if len(c) < 3:
            continue
        start, end = _to_number(c[1]), _to_number(c[2])
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            continue
        strand = (c[5] if len(c) > 5 else ".").strip()
        pos = (end - 1 if strand == "-" else start) if bed_anchor == "start" else math.floor((start + end - 1) / 2)
        name = (c[3] if len(c) > 3 else "").strip()
        add(normalize_anchor({"chrom": c[0].strip(), "pos": pos, "strand": strand, "kind": "site",
                              "label": name if name and name != "." else None}))
    return out


# ------------------------------------------------------------------------------------------------ the engine

def to_rel(s, e, a):
    return (a["pos"] + 1 - e, a["pos"] + 1 - s) if a["strand"] == "-" else (s - a["pos"], e - a["pos"])


def to_ref(w, a):
    return (a["pos"] + 1 - w["to"], a["pos"] + 1 - w["from"]) if a["strand"] == "-" else (a["pos"] + w["from"], a["pos"] + w["to"])


def needed_window(s) -> dict:
    ws = []
    if s["test"] != "none":
        ws.append(s["window"])
    if s["density"]:
        ws.append(s["density"])
    if s["requireSpan"]:
        ws.append(s["requireSpan"])
    if not ws:
        ws.append(s["window"])
    return {"from": min(w["from"] for w in ws), "to": max(w["to"] for w in ws)}


def _in_test(test, a, b, w) -> bool:
    if test == "overlap":
        return a < w["to"] and b > w["from"]
    if test == "span":
        return a <= w["from"] and b >= w["to"]
    c = (a + b) / 2
    return w["from"] <= c < w["to"]


def _targets_layer(targets, name) -> bool:
    """ruleTargetsLayer (utils/ruleMatching.ts): empty = every layer; FIRE and MSP are one layer."""
    if not targets or not name:
        return True
    if name in targets:
        return True
    return (name == "msp" and "fire" in targets) or (name == "fire" and "msp" in targets)


def _call_matches(s, name, size) -> bool:
    """footprintMatchesRule (utils/ruleMatching.ts) for a rule without conditions: layer, then the size range."""
    if not _targets_layer(s["targetLayers"], name):
        return False
    if size < s["sizeMin"]:
        return False
    if s["sizeMax"] is not None and size > s["sizeMax"]:
        return False
    return True


def _candidate_calls(read, s):
    calls = read.get("calls") or {}
    t = s["targetLayers"]
    if t:
        names = [n for n in calls if n in t or (n == "msp" and "fire" in t) or (n == "fire" and "msp" in t)]
    else:
        # Any footprint layer: never a state layer (st_<id>: a precomputed state's calls are not footprints).
        names = [n for n in calls if n not in NON_FOOTPRINT_LAYERS and not n.startswith("st_")]
    out, seen = [], set()
    for name in sorted(names):
        for iv in calls.get(name) or []:
            cs, ce = iv[0], iv[1]
            if not (ce > cs) or not _call_matches(s, name, ce - cs):
                continue
            key = (cs, ce)
            if key in seen:
                continue
            seen.add(key)
            out.append([cs, ce])
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def evaluate_read(read, anchor, rules) -> tuple:
    """evaluateRead (engine.ts): ({state: '1'|'0'|'.'}, {state: [[s, e], ...] matching calls of states that hold})."""
    states: Dict[str, str] = {}
    calls: Dict[str, list] = {}
    for s in rules["states"]:
        if not s["enabled"]:
            continue
        na, nb = to_ref(needed_window(s), anchor)
        covered = (read["start"] < nb and read["end"] > na) if s["coverage"] == "overlap" else (read["start"] <= na and read["end"] >= nb)
        if covered and s["requireSpan"]:
            # An explicit required span is covered whole, whatever the coverage mode.
            ra, rb = to_ref(s["requireSpan"], anchor)
            covered = read["start"] <= ra and read["end"] >= rb
        if not covered:
            states[s["id"]] = "."
            continue
        dep = s["dependsOn"]
        if dep:
            dv = states.get(dep["state"])
            if dv is None or dv == ".":
                states[s["id"]] = "."
                continue
            if dv != dep["value"]:
                states[s["id"]] = s["dependencyMiss"]
                continue
        cand = _candidate_calls(read, s)
        hits = []
        ok = True
        if s["test"] != "none":
            hits = [c for c in cand if _in_test(s["test"], *to_rel(c[0], c[1], anchor), s["window"])]
            ok = len(hits) < s["minCalls"] if s["negate"] else len(hits) >= s["minCalls"]
        if ok and s["density"]:
            d = s["density"]
            in_d = [c for c in cand if _in_test("centre", *to_rel(c[0], c[1], anchor), d)]
            per_kb = len(in_d) / ((d["to"] - d["from"]) / 1000)
            ok = per_kb >= d["minPerKb"] and (d["maxPerKb"] is None or per_kb <= d["maxPerKb"])
            if s["test"] == "none":
                hits = in_d
        states[s["id"]] = "1" if ok else "0"
        if ok and not s["negate"] and hits:
            calls[s["id"]] = hits
    return states, calls


def anchor_reach(anchor: dict, rules: dict) -> tuple:
    """anchorReach (engine.ts): the reference span an anchor's states read (hull of their needed windows)."""
    spans = [to_ref(needed_window(s), anchor) for s in rules["states"] if s["enabled"]]
    if not spans:
        return anchor["pos"], anchor["pos"] + 1
    return min(x for x, _ in spans), max(y for _, y in spans)


def state_reach(anchor: dict, rules: dict, state_id: str) -> tuple:
    """stateReach (engine.ts): the span one state reads with the states it depends on (its closure)."""
    by_id = {s["id"]: s for s in rules["states"]}
    lo, hi, seen = None, None, set()
    cur = by_id.get(state_id)
    while cur is not None and cur["id"] not in seen:
        seen.add(cur["id"])
        a, b = to_ref(needed_window(cur), anchor)
        lo = a if lo is None else min(lo, a)
        hi = b if hi is None else max(hi, b)
        dep = (cur.get("dependsOn") or {}).get("state")
        cur = by_id.get(dep) if dep else None
    return (lo, hi) if lo is not None else (anchor["pos"], anchor["pos"] + 1)


def unique_anchors(anchors: List[dict]) -> List[dict]:
    """uniqueAnchors (engine.ts): anchors by id, first of each."""
    seen, out = set(), []
    for a in anchors:
        if a["id"] not in seen:
            seen.add(a["id"])
            out.append(a)
    return out


def row_key(r: dict) -> tuple:
    """rowKey (engine.ts): a row's molecule key in its dataset."""
    return r["dataset"], r.get("molecule", r["read"])


def label_reads(inp: dict, rules: dict) -> List[dict]:
    """labelReads (engine.ts): every molecule x anchor with an evaluable state, in anchor then read order. A molecule
    is a read's ``molecule`` (else its id) in its dataset: records that share it (the pieces of a split read, two
    libraries' reads of one name) are folded as the hub folds them (provider_states.record_states): a state all of
    them give is the molecule's, any disagreement is '.' (not evaluated). Per state, only the records reaching that
    state's windows (state_reach) are the molecule's records for it, as a selected state hit reads them."""
    rows = []
    enabled = [s for s in rules["states"] if s["enabled"]]
    for anchor in unique_anchors(inp.get("anchors") or []):
        if anchor["chrom"] != inp.get("chrom"):
            continue
        reach = [(s["id"], state_reach(anchor, rules, s["id"])) for s in enabled]
        folded: Dict[tuple, tuple] = {}
        for read in inp.get("reads") or []:
            reached = [sid for sid, (lo, hi) in reach if read["start"] < hi and read["end"] > lo]
            if not reached:
                continue
            states, calls = evaluate_read(read, anchor, rules)
            key = (read["dataset"], read.get("molecule") or read["id"])
            if key not in folded:
                row = {"dataset": read["dataset"], "read": read["id"], "anchor": anchor["id"], "states": {}, "calls": {}}
                if read.get("molecule"):
                    row["molecule"] = read["molecule"]
                folded[key] = (row, set())
            row, seen = folded[key]
            for sid in reached:
                v = states.get(sid)
                if sid not in seen:
                    seen.add(sid)
                    row["states"][sid] = v
                elif row["states"].get(sid) != v:
                    row["states"][sid] = "."
                if sid in calls:
                    row["calls"].setdefault(sid, []).extend(calls[sid])
        for row, _seen in folded.values():
            row["states"] = {s["id"]: row["states"].get(s["id"], ".") for s in enabled}
            if any(v != "." for v in row["states"].values()):
                # Calls only of the states the molecule holds (a state its records disagree on holds no call).
                row["calls"] = {k: v for k, v in row["calls"].items() if row["states"].get(k) == "1"}
                rows.append(row)
    return rows


def dataset_order(inp: dict) -> List[str]:
    out = list(inp.get("datasets") or [])
    for r in inp.get("reads") or []:
        if r["dataset"] not in out:
            out.append(r["dataset"])
    return out


def state_table(rows: List[dict], inp: dict, rules: dict) -> List[dict]:
    """stateTable (engine.ts): anchor x state x dataset reads in the state (k) of the evaluable (n), share, Wilson 95%."""
    datasets = dataset_order(inp)
    counts: Dict[tuple, list] = {}
    for r in rows:
        for sid, v in r["states"].items():
            if v == ".":
                continue
            c = counts.setdefault((r["anchor"], sid, r["dataset"]), [0, 0])
            if v == "1":
                c[0] += 1
            c[1] += 1
    out = []
    for a in unique_anchors(inp.get("anchors") or []):
        if a["chrom"] != inp.get("chrom"):
            continue
        for s in rules["states"]:
            if not s["enabled"]:
                continue
            for ds in datasets:
                k, n = counts.get((a["id"], s["id"], ds), (0, 0))
                lo, hi = wilson_interval(k, n) if n else (None, None)
                out.append({"anchor": a["id"], "state": s["id"], "dataset": ds, "k": k, "n": n,
                            "share": k / n if n else None, "lo": lo, "hi": hi})
    return out


def joint_states(rows: List[dict], anchor_a: str, anchor_b: str, inp: dict, rules: dict) -> List[dict]:
    """jointStates (engine.ts): reads evaluated at both anchors, by their state strings at A and at B."""
    ids = [s["id"] for s in rules["states"] if s["enabled"]]

    def code(r):
        return "".join(r["states"].get(i, ".") for i in ids)
    # Joined by molecule (row_key), never by a read name two molecules share.
    at_a = {row_key(r): code(r) for r in rows if r["anchor"] == anchor_a}
    rows_by_key: Dict[str, dict] = {}
    for r in rows:
        if r["anchor"] != anchor_b:
            continue
        a = at_a.get(row_key(r))
        if a is None:
            continue
        b = code(r)
        key = f"{a}|{b}"
        row = rows_by_key.get(key)
        if row is None:
            row = rows_by_key[key] = {"key": key, "a": a, "b": b, "perDataset": {d: 0 for d in dataset_order(inp)}, "total": 0}
        row["perDataset"][r["dataset"]] = row["perDataset"].get(r["dataset"], 0) + 1
        row["total"] += 1
    return sorted(rows_by_key.values(), key=lambda x: (-x["total"], x["key"]))


def joint_label(code: str, rules: dict) -> str:
    states = [s for s in rules["states"] if s["enabled"]]
    on = [s["label"] for i, s in enumerate(states) if code[i] == "1"]
    unknown = any(code[i] == "." for i in range(len(states)))
    return (" + ".join(on) if on else "none") + (" (?)" if unknown else "")


def _fmt(x) -> str:
    return "" if x is None else f"{math.floor(x * 1e6 + 0.5) / 1e6:.6f}"


def _cell(v: str) -> str:
    return re.sub(r"[\t\r\n]+", " ", v)


TSV_HEAD = ["anchor", "anchor_kind", "anchor_label", "chrom", "pos", "strand", "state", "state_label", "dataset",
            "reads_in_state", "reads_evaluable", "share", "wilson_low", "wilson_high"]


def states_tsv(table: List[dict], inp: dict, rules: dict) -> str:
    """statesTsv (engine.ts): the same bytes."""
    anchors = {a["id"]: a for a in unique_anchors(inp.get("anchors") or [])}
    labels = {s["id"]: s["label"] for s in rules["states"]}
    lines = ["\t".join(TSV_HEAD)]
    for r in table:
        a = anchors[r["anchor"]]
        lines.append("\t".join(_cell(v) for v in [r["anchor"], a["kind"], a["label"], a["chrom"], str(a["pos"]), a["strand"],
                                                 r["state"], labels.get(r["state"], r["state"]), r["dataset"], str(r["k"]),
                                                 str(r["n"]), _fmt(r["share"]), _fmt(r["lo"]), _fmt(r["hi"])]))
    return "\n".join(lines) + "\n"


def run(inp: dict, rules: Any) -> dict:
    """Normalise the rules and evaluate: {rules, rows, table}."""
    rs = normalize_rule_set(rules)
    rows = label_reads(inp, rs)
    return {"rules": rs, "rows": rows, "table": state_table(rows, inp, rs)}
