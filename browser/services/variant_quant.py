"""Compare: carriers vs non-carriers of a native SV or a lift difference (``POST /api/variants/quantify``; FiberBrowser
3.2.1 Variants, V6; design §2.5).

The graph Quantify card's engine on new bounds. Like ``services/graph_panel/carriers.quantify_payload`` (graph
insertions, unchanged), this module is only a **units source**: it judges every read, gives each one its bound and its
six window-quant sums per measure, builds window-quant groups over a synthetic assignment, and the browser's engine
(engine.ts computeQuant) and its Python twin (services/window_quant.compute_quant) compute the table unchanged
(``compute``: the twin here, as ``quantify_window(bounds={'variant': ...})`` asks it).

**Carriers** (per dataset of the pool):

- a native SV on an aligned BAM: the carrier façade's native source (services/variant_carriers.py: the SV split's
  evidence tiers under the shared evidence policy), so Compare counts what Find, Genotype and the hub count;
- a lift difference on a lifted dataset: the Difference inspector's frozen molecule calls under the same policy
  (``/api/differences/inspect``, Variants › Inspect › Evidence), which its detailed lens reads.

**Bounds** (``part``), every read in its own frame:

- an insertion (or a replacement with inserted bases): carriers on the **alt-allele axis** of the insertion lens
  (services/insertion_lens.py for an aligned BAM, the difference lens for a lifted dataset): each carrier's own inserted
  bases are the interior ``[0, L_read)``, its reference flanks either side; non-carriers (the lens's reference reads)
  at the junction. ``interior`` (non-carriers: junction ± ``junction``), ``site`` (interior ± ``flank``),
  ``junction`` (each breakpoint ± ``junction``), ``flanks`` (``flank`` bp each side) as on graph bounds;
- a deletion (no inserted bases): both groups on the reference, on the sequence the two alleles share next to the
  breakpoints: ``junction`` (``junction`` bp outside each breakpoint) or ``flanks`` (``flank`` bp). ``interior`` and
  ``site`` are refused with the reason (a deletion has no inserted sequence to measure).

Carriers whose record holds only part of the insert (a clipped read) are not measured on the alt-allele axis; the
header says how many. The lens samples evenly above ``max_carriers`` / ``max_reference`` reads (defaults 500 / 500;
the header and notes say when it did).

**Comparisons**: ``carriers-datasets`` (default), ``carriers`` (pooled), ``genotype-datasets`` (the genotype groups of
the selected variants from the one genotype engine, services/variant_genotype.py, per dataset; each read keeps its
bound for the compared variant), ``datasets``.

Graph insertions stay on ``/api/graph/quantify``; graph deletions and replacements are refused: "carriers vs
non-carriers on graph bounds: insertions only in this release".
"""
from __future__ import annotations

import math
import re
from typing import Any, Optional

from services.graph_panel import carriers as gcar

CARRIER, NON_CARRIER, NOT_COVERING = gcar.CARRIER, gcar.NON_CARRIER, gcar.NOT_COVERING
PARTS = gcar.PARTS
DELETION_PARTS = ("junction", "flanks")
COMPARISONS = ("carriers-datasets", "carriers", "genotype-datasets", "datasets")
GRAPH_REFUSAL = "carriers vs non-carriers on graph bounds: insertions only in this release"
DELETION_REFUSAL = ("a deletion has no inserted sequence to measure: compare its junction (the shared sequence next to "
                    "each breakpoint) or its flanks")
MAX_DATASETS = 16
# The units source's own tunables (the rest are the graph card's, services/graph_panel/carriers.DEFAULTS).
DEFAULTS = {**{k: v for k, v in gcar.DEFAULTS.items() if not k.startswith("native_") and k != "min_allele_fraction"},
            "max_carriers": 500, "max_reference": 500}
_LIMITS = {"max_carriers": (1, 5000), "max_reference": (0, 5000)}
GENOTYPE_KEY = "variant-genotype|"
GENOTYPE_COLORS = ["#b45309", "#475569", "#7c3aed", "#0e7490", "#be123c", "#4d7c0f", "#92400e", "#2563eb"]


class QuantError(ValueError):
    def __init__(self, message: str, status: int = 422, code: str = "invalid_request"):
        super().__init__(message)
        self.status, self.code = status, code


# ── Request ─────────────────────────────────────────────────────────────────

def normalize_options(raw: Any) -> dict:
    """The graph card's tunables (refused by name when wrong) plus the lens caps."""
    r = dict(raw or {}) if isinstance(raw, dict) else {}
    own = {k: r.pop(k) for k in list(r) if k in _LIMITS}
    for k in [k for k in r if k.startswith("native_") or k == "min_allele_fraction"]:
        r.pop(k)   # the graph card's native-read rule: not used here (the façade's rule judges native reads)
    try:
        out = {k: v for k, v in gcar.normalize_options(r).items() if k in DEFAULTS}
    except gcar.CarrierError as exc:
        raise QuantError(str(exc)) from None
    for k, (lo, hi) in _LIMITS.items():
        v = own.get(k, DEFAULTS[k])
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            raise QuantError(f"{k} must be an integer in {lo}–{hi}")
        out[k] = v
    return out


def parse_ref(raw: Any) -> dict:
    """``{kind: 'sv'|'difference'|'graph', dataset_id, chrom, sv: {t, ref, len, end?, ref_len?, alt_len?}, target?, id?,
    label?}``. A graph ref is refused (graph insertions have their own route)."""
    if not isinstance(raw, dict):
        raise QuantError("ref: the variant to compare ({kind, dataset_id, chrom, sv | target})")
    kind = raw.get("kind")
    if kind in ("graph", "graph-bubble"):
        start, end = raw.get("start"), raw.get("end")
        if start is not None and end is not None and int(end) > int(start):
            raise QuantError(GRAPH_REFUSAL, 422, "graph_not_insertion")
        raise QuantError("graph insertions are quantified on graph bounds (POST /api/graph/quantify, the docked graph "
                         "Quantify card)", 422, "graph_route")
    if kind not in ("sv", "difference"):
        raise QuantError("ref.kind must be 'sv' (a native SV) or 'difference' (a lift difference)")
    chrom = raw.get("chrom")
    if not isinstance(chrom, str) or not chrom:
        raise QuantError("ref.chrom is required")
    out = {"kind": kind, "chrom": chrom, "dataset_id": raw.get("dataset_id"), "id": raw.get("id"), "label": raw.get("label")}
    if kind == "sv":
        sv = raw.get("sv")
        if not isinstance(sv, dict) or sv.get("t") not in ("I", "D"):
            raise QuantError("ref.sv must be {t: 'I'|'D', ref, len (, end)}")
        try:
            s = {"t": sv["t"], "ref": int(sv["ref"]), "len": int(sv["len"])}
            for k in ("end", "ref_len", "alt_len"):
                if sv.get(k) is not None:
                    s[k] = int(sv[k])
        except (KeyError, TypeError, ValueError):
            raise QuantError("ref.sv must be {t: 'I'|'D', ref, len (, end)} with integers") from None
        if s["len"] <= 0 or s["ref"] < 0:
            raise QuantError("ref.sv needs ref >= 0 and len > 0")
        out["sv"] = s
    else:
        t = raw.get("target")
        if not isinstance(t, dict) or not all(k in t for k in ("ref_start", "ref_end", "alt_bp")):
            raise QuantError("ref.target must be the difference's frozen target ({target_id, revision, target_type, chrom, "
                             "ref_start, ref_end, alt_bp})")
        out["target"] = dict(t)
    return out


def sv_of(ref: dict) -> dict:
    """The native SV a ref stands for on an aligned BAM (a difference: its geometry)."""
    if ref["kind"] == "sv":
        return dict(ref["sv"])
    t = ref["target"]
    ref_bp, alt_bp = int(t["ref_end"]) - int(t["ref_start"]), int(t["alt_bp"])
    if alt_bp >= ref_bp and alt_bp > 0:
        out = {"t": "I", "ref": int(t["ref_start"]), "len": alt_bp}
        if ref_bp:
            out.update(end=int(t["ref_end"]), ref_len=ref_bp, alt_len=alt_bp)
        return out
    return {"t": "D", "ref": int(t["ref_start"]), "len": ref_bp, "end": int(t["ref_end"])}


def is_insertion(sv: dict) -> bool:
    return sv["t"] == "I"


# ── Rows on the lens's alt-allele axis ──────────────────────────────────────

def _unsplit(intervals: list, cuts: set) -> list:
    """Join the pieces the lens split at its breakpoints (each piece keeps the whole call's size): one call is one
    footprint again, so a straddling call is never counted twice."""
    out: list = []
    for iv in intervals or []:
        if out and int(iv[0]) in cuts and int(out[-1][1]) == int(iv[0]) and list(out[-1][2:3]) == list(iv[2:3]):
            out[-1] = [out[-1][0], iv[1], *out[-1][2:]]
        else:
            out.append(list(iv))
    return out


def lens_row(read: dict, insert_len: int) -> dict:
    """A lens-local compact read for the engine: the split pieces joined, its genomic ``aligned_blocks`` dropped (they
    describe the spliced copy on the genome, not this axis), only the fields the engine reads."""
    cuts = {0, int(insert_len)}
    out = {k: v for k, v in read.items() if k not in ("aligned_blocks", "straddles", "layers", "intervals", "fire", "qualities")}
    out["intervals"] = _unsplit(read.get("intervals") or [], cuts)
    if read.get("fire"):
        out["fire"] = _unsplit(read["fire"], cuts)
    if read.get("layers"):
        out["layers"] = {name: {"intervals": _unsplit((layer or {}).get("intervals") or [], cuts)}
                         for name, layer in read["layers"].items()}
    return out


def _lens_flank(o: dict) -> int:
    """The lens's flank: enough for the widest bound (site: 2 × flank) and its baseline, plus the span margin."""
    return int(min(5000, max(2 * o["flank"], o["junction"] + o["flank"]) + o["margin"]))


def _native_lens(state, ds: str, chrom: str, sv: dict, o: dict, policy, conflict_options=None, view=None,
                 quality_window=None, strand=None) -> dict:
    from services.insertion_lens import insertion_lens_payload
    lf = _lens_flank(o)
    n = sv["len"]
    payload = insertion_lens_payload(state, chrom=chrom, pos=sv["ref"], dataset_id=ds, tolerance=50,
                                     len_min=max(1, math.floor(n * 0.8)), len_max=math.ceil(n * 1.2), ref=sv["ref"], length=n,
                                     include_duplicates=policy.includeDuplicates, include_qcfail=policy.includeQcFail,
                                     flank=lf, max_carriers=o["max_carriers"], max_reference=o["max_reference"], consensus=False,
                                     conflict_options=conflict_options,
                                     # (with Spanning reads only, the lens samples the molecules spanning the displayed
                                     # view, before its caps: Codex 321 r2 #7; quality_window judges workspace quality
                                     # read survival on the displayed view even with Spanning off)
                                     view=tuple(view) if view else None,
                                     quality_window=tuple(quality_window) if quality_window else None,
                                     strand=strand)
    if not payload.get("success"):
        raise QuantError(payload.get("error") or payload.get("reason") or "the insertion lens found no reads here", 409, "lens")
    return payload


def _lifted_lens(state, dataset, chrom: str, target: dict, o: dict, policy, view=None,
                 read_ids=None, hidden_reads=None, strand=None) -> tuple:
    from services.differences import workspace
    lf = _lens_flank(o)
    start, end = max(0, int(target["ref_start"]) - 1000), int(target["ref_end"]) + 1000
    try:
        calls = workspace.inspect(state, dataset, chrom=chrom, start=start, end=end, target=target,
                                  include_duplicates=policy.includeDuplicates, include_qcfail=policy.includeQcFail,
                                  include_putative=policy.includePutative, include_conflicting=policy.includeConflicting,
                                  include_ambiguous=policy.includeAmbiguous, analysis_scope="lifted_only",
                                  # (with Spanning on, the frozen cohort is the reads spanning the dataset's view, so
                                  # the lens samples its reference reads among them, never before; Codex 321 r3 #13)
                                  view=view, read_ids=read_ids, hidden_reads=hidden_reads, strand=strand)
        if calls.get("status"):
            raise QuantError(f"{calls['status']}: {calls.get('reason')}", 409, "lift_calls")
        lens = workspace.lens(state, dataset, chrom=chrom, start=start, end=end, target=calls["targets"][0]["target"],
                              frozen_calls=calls, flank=lf, max_reference=min(o["max_reference"], workspace.MAX_ROWS), consensus=False)
    except QuantError:
        raise
    except (ValueError, TypeError) as exc:
        raise QuantError(f"the difference's reads could not be read here: {exc}", 409, "lift_lens") from None
    if lens.get("status") and not lens.get("carriers"):
        raise QuantError(f"{lens['status']}: {lens.get('reason')}", 409, "lift_lens")
    return calls, lens


# ── Evaluation ──────────────────────────────────────────────────────────────

def _named(table: dict, name: str, *explicit) -> Optional[str]:
    """The key ``name`` has in ``table``: itself, else an explicit original QNAME the row or entry carries. Never a
    name with a trailing ``_<digits>`` removed: ``molecule_17`` and ``molecule`` are two reads (Codex audit 63 D-23)."""
    if name in table:
        return name
    for q in explicit:
        if q and str(q) in table:
            return str(q)
    return None


def _deletion_bound(sv: dict, part: str, o: dict) -> dict:
    """Both groups on the reference, on the shared sequence outside the deleted span."""
    a, b = sv["ref"], sv.get("end", sv["ref"] + sv["len"])
    J, F = o["junction"], o["flank"]
    if part == "junction":
        bound, words = [[a - J, a], [b, b + J]], f"junction ({J:,} bp outside each breakpoint)"
    else:
        bound, words = [[a - F, a], [b, b + F]], f"flanks ({F:,} bp)"
    bound = [[max(0, x), max(0, y)] for x, y in bound]
    lo, hi = bound[0][0], bound[-1][1]
    flanks = [[max(0, lo - F), lo], [hi, hi + F]]
    return {"bound": bound, "flanks": flanks, "view": [max(0, lo - F), hi + F], "words": words, "kind": "gap",
            "where": [a, b], "bp": sum(y - x for x, y in bound), "reverse": False}


def _native_statuses(state, ds: str, chrom: str, sv: dict, policy, region: tuple, conflict_options=None,
                     view=None, strand=None) -> dict:
    """Read name -> (status, tier) from the carrier façade's native source (the SV split's evidence tiers)."""
    from services import variant_carriers as vc
    body = {"source": "native", "dataset_id": ds, "chrom": chrom, "start": region[0], "end": region[1], "t": sv["t"],
            "ref": sv["ref"], "len": sv["len"]}
    if sv.get("end") is not None and (sv["t"] == "D" or sv.get("ref_len")):
        body["ref_end"] = sv["end"]
    if conflict_options is not None:
        body["conflict_options"] = conflict_options
    if view:
        # (the displayed view: the façade judges Spanning reads only on it, as Find and Inspect; Codex 321 r2 #7)
        body["view"] = [int(view[0]), int(view[1])]
    if strand:
        body["strand"] = strand
    try:
        out = vc._native(state, body, policy, True)
    except vc.CarrierFacadeError as exc:
        raise QuantError(str(exc), exc.status, exc.code) from None
    return {str(r["id"]): (r["status"], r.get("tier")) for r in out.get("reads") or []}


def resolve_target(state, dataset, chrom: str, target: dict) -> dict:
    """A lift difference's target with its own geometry: a target naming a difference (``target_id``, as Find's row
    alias gives it, possibly with the merged row's span) is read back from the dataset's Differences near it (its
    t_start, t_end, alt_bp; its explicit frozen target when it has one). Otherwise the target as given."""
    tid = target.get("target_id")
    if not tid or target.get("target_type") == "exact":
        return target
    try:
        from services.lift.differences import differences_for_region
        a, b = int(target["ref_start"]), int(target["ref_end"])
        items = differences_for_region(state, dataset, chrom, max(0, a - 5_000), b + 5_000)["items"]
    except Exception:
        return target
    item = next((i for i in items if str(i.get("id")) == str(tid)), None)
    if item is None:
        return target
    if isinstance(item.get("target"), dict):
        return dict(item["target"])
    return dict(target, ref_start=int(item["t_start"]), ref_end=int(item["t_end"]), alt_bp=int(item.get("alt_bp") or 0))


def _lifted_statuses(state, ds: str, chrom: str, target: dict, policy, records: Optional[dict] = None,
                     include=None, exclude=None, view=None) -> dict:
    """Read name -> (status, tier) from the carrier façade's lifted source (the live-lift difference's alleles, as
    Find and Genotype count it); the difference's id when the target names one. ``records`` (when given) is filled
    with read name -> the record identities of that read's rows, as the Genotype engine keys them
    (``variant_states.lifted_states``: the row's ``lift-record:v1`` key, else its id), so genotype groups join on
    record identity rather than bare names (Codex r2 HIGH 6)."""
    from services.lift.cohort import record_key
    from services import variant_carriers as vc
    body = {"source": "lifted", "dataset_id": ds, "chrom": chrom, "pos": int(target["ref_start"]), "end": int(target["ref_end"])}
    if view:
        body["view"] = [int(view[0]), int(view[1])]     # (Spanning reads only on the displayed view, Codex 321 r2 #7)
    tid = target.get("target_id")
    # A named difference is read by its own allele only: never retried without it, which would count every read of
    # its haplotype instead (Codex audit 63 G3 #1).
    attempts = [dict(body, item_id=str(tid))] if tid else [body]
    from services.read_cohort import Cohort
    cohort = Cohort(include, exclude)
    # The engine reads the cohort only (before its record cap and summaries, G5 #2), and each record is checked by
    # the one identity rule (id, QNAME, record key) before a read's records are folded (G4 #2).
    from services.read_cohort import CohortMap
    token = vc._SCOPE.set(None if cohort.everything else CohortMap(cohort))
    last = None
    try:
        for b in attempts:
            try:
                out = vc._lifted(state, b, policy, True)
                break
            except vc.CarrierFacadeError as exc:
                last = exc
        else:
            raise QuantError(str(last), last.status, last.code)
    finally:
        vc._SCOPE.reset(token)
    statuses: dict = {}
    for r in out.get("reads") or []:
        name = str(r.get("read") or r["id"])
        if not cohort.keeps(r["id"], name):
            continue
        if records is not None:
            key = record_key(r["id"]) or str(r["id"])
            keys = records.setdefault(name, [])
            if key not in keys:
                keys.append(key)
        if name in statuses and statuses[name][0] == "carrier":
            continue
        statuses[name] = (r["status"], r.get("tier"))
    return statuses


def _observation(ds: str, label: str, kind: str) -> dict:
    return {"dataset": ds, "label": label, "kind": kind, "counts": {CARRIER: 0, NON_CARRIER: 0, NOT_COVERING: 0},
            "words": {}, "clipped": 0, "unmatched": 0, "sampled": False, "rule": None}


def _displayed_view_of(views, ds: str) -> Optional[tuple]:
    """The dataset's displayed view from ``views`` ({dataset: [start, end]}), regardless of Spanning."""
    v = views.get(ds) if isinstance(views, dict) else None
    if not isinstance(v, (list, tuple)) or len(v) != 2:
        return None
    return int(v[0]), int(v[1])


def _view_of(views, ds: str) -> Optional[tuple]:
    """The dataset's displayed view from a request's ``views`` ({dataset: [start, end]}), when Spanning reads only is
    on; else None (no view judges anything)."""
    from services.signal_evidence import request_spanning
    return _displayed_view_of(views, ds) if request_spanning() else None


def evaluate(state, ref: dict, datasets: list, o: dict, policy, region: tuple, conflict_options=None,
             read_scope=None, hidden=None, views=None, strands=None) -> dict:
    """Every read's status and bound. Returns ``{observations, reads, rows, notes}`` as the graph units source does
    (rows: {(ds, aid): (row, offset, bound, status, binding)}). A dataset that cannot be compared here (no reads at
    the site, a lens refusal) is a note; only when none can is the request refused."""
    from services.read_selection import read_body_spans
    from services.variant_states import is_lifted
    obs, reads, rows, notes = [], [], {}, []
    errors: list = []
    chrom = ref["chrom"]
    for entry in datasets:
        ds = entry["dataset_id"]
        dataset = (getattr(state, "datasets", {}) or {}).get(ds)
        if dataset is None:
            raise QuantError(f"dataset {ds!r} is not loaded", 404, "unknown_dataset")
        label = getattr(dataset, "label", None) or ds
        lifted = is_lifted(dataset)
        if lifted:
            target = entry.get("target") or (ref.get("target") if ref["kind"] == "difference" and ref.get("dataset_id") in (None, ds) else None)
            if target is None:
                notes.append(f"{label}: no lift difference of this variant was given for this lifted dataset, so it is not compared")
                continue
            from services.variant_carriers import host_only_refusal
            why = host_only_refusal("lifted")
            if why:
                raise QuantError(why, 403, "host_only")
            target = resolve_target(state, dataset, chrom, target)
            sv = sv_of({"kind": "difference", "target": target})
            if not is_insertion(sv):
                if o["part"] in ("interior", "site"):
                    raise QuantError(DELETION_REFUSAL, 422, "deletion_interior")
                notes.append(f"{label}: a lifted deletion is compared on its aligned dataset (its SV); lifted datasets give "
                             "insertions and replacements with inserted bases in this release")
                continue
        else:
            sv = dict(entry.get("sv") or sv_of(ref))
            if o["part"] in ("interior", "site") and not is_insertion(sv):
                raise QuantError(DELETION_REFUSAL, 422, "deletion_interior")
        ob = _observation(ds, label, "lifted" if lifted else "aligned")
        ob["rule"] = "lift_difference_reads" if lifted else "sv_events"
        # The dataset's displayed reads (its panel's subset, [] an empty one) before anything is classified, sampled
        # or measured, and none hidden with Hide read (Codex audit 63 G3 #13: the subset applied only at the join).
        # (its displayed view, with Spanning reads only: its reads must span it, Codex 321 r2 #7; and quality_view
        # judges workspace quality-filter read survival on the displayed view even with Spanning off)
        view = _view_of(views, ds)
        quality_view = _displayed_view_of(views, ds)
        include = (read_scope or {}).get(ds) if isinstance(read_scope, dict) else None
        exclude = (hidden or {}).get(ds) if isinstance(hidden, dict) else None
        from services.read_strand import normalize_strand
        try:
            strand = normalize_strand((strands or {}).get(ds)) if isinstance(strands, dict) else None
        except ValueError as exc:
            raise QuantError(str(exc)) from None
        if include is not None or strand is not None:
            from copy import copy
            dstate = copy(state)
            if include is not None:
                dstate._variant_read_ids = frozenset(map(str, include))
            if strand is not None:
                dstate._variant_strand = strand
        else:
            dstate = state
        from services.insertion_lens import lens_read_scope
        from services.signal_evidence import read_policy_for_request
        try:
            with lens_read_scope(include, exclude), read_policy_for_request(policy.includeDuplicates, policy.includeQcFail):
                if lifted:
                    records: dict = {}
                    # (scoped per record inside: a read's records are folded only after, G4 #2)
                    statuses = _lifted_statuses(dstate, ds, chrom, target, policy, records, include, exclude,
                                                **({"view": quality_view or view} if (quality_view or view) else {}))
                    _calls, lens = _lifted_lens(dstate, dataset, chrom, target, o, policy, view=quality_view or view,
                                                read_ids=include, hidden_reads=exclude, strand=strand)
                    _lens_rows(lens, ds, ob, o, reads, rows, read_body_spans, statuses, records)
                else:
                    statuses = _scoped(_native_statuses(dstate, ds, chrom, sv, policy, region, conflict_options,
                                                        **({"view": quality_view or view} if (quality_view or view) else {}),
                                                        **({"strand": strand} if strand is not None else {})),
                                       include, exclude)
                    if is_insertion(sv):
                        lens = _native_lens(dstate, ds, chrom, sv, o, policy, conflict_options,
                                            **({"view": view} if view else {}),
                                            **({"quality_window": quality_view} if quality_view else {}),
                                            **({"strand": strand} if strand is not None else {}))
                        _lens_rows(lens, ds, ob, o, reads, rows, read_body_spans, statuses)
                    else:
                        _deletion_rows(dstate, ds, chrom, sv, o, ob, reads, rows, read_body_spans, statuses,
                                       strand=strand)
        except QuantError as exc:
            if exc.status == 403:
                raise
            errors.append(exc)
            notes.append(f"{label}: not compared here ({exc})")
            continue
        obs.append(ob)
    if not obs and errors:
        raise errors[0]
    return {"observations": obs, "reads": reads, "rows": rows, "notes": notes}


def _scoped(statuses: dict, include, exclude, records: Optional[dict] = None) -> dict:
    """Per-read statuses of the displayed reads only (``include``: the panel's subset, None every read; ``exclude``:
    hidden), matched by read name or the QNAME inside a lifted key: a read outside them is never classified, counted
    or measured (Codex audit 63 G3 #13)."""
    if include is None and not exclude:
        return statuses
    from services.window_quant_selection import _qname_of
    inc = frozenset(map(str, include)) if include is not None else None
    exc = frozenset(map(str, exclude or ()))

    def keep(k):
        # (a lifted read also by its rows' record keys, as Genotype keys its assignments)
        names = {str(k), _qname_of(str(k)), *map(str, (records or {}).get(k, ()))}
        return (inc is None or bool(names & inc)) and not (names & exc)
    return {k: v for k, v in statuses.items() if keep(k)}


def without_hidden(ev: dict, hidden) -> dict:
    """``ev`` without the reads hidden with Hide read (``hidden``: {dataset: [read ids]}, the panels' own, matched by
    the read's name, its record key or the QNAME inside a lifted key), each dataset's counts with them taken out
    (Codex audit 63 D-19: a hidden carrier was measured and exported)."""
    if not isinstance(hidden, dict) or not hidden:
        return ev
    from services.window_quant_selection import _qname_of
    ids = {str(ds): set(map(str, v or ())) for ds, v in hidden.items() if isinstance(v, (list, tuple, set))}
    by_ds = {ob["dataset"]: ob for ob in ev["observations"]}
    keep, rows = [], dict(ev["rows"])
    for r in ev["reads"]:
        gone = ids.get(str(r["dataset"])) or set()
        names = {str(r.get("id")), str(r.get("aid")), _qname_of(str(r.get("aid"))), _qname_of(str(r.get("id")))}
        if gone and names & gone:
            ob = by_ds.get(r["dataset"])
            if ob is not None and ob["counts"].get(r["status"], 0) > 0:
                ob["counts"][r["status"]] -= 1
            rows.pop((r["dataset"], r.get("aid")), None)
            continue
        keep.append(r)
    return {**ev, "reads": keep, "rows": rows}


def _judged(statuses: dict) -> int:
    return sum(1 for s, _t in statuses.values() if s in ("carrier", "non_carrier"))


def _deletion_rows(state, ds, chrom, sv, o, ob, reads, rows, read_body_spans, statuses, *, strand=None) -> None:
    from services.read_quality_filters import (
        active_quality_filters,
        apply_quality_filters,
        quality_filters_apply_to,
        quality_filters_for_request,
        quality_filters_require_full_projection,
    )
    bd = _deletion_bound(sv, o["part"], o)
    ob["words"] = {CARRIER: bd["words"], NON_CARRIER: bd["words"]}
    w0, w1 = max(0, bd["view"][0] - o["margin"]), bd["view"][1] + o["margin"]
    qfilters = active_quality_filters(state)
    # Read survival was already verified on the displayed window in _native_statuses; decode the
    # narrow measurement slice without dropping reads whose primary footprints fall below an nq gate
    # inside [w0, w1), then filter calls with drop_empty_primary=False so alignment body coverage
    # and independent layer annotations survive.
    if qfilters and quality_filters_require_full_projection(qfilters):
        with quality_filters_for_request([]):
            raw_rows = gcar._native_rows(state, ds, chrom, w0, w1, strand=strand, include_layer_qualities=True)
        native_rows = [
            apply_quality_filters(r, qfilters, drop_empty_primary=False) if quality_filters_apply_to(r) else r
            for r in raw_rows
        ]
    else:
        native_rows = gcar._native_rows(state, ds, chrom, w0, w1, strand=strand)
    seen = set()
    for r in native_rows:
        q = gcar._qname(r)
        hit = _named(statuses, q, r.get("qname"), r.get("query_name"))
        st = statuses.get(hit) if hit else None
        if st is None or q in seen:
            continue
        status = {"carrier": CARRIER, "non_carrier": NON_CARRIER}.get(st[0])
        if status is None:
            continue
        seen.add(q)
        ok = gcar.covers(gcar._shift(read_body_spans(r), w0), bd["bound"], o["spanning"], o["margin"])
        if not ok:
            status = NOT_COVERING
        ob["counts"][status] += 1
        aid = r.get("analysis_id") or r["id"]
        reads.append({"dataset": ds, "id": q, "aid": aid, "status": status, "tier": st[1]})
        if status != NOT_COVERING:
            rows[(ds, aid)] = (r, w0, bd, status, "target")
    ob["unmatched"] = max(0, _judged(statuses) - len(seen))


def _lens_rows(lens: dict, ds: str, ob: dict, o: dict, reads: list, rows: dict, read_body_spans, statuses: dict,
               records: Optional[dict] = None) -> None:
    """Carriers on the alt-allele axis and non-carriers at the junction, from a lens payload (native or lifted). The
    carrier façade's per-read status decides the group (as Find and Genotype count it); the lens gives the read's
    frame (already filtered once by active quality filters before breakpoint splitting). Reads the façade judged that
    the lens did not return (an even sample above its caps, another record) are counted in ``unmatched``; carriers
    whose record holds only part of the insert in ``clipped``."""
    lf = int(lens.get("flank") or 0)
    trunc = lens.get("truncated") or {}
    ob["sampled"] = bool(trunc.get("carriers") or trunc.get("reference"))
    ob["truncated"] = {"carriers": int(trunc.get("carriers") or 0), "reference": int(trunc.get("reference") or 0)}
    seen, matched = set(), set()
    entries = [(e, CARRIER) for e in lens.get("carriers") or []] + [(e, NON_CARRIER) for e in lens.get("reference") or []]
    per_name: dict = {}
    for e, _ in entries:
        per_name[str(e.get("id") or "")] = per_name.get(str(e.get("id") or ""), 0) + 1
    for e, lens_status in entries:
        name = str(e.get("id") or "")
        key = str(e.get("molecule_id") or name)
        if key in seen:
            continue
        hit = _named(statuses, name, e.get("qname"), (e.get("read") or {}).get("qname"))
        if hit is None:
            continue
        if records is not None and records.get(hit):
            # A lifted lens row of another record of this read (one out of scope): not this read's judged record
            # (Codex audit 63 G4 #2).
            from services.lift.cohort import record_key as _rk
            rk = _rk(name) or _rk(e.get("analysis_id")) or _rk(e.get("molecule_id"))
            if rk is not None and rk not in records[hit] and name not in records[hit]:
                continue
            # No record identity on the lens row (a plain QNAME): joined only when unambiguous, one lens row and one
            # judged record of that read; else it may be another molecule's row (Codex audit 63 G5 #3), not joined.
            if rk is None and (per_name.get(name, 0) > 1 or len(records[hit]) > 1):
                continue
        st = statuses[hit]
        status = {"carrier": CARRIER, "non_carrier": NON_CARRIER}.get(st[0])
        if status is None or status != lens_status:
            continue
        seen.add(key)
        matched.add(hit)
        n = int(e.get("len") or 0)
        if status == CARRIER and (n <= 0 or e.get("partial") or e.get("hard") or e.get("kind") == "clip"):
            ob["clipped"] += 1   # a clipped carrier: only part of the insert in this record
            continue
        row = lens_row(e.get("read") or {}, n if status == CARRIER else 0)
        bd = gcar.bound_of("interior", [lf, lf + n], o["part"], o) if status == CARRIER else gcar.bound_of("junction", [lf], o["part"], o)
        ob["words"].setdefault(status, bd["words"])
        spans = gcar._shift(read_body_spans(row), lf)
        ok = gcar.covers(spans, bd["bound"], o["spanning"], o["margin"])
        final = status if ok else NOT_COVERING
        ob["counts"][final] += 1
        read = {"dataset": ds, "id": name, "aid": key, "status": final, "tier": st[1], "len": n}
        if records is not None:
            # A lifted read's record identities (the Genotype engine's keys for it), kept for the genotype join.
            read["records"] = list(records.get(hit) or [])
        reads.append(read)
        if ok:
            rows[(ds, key)] = (row, lf, bd, final, "lens")
    ob["unmatched"] = max(0, _judged(statuses) - len(matched))


# ── Groups and profile ──────────────────────────────────────────────────────

def genotype_group_of(gmap: dict, name: str, records: Optional[list] = None, not_informative: frozenset = frozenset()):
    """A measured read's genotype group: by its record identities when it has them (a lifted read: the engine keys
    it by ``lift-record:v1`` key). Default rule: an informative group beats ``not_informative`` ones (a partial record
    of the same read); records in two informative groups give none (as the hub's record_states gives '.'). Else by
    its name (a native read); never a name with a suffix stripped (Codex audit 63 D-23)."""
    if records:
        found = {gmap[k] for k in records if k in gmap}
        informative = found - set(not_informative)
        pick = informative if informative else found
        return next(iter(pick)) if len(pick) == 1 else None
    return gmap.get(name)


def build_groups(comparison: str, obs: list, units_reads: dict, genotype: Optional[dict], records: Optional[dict] = None) -> tuple:
    """Window-quant groups over the synthetic assignment (carriers: graph-carriers|<ds> 1 / 0, as on graph bounds;
    genotype groups: variant-genotype|<ds> = the engine's group id, joined per read by ``genotype_group_of``:
    ``records`` {(ds, aid): record identities} for lifted reads)."""
    labels = {ob["dataset"]: ob["label"] for ob in obs}
    order = list(dict.fromkeys(ob["dataset"] for ob in obs))
    words = {(ob["dataset"], st): w for ob in obs for st, w in ob["words"].items()}
    assign: dict = {}
    for (ds, aid), (status, _b) in units_reads.items():
        assign.setdefault(gcar.CARRIER_KEY + ds, {})[aid] = 1 if status == CARRIER else 0
    has = {(ds, st) for (ds, _a), (st, _b) in units_reads.items()}
    groups = []
    if comparison == "carriers-datasets":
        for i, ds in enumerate(order):
            for st, cl in ((CARRIER, 1), (NON_CARRIER, 0)):
                if (ds, st) in has:
                    groups.append({"id": f"gc:{ds}:{st}", "title": f"{labels[ds]} · {st}s ({words.get((ds, st), '')})",
                                   "color": gcar.COLORS[st][i % len(gcar.COLORS[st])], "dataset": ds,
                                   "match": [{"dataset": ds, "panelKey": gcar.CARRIER_KEY + ds, "cluster": cl}]})
    elif comparison == "carriers":
        for st, cl in ((CARRIER, 1), (NON_CARRIER, 0)):
            dss = [ds for ds in order if (ds, st) in has]
            if dss:
                groups.append({"id": f"gc:all:{st}", "title": f"{st}s", "color": gcar.COLORS[st][0], "dataset": None,
                               "match": [{"dataset": ds, "panelKey": gcar.CARRIER_KEY + ds, "cluster": cl} for ds in dss]})
    elif comparison == "genotype-datasets":
        k = 0
        for ds in order:
            per = (genotype or {}).get(ds) or {}
            gmap, ginfo = per.get("assignments") or {}, per.get("groups") or []
            ni = frozenset(g["id"] for g in ginfo if g.get("kind") == "not-informative")
            present: dict = {}
            for (d, aid), (_st, name) in units_reads.items():
                if d != ds:
                    continue
                g = genotype_group_of(gmap, name, (records or {}).get((d, aid)), ni)
                if g is None:
                    continue
                assign.setdefault(GENOTYPE_KEY + ds, {})[aid] = g
                present[g] = present.get(g, 0) + 1
            for g in ginfo:
                if g.get("kind") == "not-informative" or g["id"] not in present:
                    continue
                groups.append({"id": f"gg:{ds}:{g.get('key') or g['id']}", "title": f"{labels[ds]} · {g.get('label')}",
                               "color": GENOTYPE_COLORS[k % len(GENOTYPE_COLORS)], "dataset": ds,
                               "match": [{"dataset": ds, "panelKey": GENOTYPE_KEY + ds, "cluster": g["id"]}]})
                k += 1
    else:   # datasets
        for i, ds in enumerate(order):
            if any(d == ds for (d, _a) in units_reads):
                groups.append({"id": f"ds:{ds}", "title": labels[ds], "color": gcar.HAP_COLORS[i % len(gcar.HAP_COLORS)],
                               "dataset": ds, "match": [{"dataset": ds, "panelKey": gcar.CARRIER_KEY + ds, "cluster": None}]})
    return groups, assign


def _bin_ranges(ax: dict, bd: dict) -> list:
    if bd["kind"] != "gap":
        return gcar._bin_ranges_axis(ax, bd)
    i0, i1 = bd["where"]
    out = []
    for b in ax["bins"]:
        if b["seg"] == "left":
            out.append([i0 + b["a"], i0 + b["b"]])
        elif b["seg"] == "right":
            out.append([i1 + b["a"], i1 + b["b"]])
        else:
            out.append(None)   # a deletion: nothing between the breakpoints on either allele's shared axis
    return out


def profile(rows: dict, groups: list, assign: dict, defs: list, o: dict, allele_bp: int) -> dict:
    """Per group and layer measure, Σ layer bp / Σ covered bp in each bin (graph Quantify's profile, these frames)."""
    from services.window_quant import _layer_and_span, engine_read, is_mark_layer, is_member, merge_intervals
    ax = gcar.profile_axis(o, allele_bp)
    layer_defs = [d for d in defs if d["id"].startswith("layer:") and not is_mark_layer(d["id"][len("layer:"):])]
    sums = {(d["id"], g["id"]): [[0.0, 0.0] for _ in ax["bins"]] for d in layer_defs for g in groups}
    for (ds, aid), (r, offset, bd, _status, _b) in rows.items():
        ranges = _bin_ranges(ax, bd)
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
    series = [{"measure": d["id"], "group": g["id"], "values": [s[0] / s[1] if s[1] > 0 else None for s in sums[(d["id"], g["id"])]],
               "bp": [s[1] for s in sums[(d["id"], g["id"])]]} for d in layer_defs for g in groups]
    return {**ax, "series": series}


# ── Quantify ────────────────────────────────────────────────────────────────

def _datasets(state, body: dict, ref: dict) -> list:
    raw = body.get("datasets")
    if raw is None:
        raw = [ref["dataset_id"]] if ref.get("dataset_id") else []
    if not isinstance(raw, list) or not raw:
        raise QuantError("datasets: the datasets to compare (ids, or {dataset_id, sv | target})")
    if len(raw) > MAX_DATASETS:
        raise QuantError(f"{len(raw)} datasets: at most {MAX_DATASETS}", 413)
    out = []
    for d in raw:
        if isinstance(d, str):
            out.append({"dataset_id": d})
        elif isinstance(d, dict) and isinstance(d.get("dataset_id"), str):
            e = {"dataset_id": d["dataset_id"]}
            if isinstance(d.get("sv"), dict):
                e["sv"] = parse_ref({"kind": "sv", "chrom": ref["chrom"], "sv": d["sv"]})["sv"]
            if isinstance(d.get("target"), dict):
                e["target"] = dict(d["target"])
            out.append(e)
        else:
            raise QuantError("datasets lists dataset ids or {dataset_id, sv | target}")
    return list({e["dataset_id"]: e for e in out}.values())


GENOTYPE_KEYS = ("refs", "source", "partial", "min_fraction", "min_reads", "params", "conflict_options", "read_ids",
                 "hidden_reads", "strands",
                 "auto_phase", "phase", "policy")


def _genotype(state, body: dict, ds_ids: list, policy, region: tuple, graph_table: Optional[dict] = None,
              subject: Optional[tuple] = None) -> dict:
    """The genotype groups of the selected variants, per dataset: the full engine on Genotype's own request (its view,
    read scope, SNP filters, phasing and the graph carriers prefetched as its route does: Codex audit 63 D-12). A
    request without its own view reads the subject's window (3.2.1 V6)."""
    from services.variant_genotype import GenotypeError, genotype_sync
    from services.variant_identity import canonical_chrom
    g = body.get("genotype")
    # (only the "selected" source groups by refs: HP, informative SNPs and haplotype grouping need none, G3 #11)
    if not isinstance(g, dict) or (str(g.get("source") or "selected") == "selected" and not g.get("refs")):
        raise QuantError("genotype-datasets compares the genotype groups of the selected variants: send genotype.refs "
                         "(as /api/variants/genotype takes them)")
    req = {k: g[k] for k in GENOTYPE_KEYS if k in g}
    if "conflict_options" not in req and body.get("conflict_options") is not None:
        req["conflict_options"] = body["conflict_options"]
    if "policy" not in req:
        req["policy"] = policy.as_dict()
    # One cohort: the groups read the reads Compare measures (its top-level scope wins over the nested one, and the
    # hidden reads are never grouped; Codex audit 63 G4 #3).
    if isinstance(body.get("read_ids"), dict):
        req["read_ids"] = body["read_ids"]
    if isinstance(body.get("hidden_reads"), dict):
        req["hidden_reads"] = body["hidden_reads"]
    if isinstance(body.get("strands"), dict):
        req["strands"] = body["strands"]
    chrom = body["ref"]["chrom"]
    if g.get("chrom") is not None:
        if canonical_chrom(g["chrom"]) != canonical_chrom(chrom):
            raise QuantError(f"the genotype groups are read on {g['chrom']}; this variant is on {chrom}", 422, "genotype_chrom")
        if g.get("start") is None or g.get("end") is None:
            raise QuantError("genotype: its view needs chrom, start and end")
        if subject is not None and (int(subject[1]) < int(g["start"]) or int(subject[0]) > int(g["end"])):
            # The measured reads are the variant's; groups read in a view away from it would leave them all ungrouped.
            raise QuantError(f"the genotype groups are read in the view ({g['chrom']}:{int(g['start']):,}-{int(g['end']):,}); "
                             f"this variant is at {chrom}:{int(subject[0]):,}: go there to compare its genotype groups",
                             422, "genotype_view")
        req.update(chrom=g["chrom"], start=g["start"], end=g["end"])
    else:
        req.update(chrom=chrom, start=region[0], end=region[1])
    # The source's own pool when the client names it (genotypeSourcePool: HP / informative SNPs read aligned datasets
    # with what they need, haplotypes lifted ones; Codex audit 63 G5 #17), within the compared datasets; the rest
    # are not grouped (their reads stay ungrouped, never another source's groups).
    own = g.get("datasets")
    pool = [d for d in ds_ids if d in set(map(str, own))] if isinstance(own, list) else ds_ids
    if not pool:
        raise QuantError("no compared dataset can be grouped by this genotype source", 422, "genotype_source")
    req.update(datasets=pool, include_reads=True)
    # Each compared dataset's own panel view, when Compare sends them, with or without a genotype view: the groups judge
    # Spanning where each dataset's reads are displayed and measured, never on one shared view or the subject's
    # window; a dataset with no view is not judged, as its measurement (Codex 321 r3 #7, r4 #3).
    views = body.get("views") if isinstance(body.get("views"), dict) else None
    if views is not None and "views" not in req:
        req["views"] = views
    from contextlib import nullcontext
    from services.signal_evidence import no_spanning_judgement
    try:
        # No view given: the window is the subject's fetch window, not a displayed view, so Spanning reads only is not
        # judged on it (Codex audit 63 G4 #7); with a view, the genotype engine judges it there.
        with (nullcontext() if g.get("chrom") is not None or views is not None else no_spanning_judgement()):
            out = genotype_sync(state, req, graph_table)
    except GenotypeError as exc:
        raise QuantError(str(exc), getattr(exc, "status", 422)) from None
    return {d["dataset_id"]: d for d in out["datasets"]}, out


def _genotype_notes(out: Optional[dict]) -> list:
    """The engine's notes, each dataset's refusal named (a dataset that could not be grouped is said, not dropped)."""
    if not out:
        return []
    notes = [str(n) for n in out.get("notes") or []]
    for d in out.get("datasets") or []:
        for n in d.get("notes") or []:
            notes.append(f"{d.get('dataset_id')}: {n}")
    return notes


def quantify_sync(state, body: dict, graph_table: Optional[dict] = None) -> dict:
    from services import window_quant as wq
    from services.variant_policy import parse_policy
    if not isinstance(body, dict):
        raise QuantError("the request must be an object")
    ref = parse_ref(body.get("ref"))
    body = dict(body, ref=ref)
    if ref["kind"] == "difference" or any(isinstance(d, dict) and d.get("target") for d in body.get("datasets") or []):
        # Lift differences read the host's live-lift maps (owner-only, as /api/lift/* is).
        from services.variant_carriers import host_only_refusal
        why = host_only_refusal("lifted")
        if why:
            raise QuantError(why, 403, "host_only")
    o = normalize_options(body.get("options"))
    if ref["kind"] == "difference" and ref.get("dataset_id") in (getattr(state, "datasets", {}) or {}):
        ref["target"] = resolve_target(state, state.datasets[ref["dataset_id"]], ref["chrom"], ref["target"])
    comparison = body.get("comparison") or "carriers-datasets"
    if comparison == "carriers-dataset":
        comparison = "carriers-datasets"
    if comparison not in COMPARISONS:
        raise QuantError(f"comparison must be one of {', '.join(COMPARISONS)}")
    try:
        policy = parse_policy(body.get("policy"))
    except ValueError as exc:
        raise QuantError(str(exc)) from None
    ids = body.get("measures") or list(gcar.DEFAULT_MEASURES)
    if isinstance(ids, str):
        ids = [m for m in ids.replace(",", " ").split() if m]
    try:
        defs = gcar.measure_defs(list(dict.fromkeys(ids)), o)
    except gcar.CarrierError as exc:
        raise QuantError(str(exc).replace("on graph bounds", "on variant bounds")) from None
    sv = sv_of(ref)
    if not is_insertion(sv) and o["part"] in ("interior", "site"):
        raise QuantError(DELETION_REFUSAL, 422, "deletion_interior")
    a = sv["ref"]
    b = sv.get("end", a + (sv["len"] if sv["t"] == "D" else 0))
    span = max(2_000, 2 * (o["flank"] + o["junction"] + o["margin"]) + 1_000)
    region = (max(0, a - span), b + span)
    datasets = _datasets(state, body, ref)
    co = body.get("conflict_options")
    # The displayed reads (the genotype's panel subsets, else the request's own) and the hidden ones, applied before
    # classification and sampling; without_hidden keeps a lifted record's QNAME rule for the rows (G3 #13).
    scope = body.get("read_ids") if isinstance(body.get("read_ids"), dict) else None
    if scope is None and isinstance(body.get("genotype"), dict) and isinstance(body["genotype"].get("read_ids"), dict):
        scope = body["genotype"]["read_ids"]
    hidden = body.get("hidden_reads") if isinstance(body.get("hidden_reads"), dict) else None
    views = body.get("views") if isinstance(body.get("views"), dict) else None
    strands = body.get("strands") if isinstance(body.get("strands"), dict) else None
    if strands is None and isinstance(body.get("genotype"), dict) and isinstance(body["genotype"].get("strands"), dict):
        strands = body["genotype"]["strands"]
    ev = without_hidden(evaluate(state, ref, datasets, o, policy, region, co, read_scope=scope, hidden=hidden,
                                 views=views, strands=strands), hidden)
    genotype, gout = None, None
    if comparison == "genotype-datasets":
        genotype, gout = _genotype(state, body, [e["dataset_id"] for e in datasets], policy, region, graph_table, (a, b))
    data: dict = {d["id"]: {"units": {}, "readSource": "fetch"} for d in defs}
    units_reads, names, records = {}, {}, {}
    for (ds, aid), (r, offset, bd, status, _b) in ev["rows"].items():
        u = gcar.read_units(r, offset, bd, defs, o)
        key = wq.unit_key(ds, aid)
        for mid, sums in u.items():
            if sums[1] > 0 or sums[5] > 0:
                data[mid]["units"][key] = sums
        read = next((x for x in ev["reads"] if x["dataset"] == ds and x["aid"] == aid), None)
        name = read["id"] if read else aid
        units_reads[(ds, aid)] = (status, name)
        if read and read.get("records") is not None:
            records[(ds, aid)] = read["records"]
        names.setdefault(ds, {})[aid] = name
    groups, assign = build_groups(comparison, ev["observations"], units_reads, genotype, records)
    no_comparison = comparison in ("carriers-datasets", "carriers") and not any(g["id"].endswith(":" + NON_CARRIER) for g in groups)
    carrier_lens = [x.get("len") for x in ev["reads"] if x["status"] == CARRIER and x.get("len")]
    allele_bp = (max(carrier_lens) if carrier_lens else sv["len"]) if is_insertion(sv) else sv["len"]
    bounds_bp = allele_bp if o["part"] == "interior" else max(
        (bd["bp"] for (_r, _o, bd, _s, _b) in ev["rows"].values()), default=0)
    totals = {CARRIER: 0, NON_CARRIER: 0, NOT_COVERING: 0}
    for r in ev["reads"]:
        totals[r["status"]] += 1
    notes = list(ev["notes"]) + _notes(ev["observations"]) + _genotype_notes(gout)
    variant = {"kind": "insertion" if is_insertion(sv) else "deletion", "chrom": ref["chrom"], "position": a, "end": b,
               "bp": allele_bp, "t": sv["t"], "len": sv["len"], "id": ref.get("id") or f"{sv['t']}:{a}:{sv['len']}",
               "label": ref.get("label")}
    out = {"variant": variant, "feature": {"id": variant["id"], "contig": ref["chrom"], "position": a, "bp": allele_bp},
           "options": o, "comparison": comparison, "policy": policy.as_dict(), "measures": defs, "data": data, "groups": groups,
           "assignments": assign, "boundsBp": bounds_bp, "noComparison": no_comparison, "read_names": names,
           "observations": [_public_obs(x) for x in ev["observations"]], "counts": totals, "notes": notes,
           "header": header_lines(variant, o, comparison, ev["observations"], totals),
           "profile": profile(ev["rows"], groups, assign, defs, o, allele_bp),
           "parts": list(PARTS if is_insertion(sv) else DELETION_PARTS),
           # every judged read: dataset, read name, analysis id, status, evidence tier, its allele bp (insertions)
           "reads": ev["reads"]}
    if body.get("compute"):
        spec = wq.normalize_spec({k: v for k, v in (body.get("spec") or {}).items() if k not in ("bounds", "comparison")})
        if no_comparison:
            spec["test"] = "off"
        if spec["stat"] != "mean":
            raise QuantError("On variant bounds the statistic is the mean: carriers and non-carriers are measured on bounds "
                             "of different lengths, so a sum or a curve peak would not compare")
        measures = [(d, {"units": data[d["id"]]["units"]}) for d in defs]
        result = wq.compute_quant(spec, measures, groups, assign, bounds_bp, spec["bootSeed"] if spec["bootSeed"] is not None else spec["seed"])
        out.update(spec=spec, result=result, tsv=wq.quant_tsv(result, out["header"]))
    return out


def _public_obs(ob: dict) -> dict:
    return {k: ob[k] for k in ("dataset", "label", "kind", "counts", "words", "clipped", "unmatched", "sampled", "rule") if k in ob} | (
        {"truncated": ob["truncated"]} if ob.get("truncated") else {})


def _notes(obs: list) -> list:
    notes = []
    for ob in obs:
        c = ob["counts"]
        if c[CARRIER] and not c[NON_CARRIER]:
            notes.append(f"No non-carriers are present in {ob['label']}: every read covering this variant carries it, so its "
                         "carriers are shown on their own.")
        elif c[NON_CARRIER] and not c[CARRIER]:
            notes.append(f"No reads of {ob['label']} carry this variant here.")
        if ob.get("sampled"):
            t = ob.get("truncated") or {}
            notes.append(f"{ob['label']}: the lens read an even sample ({t.get('carriers', 0):,} carriers and "
                         f"{t.get('reference', 0):,} non-carriers beyond max_carriers / max_reference not measured).")
    return notes


def header_lines(variant: dict, o: dict, comparison: str, obs: list, totals: dict) -> list:
    span = "spanning the bound + %d bp each side" % o["margin"] if o["spanning"] else "overlapping the bound"
    kind = "Insertion" if variant["kind"] == "insertion" else "Deletion"
    axis = ("carriers on the alt-allele axis (each read's inserted bases), non-carriers at the junction ± "
            f"{o['junction']:,} bp" if variant["kind"] == "insertion" else "both groups on the shared sequence outside the deleted span")
    clipped = sum(ob.get("clipped", 0) for ob in obs)
    unmatched = sum(ob.get("unmatched", 0) for ob in obs)
    lines = [f"{kind} {variant['id']} ({variant['len']:,} bp at {variant['chrom']}:{variant['position']:,})",
             f"Bound: {o['part']}; {axis}; flanks {o['flank']:,} bp; exact bp",
             f"Reads {span}: {totals[CARRIER]:,} carriers, {totals[NON_CARRIER]:,} non-carriers, {totals[NOT_COVERING]:,} not covering"
             + (f"; {clipped:,} carriers with a partial (clipped) insert not measured" if clipped else "")
             + (f"; {unmatched:,} judged reads not in the lens's sample" if unmatched else ""),
             f"Comparison: {comparison}"]
    return lines


async def quantify(state, body: dict) -> dict:
    """The async route body: a genotype comparison's graph carriers are read first, as Genotype's route reads them
    (variant_genotype.genotype; Codex audit 63 D-12: without them every graph state was not informative)."""
    import asyncio
    table = None
    g = body.get("genotype") if isinstance(body, dict) else None
    if isinstance(body, dict) and body.get("comparison") == "genotype-datasets" and isinstance(g, dict):
        from services.variant_genotype import GenotypeError, _policy, parse_refs
        from services.variant_states import prefetch_graph
        from services.variant_carriers import host_only_refusal
        try:
            refs = parse_refs(g.get("refs"))
            policy = _policy(g.get("policy") if g.get("policy") is not None else body.get("policy"))
        except GenotypeError as exc:
            raise QuantError(str(exc), getattr(exc, "status", 422)) from None
        if any(r["kind"] in ("graph", "difference") for r in refs):
            why = host_only_refusal("graph" if any(r["kind"] == "graph" for r in refs) else "lifted")
            if why:
                raise QuantError(why, 403, "host_only")
        hits = [r["hit"] for r in refs if r.get("hit")]
        table = await prefetch_graph(state, hits, policy) if hits else None
    return await asyncio.to_thread(quantify_sync, state, body, table)
