"""Shared read ordering helpers for render/compile paths."""
from __future__ import annotations

from typing import Optional, Sequence

import math

import numpy as np

from services.clustering_features import extract_features_from_compact
from services.read_metrics import DEFAULT_SAMPLE_SEED


def accessibility_score(read: dict) -> int:
    """Score a compact read by inaccessible footprint bases."""
    return sum(-iv[2] for iv in read.get("intervals", []) if iv[2] < 0)


def sort_reads_by_accessibility(reads: Sequence[dict]) -> list[dict]:
    """Order reads by decreasing accessibility score."""
    return sorted(reads, key=accessibility_score, reverse=True)


def sort_reads_by_kmeans(
    reads: Sequence[dict],
    region_width: int,
    n_clusters: int = 5,
    random_state: int = 42,
    max_bins: int = 200,
) -> list[dict]:
    """Cluster reads by binned inaccessible intervals and return label order."""
    reads = list(reads)
    if len(reads) < 2 or region_width <= 0:
        return reads

    from sklearn.cluster import MiniBatchKMeans

    n_bins = max(1, min(max_bins, region_width))
    # Bin i covers [i*W/n, (i+1)*W/n): fractional widths span the whole region,
    # so trailing bases are binned too (integer widths dropped them).
    scale = n_bins / region_width
    features = np.zeros((len(reads), n_bins), dtype=np.float32)

    for read_idx, read in enumerate(reads):
        for iv in read.get("intervals", []):
            if iv[2] >= 0:
                continue
            # Half-open [start, end): the bins it touches.
            b0 = max(0, int(math.floor(iv[0] * scale)))
            b1 = min(n_bins, int(math.ceil(iv[1] * scale)))
            if b1 > b0:
                features[read_idx, b0:b1] = 1.0

    cluster_count = max(1, min(int(n_clusters), len(reads)))
    from services.cluster_assignment import canonical_cluster_labels
    labels = MiniBatchKMeans(
        n_clusters=cluster_count,
        random_state=random_state,
        n_init=3,
    ).fit_predict(features)
    # Blocks in the canonical cluster order (largest first, ties by the smallest read id), reads in input order.
    labels = canonical_cluster_labels(labels, [read.get("id", i) for i, read in enumerate(reads)])
    return [reads[i] for i in np.argsort(labels, kind="stable")]


def _qname(value: str) -> str:
    """The QNAME a cohort identity or record key names (else the value itself)."""
    from services.lift.cohort import record_qname, record_key
    rk = record_key(value)
    return (record_qname(rk) if rk else None) or value


def sort_similarity_for_dataset(
    state,
    ds_id: str,
    chrom: str,
    start: int,
    end: int,
    spanning: bool,
    sample_seed: str = DEFAULT_SAMPLE_SEED,
    read_ids: Optional[Sequence[str]] = None,
    notebook_read_ids: Optional[Sequence[str]] = None,
    cluster_assignments_override: Optional[dict] = None,
    peak_regions_override: Optional[list] = None,
    lift_hap: Optional[str] = None,
) -> dict:
    """Sort clusters for one dataset by pattern or centroid similarity. ``peak_regions_override``: the regions the
    shown clustering used when the dataset holds none (a graph run's regions); ``lift_hap``: a split panel's."""
    dataset = state.get_dataset(ds_id)
    if not dataset:
        return {"cluster_order": [], "read_sort_order": []}

    # An explicit (even empty) override is the branch shown; only an absent one
    # falls back to the dataset's stored clustering.
    cluster_assignments = (cluster_assignments_override if cluster_assignments_override is not None
                           else dataset.cluster_assignments)
    # When opaque native alignment-record:v1 assignments are filtered by ordinary QNAMEs
    # (e.g., notebook read filters), resolve each alignment-record to its underlying row QNAME
    # from the dataset's working set so eligible qualified records are not dropped (Round 41 M3).
    qname_by_aid: dict[str, str] = {}
    has_opaque_assign = any(str(k).startswith("alignment-record:") for k in (cluster_assignments or ()))
    has_ord_scope = any(
        not str(x).startswith(("alignment-record:", "lift-cohort:v1 ", "lift-record:v1 "))
        for seq in (read_ids, notebook_read_ids) if seq is not None for x in seq
    )
    if has_opaque_assign and has_ord_scope:
        from contextlib import nullcontext
        from services.analysis_query import AnalysisReadQuery
        from services.cluster_sample import using_assigned_cluster_reads
        from services.working_sets import preserving_conjunctive_filter_groups
        # Apply the ordinary scope BEFORE any working-set cap so eligible qualified reads outside
        # an unrestricted sample cap are still resolved (Round 42 M4).
        nb_groups = [[str(x) for x in notebook_read_ids if str(x)]] if notebook_read_ids is not None else None
        ws_scope_ids = list(read_ids) if read_ids is not None else (list(notebook_read_ids) if notebook_read_ids is not None else None)
        q_lookup = AnalysisReadQuery.from_request(
            state,
            chrom=chrom,
            start=start,
            end=end,
            spanning=spanning,
            dataset_id=ds_id,
            sample_seed=sample_seed,
            include_methylation=False,
            include_layers=False,
            lift_hap_by_dataset=({ds_id: lift_hap} if lift_hap else None),
        )
        with using_assigned_cluster_reads(), (
            preserving_conjunctive_filter_groups(nb_groups) if (read_ids is not None and nb_groups is not None) else nullcontext()
        ):
            ws_lookup = q_lookup.build_working_set(state, ds_id, read_ids=ws_scope_ids)
        for r in (ws_lookup.reads or ()):
            aid = r.get("analysis_id")
            if aid:
                qname_by_aid[str(aid)] = str(r.get("id") or "")

    def _filter_assignments_scope(
        assigns: dict,
        scope_ids: Sequence[str],
        record_placements: dict[str, Optional[set[str]]],
    ) -> dict:
        from services.lift.cohort import record_key
        from services.read_selection import (
            ordinary_filter_aliases,
            read_matches_ordinary_filter,
            with_graph_record_keys,
        )
        raw_wanted = {str(read_id) for read_id in scope_ids if str(read_id)}
        if not raw_wanted:
            return {}
        # Expand record keys ONLY for graph "primary" identities (with_graph_record_keys),
        # keeping linear lift-cohort placements (chain0 vs chain1) strictly separate (Round 36 M9),
        # while tracking exact linear placement intersections across multiple scopes so disjoint
        # linear restrictions on the same graph record (e.g., chain0 & chain1) drop it (Round 43 M2).
        wanted = set(with_graph_record_keys(raw_wanted))
        placements_by_record: dict[str, set[str]] = {}
        for rid in raw_wanted:
            rk = record_key(rid)
            if rk:
                placements_by_record.setdefault(rk, set()).add(rid)
        aliases = ordinary_filter_aliases(wanted)
        out = {}
        for read_id, cluster in assigns.items():
            rid_s = str(read_id)
            resolved_qn = qname_by_aid.get(rid_s) or _qname(rid_s)
            if rid_s.startswith("lift-record:v1 "):
                broad_match = rid_s in wanted or resolved_qn in wanted
                narrow_set = placements_by_record.get(rid_s)
                if not broad_match and not narrow_set:
                    continue
                prev = record_placements.get(rid_s)
                if broad_match:
                    # Broad scope preserves whatever placement restriction prior scopes already imposed.
                    pass
                else:
                    next_set = set(narrow_set) if prev is None else (prev & narrow_set)
                    if not next_set:
                        continue
                    record_placements[rid_s] = next_set
                out[read_id] = cluster
            elif rid_s.startswith("lift-cohort:v1 "):
                rk = record_key(rid_s)
                if rid_s in wanted or (rk and rk in wanted) or resolved_qn in wanted:
                    out[read_id] = cluster
            elif (
                read_matches_ordinary_filter(rid_s, wanted, aliases)
                or read_matches_ordinary_filter(resolved_qn, wanted, aliases)
            ):
                out[read_id] = cluster
        return out
    record_placements: dict[str, Optional[set[str]]] = {}
    if read_ids is not None:
        cluster_assignments = _filter_assignments_scope(cluster_assignments, read_ids, record_placements)
    if notebook_read_ids is not None:
        cluster_assignments = _filter_assignments_scope(cluster_assignments, notebook_read_ids, record_placements)
    element_info = dataset.cluster_element_info
    # Stored patterns describe the dataset's latest clustering. An override for
    # another branch (or a copy clustered on its own) can reuse the same cluster
    # IDs for other reads, so its patterns are rebuilt from its own members below.
    if cluster_assignments_override is not None:
        stored = dataset.cluster_assignments or {}
        if any(stored.get(read_id) != cluster for read_id, cluster in cluster_assignments_override.items()):
            element_info = None

    if not cluster_assignments:
        return {"cluster_order": [], "read_sort_order": []}

    unique_clusters = sorted(set(cluster_assignments.values()))
    if len(unique_clusters) <= 1:
        return {"cluster_order": unique_clusters, "read_sort_order": []}

    # (Clusterings stored before the compact path returned patterns have None.)
    if element_info and element_info.get("cluster_patterns"):
        cluster_patterns = element_info["cluster_patterns"]
        pattern_vectors = []
        cluster_ids = []
        for cluster_id in unique_clusters:
            if cluster_id in cluster_patterns:
                pattern_vectors.append(cluster_patterns[cluster_id])
                cluster_ids.append(cluster_id)

        if len(pattern_vectors) >= 2:
            try:
                from scipy.cluster.hierarchy import linkage, leaves_list
                from scipy.spatial.distance import pdist

                x = np.array(pattern_vectors, dtype=np.float32)
                distances = pdist(x, metric="hamming")
                z = linkage(distances, method="average", optimal_ordering=True)
                leaf_order = leaves_list(z)
                sorted_clusters = [cluster_ids[i] for i in leaf_order]
                for cluster in unique_clusters:
                    if cluster not in sorted_clusters:
                        sorted_clusters.append(cluster)
                return {"cluster_order": sorted_clusters, "read_sort_order": []}
            except (ImportError, Exception) as exc:
                print(f"  {ds_id}: pattern similarity failed ({exc}), falling back")

        def pattern_sort_key(cluster_id):
            pattern = cluster_patterns.get(cluster_id, [])
            n_open = sum(pattern) if pattern else 0
            return (-n_open, tuple(pattern) if pattern else ())

        sorted_clusters = sorted(unique_clusters, key=pattern_sort_key)
        return {"cluster_order": sorted_clusters, "read_sort_order": []}

    peak_regions = dataset.cluster_peak_regions or peak_regions_override
    if chrom and start is not None and end is not None and peak_regions:
        try:
            from scipy.cluster.hierarchy import linkage, leaves_list
            from scipy.spatial.distance import pdist

            chrom_t = state.translate_chrom(chrom)
            # A lifted dataset's rows in its analysis cohort, keyed as its clustering is (cohort identities).
            from contextlib import nullcontext
            from services.lift.cohort import using_lift_cohort
            from services.working_sets import preserving_conjunctive_filter_groups
            nb_groups = [[str(x) for x in notebook_read_ids if str(x)]] if notebook_read_ids is not None else None
            ws_read_ids = read_ids if read_ids is not None else (list(notebook_read_ids) if notebook_read_ids is not None else None)
            with using_lift_cohort("analysis", lift_hap), (
                preserving_conjunctive_filter_groups(nb_groups) if (read_ids is not None and nb_groups is not None) else nullcontext()
            ):
                working_set = state.build_working_set(
                    ds_id,
                    chrom_t,
                    start,
                    end,
                    spanning,
                    read_ids=ws_read_ids,
                    sample_seed=sample_seed,
                )
            if working_set.reads:
                rel_peaks = [(p["start"] - start, p["end"] - start) for p in peak_regions]
                # The same features the clustering was built from: each peak's
                # mode, and the run's feature rules and subnucleosomal threshold.
                settings = getattr(dataset, "cluster_feature_settings", None) or {}
                feature_rules = settings.get("cluster_feature_rules") or None
                feature_kwargs = {}
                if feature_rules:
                    from services.clustering_endpoint import build_cluster_rule_context
                    feature_kwargs = dict(
                        cluster_feature_rules=feature_rules,
                        cluster_rule_context=build_cluster_rule_context(state, chrom_t, start, end),
                    )
                # Molecule metric columns rank against the cohort the clustering was fitted on, not these reads.
                if settings.get("metric_cohort"):
                    feature_kwargs["metric_cohort"] = settings["metric_cohort"]
                x, read_ids, _peak_widths, _ = extract_features_from_compact(
                    # Saved footprint-class features look reads up by dataset
                    # and chromosome (as cluster_all tags them).
                    [{**read, '_consensus_dataset_id': ds_id, '_consensus_chrom': chrom_t}
                     for read in working_set.reads],
                    rel_peaks,
                    start,
                    step=10,
                    subnucleosomal_threshold=settings.get("subnucleosomal_threshold", 90),
                    peak_modes=[p.get("mode") or "accessibility" for p in peak_regions],
                    **feature_kwargs,
                )
                if x.size > 0 and len(read_ids) > 0:
                    read_id_to_idx = {rid: i for i, rid in enumerate(read_ids)}
                    # A graph run's labels are record keys: each names its record's rows (graph features review).
                    from services.lift.cohort import record_key
                    for i, rid in enumerate(read_ids):
                        rk = record_key(rid)
                        if rk and rk not in read_id_to_idx:
                            read_id_to_idx[rk] = i
                    cluster_centroids = []
                    cluster_ids = []
                    for cluster_id in unique_clusters:
                        indices = [
                            read_id_to_idx[read_id]
                            for read_id, cluster in cluster_assignments.items()
                            if cluster == cluster_id and read_id in read_id_to_idx
                        ]
                        if indices:
                            cluster_centroids.append(x[indices].mean(axis=0))
                            cluster_ids.append(cluster_id)
                    if len(cluster_centroids) >= 2:
                        centroids_arr = np.array(cluster_centroids)
                        distances = pdist(centroids_arr, metric="euclidean")
                        z = linkage(distances, method="average", optimal_ordering=True)
                        leaf_order = leaves_list(z)
                        sorted_clusters = [cluster_ids[i] for i in leaf_order]
                        for cluster in unique_clusters:
                            if cluster not in sorted_clusters:
                                sorted_clusters.append(cluster)
                        return {"cluster_order": sorted_clusters, "read_sort_order": []}
        except (ImportError, Exception) as exc:
            print(f"  {ds_id}: centroid clustering failed ({exc})")

    cluster_sizes = {}
    for cluster in cluster_assignments.values():
        cluster_sizes[cluster] = cluster_sizes.get(cluster, 0) + 1
    sorted_clusters = sorted(unique_clusters, key=lambda cluster: -cluster_sizes.get(cluster, 0))
    return {"cluster_order": sorted_clusters, "read_sort_order": []}
