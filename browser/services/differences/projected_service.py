"""Opt-in v2 lifted summary/split adapter; legacy consumers remain default-deny.

The API produces one differences model. It does not feed composed alternatives
to the legacy strongest-evidence reducer, or install authoritative fields on
display rows. Variants and lens must pass their own convergence gates.
"""
from dataclasses import asdict, replace
from services.bam_tags import record_passes_call_rule
import json
import os

from services.reconstruction_budget import DEFAULT_LIMITS, RESERVATIONS, ResourceResult
from .calls import Call, MembershipIndex, MoleculeId, Representation, reconcile_representations
from .identity import content_id, digest_file
from .likelihood import LikelihoodBudget, LikelihoodPolicy
from .model import SCHEMA_VERSION, VERSIONS
from .projection import (MapGap, MapPath, ProjectionBudget, ProjectionPolicy, SourceAlignment,
                         call_molecule, cached_projection, geometry_matches, _walk, _boundary)
from .alleles import DafContext
from .call_policy import molecule_group


def map_paths(config, chrom, start, end, *, policy, use_cache=True):
    """Selection is analysis policy scoped, independent of display toggles."""
    from services.lift import live_lift as ll
    from services.lift.differences import primary_gaps_for_region, _source_span
    settings = replace(config.settings, alternatives=False, g_split=policy.map_margin_bp,
                       window_merge=policy.source_window_merge_bp,
                       cohort_alternatives=policy.cohort_alternatives)
    selection = ll.select_pieces(config.handle, chrom, start, end, haplotypes=config.haplotypes,
                                 settings=settings, key=config.key(), use_cache=use_cache)
    plan = ll.plan_fetch(selection, settings, fetch_range=(start, end))
    grouped = {}
    for p in selection.pieces:
        grouped.setdefault((p.chain, p.primary), []).append(p)
    paths = []
    handle = config.handle
    # Immutable observation/path namespace; fingerprint remains cache revision.
    namespace = content_id("map-target-content:v1", [digest_file(handle.path), *[
        digest_file(os.path.join(handle.map.dir, name)) for name in handle.manifest.get("target_files", {}).get(chrom, [])]])
    with handle.lock:
        for (ci, primary), pieces in grouped.items():
            chain = handle.map.chains[ci]
            if primary:
                raw_gaps = [g for c, g, _ in primary_gaps_for_region(handle, chrom, chain["haplotype"],
                    selection.start, selection.end) if c == ci]
            else:
                raw_gaps = handle.map.chain_data(ci)["gaps"]
            gaps = []
            for t, q, dt, dq, reason in raw_gaps:
                if t > selection.end or t + dt < selection.start:
                    continue
                a, b = _source_span(handle, chain, q, dq)
                gaps.append(MapGap(content_id("map-cut:v1", [namespace, ci, t, q, dt, dq]),
                                   a, b, t, t+dt, str(reason)))
            hull_start, hull_end = min(p.t_start for p in pieces), max(p.t_end for p in pieces)
            claims = {(a, b, other) for a, b, other in
                handle.map.nets.get((chain["haplotype"], handle.map.targets[chrom]), ())
                if primary and other != ci and a < hull_end and b > hull_start}
            if primary:
                # Owned gaps deliberately exclude these raw cuts. Keep their
                # independent competing-net evidence through the adapter.
                for owner, gap, competing in handle._primary_gap_cache[(chrom, chain["haplotype"])][4]:
                    if owner == ci and gap[0] < selection.end and gap[0]+max(gap[2], 1) > selection.start:
                        claims.update((c["start"], c["end"], c["chain"]) for c in competing)
            claims = tuple(dict(start=a, end=b, chain=other) for a, b, other in sorted(claims))
            paths.append(MapPath(content_id("map-path:v1", [namespace, ci, primary]), chrom,
                pieces[0].source, tuple(pieces), tuple(gaps), "primary" if primary else "secondary",
                handle.fingerprint, ownership_validated=primary, map_content_id=namespace, ownership_witnesses=claims))
    return paths, plan, selection.alternatives_capped


def _source_records(dataset, plan, *, include_sequence, include_duplicates, budget, include_qcfail=False):
    from services.bam_handles import get_bam_handle
    from services.signal_evidence import record_keeps_signal, signal_header
    from services.graph_lift import lift_hidden_predicate
    from services.sv_molecules import molecule_bundles, MoleculeBudgetError
    config = dataset.live_lift
    groups = config.settings.molecule_group_map(dataset.paths, dataset.id)
    budget.source_complete_paths = set()
    budget.source_complete_molecules = {p: set() for p in dataset.paths}
    seen = set()
    for path in dataset.paths:
        budget.check()
        bam = get_bam_handle(path)
        if bam is None:
            raise ResourceResult("unavailable", "source_bam_unavailable")
        signal, hidden = signal_header(bam.header), lift_hidden_predicate(bam.header)
        def raw_records():
            raw_seen, scanned = set(), 0
            for fetch in plan.contigs:
                if fetch.contig not in bam.references:
                    continue
                for a, b in fetch.windows:
                    occurrences = {}
                    for read in bam.fetch(fetch.contig, a, b):
                        budget.check()
                        if (read.infer_read_length() or 0) > DEFAULT_LIMITS.max_input_bases:
                            raise ResourceResult("budget_exceeded", "projection_record_bases")
                        if sum(read.get_cigar_stats()[1]) > budget.policy.max_cigar_operations:
                            raise ResourceResult("budget_exceeded", "projection_operations_cap")
                        scanned += 1
                        if scanned > 200_000:
                            raise ResourceResult("budget_exceeded", "projection_scan_records_cap")
                        import hashlib
                        sam = read.to_string().encode()
                        sha = hashlib.sha256(sam).hexdigest()
                        occurrence = occurrences.get(sha, 0)
                        occurrences[sha] = occurrence + 1
                        key = (sha, occurrence)
                        if key in raw_seen:
                            continue
                        budget.charge("spool_bytes", len(sam), min(budget.policy.max_spool_bytes, DEFAULT_LIMITS.request_bytes//2))
                        raw_seen.add(key)
                        yield read

        def eligible(read):
            budget.check()
            if read.is_unmapped or read.is_secondary or (hidden is not None and hidden(read)):
                return None
            if not _load_supplementaries(config) and read.is_supplementary:
                return None
            # A rejected primary is retained as a bundle tombstone so an
            # eligible supplementary cannot resurrect its excluded molecule.
            # Min footprints' uncalled-read rule (request; a rejected primary leaves its molecule out).
            return ((include_duplicates or not read.is_duplicate) and (include_qcfail or not read.is_qcfail)
                    and record_keeps_signal(read, signal) and record_passes_call_rule(read))

        # The raw records (a suspended fetch over the shared reader) are closed on this thread however the
        # collection stops (as sv_endpoint._bam_records): finalized on another thread they strand its reader lock.
        from services.bam_handles import closing_iter as closing
        try:
            with closing(raw_records()) as raw, closing(molecule_bundles(raw, eligible,
                    raw_budget_bytes=min(16*1024*1024, budget.policy.max_spool_bytes))) as bundles:
                for bundle in bundles:
                    occurrences = {}
                    hydrated = _hydrate_bundle(bam, bundle, config, budget)
                    if any(not r.is_supplementary and eligible(r) is False for r in hydrated):
                        budget.source_complete_molecules[path].add(MoleculeId("declared_source_library", groups[path], bundle[0].query_name).key)
                        continue
                    for read in hydrated:
                        if not eligible(read):
                            continue
                        molecule = MoleculeId("declared_source_library", groups[path], read.query_name)
                        if (read.infer_read_length() or 0) > DEFAULT_LIMITS.max_input_bases or sum(read.get_cigar_stats()[1]) > budget.policy.max_cigar_operations:
                            raise ResourceResult("budget_exceeded", "projection_record_storage", interrupted_molecule=molecule.key)
                        if read.has_tag("SA") and read.get_tag("SA").count(";") > budget.policy.max_runs:
                            raise ResourceResult("budget_exceeded", "projection_source_witnesses", interrupted_molecule=molecule.key)
                        record = SourceAlignment.from_bam(read, molecule)
                        occurrence = occurrences.get(record.record_sha256, 0)
                        occurrences[record.record_sha256] = occurrence + 1
                        if occurrence:
                            record = SourceAlignment.from_bam(read, molecule, record_occurrence=occurrence)
                        if record.record_id in seen:
                            continue
                        try:
                            budget.charge("records", 1, budget.policy.max_records)
                            budget.charge("operations", len(record.cigar), budget.policy.max_cigar_operations)
                            budget.charge("runs", len(record.witnesses), budget.policy.max_runs)
                            budget.charge("bases", int(read.query_length or 0) if include_sequence else 0, budget.policy.max_input_bases)
                        except ResourceResult as exc:
                            exc.parameters["interrupted_molecule"] = molecule.key
                            raise
                        seen.add(record.record_id)
                        if include_sequence:
                            record = replace(record, sequence=read.query_sequence,
                                             qualities=tuple(read.query_qualities) if read.query_qualities is not None else ())
                        yield record
                    budget.source_complete_molecules[path].add(MoleculeId("declared_source_library", groups[path], bundle[0].query_name).key)
            budget.source_complete_paths.add(path)
        except MoleculeBudgetError as exc:
            raise ResourceResult("budget_exceeded", "projection_molecule_spool") from exc


def _hydrate_bundle(bam, bundle, config, budget):
    """Bounded reciprocal SA lookup, including an off-window actual primary.

    A tag without its actual record remains a source/query witness. Unmatched
    or unprojectable tags supply neither target chromosomes nor conflict votes.
    """
    if not config.settings.primary_lookup or not _load_supplementaries(config):
        return bundle
    found = list(bundle)
    keys = {(r.reference_name, r.reference_start, r.cigarstring, r.is_reverse) for r in bundle}
    lookups = getattr(budget, "sa_lookups", 0)
    for read in bundle:
        if not read.has_tag("SA"):
            continue
        for entry in read.get_tag("SA").split(";"):
            budget.check()
            parts = entry.split(",")
            if len(parts) != 6:
                continue
            try:
                chrom, pos, strand, cigar = parts[0], int(parts[1])-1, parts[2], parts[3]
            except ValueError:
                continue
            key = (chrom, pos, cigar, strand == "-")
            if key in keys or chrom not in bam.references or pos < 0 or lookups >= 64:
                continue
            lookups += 1
            budget.sa_lookups = lookups
            for n, candidate in enumerate(bam.fetch(chrom, pos, pos+1)):
                budget.check()
                if n >= 4096:
                    break
                if candidate.is_unmapped or candidate.is_secondary or candidate.query_name != read.query_name:
                    continue
                if (candidate.reference_name, candidate.reference_start, candidate.cigarstring, candidate.is_reverse) != key:
                    continue
                reciprocal = f"{read.reference_name},{read.reference_start+1},{'-' if read.is_reverse else '+'},{read.cigarstring},"
                if not candidate.has_tag("SA") or not any(e.startswith(reciprocal) for e in candidate.get_tag("SA").split(";")):
                    continue
                keys.add(key)
                found.append(candidate)
                break
    return found


def _load_supplementaries(config):
    mode = config.settings.cohort_supplementaries
    return mode == "all_records" or (mode == "follow_display" and config.settings.supplementary_display != "hide")


def _public_projection(detail):
    """Compact copied diagnostics; request-local projection evidence stays intact."""
    diagnostics = []
    for record in detail.get("diagnostics", []):
        records = []
        for d in record["records"]:
            projected = {k: v for k, v in d["projection"].items() if k not in {"base_blocks", "components", "source_cigar", "edits"}}
            edits = []
            for edit in d["projection"]["edits"]:
                # Subfloor sequencing noise belongs to the internal walk. The
                # public call and diagnostic slice retain its aggregate effect.
                if max(edit["ref_end"]-edit["ref_start"], edit["alt_bp"]) < 10:
                    continue
                sequence = edit.get("observed")
                edits.append({**{k: v for k, v in edit.items() if k != "observed"},
                    "read_bases": sequence[:60] if sequence is not None else None,
                    "read_bases_length": len(sequence) if sequence is not None else edit["alt_bp"]})
            projected.update(edits=edits, base_block_count=len(d["projection"]["base_blocks"]),
                source_cigar_operations=len(d["projection"]["source_cigar"]))
            records.append({**d, "projection": projected})
        diagnostics.append({**record, "records": records})
    return {**detail, "diagnostics": diagnostics}


def projected_analysis(state, dataset, *, policy=None, **kwargs):
    """Reserve linear geometry/sequence/output storage before starting I/O.

    Likelihood reserves its rolling rows separately. Geometry never takes the
    large DP slot, so nested likelihood reservations cannot deadlock on it.
    Half the request ceiling remains available to numerical alignment work.
    """
    from services.lift.capability import require
    require(dataset, "difference_" + kwargs.get("feature", ""))
    if dataset is None or dataset.data_type != "bam_livelift":
        raise ValueError("a live-lift dataset is required")
    policy = policy or ProjectionPolicy(cohort_alternatives=dataset.live_lift.settings.cohort_alternatives)
    budget = ProjectionBudget(policy)
    reserved = (2*policy.max_response_bytes + 2048*policy.max_runs +
                32*policy.max_input_bases + 4096*policy.max_records + 256*policy.max_cigar_operations)
    if reserved > min(DEFAULT_LIMITS.job_bytes, DEFAULT_LIMITS.request_bytes//2):
        raise ResourceResult("budget_exceeded", "projection_request_bytes", reserved_bytes=reserved)
    RESERVATIONS.acquire(reserved, False, budget.deadline, budget.check)
    try:
        return _projected_analysis(state, dataset, policy=policy, budget=budget, **kwargs)
    finally:
        RESERVATIONS.release(reserved, False)


def _projected_analysis(state, dataset, *, chrom, start, end, feature, target=None,
                       policy=None, include_duplicates=False, include_qcfail=False, contexts=None, use_cache=True,
                       native_dataset_id=None, analysis_scope="lifted_only", evidence_policy=None, budget, view=None,
                       read_ids=None, hidden_reads=None, strand=None):
    """A bounded, loaded cohort with independent summary and split gates."""
    from services.lift.capability import require
    from services.lift.registration import require_enabled
    require_enabled()
    if feature not in {"summary", "split"}:
        raise ValueError("unsupported projected analysis")
    require(dataset, "difference_" + feature)
    if dataset is None or dataset.data_type != "bam_livelift":
        raise ValueError("a live-lift dataset is required")
    if analysis_scope not in {"lifted_only", "combined"}:
        raise ValueError("native_only uses the independent native SV service")
    if analysis_scope == "combined" and not native_dataset_id:
        raise ValueError("combined scope requires an independent native dataset")
    if analysis_scope == "combined":
        native_dataset = state.datasets.get(native_dataset_id)
        if native_dataset is None or native_dataset.data_type != "bam":
            raise ValueError("native_dataset_id must name a native BAM")
        source_labels = dict(dataset.live_lift.settings.molecule_groups)
        native_labels = dict(getattr(native_dataset, "molecule_groups", ()) or ())
        source_groups = {source_labels.get(p) for p in dataset.paths}
        native_groups = {native_labels.get(p) for p in native_dataset.paths}
        if (not source_groups or any(not label for label in source_groups | native_groups) or
                source_groups != native_groups):
            raise ValueError("combined scope requires shared molecule_groups for every source and native BAM")
    if analysis_scope == "lifted_only" and native_dataset_id:
        raise ValueError("native_dataset_id requires combined scope")
    if type(start) is not int or type(end) is not int or not 0 <= start < end or end-start > 2_000_000:
        raise ValueError("bounded nonempty target region required")
    policy = policy or ProjectionPolicy(cohort_alternatives=dataset.live_lift.settings.cohort_alternatives)
    if feature == "split":
        target = validate_target(target, chrom, start, end, policy)
    evidence_policy = evidence_policy or dict(include_putative=True)
    records, reasons, interrupted = [], [], set()
    try:
        paths, plan, alternatives_capped = map_paths(dataset.live_lift, chrom, start, end, policy=policy, use_cache=use_cache)
    except (OSError, ValueError) as exc:
        if analysis_scope != "combined":
            raise ResourceResult("unavailable", "map_unavailable") from exc
        from types import SimpleNamespace
        paths, alternatives_capped = [], 0
        plan = SimpleNamespace(contigs=[], source_bp=0, pieces_by_contig=lambda: {})
        reasons.append("map_unavailable")
    try:
        if paths:
            records.extend(_source_records(dataset, plan, include_sequence=bool(target and target.get("target_type") == "exact"),
                include_duplicates=include_duplicates, include_qcfail=include_qcfail, budget=budget))
    except ResourceResult as exc:
        reasons.append(exc.reason)
        if exc.parameters.get("interrupted_molecule"):
            interrupted.add(exc.parameters["interrupted_molecule"])
        # A complete bundle in this file says nothing about its remaining
        # copies in another file sharing the declared physical library.
        groups = dataset.live_lift.settings.molecule_group_map(dataset.paths, dataset.id)
        complete_paths = getattr(budget, "source_complete_paths", set())
        complete_molecules = getattr(budget, "source_complete_molecules", {})
        interrupted.update(a.molecule.key for a in records if any(
            groups[p] == a.molecule.library_id and p not in complete_paths and
            a.molecule.key not in complete_molecules.get(p, ()) for p in dataset.paths))
    grouped = {}
    for a in records:
        grouped.setdefault(a.molecule.key, []).append(a)
    if read_ids is not None or hidden_reads:
        from services.read_cohort import Cohort
        cohort = Cohort(read_ids, hidden_reads)
        grouped = {
            k: aa for k, aa in grouped.items()
            if cohort.keeps(k, aa[0].molecule.raw_name, *(a.record_id for a in aa))
        }
        records = [a for aa in grouped.values() for a in aa]
    # Max gap on the lifted side: the molecules the lifted read track shows here, judged on each projected run as the
    # track judges them (compose._run_filter), never on the source alignment (merge audit 63 Codex 321 r2 #4).
    not_displayed = 0
    if grouped:
        try:
            from contextlib import nullcontext
            from services.lift.cohort import using_lift_cohort
            # (over the records' reach: a molecule whose body skips the region, a deletion carrier, is still judged
            # on its projected runs; the rule is per run, not per window). Asked by name: never sampled down.
            reach = max((sum(n for op, n in a.cigar if op in (0, 2, 3, 7, 8)) for a in records), default=0)
            pad = min(int(reach), 100_000)
            with (using_lift_cohort("display", None, strand) if strand else nullcontext()):
                shown = display_molecules(dataset, chrom, max(0, start - pad), end + pad, include_duplicates=include_duplicates,
                                          include_qcfail=include_qcfail, names={aa[0].molecule.raw_name for aa in grouped.values()},
                                          span=view, state=state, quality_window=view, strand=strand)
        except Exception as exc:  # noqa: BLE001 - a display that can't load: the cohort is unjudged, and says so
            from services.lift.live_lift import LiftRefused
            if not isinstance(exc, (LiftRefused, OSError, ValueError)):
                raise
            shown = None
            reasons.append("display_membership_unavailable")
        if shown is not None:
            # (a displayed molecule keeps its records but those the track drops: Codex 32 r3 #7)
            rejected = getattr(shown, "rejected", frozenset())
            kept = {}
            for k, aa in grouped.items():
                if (aa[0].molecule.library_id, aa[0].molecule.raw_name) in shown:
                    own = [a for a in aa if a.record_sha256 not in rejected]
                    if own:
                        kept[k] = own
            not_displayed = len(grouped) - len(kept)
            grouped = kept
            records = [a for aa in grouped.values() for a in aa]
    native, native_interrupted = {}, set()
    if native_dataset_id:
        native, native_reasons, native_interrupted = native_bundles(state, native_dataset_id, chrom, start, end,
            include_sequence=bool(target and target.get("target_type") == "exact"),
            include_duplicates=include_duplicates, include_qcfail=include_qcfail, budget=budget,
            span=view, quality_window=view, read_ids=read_ids, hidden_reads=hidden_reads, strand=strand)
        reasons.extend(native_reasons)
    context_aliases = {}
    for key, aa in [*grouped.items(), *native.items()]:
        context_aliases.setdefault(aa[0].molecule.raw_name, set()).add(key)
    ambiguous_contexts = {name for name, keys in context_aliases.items() if len(keys) > 1 and name in (contexts or {})}
    unassessed = []
    if feature == "summary":
        # Discovery retains path membership; clustering is candidate geometry
        # only. Classification below never pools these mutually exclusive paths.
        geometries = {}
        namespace = paths[0].map_content_id if paths else content_id("unresolved-reference:v1", chrom)
        try:
            discovery = [(a, paths) for a in records]
            discovery += [(a, [native_path(aa, chrom)]) for aa in native.values() for a in aa]
            for a, candidate_paths in discovery:
                for p in candidate_paths:
                    if p.source != a.contig:
                        continue
                    projected = cached_projection(a, p, budget)
                    missing = _unassessed_discovery(a, p, projected, start, end, budget)
                    if missing:
                        unassessed.append(dict(record_id=a.record_id, molecule_id=a.molecule.key,
                            path_id=p.path_id, source_contig=a.contig, source_start=a.ref_start,
                            source_cigar=[list(c) for c in a.cigar[:60]], source_cigar_operations=len(a.cigar),
                            source_cigar_complete=len(a.cigar) <= 60, reasons=missing,
                            witnesses=projected["unresolved_witnesses"]))
                    for e in projected["edits"]:
                        if max(e["ref_end"]-e["ref_start"], e["alt_bp"]) < 10:
                            continue
                        if not start <= e["ref_start"] < end and not (e["ref_start"] < end and e["ref_end"] > start):
                            continue
                        key = (e["ref_start"], e["ref_end"], e["alt_bp"])
                        candidate = dict(target_id=content_id("projected-geometry:v1", [namespace, chrom, *key]),
                            revision=1, target_type="geometry", chrom=chrom, ref_start=key[0], ref_end=key[1], alt_bp=key[2])
                        # Geometry candidates share work, not exact allele IDs
                        # or evidence across alternative paths. Every member
                        # must match every other member: no tolerance chaining.
                        cluster = next((g for g in geometries.values() if all(
                            geometry_matches(candidate, member, policy) and geometry_matches(member, candidate, policy)
                            for member in g.get("geometry_members", [g]))), None)
                        if cluster is not None:
                            member = {k: candidate[k] for k in ("ref_start", "ref_end", "alt_bp")}
                            members = cluster.setdefault("geometry_members", [{k: cluster[k] for k in member}])
                            if member not in members:
                                members.append(member)
                            continue
                        geometries[key] = candidate
                        if len(geometries) > policy.max_targets:
                            del geometries[key]
                            raise ResourceResult("budget_exceeded", "projection_targets_cap")
        except ResourceResult as exc:
            reasons.append(exc.reason)
        targets = list(geometries.values())
        if unassessed:
            reasons.append("unassessed_projection")
    else:
        targets = [target]
    output = []
    membership = MembershipIndex()
    # The analysed dataset is in the membership even with no molecule (Spanning on a view no read spans): its frozen
    # snapshot names it, as its revision does, so the lens reads an empty cohort, never a stale snapshot (merge audit
    # 63 Codex 321 r4 #4).
    membership.rows.setdefault(dataset.id, {})
    display_pieces = None
    if records and dataset.live_lift.settings.alternatives:
        # Presentation row identities may include additional map choices. This
        # geometry-only lookup neither fetches reads nor changes analysis scope.
        from services.lift.live_lift import select_pieces
        config = dataset.live_lift
        selection = select_pieces(config.handle, chrom, start, end, haplotypes=config.haplotypes,
            settings=config.settings, key=config.key(), use_cache=use_cache)
        display_pieces = {}
        for p in selection.pieces:
            display_pieces.setdefault(p.source, []).append(p)
        display_pieces = {s: sorted(ps, key=lambda p: (p.q_start, p.q_end)) for s, ps in display_pieces.items()}
    for a in records:
        membership.add(dataset.id, a.record_id, a.molecule)
        add_display_memberships(membership, dataset, a, plan, display_pieces)
    for aa in native.values():
        for a in aa:
            membership.add(native_dataset_id, a.record_id, a.molecule)
    # Raw row aliases are dataset qualified and only unambiguous libraries fan out.
    for did, aliases in membership.payload()["legacy_aliases"].items():
        for name, molecule_key in aliases.items():
            membership.rows[did][name] = molecule_key
    likelihood_policy = LikelihoodPolicy()
    likelihood_budget = LikelihoodBudget(likelihood_policy)
    likelihood_budget.deadline = min(likelihood_budget.deadline, budget.deadline)
    calls_used = response_bytes = 0
    for t in targets:
        calls, counts, geometry_counts = {}, [0, 0, 0], [0, 0, 0]
        for key in dict.fromkeys([*grouped, *native]):
            if calls_used >= policy.max_calls:
                reasons.append("projection_calls_cap")
                break
            calls_used += 1
            aa = grouped.get(key) or native[key]
            try:
                budget.check()
                raw_context = (contexts or {}).get(key)
                if raw_context is None and len(context_aliases.get(aa[0].molecule.raw_name, ())) == 1:
                    raw_context = (contexts or {}).get(aa[0].molecule.raw_name)
                if raw_context is None and all(a.chemistry == "unknown" for a in aa):
                    raw_context = (contexts or {}).get("*")  # dataset-level default, never over an st tag
                context = DafContext(**raw_context) if raw_context is not None else None
                detail = call_molecule(grouped.get(key, []), paths, t, policy=policy, budget=budget, context=context,
                    likelihood_policy=likelihood_policy, likelihood_budget=likelihood_budget)
                if key in interrupted:
                    detail["complete"] = False
                    if not detail["available"]:
                        detail["available"] = True
                        detail["call"] = asdict(Call(reasons=("projection_records_cap",)))
                if alternatives_capped:
                    # select_pieces' independent secondary cap cannot invalidate
                    # complete primary ownership, but coequal fallback is incomplete.
                    from .calls import reconcile_hypotheses, Hypothesis
                    search = detail["search"] or {}
                    search["search_complete"] = False
                    search.setdefault("unexplored", []).append(dict(outcome="unexplored", ownership="secondary", reason="map_alternatives_cap"))
                    hs = [Hypothesis(**h) if isinstance(h["call"], Call) else Hypothesis(**{**h, "call": Call(**h["call"])}) for h in detail["hypotheses"]]
                    result = reconcile_hypotheses(hs, primary_complete=detail["primary_complete"], search=search)
                    detail.update(result)
                    gh = [Hypothesis(**{**h, "call": Call(**h["call"])}) for h in detail["geometry_hypotheses"]]
                    detail["geometry_call"] = reconcile_hypotheses(gh, primary_complete=detail["primary_complete"], search=search)["call"]
                representation = Representation("lifted", "lifted", Call(**detail["call"]),
                    admissible=detail["available"], complete=detail["complete"])
                representations = [representation]
                geometry_representations = [replace(representation, call=Call(**detail["geometry_call"]))]
                native_detail = None
                if analysis_scope == "combined":
                    if key in native:
                        native_detail = native_call(native[key], t, policy=policy, budget=budget,
                            context=context, likelihood_budget=likelihood_budget)
                        if key in native_interrupted:
                            native_detail["complete"] = False
                        representations.append(Representation("native", "native", Call(**native_detail["call"]),
                            complete=native_detail["complete"]))
                        geometry_representations.append(Representation("native", "native", Call(**native_detail["geometry_call"]), complete=native_detail["complete"]))
                    elif key in native_interrupted:
                        representations.append(Representation("native", "native", Call(reasons=("projection_records_cap",)), complete=False))
                        geometry_representations.append(representations[-1])
                    else:
                        representations.append(Representation("native", "native", Call("unavailable", reasons=("native_copy_not_loaded",)), admissible=False))
                        geometry_representations.append(representations[-1])
                final = reconcile_representations(representations, scope=analysis_scope)
                geometry_final = reconcile_representations(geometry_representations, scope=analysis_scope)
                eligible = [r for r in representations if r.admissible and r.authoritative and r.call.assignment != "unavailable"]
                sequence_resolved = (t["target_type"] == "exact" and bool(eligible) and
                    final["call"]["assignment"] in {"target", "reference", "other_allele"} and all(
                        r.complete and (r.call.method in {"exact_sequence", "sequence_likelihood"} or
                            set(r.call.reasons) & {"validated_deletion_path", "validated_split_deletion_path"})
                        for r in eligible))
                calls[key] = {**final, "sequence_resolved": bool(sequence_resolved),
                    "geometry_evidence": geometry_final["call"], "lifted": _public_projection(detail)}
                if native_detail is not None:
                    calls[key]["native"] = _public_projection(native_detail)
            except ResourceResult as exc:
                reasons.append(exc.reason)
                calls[key] = {"call": asdict(Call(reasons=(exc.reason,))), "representations": [], "complete": False}
            call = calls[key]["call"]
            group = molecule_group(dict(call=call), "exact", evidence_policy)
            counts[group] += 1
            geometry = calls[key].get("geometry_evidence", {})
            geometry_group = molecule_group(dict(call=geometry or dict(assignment="unknown")), "geometry", evidence_policy)
            calls[key]["geometry_group"] = geometry_group
            geometry_counts[geometry_group] += 1
            response_bytes += len(json.dumps(calls[key]).encode())
            if response_bytes > policy.max_response_bytes:
                return dict(schema_version=SCHEMA_VERSION, status="budget_exceeded", reason="projection_response_bytes",
                            scope=dict(search_complete=False, reasons=["projection_response_bytes"]), targets=[])
        output.append(dict(target=t, calls_by_molecule=calls, counts=counts,
            geometry_counts=geometry_counts, sequence_unresolved_count=sum(not v.get("sequence_resolved", False) for v in calls.values()),
            groups=["carriers", "reference", "not informative"],
            row_assignments={d: membership.fan_out(d, {k: v["call"] for k, v in calls.items()})
                             for d in [dataset.id, *([native_dataset_id] if native_dataset_id else [])]}))
        if calls_used >= policy.max_calls:
            if calls_used < len(targets)*len(set(grouped) | set(native)):
                reasons.append("projection_calls_cap")
            break
    payload = dict(schema_version=SCHEMA_VERSION, feature=feature, analysis_scope=analysis_scope,
        versions={**VERSIONS, "projection": policy.version}, policy=asdict(policy), targets=output,
        unassessed_projections=unassessed,
        membership=membership.payload(), scope=dict(chrom=chrom, start=start, end=end, cohort="loaded",
            records=len(records)+sum(map(len, native.values())), molecules=len(set(grouped) | set(native)), source_bp=plan.source_bp,
            # lifted molecules the read track leaves out here (Max gap on their projected runs): not in this cohort
            not_displayed=not_displayed,
            search_complete=not reasons and not alternatives_capped and all(v.get("lifted", {}).get("search", {}).get("search_complete", False) for o in output for v in o["calls_by_molecule"].values()),
            primary_calls_complete=(calls_used == len(targets)*len(set(grouped) | set(native)) and
                all(v["complete"] for o in output for v in o["calls_by_molecule"].values())),
            sequence_enrichment_complete=(bool(grouped or native) and not reasons and all(v["complete"] for o in output for v in o["calls_by_molecule"].values()) and all(d.get("sequence_assessment", {}).get("complete", False)
                for o in output for v in o["calls_by_molecule"].values() for h in v.get("lifted", {}).get("diagnostics", []) for d in h["records"])
                if target and target.get("target_type") == "exact" else None),
            reasons=sorted(set(reasons)), alternatives_capped=alternatives_capped,
            ambiguous_context_alias_count=len(ambiguous_contexts),
            unresolved_source_witnesses=sum(len(v.get("lifted", {}).get("unprojectable_witnesses", [])) for o in output for v in o["calls_by_molecule"].values()),
            map_revision=paths[0].map_revision if paths else None, sequence_enriched=bool(target and target.get("target_type") == "exact")))
    budget.check()
    if len(json.dumps(payload).encode()) > policy.max_response_bytes:
        return dict(schema_version=SCHEMA_VERSION, status="budget_exceeded", reason="projection_response_bytes",
                    scope={**payload["scope"], "search_complete": False}, targets=[])
    budget.check()
    return payload


def _unassessed_discovery(alignment, path, projected, start, end, budget):
    """Never call discovery complete after omitting a raw edit's map/flank proof."""
    missing = []
    overlaps = lambda a, b: (start <= a < end if a == b else a < end and b > start)
    if any(overlaps(g["ref_start"], g["ref_end"]) for g in projected["partial_gaps"]):
        missing.append("partial_map_gap")
    pos = alignment.ref_start
    for i, (op, length) in enumerate(alignment.cigar):
        if not i & 255:
            budget.check()
        if op in (1, 2) and length >= 10:
            stop = pos+length if op == 2 else pos
            accounted = any(e["source_ref_start"] <= pos <= stop <= e["source_ref_end"] for e in projected["edits"])
            left = any(r["source_start"] <= pos-1 < r["source_end"] for r in projected["base_blocks"])
            right = any(r["source_start"] <= stop < r["source_end"] for r in projected["base_blocks"])
            if not accounted and not (left and right):
                for piece in path.pieces:
                    a, b = max(pos, piece.q_start), min(stop, piece.q_end)
                    if ((op == 1 and piece.q_start <= pos <= piece.q_end) or (op == 2 and a < b)):
                        x, y = sorted((_boundary(piece, a), _boundary(piece, b)))
                        if overlaps(x, y):
                            missing.append("raw_edit_missing_projected_flanks")
                            break
        if op in (0, 2, 3, 7, 8):
            pos += length
    return sorted(set(missing))


class DisplayMembership(set):
    """{(molecule group, read name)} of the displayed molecules; ``rejected``: the digests of the source records that
    project here but whose projected rows the read track drops (a record outside the window is never judged)."""
    rejected: frozenset = frozenset()


def display_molecules(dataset, chrom, start, end, *, include_duplicates=False, include_qcfail=False, names=None,
                      span=None, state=None, quality_window=None, strand=None):
    """The molecules the lifted read track shows over ``[start, end)`` (a DisplayMembership): its read rules (Max gap
    on each projected run, Min footprints and its quality, duplicates, QC-fail, signal filters, active workspace
    quality filters when ``state`` is given), and, with Spanning reads only, ``span``, the displayed view the rows must
    cover (merge audit 63 Codex 32 r3 #6, #12). Judged per record too (``rejected``): a molecule's surviving
    supplementary never brings back its dropped primary (#7); supplementary records themselves follow the cohort policy
    (cohort_supplementaries). None when no rule judges projected rows (no terminal-gap rule, no Spanning view, Min
    footprints 0, no read-dropping quality filter): the source records' own filters decide.
    Min footprints is judged on every row, a QC-fail one shown by choice too, as the track's viewport step (r3 #10)."""
    from services.read_quality_filters import active_quality_filters, quality_filters_require_full_projection
    from services.signal_evidence import (request_max_terminal_gap, request_spanning, max_terminal_gap_for_request,
                                          min_footprints_for_request, request_min_footprints)
    span = (int(span[0]), int(span[1])) if span is not None and request_spanning() else None
    q_drops = state is not None and quality_filters_require_full_projection(active_quality_filters(state))
    if request_max_terminal_gap() <= 0 and span is None and request_min_footprints() <= 0 and not q_drops and not strand:
        return None
    from services.lift.reads import displayed_lifted_rows
    from services.figure.tracks.reads import strip_segment_suffix
    kw = dict(include_duplicates=include_duplicates, include_qcfail=include_qcfail, names=names, display_filter=False)
    rows = displayed_lifted_rows(dataset, chrom, int(start), int(end), span=span, state=state, **kw)
    if q_drops and quality_window is not None:
        qlo, qhi = int(quality_window[0]), int(quality_window[1])
        if qhi > qlo:
            qrows = displayed_lifted_rows(dataset, chrom, qlo, qhi, span=span, state=state, **kw)
            qkept = {str((r.get("live_lift") or {}).get("record") or "").split(":", 1)[0] for r in qrows}
            rows = [r for r in rows if str((r.get("live_lift") or {}).get("record") or "").split(":", 1)[0] in qkept]
    with max_terminal_gap_for_request(0), min_footprints_for_request(-1):
        every = displayed_lifted_rows(dataset, chrom, int(start), int(end), raw=True, **kw)
    groups = dataset.live_lift.settings.molecule_group_map(dataset.paths, dataset.id)
    out = DisplayMembership()

    def sha(r):
        return str((r.get("live_lift") or {}).get("record") or "").split(":", 1)[0]
    kept = set()
    for r in rows:
        kept.add(sha(r))
        group = groups.get(r.get("source_path"))
        q = str(r.get("id") or "")
        if group and q:
            out.add((group, q))
            out.add((group, strip_segment_suffix(q)))
    out.rejected = frozenset(h for h in map(sha, every) if len(h) == 64 and h not in kept)
    return out


def native_bundles(state, dataset_id, chrom, start, end, *, include_sequence, include_duplicates, budget, include_qcfail=False,
                   span=None, quality_window=None, read_ids=None, hidden_reads=None, strand=None):
    """Independent native adapter. It never requests a map or lifted rows. ``span``: with Spanning reads only, the
    displayed view a molecule's own eligible primary must span (as the read track; merge audit 63 Codex 321 r3 #2)."""
    from services.analysis_query import quality_filter_surviving_read_ids
    from services.read_strand import normalize_strand, record_strand
    from services.signal_evidence import request_spanning
    qwin = quality_window or span or (start, end)
    span = (int(span[0]), int(span[1])) if span is not None and request_spanning() else None
    inc_ids = frozenset(map(str, read_ids)) if read_ids is not None else None
    exc_ids = frozenset(str(x) for x in (hidden_reads or ()) if x)
    norm_strand = normalize_strand(strand)
    spanning = set()
    from services.sv_endpoint import _bam_records
    dataset = state.datasets.get(dataset_id)
    if dataset is None or dataset.data_type != "bam":
        raise ValueError("native_dataset_id must name a native BAM")
    surviving_ids = quality_filter_surviving_read_ids(
        state, dataset_id, chrom, int(qwin[0]), int(qwin[1]),
        include_duplicates=include_duplicates, include_qcfail=include_qcfail,
        read_ids=inc_ids, exclude_read_ids=exc_ids or None, strand=norm_strand,
        spanning=bool(span is not None),
    )
    labels = dict(getattr(dataset, "molecule_groups", ()) or ())
    groups = {p: labels.get(p) or f"{dataset_id}#{i}" for i, p in enumerate(dataset.paths)}
    grouped, seen, reasons, blocked, interrupted = {}, set(), [], set(), set()
    current_molecule = None
    try:
        from services.signal_bam_input import window_gap_rejected
        from services.compact_read_loader import gap_record_key
        gap_gone = {}   # (path, file chrom) -> the records Max gap hides there (the read track's decision)
        for read, actual, path, _ in _bam_records(state, dataset_id, chrom, start, end, with_handle=True, checkpoint_fn=budget.check):
            molecule = MoleculeId("declared_source_library", groups[path], read.query_name)
            current_molecule = molecule.key
            if (path, actual) not in gap_gone:
                gap_gone[(path, actual)] = window_gap_rejected(path, actual, start, end)
            gone = gap_gone[(path, actual)]
            if ((read.is_duplicate and not include_duplicates) or (read.is_qcfail and not include_qcfail)
                    or (inc_ids is not None and read.query_name not in inc_ids)
                    or (exc_ids and read.query_name in exc_ids)
                    or (norm_strand is not None and not read.is_supplementary and record_strand(read) != norm_strand)
                    or not record_passes_call_rule(read)  # Min footprints' uncalled-read rule (request)
                    or (surviving_ids is not None and not surviving_ids.allows_record(read, path))
                    or (gone and gap_record_key(read) in gone)):  # Max gap (Codex 321 r2 #4, native side)
                if not read.is_supplementary:
                    blocked.add(molecule.key)
                continue
            if (read.infer_read_length() or 0) > DEFAULT_LIMITS.max_input_bases or sum(read.get_cigar_stats()[1]) > budget.policy.max_cigar_operations:
                raise ResourceResult("budget_exceeded", "projection_record_storage")
            if read.has_tag("SA") and read.get_tag("SA").count(";") > budget.policy.max_runs:
                raise ResourceResult("budget_exceeded", "projection_source_witnesses")
            a = SourceAlignment.from_bam(read, molecule)
            if a.record_id in seen:
                continue
            budget.charge("records", 1, budget.policy.max_records)
            budget.charge("operations", len(a.cigar), budget.policy.max_cigar_operations)
            budget.charge("runs", len(a.witnesses), budget.policy.max_runs)
            budget.charge("bases", int(read.query_length or 0) if include_sequence else 0, budget.policy.max_input_bases)
            if include_sequence:
                a = replace(a, sequence=read.query_sequence,
                            qualities=tuple(read.query_qualities) if read.query_qualities is not None else ())
            seen.add(a.record_id)
            grouped.setdefault(molecule.key, []).append(a)
            if span is not None and not read.is_supplementary and read.reference_start <= span[0] \
                    and (read.reference_end or 0) >= span[1]:
                spanning.add(molecule.key)
    except ResourceResult as exc:
        reasons.append(exc.reason)
        if current_molecule:
            interrupted.add(current_molecule)
        # Coordinate iteration does not complete a molecule bundle. Later
        # records in this or another file may still disagree with every vote.
        interrupted.update(grouped)
    return {k: v for k, v in grouped.items() if k not in blocked and (span is None or k in spanning)}, reasons, interrupted


def chemistry_context(contexts, key, bundles):
    """Qualified context wins; a raw-name alias needs one physical molecule."""
    from .alleles import DafContext
    contexts = contexts or {}
    raw = contexts.get(key)
    name = bundles[key][0].molecule.raw_name
    if raw is None and sum(records[0].molecule.raw_name == name for records in bundles.values()) == 1:
        raw = contexts.get(name)
    if raw is None and all(a.chemistry == "unknown" for a in bundles[key]):
        raw = contexts.get("*")  # dataset-level default, never over an st tag
    return DafContext(**raw) if raw is not None else None


def native_call(alignments, target, *, policy, budget, context, likelihood_budget):
    """Identity-coordinate CIGAR producer, independent of any assembly service."""
    path = native_path(alignments, target.get("chrom", alignments[0].contig))
    result = call_molecule(alignments, [path], target, policy=policy, budget=budget,
                          context=context, likelihood_budget=likelihood_budget)
    # Provenance is explicit even though the coordinate-walk implementation is shared.
    for key in ("call", "geometry_call"):
        if result[key]["method"] == "assembly_projection":
            result[key]["method"] = "native_cigar"
    result["source"] = "reads"
    result["representation"] = "native"
    return result


def native_path(alignments, chrom):
    from collections import namedtuple
    Block = namedtuple("NativeBlock", "chain t_start t_end q_start q_end strand primary hap source")
    size = max(_walk(a)[3] for a in alignments) + 1
    source = alignments[0].contig
    return MapPath("native-reference-path", chrom, source,
        (Block("native", 0, size, 0, size, "+", True, None, source),),
        ownership="primary", ownership_validated=True)


def add_display_memberships(index, dataset, alignment, plan, display_pieces=None):
    """Reuse row partition/identity recipes, without chromatin decode or calls."""
    from services.lift.compose import _read_rows, _placement
    from services.lift.cohort import analysis_id
    pieces = (display_pieces if display_pieces is not None else plan.pieces_by_contig()).get(alignment.contig, [])
    numbered = {}
    for row in _read_rows(dict(reference_start=alignment.ref_start, reference_end=_walk(alignment)[3]),
                          (pieces, [p.q_start for p in pieces]), dataset.live_lift.settings):
        placement = _placement(row)
        row_index = numbered.get(placement, 0)
        numbered[placement] = row_index+1
        from services.lift.joint import molecule_key
        # The same encoder the display rows use (services/lift/compose.py), so memberships match their rows.
        ll = dict(molecule=molecule_key(alignment.molecule.library_id, alignment.molecule.raw_name),
                  record=f"{alignment.record_sha256}:{alignment.record_occurrence}",
                  row_index=row_index, placement=placement)
        identity = analysis_id(dict(id=alignment.molecule.raw_name, live_lift=ll), dataset.live_lift.settings)
        index.add(dataset.id, identity, alignment.molecule, analysis_id=identity)


def validate_target(target, chrom, start, end, policy):
    if not isinstance(target, dict):
        raise ValueError("split requires a frozen target")
    target = dict(target)
    target.setdefault("revision", 1)
    if type(target["revision"]) is not int or target["revision"] < 1:
        raise ValueError("positive frozen target revision required")
    for k in ("ref_start", "ref_end", "alt_bp"):
        if type(target.get(k)) is not int or target[k] < 0:
            raise ValueError("invalid target geometry")
    if not start <= target["ref_start"] <= target["ref_end"] <= end:
        raise ValueError("target outside requested region")
    if max(target["ref_end"]-target["ref_start"], target["alt_bp"]) > policy.max_sequence_bp:
        raise ValueError("target exceeds sequence budget")
    if target.get("target_type") not in {"geometry", "exact"} or not target.get("target_id"):
        raise ValueError("explicit target identity/type required")
    if target.get("chrom", chrom) != chrom:
        raise ValueError("target chromosome mismatch")
    if target["target_type"] == "exact":
        ds, de = target.get("diagnostic_start", target["ref_start"]), target.get("diagnostic_end", target["ref_end"])
        if type(ds) is not int or type(de) is not int or not 0 <= ds <= target["ref_start"] <= target["ref_end"] <= de or de-ds > policy.max_sequence_bp:
            raise ValueError("bounded common diagnostic window required")
        candidates = target.get("candidates") or {}
        if not isinstance(candidates, dict) or len(candidates) > 32:
            raise ValueError("bounded competing alleles required")
        if any(v is not None and (not isinstance(v, str) or len(v) > policy.max_sequence_bp) for v in candidates.values()):
            raise ValueError("bounded complete candidate strings required")
        for identity, size in ((target["target_id"], target["alt_bp"]+de-ds-(target["ref_end"]-target["ref_start"])), ("reference", de-ds)):
            if candidates.get(identity) is not None and len(candidates[identity]) != size:
                raise ValueError("candidate length differs from frozen geometry")
    return target
