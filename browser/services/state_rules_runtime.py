"""State rules on the server: the engine's input from the working set, per-read states for the hub, state layers,
precomputed layers and writing state layers into a BAM (Find > State rules, HUB_32 P5b).

- ``build_input``: the reads of the datasets over a region (the full working set, as every hub provider reads), as the
  engine's input: each read's covered span and its calls per layer in absolute reference coordinates. The browser's
  tab runs the TypeScript engine on exactly this (``/api/state_rules/input``); the server runs the Python twin on it.
- ``label``: run the rules (or read precomputed state layers) and, by default, put the states on the reads as layers
  ``st_<state id>`` (a ``.fiberlayers`` bundle per dataset in a cache folder, registered like any derived layer, so
  colours, metaprofiles, filters, Plots and Quantify read them). A layer's intervals are the calls that made the read's
  state hold, at any anchor. A re-run replaces them; sessions do not record them (they are rebuilt by running again).
- ``hub_states``: one hub hit's per-read states (``stateSpec`` kind ``state-rule``: the rule set, the anchor, the state),
  for Combinations, Associate, Differential and the toolbar's Cluster / Sort / Filter (services/hub/provider_states.py).
- ``precomputed_layers``: a BAM whose ``@CO MA-TYPES`` line declares a layer named like a state (``<id>`` or
  ``st_<id>``) already carries that state: the states are read from those layers, with no relabelling.
- ``write_state_bam``: the records of a region with the state layers appended to their MA tags (``st_<id>.:start-len``
  in molecular coordinates, copies of the calls that made the state hold), ``XS:Z`` (the states the read is in at any
  anchor, or ``none``) and ``@CO MA-TYPES`` naming the new layers. Genome-wide labelling is the FiberHMM command's.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import Dict, List, Optional

from services import state_rules as sr

LAYER_PREFIX = "st_"
LAYER_KIND = "state-rules"
MAX_READS_DEFAULT = 20_000
#: Padding around the anchors' windows when the region is derived from them. (A selected state hit replays its run's
#: own region, so table and hub read the same working set whatever the padding; audit 63 e2.)
PAD = 50
#: The widest region one browser labelling reads (anchors are the ones in view; genome-wide labelling is the FiberHMM
#: command's, fiberhmm-label-states).
MAX_SPAN = 2_000_000
_lock = threading.Lock()


class StateRulesError(ValueError):
    """A request the state rules can't serve (meta-locus, no datasets, no anchors)."""


def layer_name(state_id: str) -> str:
    return f"{LAYER_PREFIX}{state_id}"


def _is_state_layer(name: str) -> bool:
    return name.startswith(LAYER_PREFIX)


# ------------------------------------------------------------------------------------------------ input

def read_to_input(read: dict, dataset_id: str, region_start: int, region_end: Optional[int] = None) -> Optional[dict]:
    """A working-set read as the engine's read: span and calls in absolute coordinates (None without an id).

    Every call is read whole (audit 63 e8): the loader keeps each call's reference span unclipped by the region
    (``source_intervals``, primary and layers, under ``unclipped_working_set``), so a call's size and centre never
    depend on how far the region reached. A call the region cut that has no such span (a source that does not keep
    one) is evaluated as cut: the item then carries ``clipped: True`` and the run counts it, never leaves it out."""
    rid = read.get("analysis_id") or read.get("id")
    if not rid:
        return None
    width = None if region_end is None else int(region_end) - int(region_start)
    clipped = False
    lifted = bool(read.get("live_lift"))

    def spans(ivs, sources, primary=False):
        nonlocal clipped
        # A lifted row's spans are not State rules' (audit 63 e9: lifted whole spans are not carried; a folded
        # family call's span can reach a placement the fold discarded): its cut calls are evaluated cut and counted.
        use = sources if sources is not None and len(sources) == len(ivs) and not lifted else None
        for k, iv in enumerate(ivs):
            if len(iv) < 2:
                yield None, iv
                continue
            if use is not None and use[k] is not None and len(use[k]) >= 2:
                yield (region_start + int(use[k][0]), region_start + int(use[k][1])), iv
                continue
            call = not primary or (len(iv) >= 3 and int(iv[2]) > 0)     # a primary gap is no call
            if call and (int(iv[0]) <= 0 or (width is not None and int(iv[1]) >= width)):
                clipped = True
            yield (region_start + int(iv[0]), region_start + int(iv[1])), iv

    calls: Dict[str, list] = {}
    primary = []
    lo, hi = None, None
    for whole, iv in spans(list(read.get("intervals") or []), read.get("source_intervals"), True):
        if whole is None:
            continue
        s, e = region_start + int(iv[0]), region_start + int(iv[1])
        lo = s if lo is None else min(lo, s)
        hi = e if hi is None else max(hi, e)
        if len(iv) >= 3 and int(iv[2]) > 0 and e > s and not (primary and primary[-1] == list(whole)):
            primary.append(list(whole))     # a call a circular view's seam cut: its two pieces are one call
    calls["footprint"] = primary
    for name, layer in (read.get("layers") or {}).items():
        if _is_state_layer(str(name)) and str(name) not in (read.get("_precomputed_layers") or ()):
            continue
        ivs = layer.get("intervals", []) if isinstance(layer, dict) else (layer or [])
        sources = layer.get("source_intervals") if isinstance(layer, dict) else None
        out = []
        for whole, _iv in spans(list(ivs), sources):
            if whole is None:
                continue
            s, e = whole
            if e > s and not (out and out[-1] == [s, e]):     # a call cut at a circular seam: one call
                out.append([s, e])
                lo = s if lo is None else min(lo, s)
                hi = e if hi is None else max(hi, e)
        calls[str(name)] = out
    if "nuc" in (read.get("derived_layers") or []) and "nuc" not in calls:
        calls["nuc"] = list(primary)   # hydrateNucFromPrimary: the nuc layer left off the wire
    rs, re_ = read.get("reference_start"), read.get("reference_end")
    if isinstance(rs, int) and isinstance(re_, int) and re_ > rs:
        lo, hi = rs, re_
    if lo is None or hi is None:
        return None
    item = {"dataset": dataset_id, "id": str(rid), "start": int(lo), "end": int(hi), "calls": calls}
    if clipped:
        item["clipped"] = True
    return item


def unclipped_working_set(state, ds: str, chrom: str, start: int, end: int, **kw):
    """The working set State rules read: the displayed reads (the same filters), each call carrying its whole
    reference span (``source_intervals``; its own cache entry)."""
    from services.read_route_helpers import unclipped_spans
    token = unclipped_spans.set(True)
    try:
        return state.build_working_set(ds, chrom, start, end, **kw)
    finally:
        unclipped_spans.reset(token)


def region_for(anchors: List[dict], rules: dict, chrom: str) -> Optional[tuple]:
    """The span the anchors' windows read on ``chrom`` (padded), or None without an anchor there."""
    spans = []
    for a in anchors:
        if a["chrom"] != chrom:
            continue
        for s in rules["states"]:
            if s["enabled"]:
                spans.append(sr.to_ref(sr.needed_window(s), a))
        if not rules["states"]:
            spans.append((a["pos"], a["pos"] + 1))
    if not spans:
        return None
    return max(0, min(x for x, _ in spans) - PAD), max(y for _, y in spans) + PAD


def view_spanning_ids(state, ds: str, chrom: str, view, names: bool = False) -> Optional[set]:
    """"Spanning reads only" as the read track applies it (3.1.3's read filters): the ids of the reads that span the
    view ``(start, end)`` the run was asked from, or None when the request does not ask for it or names no view (a
    run that has no view, such as a state-rule hit's states, reads every read covering its windows)."""
    from services.signal_evidence import request_spanning
    if not request_spanning() or not view:
        return None
    try:
        v0, v1 = int(view[0]), int(view[1])
    except (TypeError, ValueError, IndexError):
        return None
    if v1 <= v0:
        return None
    ws = state.build_working_set(ds, chrom, v0, v1, spanning=True, include_methylation=False, include_layers=False)
    if names:
        # A BAM writer's records, by the record's own identity (audit 63 C-4): (library, read name, reference start,
        # reference end), so a non-spanning record that shares its name with a spanning one is not taken for it. A row
        # without a library or alignment span names its read in any BAM, as before.
        out = set()
        for r in ws.reads or []:
            if not r.get("id"):
                continue
            rs, re_ = r.get("reference_start"), r.get("reference_end")
            if r.get("analysis_id"):
                # A working-set row's own identity across queries: its analysis id (lifted placements share name and
                # bounds; a folded row's bounds change with the query, so they are not part of it; audit 63 o1/e2).
                out.add(("aid", str(r["analysis_id"])))
            if r.get("library_id") and isinstance(rs, int) and isinstance(re_, int):
                out.add((str(r["library_id"]), str(r["id"]), rs, re_))
            else:
                out.add(("", str(r.get("id"))))
        return out
    return {str(r.get("analysis_id") or r.get("id")) for r in ws.reads or [] if r.get("analysis_id") or r.get("id")}


def _row_spans(r: dict, spanning) -> bool:
    """Whether a working-set row is among ``view_spanning_ids(..., names=True)`` (by library, name and alignment span
    when the row has them, else by its name)."""
    rs, re_ = r.get("reference_start"), r.get("reference_end")
    if r.get("analysis_id") and any(t[0] == "aid" for t in spanning if len(t) == 2):
        return ("aid", str(r["analysis_id"])) in spanning
    if r.get("library_id") and isinstance(rs, int) and isinstance(re_, int):
        return (str(r["library_id"]), str(r.get("id")), rs, re_) in spanning
    return ("", str(r.get("id"))) in spanning or any(t[1] == str(r.get("id")) for t in spanning if len(t) == 4)


def spanning_has_record(spanning, lib: str, read) -> bool:
    """Whether a pysam record is among ``view_spanning_ids(..., names=True)``."""
    return ((lib, read.query_name, read.reference_start, read.reference_end) in spanning
            or ("", read.query_name) in spanning)


def _same_chrom(a, b) -> bool:
    try:
        from utils.chrom import same_chrom
    except ImportError:   # services imported without the browser folder on the path
        return str(a) == str(b)
    return a == b or same_chrom(str(a), str(b))


MIXED_CHROM_REFUSAL = ("The anchors are on several chromosomes ({chroms}): State rules label one chromosome per run. "
                       "Label each chromosome on its own (anchors on one chromosome per call), or label whole BAMs "
                       "with the FiberHMM command fiberhmm-label-states")


def refuse_mixed_chromosomes(anchors: List[dict], chrom: str) -> None:
    """Anchors on another chromosome than the one labelled are refused, never silently left out (audit 63 C-18)."""
    other = sorted({str(a["chrom"]) for a in anchors if not _same_chrom(a["chrom"], chrom)})
    if other:
        raise StateRulesError(MIXED_CHROM_REFUSAL.format(chroms=", ".join([str(chrom)] + other)))


def _hidden_set(hidden, ds: str) -> set:
    """The read ids hidden with Hide read in dataset ``ds``'s panels ({dataset: [ids]}, as the browser sends them)."""
    ids = (hidden or {}).get(ds) if isinstance(hidden, dict) else None
    return {str(i) for i in ids or [] if i}


def _allowed_set(read_ids, ds: str):
    """The reads dataset ``ds``'s panels show when one restricts them (Keep only, a focused cluster, a notebook filter;
    {dataset: [ids]} as the browser sends them), else None: every read (3.1.4 merge Codex #7)."""
    if not isinstance(read_ids, dict) or ds not in read_ids or not isinstance(read_ids.get(ds), list):
        return None
    return {str(i) for i in read_ids[ds] if i}


def _row_allowed(r: dict, allowed) -> bool:
    """A working-set row a panel restriction shows, as the read track matches its named reads (filter_ids)."""
    if allowed is None:
        return True
    from services.read_selection import read_matches_id_filter
    return read_matches_id_filter(r, allowed)


def _row_hidden(r: dict, hidden: set) -> bool:
    """A working-set row hidden with Hide read, as the read track matches its exclusions (useReadTrackData: readIdKeys
    and stripSegmentSuffix): any of its identities (read_selection.read_id_keys: name, analysis id, record key, a
    folded row's members) or that identity without a segment suffix (``_<n>``)."""
    if not hidden:
        return False
    from services.figure.tracks.reads import strip_segment_suffix
    from services.read_selection import read_id_keys
    keys = {str(k) for k in read_id_keys(r) if k}
    return any(k in hidden or strip_segment_suffix(k) in hidden for k in keys)


def _row_molecule(r: dict) -> str:
    """The molecule a working-set row is, as the hub keys it (provider_states.record_states): its lifted record key,
    else its analysis id, else its read name. Records that share it are folded by the engine (label_reads)."""
    from services.lift.cohort import record_key
    aid = r.get("analysis_id")
    return str(record_key(aid) or aid or r.get("id"))


def _resolve_datasets(state, dataset_ids) -> List[str]:
    ids = [d for d in (dataset_ids or list(getattr(state, "dataset_order", []) or state.datasets)) if d in state.datasets]
    if not ids:
        raise StateRulesError("No loaded dataset to label")
    return ids


def build_input(state, *, rules, anchors, dataset_ids=None, chrom: Optional[str] = None, start: Optional[int] = None,
                end: Optional[int] = None, max_reads: int = MAX_READS_DEFAULT, view=None, hidden_reads=None,
                read_ids=None) -> dict:
    """The engine's input over the anchors' windows (or ``[start, end)``): reads per dataset from the working set,
    with the request's read filters (the working set's), Spanning reads only over ``view`` (view_spanning_ids) and
    without the reads hidden with Hide read (``hidden_reads``: {dataset: [read ids]}).

    Every record is in the input, with its ``molecule`` (``_row_molecule``, the hub's key): records sharing one (a
    split read's pieces, two libraries' reads of one name) are folded by the engine as the hub folds them (audit 63
    C-4: a state they all give is the molecule's, a disagreement is '.'), whatever order the working set lists them.

    Returns ``{chrom, start, end, reads, anchors, datasets, truncated, precomputed}``; ``precomputed`` maps dataset ->
    {state id: layer} for states a BAM already carries (``precomputed_layers``)."""
    rs = sr.normalize_rule_set(rules)
    # One anchor per id, the first (uniqueAnchors; audit 63 e4): two genes sharing a TSS, or a table naming one id
    # twice, are one anchor everywhere downstream (table, joint, hub sets, BAM writer).
    every = [a for a in (sr.normalize_anchor(x) for x in (anchors or [])) if a]
    if chrom is None:
        chrom = every[0]["chrom"] if every else None
    if not chrom:
        raise StateRulesError("No anchors: pick genes in view, a TSS/TES table or a BED file of sites")
    # Refused on every anchor given (a duplicated id on another chromosome too), as the State BAM export refuses it.
    refuse_mixed_chromosomes(every, chrom)
    norm = sr.unique_anchors(every)
    # One spelling for the run (chr1 / 1 are one chromosome): the engines compare anchor and input names exactly.
    norm = [dict(a, chrom=chrom) for a in norm]
    if str(chrom).startswith("meta:"):
        raise StateRulesError("Not on a meta-locus: state rules read each anchor's own genome coordinates. "
                              "Open a site (or go back to the real locus), or use the sites as a BED file of anchors.")
    if start is None or end is None:
        span = region_for(norm, rs, chrom)
        if span is None:
            raise StateRulesError(f"No anchor on {chrom}")
        start, end = span
    if int(end) - int(start) > MAX_SPAN:
        raise StateRulesError(f"The anchors span {int(end) - int(start):,} bp on {chrom}, over the {MAX_SPAN:,} bp one labelling "
                              "reads: label the anchors in view (or a smaller table), or label whole BAMs with the FiberHMM "
                              "command fiberhmm-label-states")
    datasets = _resolve_datasets(state, dataset_ids)
    reads, truncated, precomputed, clipped = [], {}, {}, {}
    for ds in datasets:
        pre = precomputed_layers(state, ds, rs)
        if pre:
            precomputed[ds] = pre
        ws = unclipped_working_set(state, ds, chrom, int(start), int(end), include_methylation=False,
                                   include_layers=True)
        got = list(ws.reads or [])    # once: a packed working set rebuilds its rows on every pass
        spanning = view_spanning_ids(state, ds, chrom, view, names=True)
        if spanning is not None:
            # By the record's own identity (library, name, alignment span; its analysis id when it has one), never a
            # bare name another record shares.
            got = [r for r in got if _row_spans(r, spanning)]
        hidden = _hidden_set(hidden_reads, ds)
        if hidden:
            got = [r for r in got if not _row_hidden(r, hidden)]
        allowed = _allowed_set(read_ids, ds)
        if allowed is not None:
            # The panels' restriction (Keep only, focus), before the cap, as Hide read (3.1.4 merge Codex #7).
            got = [r for r in got if _row_allowed(r, allowed)]
        if max_reads is not None and int(max_reads) > 0 and len(got) > int(max_reads):
            max_reads = int(max_reads)
            total = len(got)
            # Whole molecules (audit 63 o1): a cut inside one would drop a record that may disagree with the rest.
            got = sorted(got, key=lambda r: (_row_molecule(r), str(r.get("analysis_id") or r.get("id"))))
            last = _row_molecule(got[max_reads - 1])
            cut = max_reads
            while cut < len(got) and _row_molecule(got[cut]) == last:
                cut += 1
            if cut < total:
                truncated[ds] = total     # only when records were actually left out
            got = got[:cut]
        keep = set(pre.values())
        ws_start = int(ws.start if getattr(ws, "start", None) is not None else start)
        for r in got:
            if keep:
                r = dict(r, _precomputed_layers=keep)
            item = read_to_input(r, ds, ws_start, ws_start + (int(end) - int(start)))
            if item is None:
                continue
            if item.pop("clipped", False):
                clipped[ds] = clipped.get(ds, 0) + 1
            molecule = _row_molecule(r)
            if molecule != item["id"]:
                item["molecule"] = molecule
            reads.append(item)
    out = {"chrom": chrom, "start": int(start), "end": int(end), "reads": reads, "anchors": norm,
           "datasets": datasets, "truncated": truncated, "precomputed": precomputed}
    if clipped:
        out["clipped"] = clipped      # reads evaluated on a call the region cut (no whole span from their source)
    return out


def layerless_state(s: dict) -> bool:
    """layerlessState (engine.ts): states a layer cannot carry faithfully, read from the rules even when a BAM carries
    the others: an absence (negate) leaves no calls; a dependency miss of '.' is not a call; and (audit 63 C-7) a
    state needing more than one call or a density test, whose layer (the supporting calls of every anchor, merged)
    would let one anchor's calls satisfy another's count or a zero-call density state leave no call at all."""
    return bool(s["negate"] or (s["dependsOn"] is not None and s["dependencyMiss"] == ".")
                or int(s.get("minCalls") or 1) > 1 or s.get("density") is not None)


def precomputed_rules(rules: dict, layers: Dict[str, str]) -> dict:
    """Rules that read precomputed state layers: each state holds when its layer has a call in the windows the state
    reads (centred there for centre and density states, overlapping them otherwise; the read covering them as the
    state asks), with no relabelling. A layer holds the calls of every anchor the read was labelled at, so where two
    anchors' windows meet, a call that held at one counts at the other too."""
    states = []
    for s in rules["states"]:
        if not s["enabled"]:
            continue
        if layerless_state(s):
            states.append(s)
            continue
        w = sr.needed_window(s)
        states.append({**s, "targetLayers": [layers.get(s["id"], layer_name(s["id"]))], "sizeMin": 0, "sizeMax": None,
                       "window": w, "test": "centre" if s["test"] in ("centre", "none") else "overlap", "minCalls": 1, "negate": False, "density": None,
                       # The dependency stays (audit 63): the layer merges every anchor's calls, so at this anchor
                       # the state holds only where its prerequisite does here.
                       "requireSpan": s["requireSpan"], "dependsOn": s["dependsOn"]})
    return {**rules, "states": states}


def precomputed_evaluation(inp: dict, rules: dict) -> tuple:
    """precomputedEvaluation (engine.ts): (precomputed?, input, rules to evaluate). With every dataset's BAM carrying
    the states, each read's state layer (``st_<id>`` or ``<id>``, as its own dataset declares it) is copied under
    ``st_<id>`` and the precomputed rules read that name; otherwise the input and rules as they are."""
    pre = inp.get("precomputed") or {}
    datasets = inp.get("datasets") or []
    if not (datasets and all(ds in pre for ds in datasets)):
        return False, inp, rules
    reads = [_move_precomputed(r, pre.get(r["dataset"]) or {}) for r in inp.get("reads") or []]
    return True, {**inp, "reads": reads}, precomputed_rules(rules, {})


def _move_precomputed(r: dict, mapping: Dict[str, str]) -> dict:
    """An engine read with each state layer a BAM carries under its own name moved to ``st_<id>``: under its own name
    it would count as a footprint layer for the states recomputed from the rules (table and hub alike)."""
    calls = r["calls"]
    for sid, name in mapping.items():
        canon = layer_name(sid)
        if name == canon or not r["calls"].get(name):
            continue
        if calls is r["calls"]:
            calls = dict(r["calls"])
        calls[canon] = list(calls.get(canon) or []) + list(r["calls"][name])
        calls.pop(name, None)
    return r if calls is r["calls"] else {**r, "calls": calls}


def precomputed_layers(state, dataset_id: str, rules: dict) -> Dict[str, str]:
    """{state id: layer} for the enabled states whose layer (``<id>`` or ``st_<id>``) the dataset's BAM header declares
    in ``@CO MA-TYPES`` (all of them, or {}: a partly precomputed rule set is relabelled)."""
    ds = state.datasets.get(dataset_id)
    if ds is None or getattr(ds, "data_type", None) not in ("bam", None):
        return {}
    # Every file of a pooled dataset must declare the layer (audit 63 C-8): one BAM's declaration never makes another
    # BAM's reads look precomputed.
    paths = [p for p in (getattr(ds, "paths", None) or [getattr(ds, "path", None)]) if p]
    per_file = [declared_ma_layers([p]) for p in paths]
    declared = set.intersection(*per_file) if per_file else set()
    out = {}
    for s in rules["states"]:
        if not s["enabled"] or layerless_state(s):
            continue
        name = next((n for n in (layer_name(s["id"]), s["id"]) if n in declared), None)
        if name is None:
            return {}
        out[s["id"]] = name
    return out


def declared_ma_layers(paths) -> set:
    """Layer names declared by ``@CO MA-TYPES:v1:...`` in any of these BAMs."""
    from services.bam_diagnostics import _declared_ma_layers
    out = set()
    for p in paths:
        if not p or not str(p).lower().endswith(".bam") or not os.path.exists(str(p)):
            continue
        try:
            import pysam
            with pysam.AlignmentFile(str(p), "rb") as bam:
                out |= _declared_ma_layers(bam.header)
        except Exception:
            continue
    return out


# ------------------------------------------------------------------------------------------------ label

def label(state, *, rules, anchors, dataset_ids=None, chrom=None, start=None, end=None, layers: bool = True,
          max_reads: int = MAX_READS_DEFAULT, rows: bool = False, joint=None, view=None, hidden_reads=None,
          read_ids=None) -> dict:
    """Label the reads at the anchors. Returns ``{rules, table, tsv, mode, precomputed, datasets, truncated, region,
    layers, joint?, rows?}``; ``mode`` is 'rules' or 'precomputed' (every dataset's BAM carries every state)."""
    inp = build_input(state, rules=rules, anchors=anchors, dataset_ids=dataset_ids, chrom=chrom, start=start,
                      end=end, max_reads=max_reads, view=view, hidden_reads=hidden_reads,
                      read_ids=read_ids)
    rs = sr.normalize_rule_set(rules)
    pre = inp["precomputed"]
    is_pre, inp, eval_rules = precomputed_evaluation(inp, rs)
    mode = "precomputed" if is_pre else "rules"
    out_rows = sr.label_reads(inp, eval_rules)
    table = sr.state_table(out_rows, inp, eval_rules)
    result = {"rules": rs, "table": table, "tsv": sr.states_tsv(table, inp, eval_rules), "mode": mode,
              "precomputed": pre, "datasets": inp["datasets"], "truncated": inp["truncated"], "anchors": inp["anchors"],
              # Reads evaluated on a call the region cut (their source keeps no whole span; audit 63 e8).
              "clipped": inp.get("clipped", {}),
              "region": {"chrom": inp["chrom"], "start": inp["start"], "end": inp["end"]}, "n_rows": len(out_rows)}
    if joint:
        a, b = joint
        result["joint"] = sr.joint_states(out_rows, a, b, inp, eval_rules)
    result["layers"] = materialize_layers(state, eval_rules, out_rows, inp) if layers and mode == "rules" else {}
    if rows:
        result["rows"] = out_rows
    return result


def clear_layers(state) -> List[str]:
    """Remove every state layer this module attached (all datasets)."""
    removed = []
    for ds_id, ds in (getattr(state, "datasets", None) or {}).items():
        derived = getattr(ds, "derived_layers", None) or {}
        for name in [n for n, meta in derived.items() if isinstance(meta, dict) and meta.get("kind") == LAYER_KIND]:
            derived.pop(name, None)
            (getattr(ds, "available_layers", None) or {}).pop(name, None)
            removed.append(f"{ds_id}:{name}")
        if removed:
            try:
                from services.dataset_registration import invalidate_dataset_caches
                invalidate_dataset_caches(state, ds_id)
            except Exception:
                pass
    return removed


def _cache_dir() -> str:
    base = os.environ.get("FIBERBROWSER_STATE_RULES_DIR") or os.path.join(tempfile.gettempdir(), "fiberbrowser_state_rules")
    os.makedirs(base, exist_ok=True)
    return base


def _merge(ivs: List[list]) -> List[list]:
    """Sorted, overlapping or touching intervals merged (BED12 blocks may not overlap)."""
    out: List[list] = []
    for s, e in sorted((int(a), int(b)) for a, b in ivs):
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return out


def materialize_layers(state, rules: dict, rows: List[dict], inp: dict) -> Dict[str, List[str]]:
    """Attach the states as layers ``st_<id>`` (a ``.fiberlayers`` BED bundle per dataset): {dataset: [layers]}."""
    from services.dataset_registration import invalidate_dataset_caches, register_derived_layer_file
    from services.derived_layer_export import (DerivedClass, MaterializedRow, SourceInterval, _write_autosql,
                                               _write_bed, _write_json)
    with _lock:
        clear_layers(state)
        states = [s for s in rules["states"] if s["enabled"]]
        by_ds: Dict[str, Dict[tuple, list]] = {}
        for r in rows:
            for sid, ivs in (r.get("calls") or {}).items():
                by_ds.setdefault(r["dataset"], {}).setdefault((r["read"], sid), []).extend(ivs)
        folder = tempfile.mkdtemp(prefix="run_", dir=_cache_dir())
        attached: Dict[str, List[str]] = {}
        for ds_id in inp["datasets"]:
            ds = state.datasets.get(ds_id)
            if ds is None:
                continue
            classes = [DerivedClass(class_id=layer_name(s["id"]), label=s["label"], source_layer=",".join(s["targetLayers"]) or "any",
                                    color=s["colour"], rule_id=s["id"], rules={"state": s}, group_index=i)
                       for i, s in enumerate(states)]
            mrows = []
            stats = {c.class_id: {"reads": 0, "intervals": 0} for c in classes}
            for (read_id, sid), ivs in sorted((by_ds.get(ds_id) or {}).items()):
                merged = _merge(ivs)
                if not merged:
                    continue
                s = next((x for x in states if x["id"] == sid), None)
                if s is None:
                    continue
                mrows.append(MaterializedRow(chrom=inp["chrom"], read_id=read_id, class_id=layer_name(sid),
                                             source_layer=",".join(s["targetLayers"]) or "any", rule_id=sid,
                                             color=s["colour"], intervals=[SourceInterval(a, b, b - a) for a, b in merged]))
                stats[layer_name(sid)]["reads"] += 1
                stats[layer_name(sid)]["intervals"] += len(merged)
            mrows.sort(key=lambda m: (m.start, m.end, m.read_id, m.class_id))
            base = os.path.join(folder, re.sub(r"[^A-Za-z0-9_.-]+", "_", ds_id)[:60] + ".fiberlayers")
            bed, manifest = base + ".bed", base + ".json"
            _write_bed(mrows, bed)
            _write_autosql(base + ".as")
            _write_json({
                "schema": "fiberlayers.v1", "files": {"bed": os.path.basename(bed), "autosql": os.path.basename(base + ".as")},
                "source_dataset": {"id": ds_id, "label": getattr(ds, "label", ds_id), "path": getattr(ds, "path", None)},
                "classes": {c.class_id: {"id": c.class_id, "label": c.label, "source_layer": c.source_layer, "kind": LAYER_KIND,
                                         "color": c.color, "rules": c.rules, "version": 1} for c in classes},
                "scope": {"regions": [f"{inp['chrom']}:{inp['start']}-{inp['end']}"], "genomewide": False},
                "provenance": {"exporter": "FiberBrowser state rules", "rule_set": rules.get("name"),
                               "read_policy": _request_read_policy()},
                "statistics": {"classes": stats},
            }, manifest)
            ids = register_derived_layer_file(ds, bed)
            invalidate_dataset_caches(state, ds_id)
            attached[ds_id] = ids
        return attached


def _request_read_policy() -> dict:
    """The read filters the request read with (the layers' provenance, audit 63 C-10)."""
    from services import signal_evidence as se
    return {"min_footprints": se.request_min_footprints(), "hide_uncalled": se.request_hide_uncalled(),
            "min_fp_quality": se.request_min_fp_quality(), "spanning": se.request_spanning(),
            "include_duplicates": se.request_include_duplicates(), "include_qcfail": se.request_include_qcfail(),
            "signal_filters": se.normalize_filters(se.active_signal_filters()),
            "max_terminal_gap": se.request_max_terminal_gap()}


# ------------------------------------------------------------------------------------------------ hub states

def _replayed_states(state, hit: dict, spec: dict, run: dict, anchor: dict, sid: str, datasets: List[str]) -> tuple:
    """A state hit's per-read states by replaying its run's own query (audit 63 e2): the run's region, read cap,
    view, datasets and full rule set, evaluated as the table was (precomputed_evaluation, label_reads), so the hub
    reads exactly the table's records (one working set: the same clipping, region-counted Min footprints, cap and
    fold) under the request's read filters. The run's mode decides rules versus precomputed layers."""
    full = sr.normalize_rule_set(run.get("rules") or spec.get("rules"))
    if not any(s["id"] == sid for s in full["states"]):
        full = sr.normalize_rule_set(spec.get("rules"))
    run_ds = [d for d in (run.get("datasets") or datasets) if d in state.datasets] or datasets
    view = run.get("view")
    cap = run.get("maxReads")
    inp = build_input(state, rules=full, anchors=[anchor], dataset_ids=run_ds, chrom=anchor["chrom"],
                      start=int(run["start"]), end=int(run["end"]),
                      max_reads=int(cap) if cap is not None else MAX_READS_DEFAULT,
                      view=tuple(view) if isinstance(view, (list, tuple)) and len(view) == 2 else None,
                      # the reads the run left out with Hide read, before the cap (merge audit 63 Codex r1 #4)
                      hidden_reads=run.get("hidden_reads") if isinstance(run.get("hidden_reads"), dict) else None,
                      read_ids=run.get("read_ids") if isinstance(run.get("read_ids"), dict) else None)
    if spec.get("mode") == "rules":
        eval_inp, eval_rules = inp, full
    else:
        _pre, eval_inp, eval_rules = precomputed_evaluation(inp, full)
    out = {}
    keep = set(datasets)
    # Every molecule the state reads is listed, '.' when not evaluable (as record_states lists every record): a
    # dataset whose reads are all '.' is still the hit's (its panel filters to nothing, never to everything).
    lo, hi = sr.state_reach(anchor, eval_rules, sid)
    for r in eval_inp.get("reads") or []:
        if r["dataset"] in keep and r["start"] < hi and r["end"] > lo:
            out.setdefault((r["dataset"], r.get("molecule") or r["id"]), ".")
    for row in sr.label_reads(eval_inp, eval_rules):
        if row["anchor"] == anchor["id"] and row["dataset"] in keep:
            out[(row["dataset"], row.get("molecule", row["read"]))] = row["states"].get(sid, ".")
    return out, datasets, hit.get("label"), (int(hit["start"]), int(hit["end"]))


def hub_states(state, hit: dict) -> tuple:
    """Per-read states of one state-rule hit: ({(dataset, read key): '1'|'0'|'.'}, datasets, label, (start, end))."""
    from services.hub.provider_states import record_states
    spec = hit.get("stateSpec") or {}
    rules = sr.normalize_rule_set(spec.get("rules"))
    anchor = sr.normalize_anchor(spec.get("anchor"))
    sid = spec.get("state")
    if anchor is None or not any(s["id"] == sid for s in rules["states"]):
        raise ValueError("This state-rule hit has no anchor or state: run State rules again and reselect it")
    datasets = [d for d in (hit.get("datasets") or []) if d in state.datasets]
    if not datasets:
        raise ValueError("No loaded dataset supplies this state")
    run = spec.get("run") if isinstance(spec.get("run"), dict) else None
    if run and run.get("start") is not None and run.get("end") is not None:
        return _replayed_states(state, hit, spec, run, anchor, sid, datasets)
    span = region_for([anchor], rules, anchor["chrom"])
    # One evaluation mode for every dataset, as the run's table decided it (audit 63 C-8): the run's own ``mode`` when
    # the hit carries it, else the table's rule (precomputed only when every dataset carries every state).
    pres = {ds: precomputed_layers(state, ds, rules) for ds in datasets}
    mode = spec.get("mode")
    use_pre = all(pres.values()) if mode not in ("rules", "precomputed") else mode == "precomputed"
    out = {}
    for ds in datasets:
        pre = pres[ds] if use_pre else {}
        # As the table evaluates them (precomputed_evaluation): layers moved to st_<id>, rules reading that name.
        eval_rules = precomputed_rules(rules, {}) if pre else rules
        ws = unclipped_working_set(state, ds, anchor["chrom"], span[0], span[1], include_methylation=False,
                                   include_layers=True)
        region_start = int(ws.start if getattr(ws, "start", None) is not None else span[0])
        keep = set(pre.values())

        lo, hi = sr.state_reach(anchor, rules, sid)
        items = []
        width = int(span[1]) - int(span[0])
        rows = list(ws.reads or [])          # once: a packed working set rebuilds its rows on every pass
        for read in rows:
            item = read_to_input(dict(read, _precomputed_layers=keep) if keep else read, ds, region_start,
                                 region_start + width)
            if item is not None:
                item.pop("clipped", None)
            if item is not None and pre:
                item = _move_precomputed(item, pre)
            # Only the records reaching this state's windows (with its dependencies'), as the table folds them for it
            # (label_reads / state_reach): a piece in the padded region that never reaches them says nothing here.
            if item is not None and not (item["start"] < hi and item["end"] > lo):
                continue
            items.append((read, item))

        def evaluate(pair, eval_rules=eval_rules):
            item = pair[1]
            if item is None:
                return "."
            states, _ = sr.evaluate_read(item, anchor, eval_rules)
            return states.get(sid, ".")
        out.update({(ds, k): v for k, v in record_states(items, evaluate, read_of=lambda p: p[0]).items()})
    return out, datasets, hit.get("label"), (int(hit["start"]), int(hit["end"]))


# ------------------------------------------------------------------------------------------------ BAM writing

def _ma_sections(ma: str):
    """MA tag -> (molecule length, [(name, flags, [(start1, length), ...])]) in file order."""
    parts = ma.rstrip(";").split(";")
    out = []
    for chunk in parts[1:]:
        if ":" not in chunk:
            continue
        head, data = chunk.split(":", 1)
        name, flags = head, ""
        for i, ch in enumerate(head):
            if ch in "+-.":
                name, flags = head[:i], head[i:]
                break
        ivs = []
        for t in data.split(","):
            if "-" in t:
                a, b = t.split("-", 1)
                try:
                    ivs.append((int(a), int(b)))
                except ValueError:
                    continue
        out.append((name, flags, ivs))
    return int(parts[0]), out


def _mapper(read):
    """f(start0, length, L, molecular=True) -> (ref_start, ref_end) of an MA interval, or None. A molecular-frame group
    runs along the original molecule (reversed on a reverse-strand record; hard clips are not in SEQ); a SEQ-frame
    group (audit 63 C-5: FiberHMM <= 2.12's ``+`` groups, by the file's MAGroupFrame) indexes SEQ as stored."""
    rp = read.get_reference_positions(full_length=True)
    n = len(rp)
    cig = read.cigartuples or []
    h0 = 0
    if cig:
        # The leading hard clip in SEQ order is the first CIGAR operation on either strand (the CIGAR runs along the
        # reference, as SEQ does): compact_read_loader.record_call_meta, bam_tags.seq_span_to_molecular.
        h0 = cig[0][1] if cig[0][0] == 5 else 0
    nxt = [n] * (n + 1)
    for i in range(n - 1, -1, -1):
        nxt[i] = i if rp[i] is not None else nxt[i + 1]
    prv = [-1] * n
    last = -1
    for i in range(n):
        if rp[i] is not None:
            last = i
        prv[i] = last

    def f(s0, ln, L, molecular=True):
        a = (L - (s0 + ln) if (molecular and read.is_reverse) else s0) - (h0 if molecular else 0)
        b = a + ln - 1
        if b < 0 or a >= n or n == 0:
            return None
        a, b = nxt[max(a, 0)], prv[min(b, n - 1)]
        if a >= n or b < 0 or a > b:
            return None
        x, y = rp[a], rp[b]
        return min(x, y), max(x, y) + 1

    def recode(s0, ln, L, molecular, out_molecular):
        """An interval's 0-based start in one frame -> its start in another (the SEQ index is the common ground)."""
        seq = (L - (s0 + ln) if (molecular and read.is_reverse) else s0) - (h0 if molecular else 0)
        if not out_molecular:
            return seq
        full = seq + h0
        return L - (full + ln) if read.is_reverse else full
    f.recode = recode
    return f


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _write_target(path: str) -> str:
    """The checked place to write ``path``: inside a writable root on a lab server (PathDenied otherwise), in an
    existing folder, and not a symbolic link or anything but a regular file when it exists."""
    from services.lab.paths import confine
    confine(path, write=True)
    folder = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(folder):
        raise StateRulesError("The folder does not exist")
    if os.path.islink(path):
        raise StateRulesError(f"{os.path.basename(path)} is a symbolic link: choose another name")
    if os.path.lexists(path) and not os.path.isfile(path):
        raise StateRulesError(f"{os.path.basename(path)} exists and is not a file: choose another name")
    return folder


def _pinned_target(path: str) -> tuple:
    """(folder descriptor, name) for writing ``path``: the pathname checks, then the folder opened by a confined walk
    that follows no link, and the name checked again relative to that descriptor. The caller closes it."""
    from services.lab.paths import open_write_dir
    _write_target(path)
    dfd, name = open_write_dir(path)
    try:
        _check_leaf(dfd, name)
    except BaseException:
        os.close(dfd)
        raise
    return dfd, name


def _check_leaf(dfd: int, name: str) -> None:
    """``name`` in the folder ``dfd`` is missing or a regular file (not a link, folder, FIFO...)."""
    import stat as _stat
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if _stat.S_ISLNK(st.st_mode):
        raise StateRulesError(f"{name} is a symbolic link: choose another name")
    if not _stat.S_ISREG(st.st_mode):
        raise StateRulesError(f"{name} exists and is not a file: choose another name")


def _replace_in(dfd: int, name: str, write) -> None:
    """Create a fresh exclusive file in the folder ``dfd``, fill it with ``write(fh)`` and rename it over ``name``,
    all relative to the descriptor, so an existing name is replaced, never written through."""
    import secrets
    tmp = f".{name}.{secrets.token_hex(6)}.partial"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o644,
                 dir_fd=dfd)
    try:
        with os.fdopen(fd, "wb") as fh:
            write(fh)
        os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass
        raise


def replace_file(path: str, data: bytes) -> None:
    """Write ``data`` as ``path`` through a fresh exclusive file in the same folder renamed over it, both relative to
    the folder opened by a confined walk (a folder, the file or a hard link swapped in meanwhile is never followed)."""
    dfd, name = _pinned_target(path)
    try:
        _replace_in(dfd, name, lambda fh: fh.write(data))
    finally:
        os.close(dfd)


def _index_paths(path: str) -> List[str]:
    stem = os.path.splitext(path)[0]
    return [path, path + ".bai", path + ".csi", stem + ".bai", stem + ".csi"]


def check_new_output(out_path: str, inputs) -> None:
    """Refuse an output (or its index) that is a loaded input BAM or index by file identity (the same path, a
    symbolic link or a hard link to it), and an output outside the writable places."""
    for src in inputs or []:
        if not src or "://" in str(src):
            continue
        for p in _index_paths(str(src)):
            for dest in (out_path, out_path + ".bai"):
                same = os.path.abspath(dest) == os.path.abspath(p)
                if not same and os.path.exists(dest) and os.path.exists(p):
                    try:
                        same = os.path.samefile(dest, p)
                    except OSError:
                        same = False
                if same:
                    raise StateRulesError("Write to a new file, not over a loaded dataset's BAM or its index")
    for dest in (out_path, out_path + ".bai"):
        _write_target(dest)


QUALITY_EXPORT_REFUSAL = ("Writing state layers with Min footprint quality set is not supported: set Min footprint "
                          "quality to 0 to write them, or label whole BAMs with the FiberHMM command fiberhmm-label-states")


def write_state_bam(src_paths, out_path: str, *, rules, anchors, chrom: str, start: int, end: int, protect=(),
                    view=None, state=None, dataset_id: Optional[str] = None, hidden_reads=None, read_ids=None) -> dict:
    """Write the region's records with the state layers appended to MA, XS:Z and @CO MA-TYPES. Returns counts.
    The records are the ones the read track shows (the request's read filters, per record; Spanning reads only over
    ``view`` when the state and dataset are given). ``protect``: other loaded inputs the output must not be (the
    source BAMs always are)."""
    import pysam
    from services.read_bam_subset import _header_with_pg
    rs = sr.normalize_rule_set(rules)
    every = [a for a in (sr.normalize_anchor(x) for x in (anchors or [])) if a]
    refuse_mixed_chromosomes(every, chrom)
    every = sr.unique_anchors(every)
    norm = [dict(a, chrom=chrom) for a in every if _same_chrom(a["chrom"], chrom)]
    if not norm:
        raise StateRulesError(f"No anchor on {chrom}")
    states = [s for s in rs["states"] if s["enabled"]]
    paths = [src_paths] if isinstance(src_paths, str) else list(src_paths)
    check_new_output(out_path, paths + list(protect or ()))
    from services.signal_evidence import request_min_fp_quality
    if request_min_fp_quality() > 0:
        # The states are read from each record's MA calls, which carry no per-call quality gate here: the file would
        # describe calls the read track hides. Refused rather than written differently from what the view shows.
        raise StateRulesError(QUALITY_EXPORT_REFUSAL)
    with pysam.AlignmentFile(paths[0], "rb") as first:
        data = first.header.to_dict()
    _check_pooled_headers(pysam, paths, chrom)
    if any(n in ({layer_name(s["id"]) for s in states}) for n in declared_ma_layers(paths)):
        raise StateRulesError("These BAMs already carry these state layers: they are read directly (precomputed)")
    # Only what every file declares: one file's st_<id> declared for all would make the output, read back, take the
    # other files' records as carrying that state (audit 63 C-8).
    declared = sorted(set.intersection(*[set(declared_ma_layers([p])) for p in paths]))
    if len(paths) > 1:
        # Every file's read groups (by ID; the first file's entry for an ID both have), so no record names a group
        # the output does not list.
        groups = {g.get("ID"): g for g in data.get("RG", []) or []}
        for p in paths[1:]:
            with pysam.AlignmentFile(p, "rb") as other:
                for g in other.header.to_dict().get("RG", []) or []:
                    have = groups.setdefault(g.get("ID"), g)
                    if have != g:
                        # One ID, two definitions (another sample): the records would silently take the first's.
                        raise StateRulesError(f"The pooled BAMs define read group {g.get('ID')} differently "
                                              f"({os.path.basename(paths[0])}, {os.path.basename(p)}): write each "
                                              "BAM's states on its own")
        if groups:
            data["RG"] = list(groups.values())
    data = _header_with_pg(data)
    co = [c for c in data.get("CO", []) if not str(c).startswith("MA-TYPES:v1:")]
    co.append("MA-TYPES:v1:" + ",".join(declared + [layer_name(s["id"]) for s in states if layer_name(s["id"]) not in declared]))
    co.append("State layers st_<id> written by FiberBrowser state rules (rule set: %s); XS:Z states present or none"
              % re.sub(r"[\t\n]+", " ", rs["name"]))
    data["CO"] = co
    # pysam needs paths: the records, the sort and the index are built in a private folder of the server's, then
    # copied into the destination relative to its folder descriptor (never by its pathname).
    work = tempfile.mkdtemp(prefix="fb-statebam-")
    temps = [os.path.join(work, n) for n in ("unsorted.bam", "sorted.bam", "sorted.bam.bai")]
    try:
        spanning = view_spanning_ids(state, dataset_id, chrom, view, names=True) if state is not None and dataset_id else None
        hidden = _hidden_set(hidden_reads, dataset_id) if dataset_id else set()
        allowed = _allowed_set(read_ids, dataset_id) if dataset_id else None
        if allowed is not None:
            # A record is written when a row of it is shown (a named segment m_1 is a row of record m).
            from services.read_selection import base_read_id
            allowed = allowed | {base_read_id(a) for a in allowed}
        result = _write_records(pysam, paths, temps, data, rs, states, norm, chrom, start, end, spanning, hidden,
                                allowed)
        unsorted, sorted_tmp, bai_tmp = temps
        pysam.sort("-o", sorted_tmp, "-T", os.path.join(work, "sort"), unsorted)
        pysam.index("-o", bai_tmp, sorted_tmp)
        check_new_output(out_path, paths + list(protect or ()))  # nothing swapped in meanwhile
        dfd, name = _pinned_target(out_path)
        try:
            bai_name = name + ".bai"
            _check_leaf(dfd, bai_name)
            for src, dest in ((sorted_tmp, name), (bai_tmp, bai_name)):
                with open(src, "rb") as fin:
                    _replace_in(dfd, dest, lambda fh, fin=fin: shutil.copyfileobj(fin, fh, 1 << 20))
        finally:
            os.close(dfd)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    n_reads, n_state = result
    return {"path": out_path, "reads": n_reads, "reads_with_layer": n_state, "layers": [layer_name(s["id"]) for s in states]}


def _check_pooled_headers(pysam, paths, chrom: str) -> None:
    """A pooled dataset's records go into one BAM under the first file's header (audit 63 C-6): every file must name
    the region's chromosome as the first does (an alias such as 1 / chr1 in another file is refused) and list its
    references with the same lengths, so record and mate reference ids are translated by name, never misread."""
    if len(paths) < 2:
        return
    from utils.chrom import resolve_reference_name
    with pysam.AlignmentFile(paths[0], "rb") as first:
        refs0 = dict(zip(first.references, first.lengths))
        name0 = resolve_reference_name(chrom, first.references)
    for p in paths[1:]:
        with pysam.AlignmentFile(p, "rb") as bam:
            refs = dict(zip(bam.references, bam.lengths))
            name = resolve_reference_name(chrom, bam.references)
        if name is not None and name0 is not None and name != name0:
            raise StateRulesError(f"The pooled BAMs name {chrom} differently ({name0} in {os.path.basename(paths[0])}, "
                                  f"{name} in {os.path.basename(p)}): write each BAM's states on its own")
        clash = sorted(n for n in refs if n not in refs0 or refs0[n] != refs[n])
        if clash:
            raise StateRulesError(f"The pooled BAMs' reference dictionaries differ ({os.path.basename(p)}: "
                                  f"{', '.join(clash[:3])}{' ...' if len(clash) > 3 else ''}): write each BAM's states on its own")
        if _frame_key(pysam, p) != _frame_key(pysam, paths[0]):
            # Each record's own MA groups stay as written; under the first file's header another frame rule would
            # move a reverse read's calls on reload.
            raise StateRulesError(f"The pooled BAMs place their MA calls in different frames ({os.path.basename(paths[0])}, "
                                  f"{os.path.basename(p)}: annotated by different FiberHMM versions): write each BAM's "
                                  "states on its own")


def _record_hidden(r, lib: str, hidden: set) -> bool:
    """A pysam record of the BAM writer hidden with Hide read: by its name (or the name without a segment suffix), as
    the read track hides its rows; a lifted dataset's record keys name records, not BAM names, and are matched there."""
    from services.figure.tracks.reads import strip_segment_suffix
    name = str(r.query_name)
    return name in hidden or strip_segment_suffix(name) in hidden


def _record_allowed(r, allowed: set) -> bool:
    """A pysam record a panel restriction (Keep only, focus) shows: by its name, or a named read's name without its
    segment suffix (as read_matches_id_filter)."""
    from services.read_selection import base_read_id
    name = str(r.query_name)
    return name in allowed or base_read_id(name) in allowed


def _frame_key(pysam, path) -> tuple:
    from services.bam_tags import bam_ma_group_frame
    with pysam.AlignmentFile(path, "rb") as bam:
        f = bam_ma_group_frame(bam.header)
    if f.header_molecular:
        # Every group is molecular under a molecular header (bam_tags.ma_group_is_molecular): the evidence flag and
        # per-group exceptions change nothing, so they never set two such files apart (audit 63 o1).
        return (True,)
    return (False, f.evidence, frozenset(f.molecular_layers))


def _write_records(pysam, paths, temps, data, rs, states, norm, chrom, start, end, spanning=None, hidden=None,
                   allowed=None):
    """The region's records with the state layers into the first temporary file: (reads, {state: reads with it}).
    Only records the read track shows are written (3.1.3's read filters: duplicates / QC-fail, signal filters, Min
    footprints and the uncalled rule; ``spanning``: the ids of the reads spanning the view, or None)."""
    from services.bam_tags import bam_ma_group_frame, ma_tag_is_spec, record_passes_call_rule, record_passes_read_policy
    from services.compact_read_loader import gap_record_key
    from services.signal_bam_input import window_gap_rejected
    from services.signal_evidence import record_keeps_signal, signal_header
    tmp = temps[0]
    n_reads = 0
    n_state = {s["id"]: 0 for s in states}
    with pysam.AlignmentFile(tmp, "wb", header=data) as out:
        # The output's own frame (its header: the first file's rules, _check_pooled_headers made every file's equal):
        # the state groups are written so that the output reads them back where they were evaluated.
        out_frame = bam_ma_group_frame(out.header)
        for i, p in enumerate(paths):
            lib = str(Path(p).expanduser().resolve())
            with pysam.AlignmentFile(p, "rb") as bam:
                from utils.chrom import resolve_reference_name
                name = resolve_reference_name(chrom, bam.references)
                if name is None:
                    continue
                provenance = signal_header(getattr(bam, "header", None))
                frame = bam_ma_group_frame(bam.header)
                # Another file's numeric reference ids are its own: the record is rebuilt under the output header by
                # reference name (_check_pooled_headers made every name resolvable there).
                translate = i > 0 and list(bam.references) != list(out.references)
                # Hide terminal gaps / Max gap: the loader's decision for this window's records (merge audit 63).
                gone = window_gap_rejected(p, name, max(0, int(start)), int(end))
                for r in bam.fetch(name, max(0, int(start)), int(end)):
                    if (r.is_secondary or not record_passes_read_policy(r) or not record_keeps_signal(r, provenance)
                            or not record_passes_call_rule(r) or (gone and gap_record_key(r) in gone)
                            or (spanning is not None and not spanning_has_record(spanning, lib, r))
                            or (hidden and _record_hidden(r, lib, hidden))
                            or (allowed is not None and not _record_allowed(r, allowed))):
                        continue
                    if translate:
                        r = pysam.AlignedSegment.from_dict(r.to_dict(), out.header)
                    # As the display picks it (compact_read_loader): MA in the file's frame, unless it is not a valid spec
                    # beside a Ma; Ma (fibertools' spec) is always molecular. The states go back into the same tag.
                    if r.has_tag("MA") and (not r.has_tag("Ma") or ma_tag_is_spec(str(r.get_tag("MA")))):
                        tag = "MA"
                    else:
                        tag = "Ma" if r.has_tag("Ma") else None
                    if r.is_unmapped or r.is_secondary or tag is None or r.is_supplementary:
                        if not r.is_unmapped:
                            out.write(r)
                        continue
                    L, secs = _ma_sections(str(r.get_tag(tag)))
                    f = _mapper(r)
                    calls: Dict[str, list] = {}
                    back: Dict[tuple, set] = {}
                    # The state groups are written with "." (strand-free); the display reads them in the frame the file's
                    # header gives a "." group, so each copied call is recoded into that frame.
                    ma_tag = tag == "Ma"
                    for lname, flags, ivs in secs:
                        if _is_state_layer(lname):
                            continue
                        molecular = ma_tag or frame.is_molecular(lname, flags[:1] or ".")
                        for s1, ln in ivs:
                            q = f(s1 - 1, ln, L, molecular)
                            if q is None:
                                continue
                            calls.setdefault(lname, []).append([q[0], q[1]])
                            back.setdefault((q[0], q[1]), set()).add((s1 - 1, ln, molecular))
                    item = {"dataset": "bam", "id": r.query_name, "start": r.reference_start, "end": r.reference_end, "calls": calls}
                    present, per_state = set(), {s["id"]: set() for s in states}
                    for a in norm:
                        st, cl = sr.evaluate_read(item, a, rs)
                        for sid, v in st.items():
                            if v == "1":
                                present.add(sid)
                        for sid, ivs in cl.items():
                            for cs, ce in ivs:
                                per_state[sid] |= back.get((cs, ce), set())
                    ma = str(r.get_tag(tag)).rstrip(";")
                    for s in states:
                        # Each state group in the frame the output header gives that group (bam_tags: a per-group
                        # exception is allowed), not the first state's (audit 63 o1).
                        out_molecular = ma_tag or out_frame.is_molecular(layer_name(s["id"]), ".")
                        mol = sorted({(f.recode(s0, ln, L, molecular, out_molecular) + 1, ln)
                                      for s0, ln, molecular in per_state[s["id"]]})
                        if mol:
                            ma += f";{layer_name(s['id'])}.:" + ",".join(f"{a}-{b}" for a, b in mol)
                            n_state[s["id"]] += 1
                    r.set_tag(tag, ma, "Z")
                    r.set_tag("XS", ",".join(s["id"] for s in states if s["id"] in present) or "none", "Z")
                    out.write(r)
                    n_reads += 1
    return n_reads, n_state
