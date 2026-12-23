"""The carrier façade: ``POST /api/variants/carriers`` (FiberBrowser 3.2.1 Variants; CONTRACT §3).

One response shape and one status vocabulary over the three carrier rules that exist. Each source keeps its rule and
its defaults; the façade only dispatches, maps statuses and adds the shared evidence policy (services/variant_policy.py):

=========  ====================================================  =============================================
source     rule (unchanged)                                      dispatches to
=========  ====================================================  =============================================
native     SV evidence tiers (``sv_events``)                     services.sv_endpoint.sv_split_payload
                                                                 (``POST /api/sv/split``)
lifted     live-lift difference alleles                          services.lift.differences.difference_reads
                                                                 (``GET /api/lift/difference_reads``)
graph      graph path carriage + the native CIGAR rule           services.graph_panel.carriers.carriers_payload
                                                                 (``POST /api/graph/carriers``)
=========  ====================================================  =============================================

**Statuses** (per read): ``carrier`` (with ``tier``), ``non_carrier``, ``not_covering``, ``conflicting``,
``ambiguous``, ``other_allele``.

- native: allele 0 -> carrier, tier = its evidence level (confirmed, putative; conflicting / ambiguous only when the
  policy includes them); allele 1 -> non_carrier; allele 2 -> conflicting / ambiguous by its level, else not_covering
  (the split's "not informative", which includes a read with another insertion at the site: the split's payload
  does not tell it apart; a putative carrier the policy leaves out is not_covering with ``tier: 'putative'`` and
  ``excluded: true``, as the split counts it);
- lifted: ``hg002`` (the read carries its haplotype's allele) and a carried deletion -> carrier (tier confirmed);
  ``no_insertion``, ``grch38``, ``same_as_grch38`` -> non_carrier; ``partial``, ``no_coverage`` -> not_covering;
  ``unknown`` -> ambiguous; ``other`` (and ``deleted`` at an insertion) -> other_allele;
- graph: carrier (tier confirmed), non-carrier, not covering as the graph rule says; paths carrying another allele or
  unresolved are listed with their reason and their reads are not judged.

Every response keeps the source's own counts (``raw``) beside the mapped ones, so each source's numbers are
reproduced exactly (tests/test_variants_carriers.py, against goldens recorded on the 3.2.0 code).

**Request**::

  {source: 'native'|'lifted'|'graph', policy?: EvidencePolicy, hide_uncalled?: bool, include_reads?: bool (true),
   // native
   dataset_id, chrom, start, end, t: 'I'|'D', ref, len, ref_end?, margin?, conflict_options?,
   // lifted
   dataset_id, chrom, pos, end?, item_id?, lift_hap?,
   // graph
   registration_id, revisions, feature, datasets?, options?}

**Response**::

  {source, rule, variant: {variantKey, kind, chrom, start, end, length, alias}, policy, policy_applies,
   counts: {carrier, non_carrier, not_covering, conflicting, ambiguous, other_allele}, tiers: {confirmed, putative, ...},
   datasets: [{dataset_id, counts, tiers, raw, capped?}], raw, reads?: [{dataset_id, id, status, tier?, raw}],
   notes: [], cached}

Results are cached per (ref, dataset, policy) and everything else that changes them (the files' stamps, the lift key,
the graph registration's revisions, the source options, the read filters of the request).

**Access.** The native source is allowed wherever ``/api/sv/split`` is (public servers and remote viewers included).
The lifted and graph sources read the host's live-lift maps and graph packages, whose routes are owner-only, so they
are refused (403) on a public server, in a tour tab and for a remote viewer, as those routes are.
"""
from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
from typing import Optional

from services.variant_identity import (from_graph_feature, from_lift_difference, group_key, variant_key)
from services.variant_policy import EvidencePolicy, applies, parse_policy

STATUSES = ("carrier", "non_carrier", "not_covering", "conflicting", "ambiguous", "other_allele")
SOURCES = ("native", "lifted", "graph")
RULES = {"native": "sv_events", "lifted": "lift_difference_reads", "graph": "graph_carriers"}
CACHE_MAX = 64
_CACHE: "OrderedDict[tuple, dict]" = OrderedDict()
_LOCK = threading.Lock()


class CarrierFacadeError(ValueError):
    """A request the façade refuses, with the HTTP status and a code."""

    def __init__(self, message: str, status: int = 422, code: str = "invalid_request"):
        super().__init__(message)
        self.status, self.code = status, code


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def _empty_counts() -> dict:
    return {s: 0 for s in STATUSES}


def host_only_refusal(source: str) -> Optional[str]:
    """Why ``source`` is refused for this request (public mode / tour tab / remote viewer), else None."""
    if source not in ("lifted", "graph"):
        return None
    from services.remote_access import current_request_is_remote
    from services.runtime import get_public_mode
    if get_public_mode() or current_request_is_remote():
        from services.public_mode_guard import DENIED_MESSAGE
        what = "graph packages" if source == "graph" else "live-lift maps"
        return f"{DENIED_MESSAGE} (carriers from the host's {what})"
    return None


def _stamps(paths) -> tuple:
    out = []
    for p in paths or ():
        try:
            st = os.stat(p)
            out.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((str(p), None, None))
    return tuple(out)


from contextvars import ContextVar

# The request's read scope (``read_ids``: the dataset's displayed reads, None all; ``hidden_read_ids``: hidden with Hide
# read): a read outside it is never counted or listed (Codex audit 63 G4 #5).
_SCOPE: ContextVar = ContextVar("carrier_read_scope", default=None)


def _cohort(dataset_id):
    """The request's displayed-read cohort of ``dataset_id`` (services/read_cohort.py), or None (every read)."""
    scope = _SCOPE.get()
    return scope.for_dataset(dataset_id) if scope is not None else None


def _in_scope(dataset_id, read_id, *more) -> bool:
    c = _cohort(dataset_id)
    return c is None or c.keeps(read_id, *more)


def _request_key() -> tuple:
    """The request's read filters (3.1.3's read_call_key: the uncalled rule, the Min footprints threshold, duplicates /
    QC-fail, footprint quality and Spanning reads only) and its read scope: a carrier result read under other filters
    is not reused."""
    from services.signal_evidence import read_call_key
    scope = _SCOPE.get()
    return read_call_key() + (None if scope is None else scope.key(),)


def state_key(state) -> tuple:
    """Everything of the state (and request) that changes which reads a source sees or how it reads them: the session,
    the signal and quality filters, legacy layer inference, read-end footprints, the working-set cap, the reference and
    a panel's read scope."""
    import hashlib
    from services.read_policy import workspace_read_settings_key
    from services.signal_evidence import signal_filter_key
    fasta = getattr(getattr(state, "fasta", None), "filename", None) or getattr(state, "fasta_path", None)
    if isinstance(fasta, bytes):
        fasta = fasta.decode("utf-8", "replace")
    read_ids = getattr(state, "_variant_read_ids", None)
    return (id(state), signal_filter_key(state), workspace_read_settings_key(state),
            getattr(state, "max_working_reads", None),
            str(fasta), _stamps([fasta]) if fasta else None,
            hashlib.sha1(json.dumps(sorted(map(str, read_ids))).encode()).hexdigest() if read_ids is not None else None,
            getattr(state, "_variant_strand", None),
            _request_key())


def _cache_get(key):
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None:
            _CACHE.move_to_end(key)
        return hit


def _cache_put(key, value):
    with _LOCK:
        _CACHE[key] = value
        _CACHE.move_to_end(key)
        while len(_CACHE) > CACHE_MAX:
            _CACHE.popitem(last=False)


def _int(body: dict, key: str, default=None, required: bool = True):
    v = body.get(key, default)
    if v is None:
        if required:
            raise CarrierFacadeError(f"missing {key}")
        return None
    if isinstance(v, bool):
        raise CarrierFacadeError(f"{key} must be an integer")
    try:
        return int(v)
    except (TypeError, ValueError):
        raise CarrierFacadeError(f"{key} must be an integer") from None


def _finish(source: str, variant: dict, policy: EvidencePolicy, per: dict, reads: list, raw: dict, notes: list,
            include_reads: bool) -> dict:
    counts, tiers = _empty_counts(), {}
    for d in per.values():
        for s, n in d["counts"].items():
            counts[s] += n
        for t, n in d["tiers"].items():
            tiers[t] = tiers.get(t, 0) + n
    out = {"source": source, "rule": RULES[source], "variant": variant, "policy": policy.as_dict(),
           "policy_applies": applies(source), "statuses": list(STATUSES), "counts": counts, "tiers": tiers,
           "datasets": list(per.values()), "raw": raw, "notes": notes}
    if include_reads:
        out["reads"] = reads
    return out


def _add(per: dict, reads: list, dataset_id: str, read_id, status: str, tier=None, raw=None, **extra):
    # (each engine already read only the cohort, so its summaries are the cohort's: this guards the rows it lists)
    if not _in_scope(dataset_id, read_id, extra.get("read")):
        return
    d = per.setdefault(dataset_id, {"dataset_id": dataset_id, "counts": _empty_counts(), "tiers": {}, "raw": {}})
    d["counts"][status] += 1
    if status == "carrier" and tier:
        d["tiers"][tier] = d["tiers"].get(tier, 0) + 1
    if raw is not None:
        d["raw"][str(raw)] = d["raw"].get(str(raw), 0) + 1
    row = {"dataset_id": dataset_id, "id": read_id, "status": status, "raw": raw}
    if tier:
        row["tier"] = tier
    row.update(extra)
    reads.append(row)


# ── native: SV evidence tiers ───────────────────────────────────────────────

def native_status(allele: int, evidence: Optional[dict]) -> tuple:
    """(status, tier, excluded) of one native read from the split's allele and evidence."""
    level = (evidence or {}).get("level")
    if allele == 0:
        return "carrier", level or "confirmed", False
    if allele == 1:
        return "non_carrier", None, False
    if level in ("conflicting", "ambiguous"):
        return level, None, False
    if (evidence or {}).get("kind") == "other":
        return "other_allele", None, False
    if level == "putative":
        return "not_covering", "putative", True
    return "not_covering", None, False


def _native(state, body: dict, policy: EvidencePolicy, include_reads: bool) -> dict:
    from services.sv_endpoint import SvRequestError, sv_split_payload
    from services.query_params import resolve_dataset_id
    from services.lift.capability import LiveLiftUnsupported
    dataset_id = resolve_dataset_id(state, str(body.get("dataset_id") or ""))
    dataset = state.get_dataset(dataset_id) if dataset_id and callable(getattr(state, "get_dataset", None)) else None
    if dataset is None:
        raise CarrierFacadeError(f"Dataset '{dataset_id}' not found", 404, "unknown_dataset")
    from services.lift.capability import is_lifted
    if is_lifted(dataset):
        # The SV evidence tiers read native alignments (the route is open to lifted datasets for the lifted source).
        raise CarrierFacadeError(str(LiveLiftUnsupported("sv_summary", getattr(dataset, "label", None))), 409, "lifted_unsupported")
    chrom = str(body.get("chrom") or "")
    start, end = _int(body, "start"), _int(body, "end")
    t = str(body.get("t") or "")
    ref, length = _int(body, "ref"), _int(body, "len")
    ref_end = _int(body, "ref_end", required=False)
    margin = _int(body, "margin", required=False)
    from services.signal_evidence import body_hide_uncalled, request_spanning
    hide = body_hide_uncalled(body)
    from services.read_strand import normalize_strand
    try:
        strand = normalize_strand(body.get("strand")) or getattr(state, "_variant_strand", None)
    except ValueError as exc:
        raise CarrierFacadeError(str(exc)) from None
    # The caller's displayed view (body ``view``: [start, end]), Spanning reads only and quality-filter read
    # survival judged on it as the SV list judges it; a window with no view (padding) never judges Spanning.
    v = body.get("view")
    view_span = (int(v[0]), int(v[1])) if isinstance(v, (list, tuple)) and len(v) == 2 else None
    spanning = view_span if view_span is not None and request_spanning() else None
    key = ("native", state_key(state), dataset_id, _stamps(getattr(dataset, "paths", None)), chrom, start, end, t, ref,
           length, ref_end, margin, json.dumps(body.get("conflict_options"), sort_keys=True, default=str), policy.key(), hide,
           spanning, view_span, strand)
    hit = _cache_get(key)
    if hit is None:
        cohort = _cohort(dataset_id)
        engine_state = state
        if cohort is not None or strand != getattr(state, "_variant_strand", None):
            # The engine reads the cohort and strand only, so its counts and evidence summaries are the displayed reads'.
            from copy import copy
            engine_state = copy(state)
            if cohort is not None:
                engine_state._variant_read_ids = cohort.include
                engine_state._variant_hidden_ids = cohort.exclude or None
            if strand:
                engine_state._variant_strand = strand
        try:
            payload = sv_split_payload(engine_state, dataset_id=dataset_id, chrom=chrom, start=start, end=end, t=t, ref=ref,
                                       length=length, margin=margin, conflict_options=body.get("conflict_options"),
                                       target_end=ref_end, hide_uncalled=hide, spanning=spanning,
                                       quality_window=view_span, **policy.sv_kwargs())
        except SvRequestError as exc:
            raise CarrierFacadeError(str(exc), exc.status) from None
        except LiveLiftUnsupported as exc:
            raise CarrierFacadeError(str(exc), 409, "lifted_unsupported") from None
        per, reads = {}, []
        levels = payload.get("evidence_levels") or {}
        kinds = payload.get("evidence_kinds") or {}
        for name, allele in payload["assignments"].items():
            # (the level and the kind: another allele stays another allele, Codex audit 63 D-22)
            ev = {k: v for k, v in (("level", levels.get(name)), ("kind", kinds.get(name))) if v} or None
            status, tier, excluded = native_status(allele, ev)
            extra = {"excluded": True} if excluded else {}
            _add(per, reads, dataset_id, name, status, tier, raw=["carrier", "reference", "not informative"][allele], **extra)
        per.setdefault(dataset_id, {"dataset_id": dataset_id, "counts": _empty_counts(), "tiers": {}, "raw": {}})
        raw = {"counts": payload["counts"], "evidence_counts": payload["evidence_counts"],
               "carriers_by": payload["carriers_by"], "groups": payload["groups"], "label": payload["label"],
               "margin": payload["margin"]}
        kind = "ins" if t == "I" else "del"
        s0, s1 = (ref, ref) if t == "I" else (ref, ref_end if ref_end is not None else ref + length)
        variant = {"variantKey": variant_key(chrom, kind, s0, s1, length if t == "I" else s1 - s0), "kind": kind,
                   "chrom": chrom, "start": s0, "end": s1, "length": length if t == "I" else s1 - s0,
                   "alias": {"datasetId": dataset_id, "t": t, "ref": ref, "len": length}}
        hit = _finish("native", variant, policy, per, reads, raw, [], True)
        _cache_put(key, hit)
        return dict(hit, cached=False) if include_reads else _drop_reads(hit, False)
    return dict(hit, cached=True) if include_reads else _drop_reads(hit, True)


def _drop_reads(hit: dict, cached: bool) -> dict:
    return dict({k: v for k, v in hit.items() if k != "reads"}, cached=cached)


# ── lifted: difference reads ────────────────────────────────────────────────

def lift_status(row: dict) -> tuple:
    """(status, tier) of one lifted inspection row (services/lift/differences.py's alleles)."""
    allele = row.get("allele")
    if row.get("carries_deletion"):
        return "carrier", "confirmed"
    if allele == "hg002":
        return "carrier", "confirmed"
    if allele in ("no_insertion", "grch38", "same_as_grch38"):
        return "non_carrier", None
    if allele in ("partial", "no_coverage"):
        return "not_covering", None
    if allele == "unknown":
        return "ambiguous", None
    return "other_allele", None


def selected_allele_status(row: dict, item: Optional[dict], labels: dict, selected_seq: Optional[str]) -> tuple:
    """(status, tier) of one inspection row for the selected difference ``item`` (Codex audit 63 D-4 / m1 #2).

    ``difference_reads`` calls a read ``hg002`` when it matches its *own* haplotype's sequence, whichever haplotype's
    difference was asked for: a MAT +T read and a PAT +G read were both carriers of either row. For a selected item a
    read carries it when it is of the item's haplotype, or when its haplotype's allele is the item's very sequence (a
    proven equal allele); a known different allele is ``other_allele``; equality that cannot be shown is ``ambiguous``
    (not informative), never a carrier."""
    status, tier = lift_status(row)
    if item is not None and "selected_geometry" in row:
        return observed_allele_status(row, status)
    if item is None or status != "carrier" or row.get("carries_deletion") or row.get("allele") != "hg002":
        return status, tier
    if row.get("hap_label") == labels.get(item.get("hap"), item.get("hap")):
        return status, tier
    own = row.get("hg002")
    if selected_seq is not None and own is not None:
        return ("carrier", tier) if str(own).upper() == selected_seq else ("other_allele", None)
    return "ambiguous", None


def observed_allele_status(row: dict, base_status: str) -> tuple:
    """(status, tier) of one row for the selected difference by the bases the read shows there (Codex audit 63 G3 #1):
    difference_reads compares each read's full, target-oriented bases with the selected allele (its haplotype's
    assembly bases), the reference and every other allele here. Whatever the read's haplotype: its exact allele, or
    the nearest within the length tolerance, is a carrier; the reference a non-carrier; another allele other_allele;
    an allele that cannot be told apart, or a selected allele the assembly cannot give, ambiguous (not informative).
    A read that does not cover the selected span is not covering; one at another geometry (a larger deletion over a
    substitution) carries another allele when it deletes the place, else cannot be compared."""
    if base_status == "not_covering" or not row.get("observed_complete"):
        return "not_covering", None
    if not row.get("selected_geometry"):
        return ("other_allele", None) if row.get("observed_length") == 0 else ("ambiguous", None)
    if not row.get("selected_known"):
        return "ambiguous", None
    if row.get("selected_match"):
        return "carrier", "confirmed"
    if row.get("ref_match"):
        return "non_carrier", None
    fit = row.get("selected_fit")
    if fit == "nearest":
        return "carrier", "confirmed"
    if fit in ("other", "far"):
        return "other_allele", None
    return "ambiguous", None


def selected_sequence(item: Optional[dict], rows: list, labels: dict) -> Optional[str]:
    """The selected difference's ALT sequence: the item's when known, else its own haplotype's reads' (all agreeing)."""
    if item is None:
        return None
    if item.get("alt") is not None and item.get("alt_sequence_status") != "unavailable":
        return str(item["alt"]).upper()
    label = labels.get(item.get("hap"), item.get("hap"))
    seen = {str(r["hg002"]).upper() for r in rows if r.get("hap_label") == label and r.get("allele") == "hg002"
            and r.get("hg002") is not None}
    return next(iter(seen)) if len(seen) == 1 else None


def _lifted(state, body: dict, policy: EvidencePolicy, include_reads: bool) -> dict:
    from services.lift.capability import LiveLiftUnsupported, is_lifted, require
    from services.lift.live_lift import LiftRefused
    from services.lift.registration import require_enabled
    from services.signal_evidence import body_hide_uncalled, hide_uncalled_for_request, read_policy_for_request
    try:
        require_enabled()
    except Exception as exc:   # LiveLiftDisabled
        raise CarrierFacadeError(str(exc) or "Live lift is not enabled on this server", 409, "lift_disabled") from None
    dataset_id = str(body.get("dataset_id") or "")
    dataset = (getattr(state, "datasets", {}) or {}).get(dataset_id)
    if dataset is None:
        raise CarrierFacadeError("Dataset not found", 404, "unknown_dataset")
    if not is_lifted(dataset):
        raise CarrierFacadeError("Differences require a live-lift dataset", 409, "not_lifted")
    try:
        require(dataset, "differences")
    except LiveLiftUnsupported as exc:
        raise CarrierFacadeError(str(exc), 409, "lifted_unsupported") from None
    chrom = str(body.get("chrom") or "")
    if chrom not in dataset.live_lift.handle.map.targets:
        raise CarrierFacadeError("Chromosome not in lift map", 404, "unknown_chrom")
    pos = _int(body, "pos")
    end = _int(body, "end", required=False)
    end = pos + 1 if end is None else end
    if pos < 0 or end < pos or end - pos > 50_000:
        raise CarrierFacadeError("Inspection requires 0 <= pos <= end <= pos+50000")
    item_id = body.get("item_id")
    lift_hap = body.get("lift_hap")
    hide = body_hide_uncalled(body)
    # The caller's displayed view (body ``view``: [start, end]): Spanning reads only and read-dropping workspace
    # quality filters judge survival on it independently, and the view stays in the cache key (3.2.1 filter parity).
    from services.signal_evidence import request_spanning
    v = body.get("view")
    view_span = (int(v[0]), int(v[1])) if isinstance(v, (list, tuple)) and len(v) == 2 and int(v[1]) > int(v[0]) else None
    spanning = view_span if view_span is not None and request_spanning() else None
    key = ("lifted", state_key(state), dataset_id, dataset.live_lift.key(), _stamps(dataset.paths), chrom, pos, end,
           item_id, lift_hap, policy.key(), hide, spanning, view_span)
    hit = _cache_get(key)
    if hit is None:
        from services.lift.differences import assembly_items_for_region, difference_reads, item_has_id
        try:
            with read_policy_for_request(policy.includeDuplicates, policy.includeQcFail), hide_uncalled_for_request(hide):
                cohort = _cohort(dataset_id)
                # (Spanning and quality-filter survival judged inside the inspection on view_span, before its cap
                # and summary, with the read track's rules: Codex 32 r3 #6 / #12; 3.2.1 filter parity)
                res = difference_reads(state, dataset, chrom, pos, end, lift_hap=lift_hap, item_id=item_id,
                                       cohort=cohort, view=view_span)
                if res.get("spanning_unjudged"):
                    # The view the reads must span is one the lift refuses (the track can't load it either): no
                    # carrier count, and nothing cached (merge audit 63 Codex 321 r3 #1).
                    raise LiftRefused("Live lift: Spanning reads only can't be judged on a view this wide; zoom in.")
                item = next((d for d in assembly_items_for_region(dataset.live_lift, chrom, pos, max(pos + 1, end))
                             if item_has_id(d, item_id)), None) if item_id else None
        except LiftRefused as exc:
            raise CarrierFacadeError(str(exc), exc.status, "lift_refused") from None
        per, reads = {}, []
        # The selected difference's allele, not each read's own haplotype's (Codex audit 63 D-4 / m1 #2).
        labels = dict(getattr(dataset.live_lift.handle, "haplotype_labels", {}) or {})
        seq = selected_sequence(item, res["rows"], labels)
        for row in res["rows"]:
            status, tier = selected_allele_status(row, item, labels, seq)
            _add(per, reads, dataset_id, row.get("row_id") or row.get("molecule") or row.get("id"), status, tier,
                 raw=row.get("allele"), hap=row.get("hap_label"), read=row.get("id"))
        d = per.setdefault(dataset_id, {"dataset_id": dataset_id, "counts": _empty_counts(), "tiers": {}, "raw": {}})
        d["capped"] = bool(res.get("capped"))
        raw = {"summary": res["summary"], "capped": res["capped"], "max_records": res.get("max_records"),
               "hap_status": res.get("hap_status"), "preferred_hap": res.get("preferred_hap"), "lift_key": res.get("lift_key")}
        if item is not None:
            rec = from_lift_difference(item, chrom, dataset_id, res.get("lift_key"))
            # (The key Find gives this record alone: an unknown-base small insertion's is scoped to its dataset.)
            variant = {"variantKey": group_key(rec, [rec]), **{k: rec[k] for k in ("kind", "chrom", "start", "end", "length", "alias")}}
        else:
            kind = "ins" if pos == end else "snv" if end - pos == 1 else "rep"
            variant = {"variantKey": variant_key(chrom, kind, pos, end, max(1, end - pos) if kind != "ins" else 0),
                       "kind": kind, "chrom": chrom, "start": pos, "end": end, "length": end - pos,
                       "alias": {"datasetId": dataset_id, "hap": lift_hap, "id": item_id, "lift_key": res.get("lift_key")}}
        notes = ["Capped at {} source records: counts cover the records read.".format(res.get("max_records"))] if res.get("capped") else []
        hit = _finish("lifted", variant, policy, per, reads, raw, notes, True)
        _cache_put(key, hit)
        return dict(hit, cached=False) if include_reads else _drop_reads(hit, False)
    return dict(hit, cached=True) if include_reads else _drop_reads(hit, True)


# ── graph: path carriage ────────────────────────────────────────────────────

GRAPH_STATUS = {"carrier": "carrier", "non-carrier": "non_carrier", "not covering": "not_covering"}


async def _graph(state, body: dict, policy: EvidencePolicy, include_reads: bool) -> dict:
    import asyncio
    from services.graph_panel import carriers as gcar
    from services.graph_panel import reads as graph_reads
    from services.graph_panel import service
    from services.lift.capability import LiveLiftUnsupported, require_for_ids
    from services.signal_evidence import body_hide_uncalled, hide_uncalled_for_request, read_policy_for_request
    from routers.graph_panel import _checked, _registration
    status = await service.ensure_ready()
    if not status.available:
        raise CarrierFacadeError("Graph helper unavailable", 503, "helper_unavailable")
    hide = body_hide_uncalled(body)
    try:
        reg = _registration(body.get("registration_id"))
        _checked(body, reg)
        from services.signal_evidence import request_spanning
        raw_options = dict(body.get("options") or {}) if isinstance(body.get("options"), dict) else body.get("options")
        # (the browser's Spanning reads only, when the caller sets no option of its own: a graph alias counts the reads
        # the display shows; Codex audit 63 G8 #7)
        if isinstance(raw_options, dict) and "spanning" not in raw_options and request_spanning():
            raw_options["spanning"] = True
        elif raw_options is None and request_spanning():
            raw_options = {"spanning": True}
        options = gcar.normalize_options(raw_options)
        datasets = body.get("datasets")
        if datasets is not None and (not isinstance(datasets, list) or not all(isinstance(d, str) for d in datasets)):
            raise gcar.CarrierError("datasets must list dataset ids")
        require_for_ids(state, datasets or [], "graph_quant")
        target, lo, hi, digest = gcar.parse_feature(body.get("feature"))
        key = ("graph", state_key(state), reg.id, json.dumps(reg.revisions, sort_keys=True), target, lo, hi, digest,
               tuple(datasets) if datasets is not None else None, json.dumps(options, sort_keys=True), policy.key(), hide,
               tuple((d, _stamps(getattr(ds, "paths", None)), getattr(ds, "data_type", None), getattr(ds, "label", None),
                      ds.live_lift.key() if getattr(ds, "live_lift", None) is not None else None)
                     for d, ds in sorted(state.datasets.items())))
        hit = _cache_get(key)
        if hit is None:
            feat = await gcar.resolve(reg, target, lo, hi, digest, options["min_allele_fraction"])

            def run():
                with read_policy_for_request(policy.includeDuplicates, policy.includeQcFail), hide_uncalled_for_request(hide):
                    per = {d: _cohort(d) for d in state.datasets}
                    per = {d: c for d, c in per.items() if c is not None}
                    return gcar.carriers_payload(state, reg, feat, datasets, options, per or None)
            payload = await asyncio.to_thread(run)
    except graph_reads.ReadsError as exc:
        raise CarrierFacadeError(str(exc), exc.status, getattr(exc, "code", "graph_error")) from None
    except gcar.CarrierError as exc:
        raise CarrierFacadeError(str(exc), exc.status, exc.code) from None
    except LiveLiftUnsupported as exc:
        raise CarrierFacadeError(str(exc), 409, "lifted_unsupported") from None
    if hit is not None:
        return dict(hit, cached=True) if include_reads else _drop_reads(hit, True)
    per, reads = {}, []
    for r in payload["reads"]:
        st = GRAPH_STATUS[r["status"]]
        _add(per, reads, r["dataset"], r.get("aid") or r["id"], st, "confirmed" if st == "carrier" else None,
             raw=r["status"], path=r.get("path"), hap=r.get("hap"), read=r["id"], evidence=r.get("evidence"))
    observations = payload["observations"]
    for ob in observations:
        d = per.setdefault(ob["dataset"], {"dataset_id": ob["dataset"], "counts": _empty_counts(), "tiers": {}, "raw": {}})
        d.setdefault("paths", []).append({k: ob.get(k) for k in ("binding", "hap", "kind", "path_status", "counts", "reason")})
    feature = payload["feature"]
    rec = from_graph_feature(feature)
    variant = {"variantKey": group_key(rec, [rec]), **{k: rec[k] for k in ("kind", "chrom", "start", "end", "length", "alias")},
               "zygosity": feature.get("zygosity")}
    variant["alias"] = dict(variant["alias"], revisions=reg.revisions, registration_id=reg.id)
    raw = {"counts": payload["counts"], "options": payload["options"],
           "observations": [{k: ob.get(k) for k in ("dataset", "binding", "hap", "kind", "path_status", "counts", "reason")}
                            for ob in observations]}
    hit = _finish("graph", variant, policy, per, reads, raw, list(payload.get("notes") or []), True)
    _cache_put(key, hit)
    return dict(hit, cached=False) if include_reads else _drop_reads(hit, False)


# ── entry ───────────────────────────────────────────────────────────────────

def infer_source(state, body: dict) -> str:
    source = body.get("source")
    if source is None:
        if body.get("feature") is not None or body.get("registration_id"):
            source = "graph"
        else:
            ds = (getattr(state, "datasets", {}) or {}).get(str(body.get("dataset_id") or ""))
            source = "lifted" if getattr(ds, "data_type", None) == "bam_livelift" else "native"
    if source not in SOURCES:
        raise CarrierFacadeError(f"source must be one of {', '.join(SOURCES)}")
    return source


async def carriers(state, body: dict) -> dict:
    """The façade (see the module doc). Raises ``CarrierFacadeError`` for a refused request."""
    import asyncio
    if not isinstance(body, dict):
        raise CarrierFacadeError("body must be a JSON object")
    source = infer_source(state, body)
    refusal = host_only_refusal(source)
    if refusal:
        raise CarrierFacadeError(refusal, 403, "host_only")
    try:
        policy = parse_policy(body.get("policy"))
    except ValueError as exc:
        raise CarrierFacadeError(str(exc)) from None
    include_reads = body.get("include_reads", True)
    if not isinstance(include_reads, bool):
        raise CarrierFacadeError("include_reads must be true or false")
    from services.read_cohort import cohort_map_of
    # The displayed reads: one dataset's lists (read_ids / hidden_read_ids) or per-dataset maps (read_ids /
    # hidden_reads as {dataset: [names]}, a graph request's datasets).
    try:
        scope = cohort_map_of(body)
    except ValueError as exc:
        raise CarrierFacadeError(str(exc).replace("must list read names", "must list read names")) from None
    token = _SCOPE.set(None if scope.everything else scope)
    try:
        if source == "graph":
            return await _graph(state, body, policy, include_reads)
        fn = _native if source == "native" else _lifted
        return await asyncio.to_thread(fn, state, body, policy, include_reads)
    finally:
        _SCOPE.reset(token)


def carriers_sync(state, body: dict) -> dict:
    """``carriers`` for callers outside the event loop (tests, scripts); the graph source needs the event loop."""
    import asyncio
    return asyncio.run(carriers(state, body))
