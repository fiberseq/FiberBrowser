"""Per-read variant states under the shared evidence policy (FiberBrowser 3.2.1 Variants, V5: the one genotype engine).

The hub's resolver (services/hub/provider_states.py ``browser_feature_states``) answers every browser hit's per-read
states. For variant refs it now reads them by the Variants panel's rules whenever the request carries the shared
evidence policy (services/variant_policy.py), so Variants › Genotype, Hub › Combinations, Associate, Quantify by
selection and Find's Δ / q count the same reads the same way:

- a native SV (kind ``sv`` on a BAM dataset): the SV split's per-molecule classifier (services/sv_endpoint.py
  ``sv_split_payload``; ``/api/sv/split``, the façade's native source, the SV combo), with the policy's tiers and its
  duplicates / QC-fail flags. Without a policy the 3.2.0 per-record rule stays (``classify_allele``: confirmed carriers
  only, records of a read's deletion split apart), so a 3.2.0 request keeps its numbers;
- a native SNP (kind ``snp`` on a BAM dataset): the SNP scan's allele reader (``snp_scan.read_alleles`` over the
  panel's records, primary records only, the scan's default base and mapping quality), as Variants' SNP split and
  combinations read them. Without a policy, 3.2.0's per-record reader (supplementary records decoded) stays;
- a graph insertion whose hit names its graph feature (``stateSpec.carriers``): the graph carrier rule
  (``/api/graph/carriers``; the façade's graph source), prefetched by the async caller (``prefetch_graph``);
- a live-lift difference or an SV on a lifted dataset (kinds ``difference`` / ``sv`` on a ``bam_livelift`` dataset):
  the live-lift difference reads' allele (``/api/lift/difference_reads``; the façade's lifted source, Find's lifted
  cells, Inspect's card), one state per record key. Without a policy, 3.2.0's rule stays (the difference
  inspector's molecule calls over the window's records, which lists a record under both its alignment and its lift
  key);
- everything else (graph path states): the resolver's own rule, which has no evidence tiers (``variant_policy.applies``).

``policy_scope`` sets the policy for one request; ``current_policy`` reads it (None: a 3.2.0 request).

The read settings (Codex round 2): native SNP states read with the SNP scan's filters (``min_bq``, ``min_mapq``, the
uncalled-read rule), native SV states with the SV row's conflict options and the uncalled-read rule, both within the
request's read scope, as ``/api/variants/alleles`` reads them. A Genotype request sets them for its refs
(``request_scope``: its ``params``, ``read_ids`` and ``conflict_options`` win over whatever a ref's hit carries); a hub
request reads them from each hit's stateSpec (``snp_params``, ``conflict_options``: the browser puts the Variants
panel's there, beside the policy). An SV hit's explicit target end (stateSpec ``ref_end``: a replacement's span) is the
split's ``target_end``.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Optional

from services.variant_policy import EvidencePolicy, parse_policy

_POLICY: contextvars.ContextVar = contextvars.ContextVar("variant_policy", default=None)
_GRAPH: contextvars.ContextVar = contextvars.ContextVar("variant_graph_states", default=None)
_REQUEST: contextvars.ContextVar = contextvars.ContextVar("variant_states_request", default=None)
_UNSET = object()

#: the window around a hit the native rules read (the resolver's own pad)
PAD = 100


@contextmanager
def policy_scope(policy):
    """Within this block, variant states follow ``policy`` (an EvidencePolicy, its dict, or None: 3.2.0 rules)."""
    value = policy if (policy is None or isinstance(policy, EvidencePolicy)) else parse_policy(policy)
    token = _POLICY.set(value)
    try:
        yield value
    finally:
        _POLICY.reset(token)


def current_policy() -> Optional[EvidencePolicy]:
    return _POLICY.get()


@contextmanager
def request_scope(*, params=None, read_ids=None, hidden_ids=None, strands=None, conflict_options=_UNSET, view=None):
    """Within this block, native variant states read with these settings whatever a hit carries: ``params`` (the SNP
    scan's filters, as /api/variants/alleles takes them), ``read_ids`` ({dataset: [read names]}: only those reads),
    ``hidden_ids`` ({dataset: [read names]}: hidden with Hide read), ``strands`` ({dataset: 'CT'|'GA'}),
    ``conflict_options`` (the SV row's; passed, even None, it wins over a hit's) and ``view`` ((start, end): the
    request's view, the window Spanning reads only is judged on, Codex audit 63 D-11)."""
    from services.read_strand import normalize_strand
    norm_strands = {k: s for k, v in (strands or {}).items() if (s := normalize_strand(v))}
    value = {"params": dict(params) if isinstance(params, dict) else None,
             "read_ids": {k: frozenset(map(str, v)) for k, v in (read_ids or {}).items() if v is not None},
             "hidden_ids": {k: frozenset(map(str, v)) for k, v in (hidden_ids or {}).items() if v},
             "strands": norm_strands,
             "view": (int(view[0]), int(view[1])) if view else None}
    if conflict_options is not _UNSET:
        value["conflict_options"] = conflict_options
    token = _REQUEST.set(value)
    try:
        yield value
    finally:
        _REQUEST.reset(token)


def _request() -> dict:
    return _REQUEST.get() or {}


def _displayed_view(chrom) -> Optional[tuple]:
    """(start, end) the reads must span with Spanning reads only: the request's own view (Genotype, request_scope),
    else the hub's displayed view (feature_states.states_view: selection, Combinations, Differential, association,
    notebook replay) when it is on this chromosome (chr aliases match); None: not judged (merge audit 63 Codex 321
    r1 #8)."""
    own = _request().get("view")
    if own:
        return own
    from services.feature_states import _VIEW, _same_chrom
    hub = _VIEW.get()
    if hub and _same_chrom(hub.get("chrom"), chrom):
        return int(hub["start"]), int(hub["end"])
    return None


def snp_params_for(spec: dict, policy: EvidencePolicy) -> dict:
    """The SNP scan's parameters native states read with: the request's, else the hit's ``snp_params``, else the
    scan's defaults; duplicates / QC-fail by the policy (as Genotype's alleles engine)."""
    from services.variants_endpoint import scan_params
    raw = _request().get("params")
    if raw is None:
        own = (spec or {}).get("snp_params")
        raw = own if isinstance(own, dict) else {}
    return scan_params(dict(raw, include_duplicates=policy.includeDuplicates, include_qcfail=policy.includeQcFail))


def conflict_options_for(spec: dict):
    """The SV conflict options native SV states read with: the request's, else the hit's."""
    req = _request()
    return req["conflict_options"] if "conflict_options" in req else (spec or {}).get("conflict_options")


def read_scope(dataset_id) -> Optional[frozenset]:
    """The read names a request limits ``dataset_id`` to, or None (every read)."""
    return (_request().get("read_ids") or {}).get(dataset_id)


def hidden_scope(dataset_id) -> Optional[frozenset]:
    """The read names hidden with Hide read for ``dataset_id``, or None."""
    return (_request().get("hidden_ids") or {}).get(dataset_id)


def strand_scope(dataset_id) -> Optional[str]:
    """The DAF strand ('CT'/'GA') for ``dataset_id``, or None."""
    return (_request().get("strands") or {}).get(dataset_id)


def scoped_state(state, dataset_id):
    """``state`` limited to the request's read scope, hidden reads and strand of ``dataset_id``."""
    ids = read_scope(dataset_id)
    hidden = hidden_scope(dataset_id)
    strand = strand_scope(dataset_id)
    if ids is None and not hidden and not strand:
        return state
    from copy import copy
    scoped = copy(state)
    if ids is not None:
        scoped._variant_read_ids = ids
    if hidden:
        scoped._variant_hidden_ids = hidden
    if strand:
        scoped._variant_strand = strand
    return scoped


def hit_policy(spec: dict) -> Optional[EvidencePolicy]:
    """The policy for one hit: the request's, else one its stateSpec carries, else None."""
    current = current_policy()
    if current is not None:
        return current
    raw = (spec or {}).get("policy")
    return parse_policy(raw) if isinstance(raw, dict) else None


def is_native_bam(dataset) -> bool:
    return getattr(dataset, "data_type", None) == "bam"


def native_sv_states(state, dataset_id: str, chrom: str, start: int, end: int, *, t: str, ref: int, length: int,
                     ref_end: Optional[int], policy: EvidencePolicy, conflict_options=None, hide_uncalled=None) -> dict:
    """{read name: '1' carrier, '0' reference, '.' not informative} by the SV split's classifier over [start, end)
    (``conflict_options``: the SV row's conflict rules, as the split and Genotype take them; ``ref_end``: the target's
    end, a deletion's or a replacement's span; ``hide_uncalled``: the uncalled-read rule), within the request's read
    scope."""
    from services import sv_endpoint
    from services.signal_evidence import request_spanning
    # Spanning reads only on the request's view (D-11), as the SNP states judge it (G3 #10); no view, no judgement.
    view = _displayed_view(chrom)
    res = sv_endpoint.sv_split_payload(scoped_state(state, dataset_id), dataset_id=dataset_id, chrom=chrom, start=int(start),
                                       end=int(end), t=t, ref=int(ref), length=int(length), target_end=ref_end,
                                       conflict_options=conflict_options, hide_uncalled=hide_uncalled,
                                       spanning=view if view and request_spanning() else None,
                                       quality_window=view, **policy.sv_kwargs())
    return {name: {0: "1", 1: "0"}.get(a, ".") for name, a in res["assignments"].items()}


def native_snp_states(state, dataset, chrom: str, *, snp_id: str, pos: int, variant_kind: str, alleles, alt,
                      length: int, policy: EvidencePolicy, params: Optional[dict] = None, inserted: Optional[str] = None) -> dict:
    """{read name: '1' alt allele, '0' another called allele, '.' not covered} by the SNP scan's allele reader (primary
    records; the scan's quality thresholds ``params``, from ``snp_params_for``; default: the scan's defaults with the
    policy's duplicates / QC-fail flags), within the request's read scope."""
    from services import snp_scan
    from services.variants_endpoint import _records, dataset_daf_mode, scan_params
    if params is None:
        params = scan_params({"include_duplicates": policy.includeDuplicates, "include_qcfail": policy.includeQcFail})
    pair = [str(a) for a in (alleles or [])]
    if (variant_kind or "snv") == "snv" and not (len(pair) == 2 and all(len(a) == 1 and a in "ACGT" for a in pair)):
        # The allele reader reads one base: a multi-base substitution or a FiberHMM var layer's REF / ALT labels would
        # be guessed from it (audit 63 Codex m1 #9). Refused: the column says why, no read is assigned.
        what = ("a symbolic" if any(not a.isalpha() or a.upper().startswith(("REF", "ALT")) for a in pair) else
                "a multi-base" if any(len(a) > 1 for a in pair) else "this")
        raise ValueError(f"{snp_id}: {what} SNV is not read from aligned reads (only single-base A/C/G/T SNVs and small "
                         "indels are)")
    lo, hi = max(0, int(pos) - 1), int(pos) + max(1, int(length or 1)) + 1
    cand = dict(id=snp_id, pos=int(pos), kind=variant_kind or "snv", alleles=list(alleles or []), length=int(length or 1),
                alt=alt, passes=True, depth=0, ref=None, **({"inserted": inserted} if inserted else {}))
    from services.bam_handles import closing_iter as closing
    scoped = scoped_state(state, getattr(dataset, "id", None))
    # Closed on this thread if the allele reader stops part-way (variants_endpoint._records).
    # The request's read filters (Min footprints, quality) and, with Spanning reads only, the request's view: a read
    # covering only the SNP's few bases is not a read of a view it does not span (Codex audit 63 D-11).
    view = _displayed_view(chrom)
    spans = (lambda r: r.reference_start <= view[0] and (r.reference_end or 0) >= view[1]) \
        if params.get("spanning") and view else (lambda r: True)
    with closing(_records(scoped, dataset, chrom, lo, hi, params["hide_uncalled"], params.get("min_footprints"),
                          params.get("min_fp_quality"),
                          spanning=bool(params.get("spanning") and view),
                          include_duplicates=params["include_duplicates"],
                          include_qcfail=params["include_qcfail"],
                          quality_window=view)) as fetched:
        records = (r for r in fetched if spans(r))
        matrix = snp_scan.read_alleles(records, chrom, lo, hi, [cand],
                                       min_bq=params["min_bq"], min_mapq=params["min_mapq"],
                                       include_duplicates=params["include_duplicates"], include_qcfail=params["include_qcfail"],
                                       daf=dataset_daf_mode(state, dataset, chrom, lo, hi, params),
                                       # (a read whose inserted bases are unknown, as the SNP scan reads it: G5 #21)
                                       unknown_read_bases=params.get("unknown_read_bases"))
    if not len(matrix.names):
        return {}
    letters = snp_scan.allele_letters(matrix, [cand], [0])
    if cand["kind"] == "snv":
        want = alt if alt else (list(alleles or [])[-1:] or [None])[0]
    else:
        want = cand["alleles"][0] if cand["alleles"][0] != "ref" else cand["alleles"][1]
    out = {}
    for name, (a,) in zip(matrix.names, letters):
        # Another allele there ('x': another base at a SNV, another length or another insertion's bases at an indel) is
        # neither allele, so not informative (as the alleles engine reads it; Codex r3: B's +G reads at A's +T are not
        # A's reference reads; audit 63 Codex m1 #9: a C read at an A/G site is not the A allele).
        value = "." if a is None or a == "x" or (cand["kind"] == "snv" and a not in cand["alleles"]) else "1" if a == want else "0"
        prev = out.get(name)
        out[name] = value if prev in (None, value) else "."
    return out


def is_lifted(dataset) -> bool:
    return getattr(dataset, "data_type", None) == "bam_livelift"


LIFT_STATUS = {"carrier": "1", "non_carrier": "0"}


def lifted_states(state, dataset_id: str, chrom: str, pos: int, end: int, policy: EvidencePolicy,
                  item_id: Optional[str] = None) -> dict:
    """{record key: '1' carrier, '0' non-carrier, '.' otherwise} of the live-lift difference at [pos, end) by the
    façade's lifted source (difference_reads; Find's lifted cells and Inspect's card read the same). ``item_id``: the
    selected difference, whose allele a read must carry (Codex audit 63 D-4: two haplotypes' alleles at one place are
    two variants)."""
    from services.lift.cohort import record_key
    from services.variant_carriers import carriers_sync
    # (the displayed view, as the native states: the façade judges Spanning reads only on it; Codex 321 r2 #5)
    view = _displayed_view(chrom)
    hidden = hidden_scope(dataset_id)
    ids = read_scope(dataset_id)
    res = carriers_sync(state, dict(source="lifted", dataset_id=dataset_id, chrom=chrom, pos=int(pos), end=int(max(end, pos)),
                                    include_reads=True, policy=policy.as_dict(), **({"item_id": item_id} if item_id else {}),
                                    **({"view": list(view)} if view else {}),
                                    **({"read_ids": sorted(ids)} if ids is not None else {}),
                                    **({"hidden_read_ids": sorted(hidden)} if hidden else {})))
    out = {}
    for r in res.get("reads") or []:
        key = record_key(r["id"]) or str(r["id"])
        v = LIFT_STATUS.get(r["status"], ".")
        out[key] = v if out.get(key) in (None, v) else "."
    return out


# ── graph insertions (the graph carrier rule, prefetched by the async caller) ─────────────────────────────────────────

# The request-wide fields a pooled hit's stateSpec carries for every dataset (api/features.ts withVariantPolicy).
_SHARED_SPEC_KEYS = ("policy", "conflict_options", "snp_params")


def per_dataset_states(state, source, feature: dict, evaluate):
    """A pooled Find hit whose stateSpec names each dataset's own spec (``byDataset``: the source that gave that
    dataset's displayed count; Codex audit 63 D-7 / m1 #1): each dataset read by its own spec, a SNP call at its anchor
    by the SNP reader (never the SV engine's 10 bp floor), a graph insertion by the graph carrier rule, a lift
    difference by its item. A dataset without a spec, or one its spec cannot be read in, has no states ('.'): never
    an error for the whole request. Returns as ``browser_feature_states``."""
    hit = feature["hub_hit"]
    spec = hit.get("stateSpec") or {}
    by = spec.get("byDataset") if isinstance(spec.get("byDataset"), dict) else {}
    shared = {k: spec[k] for k in _SHARED_SPEC_KEYS if k in spec}
    datasets = [d for d in hit.get("datasets", []) if d in state.datasets]
    out: dict = {}
    errors: list = []
    read = 0
    for ds in datasets:
        sub = by.get(ds)
        if not isinstance(sub, dict) or not sub.get("kind"):
            continue
        own = {**shared, **{k: v for k, v in sub.items() if k not in ("start", "end", "snpId")}}
        start = int(sub["start"]) if sub.get("start") is not None else int(hit["start"])
        end = int(sub["end"]) if sub.get("end") is not None else int(hit["end"])
        sub_hit = dict(hit, stateSpec=own, datasets=[ds], start=start, end=end, anchor=start)
        try:
            got, _d, _l, _s = evaluate(state, source, dict(feature, hub_hit=sub_hit, id=sub.get("snpId") or feature.get("id")))
        except ValueError as exc:
            errors.append(exc)
            continue
        read += 1
        out.update({k: v for k, v in got.items() if k[0] == ds})
    if not datasets:
        raise ValueError("No loaded dataset supplies this browser hit")
    # None could be read: the reason, not silent '.' states (Codex audit 63 G3 #18); one that could keeps the rest.
    if errors and not read:
        raise errors[0]
    return out, datasets, hit.get("label"), (int(hit["start"]), int(hit["end"]))


def graph_specs(hit: dict) -> list:
    """(spec, datasets) of each graph insertion a hit names: its own stateSpec, and a pooled hit's per-dataset ones."""
    spec = (hit or {}).get("stateSpec") or {}
    out = [(spec, list(hit.get("datasets") or []))]
    by = spec.get("byDataset")
    if isinstance(by, dict):
        out += [(s, [ds]) for ds, s in by.items() if isinstance(s, dict)]
    return [(s, d) for s, d in out if s.get("kind") == "graph" and isinstance(s.get("carriers"), dict)
            and s["carriers"].get("feature")]


def graph_key(carriers: dict) -> str:
    import json
    return json.dumps([carriers.get("registration_id"), carriers.get("revisions"), carriers.get("feature")], sort_keys=True,
                      default=str)


@contextmanager
def graph_scope(table: Optional[dict]):
    token = _GRAPH.set(table)
    try:
        yield
    finally:
        _GRAPH.reset(token)


def graph_states(carriers: dict) -> Optional[dict]:
    """{(dataset, read id): '1' / '0' / '.'} of a prefetched graph insertion, or None when it was not prefetched."""
    table = _GRAPH.get()
    if not table:
        return None
    return table.get(graph_key(carriers))


GRAPH_STATUS = {"carrier": "1", "non_carrier": "0"}


async def prefetch_graph(state, hits: list, policy: Optional[EvidencePolicy]) -> dict:
    """The graph carrier states of every hit whose stateSpec names a graph insertion (``carriers``), through the
    carrier façade's graph source (``/api/graph/carriers``'s rule), keyed by ``graph_key``."""
    from services.variant_carriers import carriers as facade
    out = {}
    wanted: dict = {}
    for hit in hits:
        # (a pooled Find hit's per-dataset graph specs too: Codex audit 63 D-7)
        for spec, datasets in graph_specs(hit):
            c = spec["carriers"]
            w = wanted.setdefault(graph_key(c), (c, []))
            w[1].extend(d for d in datasets if d not in w[1])
    for key, (c, datasets) in wanted.items():
        body = dict(source="graph", registration_id=c.get("registration_id"), revisions=c.get("revisions"),
                    feature=c.get("feature"), include_reads=True,
                    **({"datasets": list(datasets)} if datasets else {}),
                    **({"policy": policy.as_dict()} if policy is not None else {}))
        res = await facade(state, body)
        from services.lift.cohort import record_key
        per = {}
        for r in res.get("reads") or []:
            # The resolver's read keys: a lifted record's record key, a native read's name.
            k = (r["dataset_id"], str(record_key(r["id"]) or r.get("read") or r["id"]))
            v = GRAPH_STATUS.get(r["status"], ".")
            per[k] = v if per.get(k) in (None, v) else "."
        out[key] = per
    return out
