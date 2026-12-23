"""``POST /api/variants/find``: the server-side merge of a view's variants by ``variantKey`` (FiberBrowser 3.2.1 Variants;
CONTRACT §3). Variants › Find renders it (V3) and ``find_variants`` wraps it (V7), so the browser and Python share one
merge.

**Sources** in ``[start, end)`` on ``chrom``, per open dataset:

- ``sv``: the SV row's clusters of each native BAM dataset (``/api/variants/svs``, services/variants_endpoint.py), or of
  a bigBed dataset's FiberHMM ``sv`` layer (services/fiberhmm_variant_layers.py), as that route answers for it;
- ``snp``: SNP scans **already cached** for a native BAM dataset (``/api/variants/snps``); this route never starts a scan.
  A dataset with a FiberHMM ``var`` layer answers from the layer (the layer is the call set: nothing to scan; source
  status ``layer``, with the scan key ``/api/variants/snps`` gives);
- ``diff``: each live-lift dataset's assembly differences (``/api/lift/differences``);
- ``graph``: graph insertions of the registered packages whose target binding is on ``chrom`` (``/api/graph/features``).

Records are joined by services/variant_identity.py (``group_variants``); each row is one variant with its key, its
"seen as" sources, its aliases and a cell per dataset.

**Small insertions' bases from the graph.** A graph insertion below ``EXACT_BELOW_BP`` takes its inserted bases from
the package: every carrier path's interior is read (``/api/graph/sequence``'s helper job; reverse-complemented where
the path runs reverse), and only bases all carriers agree on are kept. A lift difference whose ALT bases are unknown
(no source FASTA) takes the graph's bases when the package binds its haplotype (``<sample>#<haplotype>``) to a carrier
path whose interior is exactly the difference's source span: the same assembly bases, so one variant
(``inserted_from: graph`` on its alias). Anything else stays unknown, and ``unknown_insertion`` keeps it apart. One
request reads the bases of at most ``graph_bases_max`` (default ``GRAPH_BASES_MAX``) small graph insertions not yet
resolved, across every package and target in the window; the rest stay unknown for this request and are read by the
next. A resolved insertion keeps its bases whatever the budget, so panning never changes an identity already shown.

**Cells.** ``cells[dataset_id][source]`` is either counts or a status saying why there are none, never a silent drop:

- counts: ``{carriers, n, ...}``. SV rows: the cluster's carriers under the policy (confirmed plus the tiers it
  includes) over the informative reads (``informative``: the cluster's own count, without the added tiers); a native
  dataset whose SV row has no cluster for the variant is counted by the carrier façade (services/variant_carriers.py,
  native rule) at the variant's geometry. SNP rows: the minor allele count over the depth (``maf`` too, and the call's
  ``alleles``, ``alt``, ``ref``, ``variant_kind``, ``length``, ``passes``). Lift differences and graph insertions: the
  façade's carriers over carriers plus non-carriers. Aliases carry what a row's actions need: an SV cluster's ``end``,
  ``uncertainty``, ``ref_len``, ``alt_len``; a difference's ``ref_bp``, ``alt_bp`` and, when explicit, its ``target``. Δ and q are the browser's (findDeltaQ.ts), so only counts are returned;
- statuses: ``not_scanned`` (no cached SNP scan of this view), ``not_called`` (scanned, not a SNP there),
  ``lifted_not_scanned`` (a lifted dataset: SNP scans and SV tiers refuse it, services/lift/capability.py),
  ``not_lifted`` (a native dataset has no assembly differences), ``no_difference`` (the lifted assembly has no
  difference matching this variant), ``no_feature`` (no graph insertion matches), ``not_bound`` (the dataset reads no
  path of the graph), ``no_graph`` (no package covers this view, or the helper is unavailable), ``host_only`` (public
  server, tour tab or remote viewer: live-lift maps and graph packages are the host's), ``too_wide`` (the view is
  wider than the source allows), ``not_counted`` (past ``max_counts``), ``not_applicable`` (not a BAM-backed dataset,
  or a kind the source has no rule for), ``error`` (with ``message``).

**Request**: ``{chrom, start, end, datasets?, kinds?, policy?, conflict_options?, min_len?, snp_params?, snp_failing?, match?,
max_counts?, graph?: {registration_id}}``. ``snp_failing``: also the cached scan's calls that fail a filter (off by default).
``conflict_options``: the SV clip-conflict options (View › SVs: Advanced; ``services/sv_conflicts.py``), beside the policy
(its shape is fixed): the SV rows' clusters and every native count classify with them, as the SV row and the lens do.

A dataset on a reference of its own (``services/panel_genomes.py``) is read with that reference, whether or not the
request names it (``panel_genome``): its cached scans are keyed by it. Graph packages bind the main reference, so a
pool of datasets all on references of their own has no graph source (``not_applicable``). Defaults: every open dataset, every kind, the shared policy's defaults, the SV row's minimum
length (``normalize_min_sv_len``), the SNP tab's default parameters (to find the cached scan), the identity layer's
match options (``sv_floor_bp`` = ``min_len``: smaller variants are matched exactly), ``max_counts`` = 40 count computations, every registered package.
"""
from __future__ import annotations

import json
from typing import Optional

from services.variant_identity import (EXACT_BELOW_BP, from_graph_feature, from_lift_difference, from_snp, from_sv_cluster,
                                       group_variants, normalize_match_options, canonical_chrom)
from services.variant_policy import EvidencePolicy, parse_policy

FIND_KINDS = ("snps", "indels", "svs", "insertions", "differences", "bubbles")
MAX_COUNTS_DEFAULT = 40
GRAPH_MAX_BP = 50_000


class _NotApplicable(Exception):
    """A source this dataset has no data for (a layer dataset without the layer)."""


class FindError(ValueError):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


GRAPH_BASES_MAX = 200     # unresolved small graph insertions whose bases one request reads (all targets together)
_GRAPH_BASES: dict = {}     # (registration, revisions, feature id) -> (bases or None, carriage)
_COMPLEMENT = str.maketrans("ACGTN", "TGCAN")


def clear_graph_bases_cache() -> None:
    _GRAPH_BASES.clear()


async def _path_sequence(reg, binding: str, start: int, end: int) -> Optional[str]:
    """A path's bases over ``[start, end)`` (the helper's sequence job, as ``/api/graph/sequence``), or None."""
    import uuid
    from services.graph_panel import service
    rid = f"seq-{uuid.uuid4().hex[:12]}"
    frame = await service.pool().submit(reg, "sequence", {"binding": binding, "interval": {"start": start, "end": end}},
                                        request_id=rid, panel_id=rid, generation=0)
    body = frame.get("result") if isinstance(frame, dict) else None
    res = body.get("result") if isinstance(body, dict) else None
    if not isinstance(res, dict) or not res.get("complete"):
        return None
    seq = "".join(str(p.get("sequence") or "") for p in res.get("pieces") or [])
    return seq if len(seq) == end - start else None


async def with_graph_bases(reg, feats: list, fetch=None, budget=GRAPH_BASES_MAX) -> None:
    """Give each small graph insertion of ``feats`` its bases (``inserted``) and its carriage (each carrier path's
    binding, ``<sample>#<haplotype>`` and interior), when every carrier path reads the same bases.

    Only a settled answer is remembered (Codex audit 63 D-20): the bases, or a deterministic no (a carrier path without
    an interior, paths that disagree). A failed or incomplete fetch is not: the next request tries again. ``budget``
    (default GRAPH_BASES_MAX) bounds the features fetched per request: an int, or ``{"left": n}`` shared by every
    call of one request (its targets and packages together, Codex audit 63 G5 #21); a feature already resolved keeps
    its bases whatever the budget, so panning never changes an identity already shown."""
    fetch = fetch or _path_sequence
    small = [f for f in feats if 0 < int(f.get("bp") or 0) < EXACT_BELOW_BP and f.get("carrier_paths")]
    if len(_GRAPH_BASES) > 20_000:
        _GRAPH_BASES.clear()
    rev = json.dumps(getattr(reg, "revisions", None), sort_keys=True, default=str)
    shared = budget if isinstance(budget, dict) else {"left": max(0, int(budget))}
    for f in small:
        key = (getattr(reg, "id", None), rev, f.get("id"))
        if key not in _GRAPH_BASES:
            if shared["left"] <= 0:
                continue
            shared["left"] -= 1
            seqs, carriage, settled = set(), [], True
            for path in f["carrier_paths"]:
                p = (f.get("paths") or {}).get(path) or {}
                if p.get("status") != "carrier" or not p.get("interior"):
                    seqs = set()
                    break
                a, b = int(p["interior"][0]), int(p["interior"][1])
                try:
                    seq = await fetch(reg, path, a, b)
                except Exception:
                    seq = None
                if not seq:
                    # transient (an error, an incomplete reply): not remembered, tried again next time
                    seqs, settled = set(), False
                    break
                seq = seq.upper()
                seqs.add(seq.translate(_COMPLEMENT)[::-1] if p.get("reverse") else seq)
                bp = (reg.binding(path) or {}).get("path") or {}
                # (the path's orientation against the target: a lift of that contig must agree, audit 63 Codex m1 #15)
                carriage.append({"binding": path, "hap": f"{bp['sample']}#{bp.get('haplotype')}" if bp.get("sample") else None,
                                 "contig": bp.get("contig"), "interior": [a, b], "reverse": bool(p.get("reverse"))})
            if not settled:
                continue
            _GRAPH_BASES[key] = (next(iter(seqs)), carriage) if len(seqs) == 1 else (None, [])
        seq, carriage = _GRAPH_BASES[key]
        if seq:
            f["inserted"], f["carriage"] = seq, carriage


def bases_from_graph(records: list, bound: Optional[dict] = None) -> None:
    """A small lift-difference insertion of unknown bases takes a graph insertion's bases when the lifted dataset is
    proven to read the carrier path (``bound``: ``{(dataset id, registration id): {binding key: source contig}}``, the
    graph-to-lift binding graph_panel/reads.py verifies by source name, size and fragments) and that path's interior
    is the difference's own source span on that contig (same target boundary and length). Every graph insertion that
    fits must agree on the bases; else they stay unknown (Codex audit 63 D-2: never another source contig's path, nor
    the first of two that disagree)."""
    graph = [r for r in records if r.get("source") == "graph" and r.get("inserted") and r.get("carriage")]
    if not graph:
        return
    for r in records:
        if (r.get("source") != "diff" or r.get("inserted") or r.get("kind") != "ins"
                or int(r.get("length") or 0) >= EXACT_BELOW_BP):
            continue
        item = r.get("item") or {}
        src, hap = item.get("src") or {}, item.get("hap")
        if not hap or src.get("start") is None or src.get("end") is None or not src.get("contig"):
            continue
        span = [int(src["start"]), int(src["end"])]
        # The lift's own orientation of its source contig (lift/differences.py reads ALT on '-' reverse-complemented):
        # a graph path read the other way round is not the same bases in target orientation (Codex m1 #15).
        strand = item.get("strand")
        if strand not in ("+", "-"):
            continue
        found = set()
        for g in graph:
            paths = (bound or {}).get((r.get("dataset"), (g.get("alias") or {}).get("registration_id"))) or {}
            if (canonical_chrom(g["chrom"]) == canonical_chrom(r["chrom"]) and int(g["start"]) == int(r["start"])
                    and int(g["length"]) == int(r["length"])
                    and any(c.get("hap") == hap and c.get("interior") == span and c.get("binding") in paths
                            and paths[c["binding"]] == src["contig"] and isinstance(c.get("reverse"), bool)
                            and c["reverse"] == (strand == "-") for c in g["carriage"])):
                found.add(g["inserted"])
        if len(found) == 1:
            r["inserted"] = next(iter(found))
            r["alias"] = dict(r.get("alias") or {}, inserted_from="graph")


def bound_paths(state, records: list, regs: dict) -> dict:
    """``{(dataset id, registration id): {binding key: source contig}}`` for each lifted dataset with a small insertion
    of unknown bases, by the verified graph-to-lift binding (graph_panel/reads.py ``_lifted_paths``); a dataset whose
    binding cannot be verified binds nothing."""
    from services.graph_panel.reads import _lifted_paths
    want = {r.get("dataset") for r in records if r.get("source") == "diff" and r.get("kind") == "ins"
            and not r.get("inserted") and int(r.get("length") or 0) < EXACT_BELOW_BP}
    out = {}
    for ds_id in want:
        ds = (getattr(state, "datasets", {}) or {}).get(ds_id)
        if ds is None:
            continue
        for reg_id, reg in regs.items():
            try:
                out[(ds_id, reg_id)] = _lifted_paths(ds, reg)[0]
            except Exception:   # noqa: BLE001 - an unverifiable binding binds nothing
                out[(ds_id, reg_id)] = {}
    return out


def _status(code: str, message: Optional[str] = None) -> dict:
    return {"status": code, **({"message": message} if message else {})}


def find_kinds(row: dict) -> list[str]:
    kind, length, seen = row["kind"], row["length"], set(row["seen_as"])
    out = []
    if kind in ("snv", "mnv"):
        out.append("snps")
    elif kind in ("ins", "del") and length < EXACT_BELOW_BP:
        out.append("indels")
    elif kind in ("ins", "del", "rep", "inv", "cpx"):
        out.append("svs")
    if kind == "ins":
        out.append("insertions")
    if "diff" in seen:
        out.append("differences")
    if "graph" in seen:
        out.append("bubbles")
    return out


def _parse(body: dict) -> dict:
    if not isinstance(body, dict):
        raise FindError("body must be a JSON object")
    chrom = str(body.get("chrom") or "")
    if not chrom:
        raise FindError("missing chrom")
    try:
        start, end = int(body.get("start")), int(body.get("end"))
    except (TypeError, ValueError):
        raise FindError("start and end must be integers") from None
    start = max(0, start)
    if end <= start:
        raise FindError("end must be after start")
    kinds = body.get("kinds") or ["all"]
    if isinstance(kinds, str):
        kinds = [kinds]
    if not isinstance(kinds, list) or not all(k in FIND_KINDS + ("all",) for k in kinds):
        raise FindError(f"kinds must list any of: all, {', '.join(FIND_KINDS)}")
    kinds = list(FIND_KINDS) if "all" in kinds else kinds
    datasets = body.get("datasets")
    if datasets is not None and (not isinstance(datasets, list) or not all(isinstance(d, str) for d in datasets)):
        raise FindError("datasets must list dataset ids")
    max_counts = body.get("max_counts", MAX_COUNTS_DEFAULT)
    if not isinstance(max_counts, int) or isinstance(max_counts, bool) or not 0 <= max_counts <= 1000:
        raise FindError("max_counts must be an integer in 0-1000")
    # How many unresolved small graph insertions' bases one request reads (all targets together; audit 63 D-26 / G5 #21).
    graph_bases_max = body.get("graph_bases_max", GRAPH_BASES_MAX)
    if not isinstance(graph_bases_max, int) or isinstance(graph_bases_max, bool) or not 0 <= graph_bases_max <= 10_000:
        raise FindError("graph_bases_max must be an integer in 0-10000")
    from services.sv_events import normalize_min_sv_len
    min_len = normalize_min_sv_len(body.get("min_len"))
    raw_match = body.get("match")
    if raw_match is not None and not isinstance(raw_match, dict):
        raise FindError("match must be an object of match options")
    try:
        policy = parse_policy(body.get("policy"))
        # Below the SV row's minimum length a variant is matched exactly (its position, length and alleles); the SV
        # row's own observations (min_len and up) keep the geometric rules. An explicit match.sv_floor_bp wins.
        match = normalize_match_options({"sv_floor_bp": min_len, **(raw_match or {})})
    except ValueError as exc:
        raise FindError(str(exc)) from None
    conflict_options = body.get("conflict_options")
    if conflict_options is not None and not isinstance(conflict_options, dict):
        raise FindError("conflict_options must be an object (the SV clip-conflict options)")
    # Each dataset's displayed reads (its panel's subset; [] an empty one): its SV rows and the SNP scan Find reads are
    # that subset's (Codex audit 63 G4 #5).
    read_ids = body.get("read_ids")
    if read_ids is not None and (not isinstance(read_ids, dict) or not all(
            isinstance(v, list) and all(isinstance(x, str) for x in v) for v in read_ids.values())):
        raise FindError("read_ids must map datasets to read names")
    # ... and the reads hidden with Hide read: never counted, listed or scanned (Codex audit 63 G5 #1).
    hidden_reads = body.get("hidden_reads")
    if hidden_reads is not None and (not isinstance(hidden_reads, dict) or not all(
            isinstance(v, list) and all(isinstance(x, str) for x in v) for v in hidden_reads.values())):
        raise FindError("hidden_reads must map datasets to read names")
    # ... and each dataset's displayed view when the region is a search window (Inspect's padded lookup): Spanning reads
    # only is judged on it, never on the padding ([start, end]; null: no displayed view, not judged; G5 #14).
    views = body.get("views")
    if views is not None and (not isinstance(views, dict) or not all(
            v is None or (isinstance(v, list) and len(v) == 2 and all(isinstance(x, (int, float)) for x in v)) for v in views.values())):
        raise FindError("views must map datasets to [start, end] or null")
    # ... and each dataset's DAF strand when its panel shows one ({dataset: 'CT' | 'GA'}; 3.1.4 merge Codex #5).
    strands = body.get("strands")
    if strands is not None and (not isinstance(strands, dict) or not all(v in ("CT", "GA", None) for v in strands.values())):
        raise FindError("strands must map datasets to CT or GA")
    return dict(chrom=chrom, read_ids=read_ids or {}, hidden_reads=hidden_reads or {}, views=views, strands=strands or {},
                start=start, end=end, kinds=kinds, datasets=datasets, policy=policy, match=match,
                conflict_options=conflict_options,
                max_counts=max_counts, min_len=min_len, graph_bases_max=graph_bases_max,
                snp_params=body.get("snp_params") if isinstance(body.get("snp_params"), dict) else {},
                snp_failing=bool(body.get("snp_failing", False)),
                hide_uncalled=body.get("hide_uncalled"), graph=body.get("graph") if isinstance(body.get("graph"), dict) else {})


def _sv_cell(c: dict, policy: EvidencePolicy) -> dict:
    extra = {"putative": policy.includePutative, "conflicting": policy.includeConflicting, "ambiguous": policy.includeAmbiguous}
    added = sum(int(c.get(t) or 0) for t, on in extra.items() if on)
    return {"carriers": int(c["confirmed"]) + added, "n": int(c["informative"]) + added, "informative": int(c["informative"]),
            "tiers": {t: int(c.get(t) or 0) for t in ("confirmed", "putative", "conflicting", "ambiguous")},
            "from": "sv_cluster"}


def _snp_peek(state, dataset_id, chrom, start, end, params_body: dict, hide_uncalled, failing: bool = False):
    """The cached scan of exactly this view (or a cached view containing it) with these parameters, or None. Calls that
    fail a filter (one strand, not DAF-safe) are left out unless ``failing`` (Find's Show failing)."""
    from services import variants_endpoint as ve
    body = dict(params_body, dataset_id=dataset_id, chrom=chrom, start=start, end=end)
    if hide_uncalled is not None:
        body["hide_uncalled"] = hide_uncalled
    params = ve.scan_params(body)
    # The dataset's own reference, as /api/variants/snps scanned it (a panel on another assembly): the cache key holds
    # the reference's identity.
    state = ve._scoped_state(state, body)
    entry = ve.peek_entry(state, dataset_id, chrom, start, end, params)
    if entry is None:
        return None
    called = ve._called(entry, params)
    return [s for s in called["snps"] if start <= int(s["pos"]) < end and (failing or s.get("passes", True))], \
        ve.scan_key(dataset_id, chrom, entry["key"][2], entry["key"][3], params, entry["key"])


def _layer_snps(state, dataset, chrom, start, end, params_body: dict, hide_uncalled, failing: bool = False):
    """A FiberHMM ``var`` layer's calls in view (``/api/variants/snps`` answers a layer dataset from it), with its scan
    key; calls failing a filter are left out unless ``failing``."""
    from services import fiberhmm_variant_layers as fvl
    body = dict(params_body, dataset_id=dataset.id, chrom=chrom, start=start, end=end)
    if hide_uncalled is not None:
        body["hide_uncalled"] = hide_uncalled
    scan = fvl.snps_payload(state, dataset, body)
    return [s for s in scan["snps"] if start <= int(s["pos"]) < end and (failing or s.get("passes", True))], scan["scan_key"]


def _with_cluster(rec: dict, c: dict, policy: EvidencePolicy) -> dict:
    """An SV row record with its cell, its alias carrying what the row's actions need (the lens target's uncertainty,
    the Difference inspector's end and allele sizes)."""
    extra = {k: c[k] for k in ("end", "uncertainty", "ref_len", "alt_len") if c.get(k) is not None}
    return dict(rec, alias=dict(rec["alias"], **extra), cell=_sv_cell(c, policy))


def _snp_detail(s: dict) -> dict:
    """A SNP cell's alleles (Find's label, and the per-read state Δ / q reads) and whether it passes every filter."""
    return {"alleles": list(s.get("alleles") or []), "alt": s.get("alt"), "ref": s.get("ref"),
            "variant_kind": s.get("kind") or "snv", "length": int(s.get("length") or 0), "passes": bool(s.get("passes", True))}


async def find(state, body: dict) -> dict:
    import asyncio
    from services.lift.capability import is_lifted
    from services import variant_carriers as vc
    from services import fiberhmm_variant_layers as fvl
    from services.panel_genomes import dataset_genome
    CarrierFacadeError, host_only_refusal = vc.CarrierFacadeError, vc.host_only_refusal
    q = _parse(body)
    conflict = q["conflict_options"]
    chrom, start, end, policy = q["chrom"], q["start"], q["end"], q["policy"]
    order = list(getattr(state, "dataset_order", None) or list((getattr(state, "datasets", {}) or {}).keys()))
    wanted = q["datasets"] if q["datasets"] is not None else order
    datasets = {}
    for ds_id in wanted:
        ds = (getattr(state, "datasets", {}) or {}).get(ds_id)
        if ds is None:
            raise FindError(f"dataset {ds_id!r} is not loaded", 404)
        # FiberHMM var / sv layers answer the SNP and SV requests of their dataset (a bigBed sample: no BAM), as the
        # 3.2.0 SNPs and SVs tabs read them: such a dataset is pooled as an aligned one.
        layers = [name for name in fvl.VARIANT_LAYER_TYPES if fvl.has_layer(ds, name)]
        kind = "lifted" if is_lifted(ds) else "native" if getattr(ds, "data_type", None) == "bam" or layers else "other"
        datasets[ds_id] = {"dataset_id": ds_id, "label": getattr(ds, "label", None) or ds_id, "kind": kind, "sources": {},
                           **({"layers": layers} if layers else {})}
    records = []
    hide = q["hide_uncalled"]

    # SV rows and cached SNP scans (native BAMs)
    def native_sources(ds_id):
        from services.variants_endpoint import VariantsRequestError, svs_payload
        info, out = datasets[ds_id], []
        layers = info.get("layers") or []
        is_bam = getattr(state.datasets[ds_id], "data_type", None) == "bam"
        body_sv = {"dataset_id": ds_id, "chrom": chrom, "start": start, "end": end, "min_len": q["min_len"],
                   "include_duplicates": policy.includeDuplicates, "include_qcfail": policy.includeQcFail}
        rid = q["read_ids"].get(ds_id)
        if rid is not None:
            body_sv["read_ids"] = rid
        hid = q["hidden_reads"].get(ds_id)
        if hid:
            body_sv["hidden_read_ids"] = hid
        strand = q["strands"].get(ds_id)
        if strand:
            body_sv["strand"] = strand
        # (each dataset's displayed view, when the region is a search window: Inspect's padded lookup; G5 #14)
        if q.get("views") is not None:
            body_sv["view"] = q["views"].get(ds_id)
        snp_body = dict(q["snp_params"], **({"read_ids": rid} if rid is not None else {}),
                        **({"hidden_read_ids": hid} if hid else {}), **({"strand": strand} if strand else {}))
        if hide is not None:
            body_sv["hide_uncalled"] = hide
        if conflict is not None:
            body_sv["conflict_options"] = conflict
        try:
            if not is_bam and fvl.SV_LAYER not in layers:
                raise _NotApplicable("this dataset has no FiberHMM sv layer (SVs read a BAM or that layer)")
            sv = svs_payload(state, body_sv)
            info["sources"]["sv"] = {"status": "computed", "n_reads": sv.get("n_reads")}
            out += [_with_cluster(from_sv_cluster(c, chrom, ds_id), c, policy) for c in sv["clusters"]]
        except _NotApplicable as exc:
            info["sources"]["sv"] = _status("not_applicable", str(exc))
        except VariantsRequestError as exc:
            info["sources"]["sv"] = _status("too_wide" if exc.status == 413 else "error", str(exc))
        except Exception as exc:   # a budget refusal (ResourceResult) or another source failure: the cell says so
            info["sources"]["sv"] = _status("error", f"{type(exc).__name__}: {exc}")
        layer_snps = fvl.VAR_LAYER in layers
        try:
            if layer_snps:
                peek = _layer_snps(state, state.datasets[ds_id], chrom, start, end, snp_body, hide, q["snp_failing"])
            elif not is_bam:
                peek, info["sources"]["snp"] = None, _status("not_applicable", "this dataset has no FiberHMM var layer (SNPs read a BAM or that layer)")
            else:
                peek = _snp_peek(state, ds_id, chrom, start, end, snp_body, hide, q["snp_failing"])
        except (VariantsRequestError, fvl.VariantLayerError) as exc:
            peek, info["sources"]["snp"] = None, _status("too_wide" if exc.status == 413 else "error", str(exc))
        if "snp" not in info["sources"]:
            if peek is None:
                info["sources"]["snp"] = _status("not_scanned")
            else:
                snps, key = peek
                info["sources"]["snp"] = {"status": "layer" if layer_snps else "cached", "scan_key": key}
                out += [dict(from_snp(s, chrom, ds_id, key), cell={"carriers": int(s["minor"]), "n": int(s["depth"]),
                                                                   "maf": s["maf"], "from": "snp_scan", **_snp_detail(s)})
                        for s in snps]
        info["sources"]["diff"] = _status("not_lifted")
        return out

    def lifted_sources(ds_id):
        from services.lift.differences import differences_for_region
        info, out = datasets[ds_id], []
        info["sources"]["sv"] = _status("lifted_not_scanned")
        info["sources"]["snp"] = _status("lifted_not_scanned")
        refusal = host_only_refusal("lifted")
        if refusal:
            info["sources"]["diff"] = _status("host_only", refusal)
            return out
        ds = state.datasets[ds_id]
        if chrom not in ds.live_lift.handle.map.targets:
            info["sources"]["diff"] = _status("not_applicable", "chromosome not in this dataset's lift map")
            return out
        try:
            payload = differences_for_region(state, ds, chrom, start, end)
        except Exception as exc:
            info["sources"]["diff"] = _status("error", f"{type(exc).__name__}: {exc}")
            return out
        if payload.get("mode") == "bins":
            info["sources"]["diff"] = _status("too_wide", "the view shows binned differences; zoom in for items")
        else:
            info["sources"]["diff"] = {"status": "computed", "lift_key": payload.get("lift_key")}
        for item in payload.get("items") or []:
            if start <= int(item["t_start"]) <= end:
                rec = from_lift_difference(item, chrom, ds_id, payload.get("lift_key"))
                # (What Find labels and Δ / q need: the alleles' sizes and the difference's explicit target, if any.)
                rec["alias"] = dict(rec["alias"], ref_bp=int(item.get("ref_bp") or 0), alt_bp=int(item.get("alt_bp") or 0),
                                    **({"target": item["target"]} if isinstance(item.get("target"), dict) else {}))
                out.append(dict(rec, item=item))
        return out

    for ds_id, info in datasets.items():
        if info["kind"] == "native":
            records += await asyncio.to_thread(native_sources, ds_id)
        elif info["kind"] == "lifted":
            records += await asyncio.to_thread(lifted_sources, ds_id)
        else:
            info["sources"] = {s: _status("not_applicable") for s in ("sv", "snp", "diff")}

    # graph insertions (graph packages bind the main reference: none for a pool all on references of their own)
    if datasets and all(dataset_genome(state, ds_id) for ds_id in datasets):
        graph = {"status": _status("not_applicable", "these datasets are on a reference of their own; graph packages bind the main reference"),
                 "records": []}
    else:
        graph = await _graph_records(state, q, chrom, start, end)
    records += graph["records"]
    if graph.get("regs"):
        bases_from_graph(records, await asyncio.to_thread(bound_paths, state, records, graph["regs"]))

    rows = []
    for g in group_variants(records, q["match"]):
        seen = sorted({r["source"] for r in g["records"]}, key=["sv", "snp", "diff", "graph"].index)
        row = {k: g[k] for k in ("variantKey", "kind", "chrom", "start", "end", "length", "matched")}
        row["seen_as"] = seen
        row["aliases"] = [dict({"source": r["source"], "id": r.get("id"), "dataset": r.get("dataset")}, **(r.get("alias") or {}))
                          for r in g["records"]]
        row["findKinds"] = find_kinds(row)
        row["_records"] = g["records"]
        rows.append(row)
    rows = [r for r in rows if set(r["findKinds"]) & set(q["kinds"])]

    budget = {"left": q["max_counts"]}

    async def count(req) -> dict:
        if budget["left"] <= 0:
            return _status("not_counted", f"over max_counts ({q['max_counts']})")
        budget["left"] -= 1
        try:
            extra = {"hide_uncalled": hide} if hide is not None else {}
            if conflict is not None and req.get("source") == "native":
                extra["conflict_options"] = conflict
            # Every count reads the displayed cohort, as the discovery and scans do (G5 #1): one dataset's lists, or a
            # graph count's per-dataset maps.
            if req.get("dataset_id") is not None:
                ds = req["dataset_id"]
                if ds in q["read_ids"]:
                    extra["read_ids"] = q["read_ids"][ds]
                if q["hidden_reads"].get(ds):
                    extra["hidden_read_ids"] = q["hidden_reads"][ds]
                if q["strands"].get(ds) and req.get("source") == "native":
                    extra["strand"] = q["strands"][ds]
                # (its displayed view: Find's region itself, or the one the request names, G5 #14)
                view = q["views"].get(ds) if q.get("views") is not None else [q["start"], q["end"]]
                # (lifted carriers too: their Spanning rule reads it, merge audit 63 Codex 321 r2 #5)
                if view is not None and req.get("source") in ("native", "lifted"):
                    extra["view"] = view
            else:
                if q["read_ids"]:
                    extra["read_ids"] = q["read_ids"]
                if q["hidden_reads"]:
                    extra["hidden_reads"] = q["hidden_reads"]
            return await vc.carriers(state, dict(req, policy=policy.as_dict(), include_reads=False, **extra))
        except CarrierFacadeError as exc:
            return _status("host_only" if exc.status == 403 else "too_wide" if exc.status == 413 else "error", str(exc))

    def counted(res: dict, ds_id: str, src: str) -> dict:
        if "status" in res:
            return res
        d = next((x for x in res["datasets"] if x["dataset_id"] == ds_id), None)
        if d is None:
            return _status("not_bound" if src == "graph" else "not_applicable")
        c = d["counts"]
        return {"carriers": c["carrier"], "n": c["carrier"] + c["non_carrier"], "counts": c, "tiers": d["tiers"],
                "from": f"carriers:{res['source']}", **({"capped": True} if d.get("capped") else {})}

    for row in rows:
        recs = row.pop("_records")
        cells = {ds_id: {} for ds_id in datasets}
        geometry = next((r for r in recs if r["source"] in ("sv", "diff", "graph") and r["kind"] in ("ins", "del")), None)
        for ds_id, info in datasets.items():
            cell = cells[ds_id]
            mine = [r for r in recs if r.get("dataset") == ds_id]
            if info["kind"] == "native":
                sv = next((r for r in mine if r["source"] == "sv"), None)
                if sv is not None:
                    cell["sv"] = sv["cell"]
                elif info["sources"].get("sv", {}).get("status") != "computed":
                    cell["sv"] = info["sources"].get("sv")
                elif geometry is not None and row["length"] >= q["min_len"]:
                    t = "I" if geometry["kind"] == "ins" else "D"
                    # (a replacement classified an insertion keeps its replaced span too: Codex audit 63 G3 #17)
                    # (the shaped alias holds an insertion-classified replacement's replaced end: the record itself is
                    # zero-width at the insertion point, Codex audit 63 G4 #10)
                    a_end = (geometry.get("alias") or {}).get("end")
                    g_end = int(a_end) if t == "I" and a_end is not None and int(a_end) > int(geometry["start"]) else int(geometry["end"])
                    ref_end = g_end if t == "D" or g_end > int(geometry["start"]) else None
                    spec = {"t": t, "ref": int(geometry["start"]), "len": max(1, int(geometry["length"])),
                            **({"ref_end": int(ref_end)} if ref_end is not None else {})}
                    res = await count({"source": "native", "dataset_id": ds_id, "chrom": chrom, "start": start, "end": end,
                                       **spec})
                    # The cell names the carrier rule it was counted by (Codex audit 63 G3 #4): its per-read states
                    # are read by the same rule (this dataset has no cluster of its own to name it).
                    cell["sv"] = dict(counted(res, ds_id, "sv"), observed=False, spec=spec) if "status" not in res else res
                if row["kind"] in ("snv", "mnv") or "snp" in row["seen_as"]:
                    snp = next((r for r in mine if r["source"] == "snp"), None)
                    status = info["sources"].get("snp", {}).get("status")
                    cell["snp"] = snp["cell"] if snp else _status("not_called") if status in ("cached", "layer") else info["sources"].get("snp")
                if "diff" in row["seen_as"]:
                    cell["diff"] = _status("not_lifted")
            elif info["kind"] == "lifted":
                if "sv" in row["seen_as"] or row["kind"] in ("ins", "del") and row["length"] >= q["min_len"]:
                    cell["sv"] = _status("lifted_not_scanned")
                if "snp" in row["seen_as"]:
                    cell["snp"] = _status("lifted_not_scanned")
                diffs = [r for r in mine if r["source"] == "diff"]
                dstatus = info["sources"].get("diff", {})
                if dstatus.get("status") != "computed":
                    cell["diff"] = dstatus
                elif not diffs:
                    cell["diff"] = _status("no_difference")
                else:
                    item = diffs[0]["item"]
                    spec = {"item_id": item["id"], "pos": int(item["t_start"]), "end": int(item["t_end"])}
                    res = await count({"source": "lifted", "dataset_id": ds_id, "chrom": chrom, **spec})
                    # (the item and its own target span: a matched item at another boundary is read there, G3 #5)
                    cell["diff"] = (dict(counted(res, ds_id, "diff"), haps=[r.get("hap") for r in diffs], spec=spec)
                                    if "status" not in res else res)
            else:
                cell["all"] = _status("not_applicable")
            # graph
            if graph["status"]["status"] != "computed":
                if row["kind"] == "ins":
                    cell["graph"] = graph["status"]
            elif "graph" in row["seen_as"]:
                cell["graph"] = {"pending": True}
            elif row["kind"] == "ins":
                cell["graph"] = _status("no_feature")
        if "graph" in row["seen_as"] and graph["status"]["status"] == "computed":
            g = next(r for r in recs if r["source"] == "graph")
            res = await count({"source": "graph", "registration_id": g["alias"]["registration_id"],
                               "revisions": g["alias"]["revisions"], "feature": g["id"]})
            for ds_id in datasets:
                cells[ds_id]["graph"] = counted(res, ds_id, "graph") if "status" not in res else res
                if "status" not in res and "status" not in cells[ds_id]["graph"]:
                    cells[ds_id]["graph"]["zygosity"] = res["variant"].get("zygosity")
        row["cells"] = cells
    kind_counts = {k: sum(k in r["findKinds"] for r in rows) for k in FIND_KINDS}
    return {"region": {"chrom": chrom, "start": start, "end": end}, "policy": policy.as_dict(), "match": q["match"],
            "conflict_options": conflict,
            "kinds": q["kinds"], "kind_counts": kind_counts, "datasets": list(datasets.values()),
            "graph": graph["status"], "rows": rows, "max_counts": q["max_counts"],
            "counted": q["max_counts"] - budget["left"]}


async def _graph_records(state, q: dict, chrom: str, start: int, end: int) -> dict:
    """Graph insertions of every registered package (or the one named) whose target binding is on ``chrom``."""
    from services.variant_carriers import host_only_refusal
    refusal = host_only_refusal("graph")
    if refusal:
        return {"status": _status("host_only", refusal), "records": []}
    from services.graph_panel import carriers as gcar
    from services.graph_panel import service
    try:
        # As the graph routes: the helper first (it registers the configured packages), then the registry.
        status = await service.ensure_ready()
        regs = service.registry().list()
    except Exception as exc:
        return {"status": _status("no_graph", f"graph packages unavailable: {exc}"), "records": []}
    want = q["graph"].get("registration_id")
    regs = [r for r in regs if not want or r.get("id") == want]
    if not regs:
        return {"status": _status("no_graph", "no graph package is registered"), "records": []}
    if not status.available:
        return {"status": _status("no_graph", "the graph helper is unavailable"), "records": []}
    if end - start > GRAPH_MAX_BP:
        return {"status": _status("too_wide", f"graph insertions are listed in windows of up to {GRAPH_MAX_BP:,} bp"),
                "records": []}
    records, used, errors, bound_regs = [], [], [], {}
    # (one budget for the request: every package and target together, G5 #21)
    bases_budget = {"left": max(0, int(q.get("graph_bases_max", GRAPH_BASES_MAX)))}
    for pub in regs:
        try:
            reg = service.registry().get(pub["id"])
            service.registry().check_unchanged(reg)
        except Exception as exc:
            errors.append(f"{pub.get('id')}: {exc}")
            continue
        targets = sorted({m.get("target") for m in reg.maps if m.get("target")})
        for target in targets:
            contig = (reg.binding(target) or {}).get("path", {}).get("contig")
            if not contig or canonical_chrom(contig) != canonical_chrom(chrom):
                continue
            try:
                feats = await gcar.list_features(reg, target, start, end, 0)
            except gcar.CarrierError as exc:
                errors.append(f"{target}: {exc}")
                continue
            used.append({"registration_id": reg.id, "target": target})
            bound_regs[reg.id] = reg
            try:
                await with_graph_bases(reg, feats, budget=bases_budget)
            except Exception:   # (bases are a refinement: without them a small insertion stays its own row)
                pass
            for f in feats:
                rec = from_graph_feature(f, chrom)
                if f.get("inserted"):
                    rec.update(inserted=f["inserted"], carriage=f["carriage"])
                rec["alias"] = dict(rec["alias"], registration_id=reg.id, revisions=reg.revisions)
                rec["zygosity"] = f.get("zygosity")
                records.append(rec)
    if not used:
        return {"status": _status("no_graph" if not errors else "error", "; ".join(errors) or "no package covers this view"),
                "records": []}
    return {"status": {"status": "computed", "packages": used, **({"errors": errors} if errors else {})}, "records": records,
            "regs": bound_regs}
