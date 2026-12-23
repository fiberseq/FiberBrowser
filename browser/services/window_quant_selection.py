"""Quantify by selection: the Python twin of the browser's comparison 'selection' (3.2 hub Quantify).

A port of ``frontend/src/features/windowQuant/selection.ts`` (``selectionPlan``, ``selectionGroups``,
``selectionShareData``, ``selectionMeasureDefs``, ``defaultSelectionMeasures``) and the ``patternGroups`` engine it uses
(``utils/featureClustering.ts``), on top of the Combinations twin (``class_combinations``: class columns, folded
states) and the Quantify twin (``window_quant.compute_quant``: values, Wilson intervals, tests).

- Groups are the combinations of the selected classes over the reads callable for every selected class (the
  Combinations tab's denominator); reads not callable for some class are "Not covered" (``not_covered='separate'``)
  or left out (``'exclude'``).
- ``group_by``: empty = the first selected class (carriers vs non-carriers); ``['*']`` = every combination; class keys
  or short names = those classes' combinations. More than ``max_k`` classes is refused with the browser's message.
- Measures: each selected class's share of reads (``sel:<class key>``), by default the classes not grouped on.

Pinned to the browser by tests/fixtures/window_quant/selection_golden.json (written by
``windowQuant/pythonTwinGolden.test.ts``, checked by ``tests/test_window_quant_twin.py``).
"""
from __future__ import annotations


from typing import Dict, List, Optional, Sequence

from services import class_combinations as cc
from services import window_quant as wq

SELECTION_SOURCE = "selection"
SELECT_EVERY = "*"
NOT_COVERED_TITLE = "Not covered"
VERB = {"fp-class": "bound", "nfr": "open", "nfr-variant": "open", "nuc-geometry": "carried", "peaks-peak": "open"}


def selection_measure_id(class_key: str) -> str:
    return f"sel:{class_key}"


def selection_panel_key(dataset: str) -> str:
    return f"sel:{dataset}"


def selection_measure_label(column: dict) -> str:
    return f"{column['short']} {VERB.get(column.get('kind'), 'present')}"


def selection_plan(columns: List[dict], group_by: Optional[Sequence[str]], max_k: int) -> dict:
    """selectionPlan: the classes the groups come from, and why nothing can be grouped."""
    if not columns:
        return dict(columns=columns, groupIdx=[], mode="first",
                    blocker="Quantify by selection: no classes selected here. Right-click a class in the tracks above the "
                            "reads (or a row in the hub) to select it.")
    cap = cc.k_cap_message(len(columns), max_k)
    want = [g for g in (group_by or []) if g]
    if SELECT_EVERY in want:
        idx, mode = list(range(len(columns))), "every"
    else:
        idx = [i for i, c in enumerate(columns) if c["key"] in want or c["short"] in want]
        mode = "classes" if idx else "first"
        if not idx:
            idx = [0]
    return dict(columns=columns, groupIdx=idx, mode=mode, blocker=cap)


def pattern_groups(states: dict, features: Sequence[dict], not_covered: str = "separate", na_label: str = "Not informative",
                   short_names: Optional[Sequence[str]] = None) -> dict:
    """patternGroups (featureClustering.ts): one group per pattern over the reads evaluated for every feature that
    applies to their dataset; the rest the "not covered" group. Returns {byDataset, groups: [{id, key, label, count}]}."""
    short = list(short_names) if short_names is not None else [cc.feature_short_name(f) for f in features]
    infos = states.get("features") or []
    counts: Dict[str, int] = {}
    pattern_of: Dict[str, Dict[str, str]] = {}
    na: Dict[str, List[str]] = {}
    for dataset, reads in (states.get("by_dataset") or {}).items():
        applies = [(dataset in (f.get("datasets") or [])) if (f.get("datasets") or []) else ((cc.ref_dataset(features[i]) or dataset) == dataset)
                   for i, f in enumerate(infos)]
        if not any(applies):
            continue
        for name, s in reads.items():
            chars = list(s)
            if any(applies[i] and c == "." for i, c in enumerate(chars) if i < len(applies)):
                na.setdefault(dataset, []).append(name)
                continue
            key = "".join(c if (i < len(applies) and applies[i]) else "." for i, c in enumerate(chars))
            pattern_of.setdefault(dataset, {})[name] = key
            counts[key] = counts.get(key, 0) + 1
    keys = sorted(counts, key=lambda k: (-counts[k], k))
    id_of = {k: i for i, k in enumerate(keys)}
    na_id = len(keys)
    na_count = sum(len(v) for v in na.values())
    groups = [dict(id=i, key=k, count=counts[k], label=cc.combo_label(k, short)) for i, k in enumerate(keys)]
    keep_na = not_covered != "exclude"
    if na_count and keep_na:
        groups.append(dict(id=na_id, key="na", count=na_count, label=na_label))
    by_dataset: Dict[str, Dict[str, int]] = {}
    for dataset, reads in pattern_of.items():
        by_dataset[dataset] = {name: id_of[key] for name, key in reads.items()}
    if keep_na:
        for dataset, names in na.items():
            for name in names:
                by_dataset.setdefault(dataset, {})[name] = na_id
    return dict(byDataset=by_dataset, groups=groups)


def selection_groups(folded: dict, plan: dict, not_covered: str, datasets: Sequence[dict]) -> dict:
    """selectionGroups: groups per dataset × state (``sel:<state>|<dataset>``), the synthetic assignments
    (``sel:<dataset>`` -> read -> state index), the state keys and the per-dataset counts."""
    columns, gidx = plan["columns"], plan["groupIdx"]
    shorts = [c["short"] for c in columns]
    reps = [c["refs"][0] for c in columns]
    inp = pattern_groups(folded, reps, not_covered, NOT_COVERED_TITLE, shorts)

    def collapse(key):
        return "".join(key[i] if i < len(key) else "." for i in gidx)
    keys: List[str] = []
    for g in inp["groups"]:
        if g["key"] != "na":
            k = collapse(g["key"])
            if k not in keys:
                keys.append(k)
    if plan["mode"] != "every":
        keys = sorted(keys, reverse=True)
    if any(g["key"] == "na" for g in inp["groups"]):
        keys.append("na")
    index = {k: i for i, k in enumerate(keys)}
    id_to_key = {g["id"]: ("na" if g["key"] == "na" else collapse(g["key"])) for g in inp["groups"]}
    assignments: Dict[str, Dict[str, int]] = {}
    counts: Dict[str, Dict[str, int]] = {}
    for ds, reads in inp["byDataset"].items():
        a, c = {}, {}
        for read, gid in reads.items():
            k = id_to_key[gid]
            a[read] = index[k]
            c[k] = c.get(k, 0) + 1
        assignments[selection_panel_key(ds)] = a
        counts[ds] = c
    g_shorts = [shorts[i] for i in gidx]
    present = [d for d in datasets if d["id"] in (folded.get("by_dataset") or {})]
    many = len(present) > 1
    groups = []
    for d in present:
        for k in keys:
            if "." in k and not counts.get(d["id"], {}).get(k):
                continue
            label = NOT_COVERED_TITLE if k == "na" else (cc.combo_label(k, g_shorts) or f"{' · '.join(g_shorts)} not available here")
            g = {"id": f"sel:{k}|{d['id']}", "title": f"{label} · {d.get('label') or d['id']}" if many else label,
                 "dataset": d["id"], "match": [{"dataset": d["id"], "panelKey": selection_panel_key(d["id"]), "cluster": index[k]}]}
            if d.get("color"):
                g["color"] = d["color"]
            groups.append(g)
    return dict(groups=groups, assignments=assignments, keys=keys, counts=counts)


def selection_share_data(folded: dict, columns: List[dict], ids: Sequence[str]) -> dict:
    """selectionShareData: per selected class, one share unit per read callable for it."""
    out = {}
    for ci, c in enumerate(columns):
        mid = selection_measure_id(c["key"])
        if mid not in ids:
            continue
        units, sampled = {}, {}
        for ds, reads in (folded.get("by_dataset") or {}).items():
            n = 0
            for read, s in reads.items():
                ch = s[ci] if ci < len(s) else "."
                if ch not in ("0", "1"):
                    continue
                units[wq.unit_key(ds, read)] = [1, 1, 0, 0, 1, 1] if ch == "1" else [0, 1, 0, 0, 0, 1]
                n += 1
            if n:
                sampled[ds] = {"used": n}
        out[mid] = {"units": units, "sampled": sampled}
    return out


def selection_measure_defs(columns: List[dict]) -> List[dict]:
    out = []
    for c in columns:
        d = {"id": selection_measure_id(c["key"]), "label": selection_measure_label(c), "source": SELECTION_SOURCE,
             "kind": "share", "unit": "share of reads", "enrichment": True, "windowed": False,
             "note": "the selected class's per-read state, as Combinations counts it"}
        if c.get("colour"):
            d["color"] = c["colour"]
        # The span on one chromosome (the first ref's that has one): over hits it counts only at hits there.
        chrom = next((r.get("chrom") for r in c["refs"] if r.get("chrom")), None)
        on = [r for r in c["refs"] if not chrom or r.get("chrom") == chrom]
        starts = [r["start"] for r in on if isinstance(r.get("start"), (int, float)) and not isinstance(r.get("start"), bool)]
        ends = [r["end"] for r in on if isinstance(r.get("end"), (int, float)) and not isinstance(r.get("end"), bool)]
        if starts and ends:
            d["span"] = [min(starts), max(ends)]
            if chrom:
                d["spanChrom"] = chrom
        out.append(d)
    return out


def default_selection_measures(plan: dict) -> List[str]:
    return [selection_measure_id(c["key"]) for i, c in enumerate(plan["columns"]) if i not in plan["groupIdx"]]


def quantify_selection(refs: Sequence[dict], states: dict, datasets: Sequence[dict], spec: Optional[dict] = None, *,
                       group_by: Optional[Sequence[str]] = None, not_covered: str = "separate", max_k: int = 6,
                       measures: Optional[Sequence[str]] = None, hits: Optional[Sequence[dict]] = None) -> dict:
    """The hub Quantify card's result for comparison 'selection': ``{result, groups, plan, counts, measures}``.

    ``refs``: the selected classes (feature refs); ``states``: their ``/api/features/states`` answer; ``datasets``:
    ``[{id, label, color?}]`` in panel order; ``measures``: share measure ids (``sel:<class key>``) or class short names
    (default: the classes not grouped on). Raises ValueError with the browser's message when nothing can be grouped."""
    q = wq.normalize_spec({**(spec or {}), "comparison": "selection"})
    columns = cc.class_columns(refs)
    plan = selection_plan(columns, group_by if group_by is not None else (spec or {}).get("selectionGroupBy"),
                          max(1, min(cc.MAX_K_LIMIT, int(max_k))))
    if plan["blocker"]:
        raise ValueError(plan["blocker"])
    folded = cc.fold_states(states, refs, columns)
    sg = selection_groups(folded, plan, not_covered, datasets)
    if not sg["groups"]:
        raise ValueError("Quantify by selection: no dataset has reads with a state at the selected classes.")
    defs = {d["id"]: d for d in selection_measure_defs(columns)}
    by_short = {c["short"]: selection_measure_id(c["key"]) for c in columns}
    wanted = list(measures) if measures else (q["measures"] or default_selection_measures(plan))
    ids = []
    for m in wanted:
        mid = by_short.get(m, m)
        if mid not in defs:
            raise ValueError(f"Quantify by selection here measures the selected classes' shares: {m!r} is not one "
                             f"(the selected classes: {', '.join(c['short'] for c in columns)}). Layer measures by "
                             "selection are computed in the browser's hub Quantify tab.")
        if mid not in ids:
            ids.append(mid)
    if not ids:
        raise ValueError("Quantify by selection: every selected class is grouped on; pick a class's share to measure "
                         "(measures=[...]) or group by fewer classes.")
    data = selection_share_data(folded, columns, ids)
    hit_list = [{k: h[k] for k in ("id", "label", "chrom", "from", "to")} for h in hits] if hits else None
    if hit_list:
        # Over selected hits each class's share is loaded once and counts at the hits it overlaps on its chromosome.
        spread = {i: wq.spread_once(defs[i], data[i], hit_list) for i in ids}
        parts = [{i: spread[i][j] for i in ids if spread[i][j]} for j in range(len(hit_list))]
        data = wq.merge_hit_data(parts, q["hitUnion"], True, {i: "share" for i in ids})
    result = wq.compute_quant(q, [(defs[i], data.get(i) or {}) for i in ids], sg["groups"], sg["assignments"],
                              wq.hits_bounds_bp(hit_list) if hit_list else 0,
                              q["bootSeed"] if q["bootSeed"] is not None else q["seed"], hits=hit_list)
    return dict(result=result, groups=sg["groups"], counts=sg["counts"], measures=ids,
                plan=dict(groupIdx=plan["groupIdx"], mode=plan["mode"], classes=[c["short"] for c in columns]))


_LIFT_PREFIXES = ("lift-record:v1 ", "lift-cohort:v1 ")


def _qname_of(key: str) -> str:
    """qnameOfId (utils/recordKeys.ts): the QNAME inside a lifted record key or analysis id, else the key itself."""
    for prefix in _LIFT_PREFIXES:
        if key.startswith(prefix):
            try:
                import json
                parts = json.loads(key[len(prefix):])
            except ValueError:
                return key
            return parts[1] if isinstance(parts, list) and len(parts) > 1 and isinstance(parts[1], str) else key
    return key


def without_hidden_reads(states: dict, hidden: dict) -> dict:
    """withoutHiddenReads (selectionSource.ts): class_combinations.without_hidden_reads, the stdlib twin the Python
    client's Combinations shares."""
    return cc.without_hidden_reads(states, hidden)
