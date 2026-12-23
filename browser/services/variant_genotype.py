"""Genotype groups: ``POST /api/variants/genotype`` (FiberBrowser 3.2.1 Variants, V5; design §2.4).

One engine for every way the reads are grouped or split by genotype (Variants › Genotype, the SV row's Group / Split,
the toolbar feature chip, the lens's "Group by this insertion", the graph Carriers submenu, the Difference inspector's
split by carrier):

- SNP and native SV refs on a native BAM dataset: ``/api/variants/alleles`` (services/variants_endpoint.py), the engine
  of 3.2.0's SNP split, Combinations and SV combo, unchanged. It reads SNP alleles from the SNP scan's matrix and SV
  genotypes from the SV split's classifier, under the shared evidence policy;
- any other mix (lift differences, graph insertions and bubbles, SVs on a lifted dataset, a SNP with a graph
  insertion, ...): the hub's per-read states (services/hub/provider_states.py ``browser_feature_states``), extended
  with the policy (services/variant_states.py), joined per read on the record key (a native read's name, a lifted
  record's ``lift-record:v1`` key: the key graph clustering uses), then grouped by the same pattern rule
  (``snp_scan.genotype_groups``).

Both answer per dataset: every dataset of the pool is evaluated with the same refs, and a dataset a source cannot read
says why (``notes``), never a silent drop. Both read with the request's SNP filters (``params``), read scope
(``read_ids``) and SV conflict options, and an SV ref's explicit ``end`` (a replacement's span) is its target end in
both (services/variant_states.py ``request_scope``).

One column order (Codex round 2): the selected SNPs by position, then the other refs in selection order (the alleles
engine's own order), for the response's ``columns`` and every dataset's; each dataset's groups are lined up to it
before the pooled ``table`` joins them on (column ids, alleles): each group's ``join_key``.

Request::

  {chrom, start, end, datasets?: [id], refs: [{kind: 'snp'|'sv'|'difference'|'graph', id, label?, dataset_id?,
   snp?: {id, pos, kind, alleles, alt, length}, sv?: {t, ref, len, end?}, hit?: <browser hub hit>}],
   source?: 'selected'|'informative'|'hp'|'haplotype', partial?: false, min_fraction?: 0.02, min_reads?: 3,
   auto_phase?: true, policy?: EvidencePolicy, params?: {SNP scan filters}, read_ids?: {dataset: [names]},
   conflict_options?, include_reads?: true}

Response::

  {source, policy, columns: [{id, name, kind}], datasets: [{dataset_id, engine, groups, assignments?, n_reads,
   covering, placed?, distinct, threshold, phase, tags, sv_evidence_levels?, notes}], table: [{key, label, kind,
   alleles, counts: {dataset: n}, shares: {dataset: share}}], notes}
"""
from __future__ import annotations

import asyncio
from typing import Optional

from services.variant_policy import parse_policy

SOURCES = ("selected", "informative", "hp", "haplotype")
REF_KINDS = ("snp", "sv", "difference", "graph")
MAX_REFS = 8
MAX_SV_LIKE = 4          # SVs, differences and graph variants in one grouping (the SV combo's limit)
MAX_DATASETS = 16


class GenotypeError(ValueError):
    def __init__(self, message: str, status: int = 422, code: str = "invalid_request"):
        super().__init__(message)
        self.status, self.code = status, code


def _policy(raw):
    """The request's evidence policy; a malformed one is a validation error (422), not a server error."""
    try:
        return parse_policy(raw)
    except ValueError as exc:
        raise GenotypeError(str(exc)) from None


def _int(v, name, lo=None, hi=None):
    if isinstance(v, bool):
        raise GenotypeError(f"{name} must be an integer")
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise GenotypeError(f"{name} must be an integer") from None
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def _float(v, default, lo, hi):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, f))


def parse_refs(raw) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise GenotypeError("refs must be a list")
    if len(raw) > MAX_REFS:
        raise GenotypeError(f"{len(raw)} variants: group by {MAX_REFS} or fewer", 413)
    out = []
    for r in raw:
        if not isinstance(r, dict) or r.get("kind") not in REF_KINDS:
            raise GenotypeError(f"each ref needs kind ({', '.join(REF_KINDS)})")
        ref = dict(kind=r["kind"], id=str(r.get("id") or ""), label=str(r.get("label") or "")[:60],
                   dataset_id=r.get("dataset_id") or None)
        if r.get("chrom"):
            ref["chrom"] = str(r["chrom"])     # checked against the request's (Codex audit 63 m1 #4)
        if r["kind"] == "snp":
            ref["snp"] = canonical_snp(r)
        if r["kind"] == "sv":
            sv = r.get("sv") if isinstance(r.get("sv"), dict) else None
            if sv is None or sv.get("t") not in ("D", "I"):
                raise GenotypeError("an SV ref needs sv: {t, ref, len}")
            ref["sv"] = dict(t=sv["t"], ref=_int(sv.get("ref"), "sv.ref"), len=_int(sv.get("len"), "sv.len"),
                             end=_int(sv["end"], "sv.end") if sv.get("end") is not None else None)
            if ref["sv"]["len"] <= 0:
                raise GenotypeError("an SV's len must be positive")
        hit = r.get("hit")
        if hit is not None:
            if not isinstance(hit, dict) or not isinstance(hit.get("stateSpec"), dict):
                raise GenotypeError("a ref's hit must be a browser hub hit with a stateSpec")
            _refuse_small_legacy_find_sv(hit)
            ref["hit"] = hit
        elif r["kind"] in ("difference", "graph"):
            raise GenotypeError(f"a {r['kind']} ref needs its hub hit (hit) for per-read states")
        out.append(ref)
    if sum(1 for r in out if r["kind"] != "snp") > MAX_SV_LIKE:
        raise GenotypeError(f"combine {MAX_SV_LIKE} or fewer SVs, differences and graph variants", 413)
    return out


def canonical_snp(r: dict) -> dict:
    """A SNP ref's call by the one id decoder (variant_identity.parse_snp_id), whatever the client sent beside it:
    a malformed id is a 422 (Codex audit 63 D-27), metadata that contradicts the id is a 422, and an indel's ``alt``,
    ``kind``, ``length`` and bases come from the id (Codex audit 63 D-10: an insertion-major id ``+1/ref`` sent with
    ``alt: 'ref'`` read every insertion read as the reference)."""
    from services.variant_identity import parse_snp_id
    snp = r.get("snp") if isinstance(r.get("snp"), dict) else {}
    sid = str(snp.get("id") or r.get("snp_id") or "")
    if not sid:
        raise GenotypeError("a SNP ref needs its SNP id (snp.id)")
    try:
        p = parse_snp_id(sid)
    except ValueError as exc:
        raise GenotypeError(str(exc)) from None
    if snp.get("kind") not in (None, "", p["kind"]):
        raise GenotypeError(f"SNP {sid!r}: kind {snp.get('kind')!r} is not its id's ({p['kind']})")
    if snp.get("pos") is not None:
        try:
            pos = int(snp["pos"])
        except (TypeError, ValueError):
            raise GenotypeError(f"SNP {sid!r}: pos must be an integer") from None
        if pos != p["pos"]:
            raise GenotypeError(f"SNP {sid!r}: pos {pos} is not its id's ({p['pos']})")
    if p["kind"] != "snv" and snp.get("length") not in (None, "", 0):
        try:
            length = int(snp["length"])
        except (TypeError, ValueError):
            raise GenotypeError(f"SNP {sid!r}: length must be an integer") from None
        if length != p["length"]:
            raise GenotypeError(f"SNP {sid!r}: length {snp['length']} is not its id's ({p['length']})")
    alleles = p["alleles"]
    if p["kind"] == "snv":
        given = snp.get("alleles")
        if isinstance(given, list) and len(given) == 2 and sorted(map(str, given)) == sorted(alleles):
            alleles = [str(a) for a in given]
        alt = snp.get("alt") if snp.get("alt") in alleles else alleles[1]
    else:
        alt = p["alt"]
    out = dict(id=sid, pos=p["pos"], kind=p["kind"], alleles=list(alleles), alt=alt, length=p["length"])
    # A small insertion's bases (its id's, else the ref's): each read's insertion is compared by them (Codex r3).
    seq = p["inserted"]
    if seq is None and p["kind"] == "ins" and snp.get("inserted"):
        from services.snp_scan import candidate_inserted
        seq = candidate_inserted(dict(out, inserted=snp.get("inserted")))
        if not seq:
            raise GenotypeError(f"SNP {sid!r}: inserted bases {snp['inserted']!r} are not {p['length']} base(s)")
        if seq:
            # A 3.2.0 id sent with its bases: the id that names them, so every engine reads only reads carrying these
            # bases (a native alleles request forwards the id alone; audit 63 Codex m1 #8).
            out["id"] = f"{sid}:{seq}"
            out["legacy_id"] = sid
    elif seq is not None and snp.get("inserted") and str(snp["inserted"]).strip().upper() != seq:
        raise GenotypeError(f"SNP {sid!r}: inserted bases {snp['inserted']!r} are not its id's ({seq})")
    if seq:
        out["inserted"] = seq
    return out


def canonical_refs(refs: list) -> list:
    """The one column order: the SNPs by position (and kind), then the other refs in selection order (the alleles
    engine's own order: /api/variants/alleles sorts its SNP columns so and appends its SVs)."""
    snps = [r for r in refs if r["kind"] == "snp"]
    rest = [r for r in refs if r["kind"] != "snp"]

    def where(r):
        s = r["snp"]
        return (int(s["pos"]), str(s.get("kind") or ""))
    return sorted(snps, key=where) + rest


def _sv_name(sv: dict) -> str:
    return f"{'INS' if sv['t'] == 'I' else 'DEL'} {sv['len']:,} bp"


def _column(ref: dict) -> dict:
    if ref["kind"] == "snp":
        pos = ref["snp"]["pos"]
        seq = ref["snp"].get("inserted")
        # (+T and +G at one anchor: two columns, named apart; an insertion between its anchor and the next base, as
        # Find names it, 100^101: Codex audit 63 G5 #23)
        at = f"{int(pos) + 1:,}^{int(pos) + 2:,}" if ref["snp"].get("kind") == "ins" else f"{int(pos) + 1:,}"
        return dict(id=ref["snp"]["id"], name=at + (f" +{seq}" if seq else ""), kind="snv")
    if ref["kind"] == "sv":
        sv = ref["sv"]
        return dict(id=f"{sv['t']}:{sv['ref']}:{sv['len']}", name=(ref["label"] or _sv_name(sv))[:40], kind="sv")
    return dict(id=ref["id"] or (ref.get("hit") or {}).get("hitId") or ref["kind"], name=(ref["label"] or ref["kind"])[:40],
                kind="sv")


def _snp_spec(ref: dict) -> dict:
    """A parsed SNP ref's call (``canonical_snp``: already checked against its id)."""
    s = ref["snp"]
    return dict(id=s["id"], pos=int(s["pos"]), kind=s["kind"], alleles=list(s["alleles"]), alt=s["alt"],
                length=int(s["length"]), **({"inserted": s["inserted"]} if s.get("inserted") else {}))


def _refuse_small_legacy_find_sv(hit: dict) -> None:
    """A 3.2.1 Find hit saved before each dataset had its own spec, of an insertion below the SV rule's floor: refused
    as the hub refuses it (provider_states), never read by the SV engine with every carrier as reference (Codex audit
    63 G4 #9)."""
    spec = hit.get("stateSpec") or {}
    if hit.get("setId") != "browser:variants-find" or spec.get("kind") != "sv" or isinstance(spec.get("byDataset"), dict):
        return
    from services.sv_events import SV_EVIDENCE_FLOOR
    if int(spec.get("length") or 0) < SV_EVIDENCE_FLOOR:
        raise GenotypeError(f"This saved Find row ({spec.get('length')} bp) is below the SV rule's {SV_EVIDENCE_FLOOR} bp "
                            "floor: tick it again in Variants › Find to read each dataset by its own call")


def ref_for_dataset(ref: dict, dataset_id: str) -> dict:
    """A SNP or SV ref of a pooled Find row (its ``hit`` names each dataset's spec, ``stateSpec.byDataset``) as this
    dataset reads it (Codex audit 63 G3 #3): a SNP call → that SNP ref, a cluster (or the rule Find counted it by) →
    that SV ref, a lift item or graph insertion → the hit (per-read states). Its column (id, label) stays the row's.
    A ref without a pooled hit, or a dataset the hit names no spec for, keeps the ref's own rule."""
    hit = ref.get("hit")
    if ref["kind"] not in ("snp", "sv") or not isinstance(hit, dict):
        return ref
    by = (hit.get("stateSpec") or {}).get("byDataset")
    sub = by.get(dataset_id) if isinstance(by, dict) else None
    own = {k: v for k, v in ref.items() if k != "hit"}
    if not isinstance(sub, dict):
        return own
    keep = dict(kind=None, id=ref["id"], label=ref["label"], dataset_id=ref.get("dataset_id"),
                **({"chrom": ref["chrom"]} if ref.get("chrom") else {}))
    if sub.get("kind") == "snp" and sub.get("snpId"):
        snp = {"id": sub["snpId"], **({"alleles": sub["alleles"]} if sub.get("alleles") else {}),
               **({"inserted": sub["inserted"]} if sub.get("inserted") else {})}
        if sub.get("variantKind") == "snv" and sub.get("alt") is not None:
            snp["alt"] = sub["alt"]
        return dict(keep, kind="snp", snp=canonical_snp({"snp": snp}))
    if sub.get("kind") == "sv" and sub.get("t") in ("I", "D") and sub.get("length") and sub.get("start") is not None:
        return dict(keep, kind="sv", sv=dict(t=sub["t"], ref=int(sub["start"]), len=int(sub["length"]),
                                             end=int(sub["ref_end"]) if sub.get("ref_end") is not None else None))
    if sub.get("kind") in ("difference", "graph"):
        return ref
    return own


def _hit_for(ref: dict, dataset_id: str, chrom: str) -> dict:
    """The browser hub hit whose per-read states the resolver answers for ``ref`` in one dataset."""
    if ref.get("hit"):
        return dict(ref["hit"], datasets=[dataset_id])
    if ref["kind"] == "sv":
        sv = ref["sv"]
        end = sv["ref"] if sv["t"] == "I" else (sv["end"] if sv.get("end") is not None else sv["ref"] + sv["len"])
        # An explicit end (a replacement's span) is the target's end for an insertion too (stateSpec ref_end).
        spec = dict(kind="sv", t=sv["t"], length=sv["len"], **({"ref_end": sv["end"]} if sv.get("end") is not None else {}))
        return dict(setId="browser:sv", hitId=f"sv:{chrom}:{sv['t']}:{sv['ref']}:{sv['len']}", typeId="var.sv", chrom=chrom,
                    start=sv["ref"], end=end, anchor=sv["ref"], stateSpec=spec, datasets=[dataset_id])
    s = _snp_spec(ref)
    return dict(setId=f"browser:snp:{dataset_id}:genotype", hitId=f"snp:{dataset_id}:{chrom}:{s['id']}", typeId="var.snp",
                chrom=chrom, start=s["pos"], end=s["pos"] + (s["length"] if s["kind"] == "del" else 1), anchor=s["pos"],
                stateSpec=dict(kind="snp", alleles=s["alleles"], alt=s["alt"], variantKind=s["kind"], length=s["length"],
                               **({"inserted": s["inserted"]} if s.get("inserted") else {})),
                datasets=[dataset_id])


def _alleles_body(body: dict, dataset_id: str, refs: list, policy, source: str) -> dict:
    """The /api/variants/alleles request 3.2.0's buttons sent for these refs (one dataset)."""
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    out = dict(params, dataset_id=dataset_id, chrom=body["chrom"], start=body["start"], end=body["end"],
               include_putative=policy.includePutative, include_ambiguous=policy.includeAmbiguous,
               include_conflicting=policy.includeConflicting, include_duplicates=policy.includeDuplicates,
               include_qcfail=policy.includeQcFail,
               partial=bool(body.get("partial", False)), min_fraction=_float(body.get("min_fraction"), 0.02, 0.0, 0.5),
               min_reads=_int(body.get("min_reads", 3), "min_reads", 1, 1_000_000),
               auto_phase=bool(body.get("auto_phase", True)))
    if body.get("conflict_options") is not None:
        out["conflict_options"] = body["conflict_options"]
    ids = (body.get("read_ids") or {}).get(dataset_id) if isinstance(body.get("read_ids"), dict) else None
    if ids is not None:
        out["read_ids"] = ids
    hidden = _hidden_of(body, dataset_id)
    if hidden:
        out["hidden_read_ids"] = sorted(hidden)
    # The dataset's DAF strand when its panel shows one (``strands``: {dataset: 'CT' | 'GA'}; 3.1.4 merge Codex #5).
    strand = (body.get("strands") or {}).get(dataset_id) if isinstance(body.get("strands"), dict) else None
    if strand:
        out["strand"] = strand
    if source == "hp":
        out.update(source="hp")
        return out
    if source == "informative":
        out.update(source="snps", snps="informative", as_combination=True)
        return out
    snps = [r["snp"]["id"] for r in refs if r["kind"] == "snp"]
    svs = [dict(t=r["sv"]["t"], ref=r["sv"]["ref"], len=r["sv"]["len"], name=_column(r)["name"],
                **({"end": r["sv"]["end"]} if r["sv"].get("end") is not None else {})) for r in refs if r["kind"] == "sv"]
    out.update(source="snps", snps=snps, as_combination=len(refs) > 1 or bool(svs))
    if svs:
        out["svs"] = svs
    return out


def _hidden_of(body: dict, dataset_id: str) -> frozenset:
    """The reads of ``dataset_id`` hidden with Hide read (``hidden_reads``: {dataset: [read ids]}): never grouped, so a
    hidden read never decides whether a group reaches Min reads (Codex audit 63 G4 #3)."""
    hidden = body.get("hidden_reads")
    if hidden is None:
        return frozenset()
    if not isinstance(hidden, dict):
        raise GenotypeError("hidden_reads must map datasets to read names")
    ids = hidden.get(dataset_id)
    if ids is None:
        return frozenset()
    if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
        raise GenotypeError("hidden_reads must list read names per dataset")
    return frozenset(ids)


def _cohort(body: dict, dataset_id: str):
    """The dataset's displayed reads in a Genotype request (services/read_cohort.Cohort)."""
    from services.read_cohort import cohort_of
    _hidden_of(body, dataset_id)              # (its messages for a malformed value)
    try:
        return cohort_of({"read_ids": body.get("read_ids") if isinstance(body.get("read_ids"), dict) else None,
                          "hidden_reads": body.get("hidden_reads")}, dataset_id)
    except ValueError as exc:
        raise GenotypeError(str(exc).replace("read_ids must list read names", "read_ids must list read names per dataset")) from None


def _is_hidden(key: str, hidden: frozenset) -> bool:
    return bool(hidden) and (key in hidden or _read_name(key) in hidden)


def _read_name(key: str) -> str:
    """A states key's read name: a native read's name, a lifted record key's QNAME."""
    from services.lift.cohort import _RECORD_PREFIX
    import json
    k = str(key)
    if k.startswith(_RECORD_PREFIX):
        try:
            parts = json.loads(k[len(_RECORD_PREFIX):])
            return str(parts[1])
        except (ValueError, IndexError, TypeError):
            return k
    return k


def _states_groups(state, body: dict, dataset_id: str, refs: list, policy) -> dict:
    """Genotype groups of one dataset from the resolver's per-read states, joined per read key. The request's SNP
    filters, read scope and SV conflict options apply as the alleles engine applies them (variant_states.request_scope:
    they win over whatever a ref's hit carries)."""
    from services import snp_scan
    from services.hub.provider_states import browser_feature_states
    from services.variant_states import policy_scope, request_scope
    chrom = body["chrom"]
    columns = [_column(r) for r in refs]
    per_ref, notes = [], []
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    read_ids = body.get("read_ids") if isinstance(body.get("read_ids"), dict) else {}
    ids = read_ids.get(dataset_id)
    if ids is not None and (not isinstance(ids, list) or not all(isinstance(x, str) for x in ids)):
        raise GenotypeError("read_ids must list read names per dataset")
    hidden_map = body.get("hidden_reads") if isinstance(body.get("hidden_reads"), dict) else {}
    hidden_ds = hidden_map.get(dataset_id)
    strands_map = body.get("strands") if isinstance(body.get("strands"), dict) else {}
    strand_ds = strands_map.get(dataset_id)
    cohort = _cohort(body, dataset_id)
    keep = cohort.keeps
    with policy_scope(policy), request_scope(params=params, read_ids={dataset_id: ids} if ids is not None else None,
                                             hidden_ids={dataset_id: hidden_ds} if hidden_ds else None,
                                             strands={dataset_id: strand_ds} if strand_ds else None,
                                             conflict_options=body.get("conflict_options"),
                                             view=(int(body["start"]), int(body["end"]))):
        for ref in refs:
            hit = _hit_for(ref, dataset_id, chrom)
            try:
                states, _ds, _label, _span = browser_feature_states(state, hit["setId"], dict(hub_hit=hit, id=hit["hitId"]))
            except ValueError as exc:
                notes.append(f"{columns[len(per_ref)]['name']}: {exc}")
                states = {}
            letters = {}
            if ref["kind"] == "snp":
                s = _snp_spec(ref)
                other = next((a for a in s["alleles"] if a != s["alt"]), s["alleles"][0] if s["alleles"] else "ref")
                table = {"1": s["alt"], "0": other}
            else:
                table = {"1": "+", "0": "-"}
            for (ds, key), v in states.items():
                if ds == dataset_id and keep(key):
                    letters[key] = table.get(v)
            per_ref.append(letters)
    names = list(dict.fromkeys(k for letters in per_ref for k in letters))
    rows = [[letters.get(n) for letters in per_ref] for n in names]
    result = snp_scan.genotype_groups(names, rows, columns, partial=bool(body.get("partial", False)),
                                      min_fraction=_float(body.get("min_fraction"), 0.02, 0.0, 0.5),
                                      min_reads=_int(body.get("min_reads", 3), "min_reads", 1, 1_000_000))
    result["columns"] = columns
    result["notes"] = notes
    return result


def _haplotype_groups(state, body: dict, dataset_id: str, policy=None) -> dict:
    """A lifted dataset's reads by the haplotype they are lifted from (the live-lift header's "Group by haplotype")."""
    from contextlib import nullcontext
    from services.hub.provider_states import record_states
    from services.lift.cohort import using_lift_cohort
    from services.read_quality_filters import active_quality_filters, quality_filters_require_full_projection
    from services.signal_evidence import read_policy_for_request, request_spanning
    # (Spanning reads only, workspace quality filters, and policy duplicate / QC-fail flags as the read track's)
    strands = body.get("strands") if isinstance(body.get("strands"), dict) else {}
    strand = strands.get(dataset_id)
    need_layers = quality_filters_require_full_projection(active_quality_filters(state))
    chrom = state.translate_chrom(body["chrom"]) if callable(getattr(state, "translate_chrom", None)) else body["chrom"]
    ctx = read_policy_for_request(policy.includeDuplicates, policy.includeQcFail) if policy is not None else nullcontext()
    with ctx, using_lift_cohort("display", None, strand):
        reads = state.build_working_set(
            dataset_id, chrom, int(body["start"]), int(body["end"]),
            spanning=request_spanning(),
            include_methylation=bool(strand),
            include_layers=need_layers,
            include_layer_qualities=need_layers,
        ).reads
    # The request's read scope (a panel's subset; [] an empty one) and Hide read, by one identity-aware rule with every
    # other engine (services/read_cohort.py: id, QNAME, lifted QNAME, analysis id, record key; G3 #9, G5 #7).
    cohort = _cohort(body, dataset_id)
    if not cohort.everything:
        reads = [r for r in reads if cohort.keeps_row(r)]
    states = record_states(reads, lambda r: str((r.get("live_lift") or {}).get("hap_label") or (r.get("live_lift") or {}).get("hap") or "."))
    labels = sorted({v for v in states.values() if v != "."})
    gid = {v: i for i, v in enumerate(labels)}
    ni = len(labels)
    assignments, sizes = {}, {}
    for k, v in states.items():
        g = gid.get(v, ni)
        assignments[k] = g
        sizes[g] = sizes.get(g, 0) + 1
    groups = [dict(id=g, key=f"hap:{v}", label=v, alleles=[v], count=sizes.get(g, 0), kind="combo") for v, g in gid.items()]
    groups.append(dict(id=ni, key="not-informative", label="Not informative", alleles=[], count=sizes.get(ni, 0),
                       kind="not-informative"))
    return dict(groups=groups, assignments=assignments, n_reads=len(states), covering=len(states) - sizes.get(ni, 0),
                distinct=len(labels), threshold=0, phase=None, tags=None, snps=[])


def _dataset_kind(state, dataset_id: str) -> Optional[str]:
    ds = (getattr(state, "datasets", {}) or {}).get(dataset_id)
    if ds is None:
        return None
    from services import fiberhmm_variant_layers as fvl
    t = getattr(ds, "data_type", None)
    if t == "bam_livelift":
        return "lifted"
    if t == "bam" or fvl.has_layer(ds, fvl.VAR_LAYER) or fvl.has_layer(ds, fvl.SV_LAYER):
        return "native"
    return None


def group_key(group: dict, column_ids=None) -> str:
    """A group's identity across datasets: its alleles at its columns (``<column ids>=<alleles>``; alleles alone for
    groups without columns: HP tags, haplotypes), or its bin. The engine stamps it on each group (``join_key``)."""
    if group.get("join_key"):
        return str(group["join_key"])
    if group.get("kind") == "combo":
        alleles = "|".join("?" if a is None else str(a) for a in (group.get("alleles") or [])) or str(group.get("key") or group.get("label"))
        return f"{','.join(map(str, column_ids))}={alleles}" if column_ids else alleles
    return str(group.get("kind"))


def column_ids(entry: dict) -> list:
    """The ids of a dataset's columns, in its groups' allele order (``columns``, else its SNPs then SVs)."""
    if entry.get("columns"):
        return [str(c["id"]) for c in entry["columns"]]
    return [str(x) for x in (entry.get("snps") or [])] + [str(x) for x in (entry.get("svs") or [])]


def _token(col: dict, a) -> str:
    """snp_scan.genotype_groups' label token."""
    if col.get("kind") == "sv":
        return f"{col['name']}{'+' if a == '+' else snp_scan_minus() if a == '-' else '?'}"
    return f"{col['name']} {a if a else '?'}"


def snp_scan_minus() -> str:
    from services.snp_scan import MINUS
    return MINUS


def _roles(ref: dict) -> Optional[tuple]:
    """A column's vocabulary: ("sv", "+", "-") for an SV; ("indel", event allele, other) for an insertion / deletion
    SNP call (its event allele is the SV's +); None for a substitution (its alleles are bases, matched as bases)."""
    if ref["kind"] == "sv":
        return ("sv", "+", "-")
    if ref["kind"] == "snp" and ref.get("snp", {}).get("alleles"):
        s = _snp_spec(ref)
        if s["kind"] in ("ins", "del"):
            return ("indel", s["alt"], next((a for a in s["alleles"] if a != s["alt"]), None))
    return None


def _to_parent_columns(entry: dict, local: list, parent: list, local_roles: Optional[list] = None,
                       parent_roles: Optional[list] = None, parent_columns: Optional[list] = None) -> None:
    """A dataset's columns named by the pooled row's identity, not its own geometry (Codex audit 63 G4 #8): a merged
    insertion read as I:103:298 in B is the row's I:100:300 column, so one carrier group joins A and B. Only across
    vocabularies are alleles translated (B's SV + is the row's insertion call's event allele, its - the other);
    bases are bases in every dataset (A/G and G/A calls are one SNV with no allele renamed, G5 #9)."""
    local, parent = [str(x) for x in local], [str(x) for x in parent]
    if len(set(local)) != len(local) or len(set(parent)) != len(parent):
        return
    rename = {a: b for a, b in zip(local, parent) if a != b}
    have = column_ids(entry)
    if local_roles and parent_roles and have and sorted(have) == sorted(local):
        tr = {}
        for lid, lr, pr in zip(local, local_roles, parent_roles):
            if lr and pr and lr[0] != pr[0]:
                tr[lid] = {lr[1]: pr[1], **({lr[2]: pr[2]} if lr[2] is not None and pr[2] is not None else {})}
        if tr:
            cols = {lid: c for lid, c in zip(local, parent_columns or [])}
            for g in entry.get("groups") or []:
                alleles = g.get("alleles") or []
                if g.get("kind") != "combo" or len(alleles) != len(have):
                    continue
                g["alleles"] = [tr.get(cid, {}).get(a, a) if a is not None else None for cid, a in zip(have, alleles)]
                g["key"] = "-".join("?" if a is None else str(a) for a in g["alleles"])
                if all(cid in cols for cid in have):
                    g["label"] = " \u00b7 ".join(_token(cols[cid], a) for cid, a in zip(have, g["alleles"]))
    if not rename:
        return
    if entry.get("columns"):
        entry["columns"] = [dict(c, id=rename.get(str(c["id"]), c["id"])) for c in entry["columns"]]
    for k in ("snps", "svs"):
        if isinstance(entry.get(k), list):
            entry[k] = [rename.get(str(x), x) if isinstance(x, str) else x for x in entry[k]]
    for g in entry.get("groups") or []:
        g.pop("join_key", None)


def align_columns(entry: dict, columns: list) -> dict:
    """One dataset's groups in the request's column order (``columns``): each combination's alleles (and its key and
    label) reordered when the dataset's engine listed the columns in another order; then every group's ``join_key``."""
    have = column_ids(entry)
    want = [str(c["id"]) for c in columns]
    if want and have and have != want and sorted(have) == sorted(want):
        perm = [have.index(c) for c in want]
        for g in entry.get("groups") or []:
            alleles = g.get("alleles") or []
            if g.get("kind") != "combo" or len(alleles) != len(have):
                continue
            g["alleles"] = [alleles[k] for k in perm]
            g["key"] = "-".join("?" if a is None else str(a) for a in g["alleles"])
            g["label"] = " \u00b7 ".join(_token(c, a) for c, a in zip(columns, g["alleles"]))
        have = want
    if columns and have == want:
        entry["columns"] = [dict(c) for c in columns]
    for g in entry.get("groups") or []:
        g.pop("join_key", None)
        g["join_key"] = group_key(g, have)
    return entry


def _table(per: list) -> list:
    rows, order = {}, []
    for d in per:
        total = sum(g["count"] for g in d.get("groups", []))
        ids = column_ids(d)
        for g in d.get("groups", []):
            k = group_key(g, ids)
            if k not in rows:
                label = g["label"]
                if g.get("kind") == "combo" and " (" in label and "carriers)" in label:
                    label = label.split(" (")[0]   # the per-dataset evidence suffix
                rows[k] = dict(key=k, label=label, kind=g["kind"], alleles=g.get("alleles") or [], counts={}, shares={})
                order.append(k)
            rows[k]["counts"][d["dataset_id"]] = rows[k]["counts"].get(d["dataset_id"], 0) + g["count"]
        for k in order:
            if d["dataset_id"] in rows[k]["counts"]:
                rows[k]["shares"][d["dataset_id"]] = (rows[k]["counts"][d["dataset_id"]] / total) if total else None
    kind_rank = {"combo": 0, "other": 1, "not-informative": 2}
    out = [rows[k] for k in order]
    out.sort(key=lambda r: (kind_rank.get(r["kind"], 3), -sum(r["counts"].values())))
    return out


def _dataset_view_body(body: dict, ds: str, *, quality_view_sensitive: bool = False) -> dict:
    """With Spanning reads only or a read-dropping workspace quality filter, and a per-dataset ``views``
    ({dataset: [start, end]}, Compare's), the dataset's groups are read on its own panel view, where its
    reads are displayed (merge audit 63 Codex 321 r3 #7; 3.2.1 Variants filter parity); else the request's one view."""
    from services.signal_evidence import request_spanning
    views = body.get("views")
    v = views.get(ds) if isinstance(views, dict) else None
    if not (request_spanning() or quality_view_sensitive) or not isinstance(v, (list, tuple)) or len(v) != 2:
        return body
    lo, hi = int(v[0]), int(v[1])
    return dict(body, start=lo, end=hi) if hi > lo else body


def _dataset_judgement(body: dict, ds: str):
    """With a per-dataset ``views`` map, a dataset it gives no view (not displayed on this chromosome) is not judged
    for Spanning, as Compare's measurement leaves it (Codex 321 r4 #3); otherwise the request's own rule."""
    from contextlib import nullcontext
    from services.signal_evidence import no_spanning_judgement
    views = body.get("views")
    if isinstance(views, dict) and not isinstance(views.get(ds), (list, tuple)):
        return no_spanning_judgement()
    return nullcontext()


def genotype_sync(state, body: dict, graph_table: Optional[dict] = None) -> dict:
    from services.variant_states import graph_scope
    from services.variants_endpoint import VariantsRequestError, alleles_payload
    if not isinstance(body, dict):
        raise GenotypeError("the request must be an object")
    for k in ("chrom", "start", "end"):
        if body.get(k) is None:
            raise GenotypeError(f"missing {k}")
    body = dict(body, start=_int(body["start"], "start", 0), end=_int(body["end"], "end", 0))
    if body["end"] <= body["start"]:
        raise GenotypeError("empty region")
    source = str(body.get("source") or "selected")
    if source not in SOURCES:
        raise GenotypeError(f"source must be one of {', '.join(SOURCES)}")
    policy = _policy(body.get("policy"))
    refs = canonical_refs(parse_refs(body.get("refs")))
    if source == "selected" and not refs:
        raise GenotypeError("select variants first (refs)")
    # A variant of another chromosome is never read at this request's coordinates (Codex audit 63 m1 #4).
    from services.variant_identity import canonical_chrom
    off = sorted({r["chrom"] for r in refs if r.get("chrom") and canonical_chrom(r["chrom"]) != canonical_chrom(body["chrom"])})
    if off:
        raise GenotypeError(f"the selected variants on {', '.join(off)} are not on this request's {body['chrom']}: "
                            "group variants of the region's chromosome")
    datasets = body.get("datasets")
    if datasets is None:
        datasets = list(dict.fromkeys([r["dataset_id"] for r in refs if r.get("dataset_id")]
                                      + [d for r in refs for d in ((r.get("hit") or {}).get("datasets") or [])]))
    if not isinstance(datasets, list) or not all(isinstance(d, str) for d in datasets):
        raise GenotypeError("datasets must list dataset ids")
    if len(datasets) > MAX_DATASETS:
        raise GenotypeError(f"{len(datasets)} datasets: at most {MAX_DATASETS}", 413)
    if not datasets:
        raise GenotypeError("no dataset to group: open a BAM")
    include_reads = bool(body.get("include_reads", True))
    from services.read_quality_filters import active_quality_filters, quality_filters_require_full_projection
    q_drops = quality_filters_require_full_projection(active_quality_filters(state))
    per, notes = [], []
    with graph_scope(graph_table):
        for ds in datasets:
            kind = _dataset_kind(state, ds)
            entry = dict(dataset_id=ds, notes=[])
            if kind is None:
                entry.update(engine=None, groups=[], n_reads=0, covering=0, distinct=0, threshold=0, phase=None)
                entry["notes"].append("not a BAM dataset: no reads to group")
                per.append(entry)
                continue
            if kind == "lifted":
                from services.variant_carriers import host_only_refusal
                why = host_only_refusal("lifted")
                if why:
                    entry.update(engine=None, groups=[], n_reads=0, covering=0, distinct=0, threshold=0, phase=None, code="host_only")
                    entry["notes"].append(why)
                    per.append(entry)
                    continue
            # Each dataset's own rule for a pooled Find row (Codex audit 63 G3 #3): its SNP call, its cluster, its lift
            # item or the graph carrier rule, as Find counted it there.
            refs_ds = [ref_for_dataset(r, ds) for r in refs]
            body_ds = _dataset_view_body(body, ds, quality_view_sensitive=q_drops)
            native_rule = all(r["kind"] in ("snp", "sv") and not r.get("hit") for r in refs_ds)
            try:
                with _dataset_judgement(body, ds):
                    if source == "haplotype":
                        if kind != "lifted":
                            raise GenotypeError("Haplotype groups come from a lifted dataset's haplotypes; for a native BAM use HP tag", 409, "not_lifted")
                        res, engine = _haplotype_groups(state, body_ds, ds, policy=policy), "haplotype"
                    elif source in ("informative", "hp") or (native_rule and kind == "native"):
                        if kind != "native":
                            raise GenotypeError("lifted: not scanned (SNP scans read the aligned BAM)", 409, "lifted_not_scanned")
                        res, engine = alleles_payload(state, _alleles_body(body_ds, ds, refs_ds, policy, source)), "alleles"
                    else:
                        res, engine = _states_groups(state, body_ds, ds, refs_ds, policy), "states"
            except GenotypeError as exc:
                entry.update(engine=None, groups=[], n_reads=0, covering=0, distinct=0, threshold=0, phase=None)
                entry["notes"].append(str(exc))
                per.append(entry)
                continue
            except VariantsRequestError as exc:
                entry.update(engine=None, groups=[], n_reads=0, covering=0, distinct=0, threshold=0, phase=None)
                entry["notes"].append(str(exc))
                per.append(entry)
                continue
            entry["notes"] += list(res.get("notes") or [])
            keep = ("groups", "n_reads", "covering", "placed", "partial", "distinct", "threshold", "phase", "tags",
                    "sv_evidence_levels", "columns", "snps", "svs", "scan_key", "mode", "region")
            entry.update({k: res[k] for k in keep if k in res}, engine=engine)
            if source == "selected":
                _to_parent_columns(entry, [_column(r)["id"] for r in refs_ds], [_column(r)["id"] for r in refs],
                                   [_roles(r) for r in refs_ds], [_roles(r) for r in refs], [_column(r) for r in refs])
            if include_reads:
                entry["assignments"] = res.get("assignments", {})
            per.append(entry)
    columns = [_column(r) for r in refs] if source == "selected" else []
    for d in per:
        align_columns(d, columns)
    ins = {}
    for r in refs:
        if r["kind"] == "snp" and r["snp"].get("inserted"):
            ins.setdefault(_snp_spec(r)["pos"], set()).add(r["snp"]["inserted"])
    clash = sorted(p for p, seqs in ins.items() if len(seqs) > 1)
    if clash and not body.get("partial", False):
        # (Codex r3: +T and +G at one anchor are two alleles; a read carrying one is neither allele at the other's column.)
        notes.append(f"Insertions of different bases at {', '.join(f'{p + 1:,}' for p in clash)}: a read carrying one is "
                     "not informative at the other's column while every column is required (untick Require all to group it "
                     "by the columns it has)")
    if all(not d.get("engine") for d in per):
        notes.append("No dataset could be grouped by these variants here")
    return dict(source=source, policy=policy.as_dict(), columns=columns, datasets=per, table=_table(per), notes=notes,
                region=dict(chrom=body["chrom"], start=body["start"], end=body["end"]))


async def genotype(state, body: dict) -> dict:
    """The async route body: graph insertions' carriers are read first (the graph helper is async)."""
    from services.variant_states import prefetch_graph
    from services.variant_carriers import host_only_refusal
    refs = parse_refs((body or {}).get("refs") if isinstance(body, dict) else None)
    policy = _policy((body or {}).get("policy") if isinstance(body, dict) else None)
    hits = [r["hit"] for r in refs if r.get("hit")]
    if any(r["kind"] in ("graph", "difference") for r in refs):
        why = host_only_refusal("graph" if any(r["kind"] == "graph" for r in refs) else "lifted")
        if why:
            raise GenotypeError(why, 403, "host_only")
    table = await prefetch_graph(state, hits, policy) if hits else None
    return await asyncio.to_thread(genotype_sync, state, body, table)
