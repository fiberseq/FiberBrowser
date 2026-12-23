"""Carriers of a graph insertion, and Quantify on graph bounds (FiberBrowser 3.2, graph-panel interactions).

**The feature.** An insertion is a run of non-target graph nodes between two adjacent target bases ``(lo, hi)``
(``hi == lo + 1``), as graph clustering frames it (``columns._insertion_features``). Its identity is the target
binding, the anchor and a digest of its node run (``ins:<target>:<lo>-<hi>:<digest>``); the registration's revisions
travel beside it, so a request against a changed package is refused, never re-resolved by position.

**Carriage per path** (every package path compared with the target, from the same fixed analysis tiles graph
clustering reads): a path that carries both anchor bases is

- a *carrier* when its walk between them holds the feature's nodes (its interior is the source span between them);
- a *non-carrier* when the two bases are adjacent on it (the target walk: no inserted sequence); its junction is the
  boundary between them;
- *another allele* (other inserted sequence) or *unresolved* (an anchor base not carried, repeated or unresolved)
  otherwise: its reads are not judged.

**Carrier status per read.**

- Rows of a lifted dataset on a path (graph rows, decoded as graph clustering decodes them, in source coordinates):
  the path's carriage, when the read covers its bound (``spanning``: the bound plus ``margin`` bp each side, else
  any overlap). This is the read-level form of the graph run's -2 "not a carrier" rule.
- Rows of a native dataset on the target: a *carrier* when one of its records has an insertion (CIGAR) or a clip of
  at least ``min_allele_fraction`` of the allele within ``native_window`` bp of the boundary; a *non-carrier* when an
  aligned block crosses the boundary with no such event (always required, whatever ``spanning`` says) and the read
  covers its bound; otherwise not covering. ``native_non_carriers=False`` leaves native reads without an event out.

**Bounds** (``part``), per path in its own coordinates:

- ``interior``: the inserted sequence on carriers; non-carriers have none, so they are measured at the junction
  ± ``junction`` bp (the comparable bound, named in every label);
- ``site``: the interior plus ``flank`` bp of shared sequence each side (non-carriers: the junction ± ``flank``);
- ``junction``: each breakpoint ± ``junction`` bp (non-carriers: the junction ± ``junction``);
- ``flanks``: ``flank`` bp each side only.

Native reads have no interior (their inserted bases are not on the target), so they are measured at the junction.

**Quantify.** Each evaluated read gives the window-quant engine's six sums (bound, baseline flanks of ``flank`` bp
outside the bound, the whole site) for the layers, the footprint size band and the opening share (an
accessibility/FIRE call of at least ``opening_bp`` overlapping), keyed ``<dataset>\\u0001<read>``. Groups (carriers ×
dataset by default) are built here as ordinary window-quant groups over a synthetic assignment
(``graph-carriers|<dataset>``: 1 carrier, 0 non-carrier), so the browser's engine (engine.ts computeQuant) and its
Python twin (services/window_quant.compute_quant) compute the table unchanged. A dataset with no non-carriers shows its
carriers only, with a note: no other reads are substituted as a comparison group.

The profile along the feature (``axis``: ``scaled`` interior 0-1, or ``bp`` from the left breakpoint) is computed
here too, so the card and a script draw the same curve.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Optional

from services.graph_panel import columns as gc

PARTS = ("interior", "site", "junction", "flanks")
COMPARISONS = ("carriers-datasets", "carriers", "haplotype-datasets", "datasets")
AXES = ("scaled", "bp")
CARRIER, NON_CARRIER, NOT_COVERING = "carrier", "non-carrier", "not covering"
OPENING_MEASURE = "graph:opening"
DEFAULT_MEASURES = (OPENING_MEASURE, "layer:fire", "layer:nuc")
GRAPH_MEASURES = ("layer:nuc", "layer:tf", "layer:fire", "layer:m6a", "size:band", OPENING_MEASURE)
DEFAULTS: dict = {
    "part": "interior",          # interior | site | junction | flanks
    "flank": 500,                # bp of shared sequence each side (site, flanks, the baseline flanks)
    "junction": 150,             # bp each side of a breakpoint (non-carriers' bound for the interior)
    "margin": 50,                # bp past the bound a read must reach when spanning is on
    "spanning": False,           # the toolbar's "spanning reads" checkbox: span the bound (+ margin) or any overlap
    "opening_bp": 150,           # an accessibility/FIRE call at least this long is an opening
    "min_allele_fraction": 0.5,  # native carriers: an insertion or clip of at least this share of the allele
    "native_window": 50,         # ... within this many bp of the boundary
    "native_non_carriers": True,  # native reads crossing the boundary with no such event are non-carriers
    "native_partial_bp": 10,     # a shorter insertion or clip of at least this many bp near the boundary: not judged
    "axis": "scaled",            # profile across the interior: scaled 0-1, or bp from the left breakpoint
    "interior_bins": 20,         # profile bins across the interior
    "flank_bins": 10,            # profile bins across each flank
    "size_from": 0, "size_to": 90,  # the footprint size band (size:band)
}
_LIMITS = {"flank": (1, 20_000), "native_partial_bp": (1, 10_000), "junction": (1, 5_000), "margin": (0, 5_000), "opening_bp": (1, 100_000),
           "native_window": (0, 5_000), "interior_bins": (2, 200), "flank_bins": (1, 100),
           "size_from": (0, 100_000), "size_to": (1, 100_000)}
PAD_BP = 1_000
MAX_INSERTION_BP = 50_000
COLORS = {CARRIER: ["#b45309", "#c2410c", "#a16207", "#9a3412"], NON_CARRIER: ["#475569", "#0e7490", "#4d7c0f", "#6d28d9"]}
HAP_COLORS = ["#be123c", "#2563eb", "#7c3aed", "#0e7490", "#4d7c0f", "#92400e"]


class CarrierError(ValueError):
    def __init__(self, message: str, code: str = "invalid_request", status: int = 422):
        super().__init__(message)
        self.code, self.status = code, status


# ── Options and identities ──────────────────────────────────────────────────

def normalize_options(raw: Any) -> dict:
    """Every tunable with its default; a bad value is refused with its name (never silently replaced)."""
    r = dict(raw or {}) if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    for k, v in r.items():
        if k not in DEFAULTS:
            raise CarrierError(f"unknown option {k!r} (options: {', '.join(sorted(DEFAULTS))})")
        d = DEFAULTS[k]
        if isinstance(d, bool):
            if not isinstance(v, bool):
                raise CarrierError(f"{k} must be true or false")
            out[k] = v
        elif k == "part":
            if v not in PARTS:
                raise CarrierError(f"part must be one of {', '.join(PARTS)}")
            out[k] = v
        elif k == "axis":
            if v not in AXES:
                raise CarrierError(f"axis must be one of {', '.join(AXES)}")
            out[k] = v
        elif k == "min_allele_fraction":
            if not isinstance(v, (int, float)) or isinstance(v, bool) or not 0 < v <= 1:
                raise CarrierError("min_allele_fraction must be in (0, 1]")
            out[k] = float(v)
        else:
            lo, hi = _LIMITS[k]
            if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                raise CarrierError(f"{k} must be an integer in {lo}–{hi}")
            out[k] = v
    if out["size_from"] >= out["size_to"]:
        raise CarrierError("size_from must be below size_to")
    return out


_ID_RE = re.compile(r"^ins:([^:]+):(\d+)-(\d+)(?::([0-9a-f]{6,64}))?$")


def feature_id(target: str, lo: int, hi: int, nodes: list) -> str:
    return f"ins:{target}:{lo}-{hi}:{node_digest(nodes)}"


def node_digest(nodes: list) -> str:
    return hashlib.sha1(json.dumps(sorted(str(n) for n in nodes)).encode()).hexdigest()[:12]


def parse_feature(feature: Any) -> tuple[str, int, int, Optional[str]]:
    """``(target, lo, hi, digest)`` from an id (``ins:<target>:<lo>-<hi>[:<digest>]``) or ``{target, position}``
    (the insertion boundary: the target base after the slot, ``lo = position - 1``) / ``{target, lo, hi}``."""
    if isinstance(feature, str):
        m = _ID_RE.match(feature.strip())
        if not m:
            raise CarrierError("feature must be an insertion id ins:<target>:<lo>-<hi>:<digest>, or {target, position}")
        lo, hi = int(m.group(2)), int(m.group(3))
        target, digest = m.group(1), m.group(4)
    elif isinstance(feature, dict):
        target = feature.get("target")
        if not isinstance(target, str) or not target:
            raise CarrierError("feature.target must name the target binding")
        if feature.get("position") is not None:
            p = feature["position"]
            if not isinstance(p, int) or isinstance(p, bool) or p < 1:
                raise CarrierError("feature.position must be a positive integer (the insertion boundary)")
            lo, hi = p - 1, p
        else:
            lo, hi = feature.get("lo"), feature.get("hi")
            if not all(isinstance(x, int) and not isinstance(x, bool) for x in (lo, hi)):
                raise CarrierError("feature needs position, or lo and hi")
        digest = feature.get("digest") if isinstance(feature.get("digest"), str) else None
    else:
        raise CarrierError("feature must be an insertion id or {target, position}")
    if hi != lo + 1 or lo < 0:
        raise CarrierError("carriers are available for insertions (an empty target span) in this release")
    return target, lo, hi, digest


# ── Resolving the feature on every path ─────────────────────────────────────

def _compared(reg, target: str) -> list[str]:
    return sorted({m.get("source") for m in reg.maps if m.get("target") == target and m.get("source")})


def _columns(reg, target: str, sources: list[str], a: int, b: int, tiles: dict):
    cells = gc.cells_for(a, b)
    results = [res for per in tiles.values() for c, res in per.items() if c in cells]
    target_occs = gc.merge_occurrences(results, target)
    path_occs = {s: gc.merge_occurrences([tiles[s][c] for c in cells if c in tiles.get(s, {})], s) for s in sources}
    cell_results = {s: {c: tiles[s][c] for c in cells if c in tiles.get(s, {})} for s in sources}
    return gc.region_columns(0, a, b, target, target_occs, [gc.Observation(s, s) for s in sources], path_occs,
                             cell_results, insertions=True, binding_order=[x["key"] for x in reg.bindings])


def path_carriage(rc, lo: int, hi: int, sources: list[str], carriers: set) -> dict:
    """Each path's carriage of the insertion at ``(lo, hi)`` from a region's columns (pure; see the module doc)."""
    out = {}
    for s in sources:
        own = rc.carried.get(s) or {}
        cl, cr = own.get(lo - rc.start), own.get(hi - rc.start)
        if cl is None or cr is None:
            why = ("its sequence here is repeated" if rc.report.get("repeats", {}).get(s)
                   else "an anchor base is not on this path" if rc.report.get("absent", {}).get(s)
                   else "its walk here is unresolved")
            out[s] = {"status": "unresolved", "reason": why}
            continue
        if cl[1] != cr[1]:
            out[s] = {"status": "unresolved", "reason": "the anchor bases run in opposite directions on this path"}
            continue
        g_lo, g_hi = min(cl[0], cr[0]), max(cl[0], cr[0])
        bp = g_hi - g_lo - 1
        if bp == 0:
            out[s] = {"status": NON_CARRIER, "junction": g_hi, "reverse": bool(cl[1]), "bp": 0}
        elif s in carriers and bp > 0:
            out[s] = {"status": CARRIER, "interior": [g_lo + 1, g_hi], "reverse": bool(cl[1]), "bp": bp}
        else:
            out[s] = {"status": "other", "reason": f"another allele here ({bp:,} bp)" if bp > 0 else "its walk here is unresolved",
                      "bp": max(0, bp)}
    return out


def insertion_features(reg, target: str, rc, sources: list[str], min_bp: int = 0,
                       min_fraction: float = DEFAULTS["min_allele_fraction"]) -> list[dict]:
    """The insertions of a region's columns: one per anchor (its node-run pieces joined), with each path's carriage.
    A path whose inserted sequence there is shorter than ``min_fraction`` of the longest allele carries another
    allele (not judged), as the native rule needs that share of the allele."""
    by_anchor: dict = {}
    for f in rc.features:
        if f.kind != "insertion" or not f.anchor or f.anchor[1] != f.anchor[0] + 1:
            continue
        e = by_anchor.setdefault(tuple(f.anchor), {"nodes": [], "carriers": set()})
        e["nodes"].extend(n for n in f.nodes if n not in e["nodes"])
        e["carriers"].update(f.blocks.keys())
    out = []
    for (lo, hi), e in sorted(by_anchor.items()):
        paths = path_carriage(rc, lo, hi, sources, e["carriers"])
        bp = max((p.get("bp") or 0 for p in paths.values() if p["status"] == CARRIER), default=0)
        for s_, p in paths.items():
            if p["status"] == CARRIER and p["bp"] < allele_need(bp, min_fraction):
                paths[s_] = {"status": "other", "reason": f"another allele here ({p['bp']:,} bp)", "bp": p["bp"]}
        if bp < min_bp:
            continue
        carriers = [s for s, p in paths.items() if p["status"] == CARRIER]
        non = [s for s, p in paths.items() if p["status"] == NON_CARRIER]
        out.append({"id": feature_id(target, lo, hi, e["nodes"]), "kind": "insertion", "target": target,
                    "contig": (reg.binding(target) or {}).get("path", {}).get("contig"), "lo": lo, "hi": hi,
                    "position": hi, "bp": bp, "nodes": e["nodes"][:64], "node_count": len(e["nodes"]),
                    "carrier_paths": carriers, "non_carrier_paths": non,
                    # Another allele on a path is heterozygous too (it does not carry this one: not judged).
                    "zygosity": "none" if not carriers else "heterozygous" if non or any(
                        p["status"] == "other" for p in paths.values()) else "homozygous",
                    "paths": paths})
    return out


async def resolve(reg, target: str, lo: int, hi: int, digest: Optional[str] = None,
                  min_fraction: float = DEFAULTS["min_allele_fraction"]) -> dict:
    """The insertion at ``(lo, hi)`` on every compared path (refused when there is none, or its node run changed)."""
    from services.graph_panel.analysis import GraphRunError, fetch_tiles
    if reg.binding(target) is None or target not in {m.get("target") for m in reg.maps}:
        raise CarrierError(f"unknown target binding {target!r}")
    sources = _compared(reg, target)
    a, b = max(0, lo - PAD_BP), hi + 1 + PAD_BP
    try:
        tiles = await fetch_tiles(reg, target, sources, gc.cells_for(a, b))
    except GraphRunError as exc:
        raise CarrierError(str(exc), exc.code, exc.status) from None
    rc = _columns(reg, target, sources, a, b, tiles)
    found = [f for f in insertion_features(reg, target, rc, sources, 0, min_fraction) if f["lo"] == lo and f["hi"] == hi]
    if not found:
        raise CarrierError(f"No insertion between {lo + 1:,} and {hi + 1:,} on {target} in this graph", "no_feature", 404)
    feat = found[0]
    if digest and not feat["id"].endswith(":" + digest):
        raise CarrierError("This insertion's node run differs from the one named: inspect it again", "feature_changed", 409)
    return feat


async def list_features(reg, target: str, start: int, end: int, min_bp: int = 0) -> list[dict]:
    """Insertions of at least ``min_bp`` on any path in ``[start, end)`` (at most 50 kb at a time)."""
    from services.graph_panel.analysis import GraphRunError, fetch_tiles
    if reg.binding(target) is None or target not in {m.get("target") for m in reg.maps}:
        raise CarrierError(f"unknown target binding {target!r}")
    if not 0 <= start < end or end - start > gc.MAX_FEATURE_BP:
        raise CarrierError(f"a window is 1–{gc.MAX_FEATURE_BP:,} bp", "selection_limit", 413)
    sources = _compared(reg, target)
    try:
        tiles = await fetch_tiles(reg, target, sources, gc.cells_for(start, end))
    except GraphRunError as exc:
        raise CarrierError(str(exc), exc.code, exc.status) from None
    rc = _columns(reg, target, sources, start, end, tiles)
    return insertion_features(reg, target, rc, sources, min_bp)


# ── Bounds ──────────────────────────────────────────────────────────────────

def _merged(ivs) -> list[list[int]]:
    out: list[list[int]] = []
    for a, b in sorted([int(a), int(b)] for a, b in ivs if b > a):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def bound_of(kind: str, where: list, part: str, o: dict, reverse: bool = False) -> dict:
    """A read's bound in its own coordinates: ``kind`` 'interior' (``where`` = [i0, i1] on a carrier path) or
    'junction' (``where`` = [j], a non-carrier path or the target). Returns the bound intervals, the baseline flanks
    outside it, the site (view) and the words its label uses."""
    F, J = o["flank"], o["junction"]
    if kind == "interior":
        i0, i1 = where
        bound = {"interior": [[i0, i1]], "site": [[i0 - F, i1 + F]], "junction": [[i0 - J, i0 + J], [i1 - J, i1 + J]],
                 "flanks": [[i0 - F, i0], [i1, i1 + F]]}[part]
        words = {"interior": "interior", "site": f"interior ± {F:,} bp", "junction": f"breakpoints ± {J:,} bp",
                 "flanks": f"flanks ({F:,} bp)"}[part]
    else:
        j = where[0]
        bound = {"interior": [[j - J, j + J]], "site": [[j - F, j + F]], "junction": [[j - J, j + J]],
                 "flanks": [[j - F, j], [j, j + F]]}[part]
        words = {"interior": f"junction ± {J:,} bp", "site": f"junction ± {F:,} bp", "junction": f"junction ± {J:,} bp",
                 "flanks": f"flanks ({F:,} bp)"}[part]
    bound = [[max(0, a), max(0, b)] for a, b in _merged(bound)]
    lo, hi = bound[0][0], bound[-1][1]
    flanks = [[max(0, lo - F), lo], [hi, hi + F]] if F > 0 else [[lo, lo], [hi, hi]]
    return {"bound": bound, "flanks": flanks, "view": [max(0, lo - F), hi + F], "words": words, "kind": kind,
            "where": list(where), "bp": sum(b - a for a, b in bound), "reverse": bool(reverse)}


def covers(spans: list, bound: list, spanning: bool, margin: int) -> bool:
    """The eligibility rule (the toolbar's spanning checkbox): spanning = one continuous body span holds the whole
    bound plus ``margin`` bp each side; otherwise any overlap with the bound."""
    if not spans:
        return False
    lo, hi = bound[0][0], bound[-1][1]
    if spanning:
        return any(s0 <= lo - margin and s1 >= hi + margin for s0, s1 in spans)
    return any(min(s1, b) > max(s0, a) for s0, s1 in spans for a, b in bound)


# ── Reads ───────────────────────────────────────────────────────────────────

def _shift(spans, offset):
    return [[a + offset, b + offset] for a, b in spans]


def _record_evidence(rec, j: int, W: int) -> tuple[int, int]:
    """(inserted bp, clipped bp) of one record within W bp of the boundary ``j``, straight from its CIGAR: every
    insertion op whose reference position is in the window (split pieces add up), and a soft or hard clip at an
    alignment end in the window."""
    ins = 0
    pos = rec.reference_start
    for op, n in rec.cigartuples or ():
        if op == 1 and abs(pos - j) <= W:
            ins += n
        if op in (0, 2, 3, 7, 8):
            pos += n
    clip = 0
    cig = rec.cigartuples or ()
    if cig:
        left = sum(n for op, n in cig[:2] if op in (4, 5)) if cig[0][0] in (4, 5) else 0
        right = sum(n for op, n in cig[-2:] if op in (4, 5)) if cig[-1][0] in (4, 5) else 0
        if left and abs(rec.reference_start - j) <= W:
            clip = max(clip, left)
        if right and abs(rec.reference_end - j) <= W:
            clip = max(clip, right)
    return ins, clip


def allele_need(allele_bp: int, fraction: float) -> int:
    """The bp an insertion or clip must reach to carry an allele: at least ``fraction`` of it, rounded up."""
    import math
    return max(1, math.ceil(fraction * allele_bp - 1e-9))


def _contiguous(blocks) -> list:
    """Aligned blocks joined where they meet on the reference (an insertion splits blocks without a reference gap)."""
    out: list = []
    for a, b in blocks:
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _native_events(dataset, contig: str, j: int, allele_bp: int, o: dict) -> dict:
    """(library, QNAME) -> {"evidence": "cigar" | "clip" | None, "partial": bool, "crosses": bool} for native
    records near the boundary ``j``; the library is the BAM's resolved path (the rows' ``library_id``), so two
    molecules sharing a name in different BAMs never share evidence.

    - evidence: inserted bp (CIGAR) or a clip of at least min_allele_fraction of the allele within native_window bp;
    - partial: less than that but at least min(native_partial_bp, the allele share), e.g. a read ending inside a long
      insertion with part of it clipped: neither carrier nor non-carrier (not covering);
    - crosses: an aligned block covers native_window bp on both sides of the boundary."""
    from pathlib import Path

    import pysam
    from services.bam_tags import record_passes_read_policy
    from services.compact_read_loader import gap_record_key
    from services.signal_bam_input import records_gap_rejected
    from services.signal_evidence import record_keeps_signal, signal_header
    need = allele_need(allele_bp, o["min_allele_fraction"])
    floor = max(1, min(need, o["native_partial_bp"]))
    W = o["native_window"]
    out: dict = {}
    for path in getattr(dataset, "paths", None) or [getattr(dataset, "path", None)]:
        if not path:
            continue
        lib = str(Path(path).expanduser().resolve())
        with pysam.AlignmentFile(path, "rb") as bam:
            if contig not in bam.references:
                continue
            provenance = signal_header(getattr(bam, "header", None))
            # A record the read track hides (a duplicate or QC-fail piece, a signal-filtered record, one Max gap
            # hides) gives no evidence to the read it shares a name with (3.1.3's read filters, per record). Min
            # footprints is the read's rule, not a piece's: evidence is looked up only for the rows the display
            # shows (_native_rows, graph_window_rows), which already pass it.
            recs = [rec for rec in bam.fetch(contig, max(0, j - W - 1), j + W + 1)
                    if not rec.is_unmapped and not rec.is_secondary
                    and record_passes_read_policy(rec) and record_keeps_signal(rec, provenance)]
            gone = records_gap_rejected(path, recs)
            for rec in recs:
                if gone and gap_record_key(rec) in gone:
                    continue
                e = out.setdefault((lib, rec.query_name), {"evidence": None, "partial": False, "crosses": False})
                if any(a <= j - W and b >= j + W for a, b in _contiguous(rec.get_blocks())):
                    e["crosses"] = True
                ins, clip = _record_evidence(rec, j, W)
                if ins >= need:
                    e["evidence"] = "cigar"
                elif clip >= need:
                    e["evidence"] = e["evidence"] or "clip"
                elif max(ins, clip) >= floor:
                    e["partial"] = True
    return out


def _native_lookup(events: dict, row: dict, libs: list) -> dict:
    q = _qname(row)
    lib = row.get("library_id")
    if lib:
        return events.get((str(lib), q)) or {}
    if len(libs) == 1:   # a row without a library identity: only unambiguous with one BAM
        return events.get((libs[0], q)) or events.get((libs[0], re.sub(r"_\d+$", "", q))) or {}
    return {}


def _native_rows(state, ds: str, contig: str, w0: int, w1: int, *, strand=None,
                 include_layer_qualities: bool = False) -> list:
    from services.analysis_query import AnalysisReadQuery
    # Spanning: the carriers' own coverage rule (the bound plus its margin, `covers`) decides which reads span the
    # feature; the request's "Spanning reads only" over this padded window would drop reads the bound keeps. Graph
    # mode does not apply Spanning reads only (3.1.3; the graph panel says so). Every other read filter applies.
    q = AnalysisReadQuery.from_request(
        state, chrom=contig, start=w0, end=w1, dataset_ids=[ds], capability="analysis",
        include_methylation=True, include_layers=True,
        include_layer_qualities=bool(include_layer_qualities),
        strand_by_dataset={ds: strand} if strand else None,
        spanning=False,
    )
    return q.build_working_set(state, ds).reads


def _qname(r: dict) -> str:
    return str(r.get("id") or "")


def parse_cohort(body: dict) -> Optional[dict]:
    """The displayed cohort a request carries (Codex audit 63 G4 #4): ``read_ids`` {dataset: [read names]} (a panel's
    subset; [] an empty one) and ``hidden_reads`` {dataset: [read names]} (Hide read), as {dataset: Cohort}
    (services/read_cohort.py: one identity-aware rule with every Variants engine). None: every read."""
    from services.read_cohort import cohort_of
    for key in ("read_ids", "hidden_reads"):
        v = body.get(key)
        if v is not None and not isinstance(v, dict):
            raise CarrierError(f"{key} must map datasets to read names")
    named = set((body.get("read_ids") or {})) | set((body.get("hidden_reads") or {}))
    try:
        out = {ds: cohort_of({k: body.get(k) for k in ("read_ids", "hidden_reads")}, ds) for ds in named}
    except ValueError as exc:
        raise CarrierError(str(exc)) from None
    out = {ds: c for ds, c in out.items() if not c.everything}
    return out or None


def _in_cohort(cohort: Optional[dict], ds: str, row: dict, *names) -> bool:
    """Whether a read (its row's identities: id, QNAME, analysis id, record key; plus ``names``) is displayed."""
    c = (cohort or {}).get(ds)
    if c is None:
        return True
    from services.read_cohort import row_identities, read_identities
    return c.keeps_ids(row_identities(row) | read_identities(*names))


def evaluate(state, reg, feat: dict, datasets: Optional[list], o: dict, cohort: Optional[dict] = None) -> dict:
    """Every read's carrier status and bound, with the rows (for measuring). Returns
    ``{observations: [...], reads: [...], rows: {(ds, aid): (row, offset, bound)}}``."""
    from services.graph_panel.analysis import GraphRunError, GraphSource, graph_window_rows
    from services.graph_panel.reads import read_bindings
    from services.read_selection import read_body_spans
    bindings = {b["dataset_id"]: b for b in read_bindings(state, reg)}
    target = feat["target"]
    t_contig = (reg.binding(target) or {}).get("path", {}).get("contig")
    if datasets is None:
        datasets = [d for d in bindings if bindings[d]["paths"]]
    obs, reads, rows = [], [], {}
    allele_bp = feat["bp"]
    for ds in datasets:
        b = bindings.get(ds)
        if ds not in state.datasets:
            raise CarrierError(f"dataset {ds!r} is not loaded", "unknown_dataset", 404)
        if b is None or not b["paths"]:
            raise CarrierError(f"dataset {ds!r} does not bind a path of this graph")
        label = b.get("label") or ds
        if b["kind"] == "lifted":
            for binding, contig in b["paths"].items():
                p = feat["paths"].get(binding)
                if p is None:
                    continue
                hap = (b.get("haps") or {}).get(binding) or binding
                ob = {"dataset": ds, "label": label, "kind": "graph", "binding": binding, "contig": contig, "hap": hap,
                      "path_status": p["status"], "counts": {CARRIER: 0, NON_CARRIER: 0, NOT_COVERING: 0}}
                obs.append(ob)
                if p["status"] not in (CARRIER, NON_CARRIER):
                    ob["reason"] = p.get("reason")
                    continue
                bd = bound_of("interior", p["interior"], o["part"], o, p.get("reverse", False)) if p["status"] == CARRIER \
                    else bound_of("junction", [p["junction"]], o["part"], o, p.get("reverse", False))
                ob["bound"] = bd
                w0, w1 = max(0, bd["view"][0] - o["margin"]), bd["view"][1] + o["margin"]
                try:
                    got, _desc = graph_window_rows(state, GraphSource(ds, binding, contig), w0, w1)
                except GraphRunError as exc:
                    raise CarrierError(str(exc), exc.code, exc.status) from None
                for r in got:
                    aid = r.get("analysis_id") or r["id"]
                    if not _in_cohort(cohort, ds, r, aid):
                        continue
                    spans = _shift(read_body_spans(r), w0)
                    ok = covers(spans, bd["bound"], o["spanning"], o["margin"])
                    status = p["status"] if ok else NOT_COVERING
                    ob["counts"][status] += 1
                    reads.append({"dataset": ds, "id": _qname(r), "aid": aid, "path": binding, "hap": hap,
                                  "status": status, "evidence": "path" if ok else None})
                    if ok:
                        rows[(ds, aid)] = (r, w0, bd, status, binding)
        else:
            # The dataset's contig for this feature's target binding (a native BAM binds every target it shares).
            contig = b["paths"].get(target)
            if contig is None or contig != t_contig:
                continue
            j = feat["hi"]
            bd = bound_of("junction", [j], o["part"], o)
            ob = {"dataset": ds, "label": label, "kind": "linear", "binding": target, "contig": contig, "hap": None,
                  "path_status": "native", "bound": bd, "counts": {CARRIER: 0, NON_CARRIER: 0, NOT_COVERING: 0}}
            obs.append(ob)
            events = _native_events(state.datasets[ds], contig, j, allele_bp, o)
            libs = sorted({lib for lib, _q in events})
            w0, w1 = max(0, bd["view"][0] - o["margin"]), bd["view"][1] + o["margin"]
            for r in _native_rows(state, ds, contig, w0, w1):
                aid = r.get("analysis_id") or r["id"]
                if not r.get("analysis_id") and len(libs) > 1 and r.get("library_id"):
                    # Two BAMs may share a read name: the unit is the (library, read) pair; the name is kept for panels.
                    aid = f"{r['id']}@{libs.index(str(r['library_id'])) if str(r['library_id']) in libs else r['library_id']}"
                q = _qname(r)
                if not _in_cohort(cohort, ds, r, aid):
                    continue
                e = _native_lookup(events, r, libs)
                ev = e.get("evidence")
                spans = _shift(read_body_spans(r), w0)
                ok = covers(spans, bd["bound"], o["spanning"], o["margin"])
                if ev and ok:
                    status = CARRIER
                elif not ev and not e.get("partial") and e.get("crosses") and ok and o["native_non_carriers"]:
                    status = NON_CARRIER
                else:
                    status = NOT_COVERING
                ob["counts"][status] += 1
                reads.append({"dataset": ds, "id": q, "aid": aid, "path": target, "hap": None, "status": status,
                              "evidence": ev or ("aligned across the boundary" if status == NON_CARRIER else None)})
                if status != NOT_COVERING:
                    rows[(ds, aid)] = (r, w0, bd, status, target)
    return {"observations": obs, "reads": reads, "rows": rows}


def carriers_payload(state, reg, feat: dict, datasets: Optional[list], o: dict, cohort: Optional[dict] = None) -> dict:
    ev = evaluate(state, reg, feat, datasets, o, cohort)
    totals = {CARRIER: 0, NON_CARRIER: 0, NOT_COVERING: 0}
    for r in ev["reads"]:
        totals[r["status"]] += 1
    return {"feature": _public_feature(feat), "options": o, "observations": [_public_obs(x) for x in ev["observations"]],
            "reads": ev["reads"], "counts": totals, "notes": _notes(ev["observations"], feat)}


def _public_feature(feat: dict) -> dict:
    return {k: v for k, v in feat.items() if k != "nodes"} | {"nodes": feat.get("nodes", [])[:16]}


def _public_obs(ob: dict) -> dict:
    out = {k: v for k, v in ob.items() if k != "bound"}
    if ob.get("bound"):
        out["bound"] = {k: ob["bound"][k] for k in ("bound", "flanks", "view", "words", "kind", "bp")}
    return out


def _notes(obs: list, feat: dict) -> list[str]:
    notes = []
    by_ds: dict = {}
    for ob in obs:
        c = by_ds.setdefault(ob["label"], {CARRIER: 0, NON_CARRIER: 0})
        c[CARRIER] += ob["counts"][CARRIER]
        c[NON_CARRIER] += ob["counts"][NON_CARRIER]
    for label, c in by_ds.items():
        if c[CARRIER] and not c[NON_CARRIER]:
            notes.append(f"No non-carriers are present in {label}: every read covering this insertion carries it, "
                         "so its carriers are shown on their own.")
        elif c[NON_CARRIER] and not c[CARRIER]:
            notes.append(f"No reads of {label} carry this insertion here.")
    if feat.get("zygosity") == "homozygous" and not notes:
        notes.append("Every path of this graph that reaches here carries the insertion.")
    return notes


# ── Measures ────────────────────────────────────────────────────────────────

def measure_defs(ids: list, o: dict) -> list[dict]:
    from services.window_quant import layer_measure, size_band_measure
    out = []
    for mid in ids:
        if mid == OPENING_MEASURE:
            out.append({"id": mid, "label": f"Opening ≥ {o['opening_bp']:,} bp", "source": "graph", "kind": "share",
                        "unit": "share of reads", "enrichment": True, "windowed": True,
                        "note": f"reads with an accessibility or FIRE call of at least {o['opening_bp']:,} bp overlapping the bound"})
        elif mid == "size:band":
            out.append({**size_band_measure(), "label": f"Footprints {o['size_from']}–{o['size_to']} bp"})
        elif mid.startswith("layer:") and mid in GRAPH_MEASURES:
            out.append(layer_measure(mid[len("layer:"):]))
        else:
            from services.window_quant import UNSUPPORTED_SOURCES
            src = mid.split(":", 1)[0]
            why = UNSUPPORTED_SOURCES.get(src)
            raise CarrierError(f"{mid}: {why} on graph bounds come in a later release" if why else
                               f"unknown measure {mid!r} on graph bounds (measures: {', '.join(GRAPH_MEASURES)})")
    return out


def _span_of(ivs):
    return [[a, b] for a, b in ivs if b > a]


def read_units(r: dict, offset: int, bd: dict, defs: list, o: dict) -> dict:
    """One read's six sums per measure over its bound (``bd``), baseline flanks and site."""
    from services.window_quant import (ALL_FOOTPRINTS, _layer_and_span, band_counts, cut_both_ends, engine_read,
                                       is_mark_layer, mark_layer_points, merge_intervals, original_bounds,
                                       read_point_channels)
    bound, flanks, view = bd["bound"], _span_of(bd["flanks"]), [bd["view"]]
    out = {}
    for d in defs:
        mid = d["id"]
        if mid == OPENING_MEASURE:
            er = engine_read(r, offset, "fire")
            if not er:
                continue
            calls = [iv for iv in er["intervals"] if (iv[2] if len(iv) > 2 else iv[1] - iv[0]) >= o["opening_bp"]]
            span = [[er["start"], er["end"]]]

            def has(ranges):
                return 1 if any(min(b, y) > max(a, x) for a, b, *_ in calls for x, y in ranges) else 0

            def seen(ranges):
                return 1 if any(min(b, y) > max(a, x) for a, b in span for x, y in ranges) else 0
            out[mid] = [has(bound), 1, has(flanks), seen(flanks), has(view), seen(view)]
        elif mid == "size:band":
            er = engine_read(r, offset, ALL_FOOTPRINTS)
            if not er:
                continue
            v = {"start": view[0][0], "end": view[0][1]}
            fps = []
            for iv in er.get("intervals") or []:
                if not iv[1] > iv[0] or cut_both_ends(iv, v):
                    continue
                whole = iv[2] if len(iv) > 2 else None
                a, b = original_bounds(iv[0], iv[1], whole, v)
                fps.append([a, b, whole if whole is not None else iv[1] - iv[0]])
            band = [o["size_from"], o["size_to"]]
            w, f, vv = band_counts(fps, bound, band), band_counts(fps, flanks, band), band_counts(fps, view, band)
            out[mid] = [w[0], w[1], f[0], f[1], vv[0], vv[1]]
        else:
            key = mid[len("layer:"):]
            mark = is_mark_layer(key)
            span = engine_read(r, offset, "nuc" if mark else key)
            if not span:
                continue
            er = ({"start": span["start"], "end": span["end"],
                   "points": [offset + x for x in mark_layer_points(read_point_channels(r), key)]} if mark else span)
            merged = None if er.get("points") is not None else merge_intervals(er.get("intervals") or [])
            n0, d0 = _layer_and_span(er, bound, merged)
            n1, d1 = _layer_and_span(er, flanks, merged)
            n2, d2 = _layer_and_span(er, view, merged)
            out[mid] = [n0, d0, n1, d1, n2, d2]
    return out


# ── Groups ──────────────────────────────────────────────────────────────────

CARRIER_KEY = "graph-carriers|"
HAP_KEY = "graph-hap|"


def build_groups(comparison: str, obs: list, units_reads: dict, o: dict) -> tuple[list, dict]:
    """Window-quant groups and their synthetic assignments: ``units_reads`` {(ds, aid): (status, binding)} of the
    evaluated reads. Empty groups are left out (a dataset with no non-carriers shows its carriers alone)."""
    order, labels = [], {}
    for ob in obs:
        if ob["dataset"] not in labels:
            order.append(ob["dataset"])
            labels[ob["dataset"]] = ob["label"]
    words = {}
    for ob in obs:
        if ob.get("bound"):
            words.setdefault((ob["dataset"], CARRIER if ob["path_status"] == CARRIER else NON_CARRIER
                              if ob["path_status"] == NON_CARRIER else "native"), ob["bound"]["words"])
    assign: dict = {}
    haps: list = []
    for (ds, aid), (status, binding) in units_reads.items():
        assign.setdefault(CARRIER_KEY + ds, {})[aid] = 1 if status == CARRIER else 0
        if binding not in haps:
            haps.append(binding)
    hap_index = {b: i for i, b in enumerate(sorted(haps))}
    for (ds, aid), (status, binding) in units_reads.items():
        assign.setdefault(HAP_KEY + ds, {})[aid] = hap_index[binding]
    has = {(ds, st) for (ds, _a), (st, _b) in units_reads.items()}
    native = {ob["dataset"] for ob in obs if ob["kind"] == "linear"}
    def bwords(ds, st):
        if ds in native:
            return words.get((ds, "native"), "")
        return words.get((ds, st), "")
    groups = []
    if comparison == "carriers-datasets":
        for i, ds in enumerate(order):
            for st, cl in ((CARRIER, 1), (NON_CARRIER, 0)):
                if (ds, st) not in has:
                    continue
                groups.append({"id": f"gc:{ds}:{st}", "title": f"{labels[ds]} · {st}s ({bwords(ds, st)})",
                               "color": COLORS[st][i % len(COLORS[st])], "dataset": ds,
                               "match": [{"dataset": ds, "panelKey": CARRIER_KEY + ds, "cluster": cl}]})
    elif comparison == "carriers":
        for st, cl in ((CARRIER, 1), (NON_CARRIER, 0)):
            dss = [ds for ds in order if (ds, st) in has]
            if dss:
                groups.append({"id": f"gc:all:{st}", "title": f"{st}s", "color": COLORS[st][0], "dataset": None,
                               "match": [{"dataset": ds, "panelKey": CARRIER_KEY + ds, "cluster": cl} for ds in dss]})
    elif comparison == "haplotype-datasets":
        hap_label = {ob["binding"]: (ob["hap"] or "target") for ob in obs}
        for ds in order:
            for b, k in sorted(hap_index.items(), key=lambda x: x[1]):
                if not any(d == ds and bb == b for (d, _a), (_s, bb) in units_reads.items()):
                    continue
                groups.append({"id": f"gh:{ds}:{b}", "title": f"{labels[ds]} · {hap_label.get(b, b)}",
                               "color": HAP_COLORS[k % len(HAP_COLORS)], "dataset": ds,
                               "match": [{"dataset": ds, "panelKey": HAP_KEY + ds, "cluster": k}]})
    else:   # datasets
        for i, ds in enumerate(order):
            if any(d == ds for (d, _a) in units_reads):
                groups.append({"id": f"ds:{ds}", "title": labels[ds], "color": HAP_COLORS[i % len(HAP_COLORS)],
                               "dataset": ds, "match": [{"dataset": ds, "panelKey": CARRIER_KEY + ds, "cluster": None}]})
    return groups, assign


# ── Profile along the feature ───────────────────────────────────────────────

def profile_axis(o: dict, allele_bp: int) -> dict:
    """The profile's bins: left flank (bp), interior (scaled 0-1, or bp from the left breakpoint up to the longest
    allele), right flank (bp). Non-carriers have no interior."""
    F, nf, ni = o["flank"], o["flank_bins"], o["interior_bins"]
    left = [{"seg": "left", "a": -F + k * F / nf, "b": -F + (k + 1) * F / nf} for k in range(nf)] if F > 0 else []
    right = [{"seg": "right", "a": k * F / nf, "b": (k + 1) * F / nf} for k in range(nf)] if F > 0 else []
    if o["axis"] == "scaled":
        inner = [{"seg": "interior", "a": k / ni, "b": (k + 1) / ni} for k in range(ni)]
    else:
        step = max(1, allele_bp) / ni
        inner = [{"seg": "interior", "a": k * step, "b": (k + 1) * step} for k in range(ni)]
    return {"axis": o["axis"], "bins": left + inner + right, "allele_bp": allele_bp, "flank": F}


def profile(rows: dict, groups: list, assign: dict, defs: list, o: dict, allele_bp: int) -> dict:
    """Per group and layer measure, Σ layer bp / Σ covered bp in each bin (window-quant's pooling, per bin)."""
    from services.window_quant import _layer_and_span, engine_read, is_mark_layer, is_member, merge_intervals
    ax = profile_axis(o, allele_bp)
    layer_defs = [d for d in defs if d["id"].startswith("layer:") and not is_mark_layer(d["id"][len("layer:"):])]
    series = []
    sums = {(d["id"], g["id"]): [[0.0, 0.0] for _ in ax["bins"]] for d in layer_defs for g in groups}
    for (ds, aid), (r, offset, bd, _status, _b) in rows.items():
        ranges = _bin_ranges_axis(ax, bd)
        member = [g for g in groups if is_member(g, ds, aid, assign)]
        if not member:
            continue
        for d in layer_defs:
            er = engine_read(r, offset, d["id"][len("layer:"):])
            if not er:
                continue
            merged = merge_intervals(er.get("intervals") or [])
            for k, rg in enumerate(ranges):
                if rg is None:
                    continue
                n, dd = _layer_and_span(er, [rg], merged)
                if dd <= 0:
                    continue
                for g in member:
                    s = sums[(d["id"], g["id"])][k]
                    s[0] += n
                    s[1] += dd
    for d in layer_defs:
        for g in groups:
            ss = sums[(d["id"], g["id"])]
            series.append({"measure": d["id"], "group": g["id"],
                           "values": [s[0] / s[1] if s[1] > 0 else None for s in ss],
                           "bp": [s[1] for s in ss]})
    return {**ax, "series": series}


def _bin_ranges_axis(ax: dict, bd: dict) -> list:
    """Each profile bin's interval in the read's own coordinates. Bins are oriented on the target (left flank on the
    target's left): on a path that runs against the target the flanks swap sides and the interior is read from its
    other end, so forward and reverse carriers pool homologous positions."""
    out = []
    if bd["kind"] == "interior":
        i0, i1 = bd["where"]
    else:
        i0 = i1 = bd["where"][0]
    L = i1 - i0
    rev = bool(bd.get("reverse"))
    for b in ax["bins"]:
        a_, b_ = b["a"], b["b"]
        if b["seg"] == "left":       # a_ < b_ <= 0
            out.append([i1 - b_, i1 - a_] if rev else [i0 + a_, i0 + b_])
        elif b["seg"] == "right":    # 0 <= a_ < b_
            out.append([i0 - b_, i0 - a_] if rev else [i1 + a_, i1 + b_])
        elif L <= 0:
            out.append(None)
        elif ax["axis"] == "scaled":
            out.append([i1 - b_ * L, i1 - a_ * L] if rev else [i0 + a_ * L, i0 + b_ * L])
        elif rev:
            lo, hi = max(i0, i1 - b_), i1 - a_
            out.append([lo, hi] if hi > lo else None)
        else:
            lo, hi = i0 + a_, min(i1, i0 + b_)
            out.append([lo, hi] if hi > lo else None)
    return out


# ── Quantify ────────────────────────────────────────────────────────────────

def quantify_payload(state, reg, feat: dict, body: dict, o: dict) -> dict:
    """Units, groups and assignments for the window-quant engine (and, with ``compute``, the twin's table)."""
    from services import window_quant as wq
    comparison = body.get("comparison") or "carriers-datasets"
    if comparison not in COMPARISONS:
        raise CarrierError(f"comparison must be one of {', '.join(COMPARISONS)} on graph bounds")
    ids = body.get("measures") or list(DEFAULT_MEASURES)
    if isinstance(ids, str):
        ids = [m for m in ids.replace(",", " ").split() if m]
    defs = measure_defs(list(dict.fromkeys(ids)), o)
    datasets = body.get("datasets")
    ev = evaluate(state, reg, feat, datasets, o, parse_cohort(body))
    data: dict = {d["id"]: {"units": {}, "readSource": "fetch"} for d in defs}
    units_reads = {}
    for (ds, aid), (r, offset, bd, status, binding) in ev["rows"].items():
        u = read_units(r, offset, bd, defs, o)
        key = wq.unit_key(ds, aid)
        for mid, sums in u.items():
            if sums[1] > 0 or sums[5] > 0:
                data[mid]["units"][key] = sums
        units_reads[(ds, aid)] = (status, binding)
    groups, assign = build_groups(comparison, ev["observations"], units_reads, o)
    # Carriers with no non-carriers (a homozygous feature): no comparison, so no test of equal shares either (the
    # datasets' carriers are the same feature on other bounds, not a comparison group).
    no_comparison = comparison in ("carriers-datasets", "carriers") and not any(
        g["id"].endswith(":" + NON_CARRIER) for g in groups)
    bounds_bp = feat["bp"] if o["part"] == "interior" else max(
        (ob["bound"]["bp"] for ob in ev["observations"] if ob.get("bound")), default=0)
    totals = {CARRIER: 0, NON_CARRIER: 0, NOT_COVERING: 0}
    for r in ev["reads"]:
        totals[r["status"]] += 1
    out = {"feature": _public_feature(feat), "options": o, "comparison": comparison, "measures": defs,
           "data": data, "groups": groups, "assignments": assign, "boundsBp": bounds_bp, "noComparison": no_comparison,
           # analysis id -> read name per dataset (units are keyed by analysis id; panels select and filter by name)
           "read_names": {ds: {r["aid"]: r["id"] for r in ev["reads"] if r["dataset"] == ds and r["status"] != NOT_COVERING}
                          for ds in dict.fromkeys(r["dataset"] for r in ev["reads"])},
           "observations": [_public_obs(x) for x in ev["observations"]], "counts": totals,
           "notes": _notes(ev["observations"], feat), "header": header_lines(feat, o, comparison, ev["observations"], totals),
           "profile": profile(ev["rows"], groups, assign, defs, o, feat["bp"])}
    if body.get("compute"):
        spec = wq.normalize_spec({k: v for k, v in (body.get("spec") or {}).items() if k not in ("bounds", "comparison")})
        if no_comparison:
            spec["test"] = "off"
        if spec["stat"] != "mean":
            raise CarrierError("On graph bounds the statistic is the mean: carriers and non-carriers are measured on "
                               "bounds of different lengths, so a sum or a curve peak would not compare")
        measures = [(d, {"units": data[d["id"]]["units"]}) for d in defs]
        result = wq.compute_quant(spec, measures, groups, assign, bounds_bp, spec["bootSeed"] if spec["bootSeed"] is not None else spec["seed"])
        out["spec"] = spec
        out["result"] = result
        out["tsv"] = wq.quant_tsv(result, out["header"])
    return out


def header_lines(feat: dict, o: dict, comparison: str, obs: list, totals: dict) -> list[str]:
    span = "spanning the bound + %d bp each side" % o["margin"] if o["spanning"] else "overlapping the bound"
    return [f"Graph insertion {feat['id']} ({feat['bp']:,} bp at {feat['contig']}:{feat['position']:,}, {feat['zygosity']})",
            f"Bound: {o['part']}; non-carriers and native reads at the junction ± {o['junction']:,} bp; flanks {o['flank']:,} bp; exact bp",
            f"Reads {span}: {totals[CARRIER]:,} carriers, {totals[NON_CARRIER]:,} non-carriers, {totals[NOT_COVERING]:,} not covering",
            f"Comparison: {comparison}"]
