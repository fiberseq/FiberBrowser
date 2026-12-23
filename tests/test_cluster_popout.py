"""Backend & integration tests for cluster pop-outs as first-class native BAM datasets (3.2).

Covers:
- Private indexed BAM materialization (exact members, zero parent-only reads, scratch paths hidden).
- Primary acceptance workflow: from one BAM, cluster on enhancer accessibility, pop out two clusters
  separately, co-cluster their TFs in ONE /api/cluster_all fit, verify separate dataset groups in
  metaprofiles, compact reads, read stats, window quant / quantify, BAM export, Hub scan planning,
  and Find classes / consensus shared-molecule protection (disjoint allowed, overlap refused).
- Linked two-dataset pop-out (WT + KO -> "WT · Cluster N", "KO · Cluster N", never pooled).
- Multi-cluster union vs separate, fit-only vs current (refill), hidden / filtered / notebook scope.
- Follow mode (grows on zoom-out via refill, retains starting reads, pauses when source fit changes
  or closes) vs Freeze mode (exact starting molecules, refuses refresh) & outside-fitted-region.
- Session v2.1 export/import round-trip, relinking, and fingerprint mismatch refusal.
- Capability refusals (BigBed, meta:, live-lift, empty scope, >max_created, atomic rollback).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pysam
import pytest
from fastapi.testclient import TestClient

from server import app
from services.cluster_popout import (
    freeze_read_pool_for_request,
    get_read_pool_payload,
    pop_out_clusters_for_request,
    refresh_read_pool_for_request,
)
from services.read_pools import ReadPoolError, membership_digest
from state.browser_state import BrowserState
from state.dependencies import get_jupyter_state, get_state
from models.domain import JupyterState


def _write_synthetic_cluster_bam(path: Path, *, prefix: str = "r", chrom: str = "chr1", chrom_len: int = 50_000) -> dict:
    """Create an indexed BAM with clear enhancer accessibility clusters AND distinct TF footprints,
    plus a parent-only cluster, extra wider-window reads (for Follow zoom-out), and duplicate/qcfail/uncalled reads.

    Enhancer peaks (origin window 10_000..12_000):
      - Enhancer X: 10_400..10_700 (MSP/accessible on X-only and X+Y)
      - Enhancer Y: 11_200..11_500 (MSP/accessible on X+Y only)
    TF peaks inside origin window:
      - TF1: 10_800..10_860 (tf footprint on half of X-only & half of X+Y)
      - TF2: 11_000..11_060 (tf footprint on the other half)
    Groups (all spanning 9_800..12_200 unless noted):
      - 12 reads `{prefix}_xonly_0..11`: accessible at X only (MSP 10400..10700), alternating TF1/TF2
      - 12 reads `{prefix}_xy_0..11`: accessible at X and Y (MSP 10400..10700 + 11200..11500), alternating TF1/TF2
      - 10 reads `{prefix}_closed_0..9`: parent-only closed reads (no MSP at X or Y)
      - 6 reads `{prefix}_outer_xy_0..5`: start at 9_200..11_600 (wait: start at 8_500..11_700 -> overlap
        origin? No, let's place them at 10_350..13_500 vs 8_000..10_200! For Follow zoom-out to pick up
        NEW reads that overlap the fitted enhancer peaks when zooming out with `spanning=False` or
        in a wider window where the fit ran on a tighter window, place 6 extra X+Y reads spanning
        10_400..13_200 and fit initially on 10_300..11_600 with spanning=True, or place reads starting at
        11_450..13_500 overlapping Enhancer Y in a zoomed-out window!)
      - 2 duplicate reads (`flag=0x400`), 2 qcfail reads (`flag=0x200`), 2 uncalled reads (no ns/nl/MA)
    """
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}

    def _make_read(name: str, rstart: int, rlen: int, *, msps: list[tuple[int, int]], tfs: list[tuple[int, int]],
                   flag: int = 0, called: bool = True) -> pysam.AlignedSegment:
        a = pysam.AlignedSegment()
        a.query_name = name
        a.query_sequence = "A" * rlen
        a.flag = flag
        a.reference_id = 0
        a.reference_start = rstart
        a.mapping_quality = 60
        a.cigar = ((0, rlen),)
        a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
        if not called:
            return a
        # Nucleosomes every 190 bp away from MSPs/TFs so every called read has >= 8 footprints (passes min_footprints=5).
        nucs: list[tuple[int, int]] = []
        pos = rstart + 30
        while pos + 150 < rstart + rlen - 30:
            overlaps_open = any(pos < e and pos + 150 > s for s, e in msps + tfs)
            if not overlaps_open:
                nucs.append((pos, pos + 150))
            pos += 190
        # Build legacy ns/nl + as/al + MA/AQ tags (standard FiberHMM format).
        ns = [s - rstart for s, _ in nucs]
        nl = [e - s for s, e in nucs]
        a.set_tag("ns", ns)
        a.set_tag("nl", nl)
        if msps:
            a.set_tag("as", [s - rstart for s, _ in msps])
            a.set_tag("al", [e - s for s, e in msps])
        # Build MA tag with nuc., tf., msp. layers (SAM MA spec: "<rlen>;<layer>.:<1based-start>-<len>,...").
        ma_parts = []
        if nucs:
            ma_parts.append("nuc.:" + ",".join(f"{s - rstart + 1}-{e - s}" for s, e in nucs))
        if tfs:
            ma_parts.append("tf.:" + ",".join(f"{s - rstart + 1}-{e - s}" for s, e in tfs))
        if msps:
            ma_parts.append("msp.:" + ",".join(f"{s - rstart + 1}-{e - s}" for s, e in msps))
        if ma_parts:
            a.set_tag("MA", f"{rlen};" + ";".join(ma_parts), "Z")
        return a

    records = []
    groups: dict[str, list[str]] = {"xonly": [], "xy": [], "closed": [], "outer_xy": [], "filtered": []}

    for i in range(12):
        name = f"{prefix}_xonly_{i:02d}"
        tf = [(10_810, 10_850)] if i < 6 else [(11_010, 11_050)]
        records.append(_make_read(name, 9_800, 2_500, msps=[(10_400, 10_700)], tfs=tf))
        groups["xonly"].append(name)

    for i in range(12):
        name = f"{prefix}_xy_{i:02d}"
        tf = [(10_810, 10_850)] if i < 6 else [(11_010, 11_050)]
        records.append(_make_read(name, 9_800, 2_500, msps=[(10_400, 10_700), (11_200, 11_500)], tfs=tf))
        groups["xy"].append(name)

    for i in range(10):
        name = f"{prefix}_closed_{i:02d}"
        records.append(_make_read(name, 9_800, 2_500, msps=[], tfs=[]))
        groups["closed"].append(name)

    # Extra X+Y reads starting at 11_300..14_000 (don't overlap origin 10_300..11_000, DO overlap widened 10_300..12_000!).
    # Wait: make them overlap Enhancer X when zoomed out? For Follow zoom-out test:
    # Fit on 10_200..11_700 with spanning=False, where initial window is 10_350..11_150? Better:
    # Put 6 outer X+Y reads at 11_350..14_000 (accessible at Y 11_200..11_500, so NOT overlapping 10_300..11_300,
    # or even cleaner: origin window = 10_000..11_600 and outer reads at 11_650..14_200? No, refill assigns reads
    # overlapping the fitted peaks! So put Enhancer X at 10_400..10_700, Enhancer Y at 11_200..11_500,
    # origin window = 10_000..11_100? Then Y isn't inside origin!
    # Cleanest geometry: Enhancer X at 10_400..10_700, Enhancer Y at 11_200..11_500;
    # origin window = 10_300..11_600; outer_xy reads span 9_600..12_400 and we fit initially on a subset
    # (or initial window 10_450..11_450 with spanning=False, and outer_xy reads start at 11_460..14_000 overlapping
    # Enhancer Y [11_200..11_500]!).
    for i in range(6):
        name = f"{prefix}_outer_xy_{i:02d}"
        # Starts at 11_010: does not overlap narrower origin [10_000..11_000], has a flanking nucleosome at
        # 11_040..11_190 before peak Y [11_200..11_500] so it fully spans peak Y when zoomed out!
        records.append(_make_read(name, 11_010, 2_600, msps=[(11_200, 11_500)], tfs=[(11_800, 11_840)]))
        groups["outer_xy"].append(name)

    # Filtered reads overlapping origin: 2 duplicates, 2 qcfail, 2 uncalled.
    for i in range(2):
        dup = f"{prefix}_dup_{i}"
        records.append(_make_read(dup, 9_800, 2_500, msps=[(10_400, 10_700)], tfs=[(10_810, 10_850)], flag=0x400))
        groups["filtered"].append(dup)
        qf = f"{prefix}_qcfail_{i}"
        records.append(_make_read(qf, 9_800, 2_500, msps=[(10_400, 10_700)], tfs=[(10_810, 10_850)], flag=0x200))
        groups["filtered"].append(qf)
        unc = f"{prefix}_uncalled_{i}"
        records.append(_make_read(unc, 9_800, 2_500, msps=[], tfs=[], called=False))
        groups["filtered"].append(unc)

    records.sort(key=lambda r: (r.reference_id, r.reference_start))
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for r in records:
            out.write(r)
    pysam.index(str(path))
    return groups


@pytest.fixture
def isolated_pool_env(tmp_path, monkeypatch):
    pool_dir = tmp_path / "read_pools"
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(pool_dir))
    return pool_dir


def _make_client_with_state(state: BrowserState, jupyter: JupyterState | None = None):
    from services.local_auth import auth_headers
    jstate = jupyter or JupyterState()
    app.dependency_overrides[get_state] = lambda: state
    app.dependency_overrides[get_jupyter_state] = lambda: jstate
    return TestClient(app, headers=auth_headers())


def test_popout_materialization_cocluster_and_downstream_isolation(tmp_path, isolated_pool_env):
    """Required acceptance workflow (backend + cross-analysis):
    1 BAM -> cluster on enhancers X & Y -> pop out X-only and X+Y separately ->
    co-cluster their TFs in ONE /api/cluster_all fit -> verify two dataset groups in
    compact reads, metaprofiles, read stats, window_quant, BAM export, Hub scan planning,
    and consensus shared-molecule protection, with ZERO parent-only reads anywhere.
    """
    bam_path = tmp_path / "wt.bam"
    groups = _write_synthetic_cluster_bam(bam_path, prefix="wt")

    state = BrowserState(None, reference_only=True)
    ds = state.add_dataset("wt", str(bam_path), label="WT")
    client = _make_client_with_state(state)
    try:
        # 1. Cluster on enhancer peaks X (10400..10700) and Y (11200..11400) in origin 10000..11450.
        fit_resp = client.post(
            "/api/cluster_all?chrom=chr1&start=10000&end=11450&spanning=false&min_footprints=5",
            json={
                "dataset_ids": [ds.id],
                "method": "combinatorial",
                "peak_regions": [
                    {"start": 10_400, "end": 10_700, "mode": "accessibility"},
                    {"start": 11_200, "end": 11_400, "mode": "accessibility"},
                ],
                "sample_seed": "popout-test-seed",
            },
        )
        assert fit_resp.status_code == 200, fit_resp.text
        fit_data = fit_resp.json()
        assigns = fit_data["results"][ds.id]["assignments"]
        # Identify X-only, X+Y, and closed cluster IDs from known reads.
        cid_xonly = assigns[groups["xonly"][0]]
        cid_xy = assigns[groups["xy"][0]]
        cid_closed = assigns[groups["closed"][0]]
        assert len({cid_xonly, cid_xy, cid_closed}) == 3

        # 2. Pop out X-only and X+Y separately (default follow mode).
        pop_resp = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [
                    {
                        "source_dataset_id": ds.id,
                        "cluster_ids": [cid_xonly, cid_xy],
                        "combine": "separate",
                        "mode": "follow",
                        "membership": "current",
                        "origin": {"chrom": "chr1", "start": 10_000, "end": 11_400},
                    }
                ]
            },
        )
        assert pop_resp.status_code == 200, pop_resp.text
        pop_data = pop_resp.json()
        assert pop_data["success"] is True
        assert len(pop_data["datasets"]) == 2
        pop_ids = [d["id"] for d in pop_data["datasets"]]
        pop_by_cluster = {d["read_pool"]["cluster_ids"][0]: d for d in pop_data["datasets"]}
        d_xonly = pop_by_cluster[cid_xonly]
        d_xy = pop_by_cluster[cid_xy]

        # Scratch BAM paths are never exposed in API dataset listing.
        assert d_xonly["path"] == "" and d_xonly["paths"] == []
        assert d_xy["path"] == "" and d_xy["paths"] == []
        assert d_xonly["data_type"] == "bam" and d_xy["data_type"] == "bam"
        assert d_xonly["read_pool"]["count"] == len(groups["xonly"])
        assert d_xy["read_pool"]["count"] == len(groups["xy"])
        assert d_xonly["read_pool"]["membership_digest"] == membership_digest(groups["xonly"])
        assert d_xy["read_pool"]["membership_digest"] == membership_digest(groups["xy"])

        # Direct pysam check on the private materialized BAMs: exact molecules, zero parent-only/filtered reads.
        parent_only_set = set(groups["closed"]) | set(groups["filtered"]) | set(groups["outer_xy"])
        for did, expected_names in ((d_xonly["id"], set(groups["xonly"])), (d_xy["id"], set(groups["xy"]))):
            mat_ds = state.datasets[did]
            assert len(mat_ds.paths) == 1
            assert os.path.isfile(mat_ds.paths[0]) and os.path.isfile(mat_ds.paths[0] + ".bai")
            with pysam.AlignmentFile(mat_ds.paths[0], "rb") as fh:
                actual_names = {r.query_name for r in fh.fetch(until_eof=True)}
            assert actual_names == expected_names
            assert actual_names.isdisjoint(parent_only_set)

        # 3. Co-cluster TF footprints across the TWO pop-outs in ONE /api/cluster_all fit!
        tf_resp = client.post(
            "/api/cluster_all?chrom=chr1&start=10000&end=11400&spanning=false&min_footprints=5",
            json={
                "dataset_ids": [d_xonly["id"], d_xy["id"]],
                "method": "combinatorial",
                "peak_regions": [
                    {"start": 10_800, "end": 10_860, "mode": "tf"},
                    {"start": 11_000, "end": 11_060, "mode": "tf"},
                ],
                "sample_seed": "tf-cocluster-seed",
            },
        )
        assert tf_resp.status_code == 200, tf_resp.text
        tf_data = tf_resp.json()
        assert set(tf_data["results"].keys()) == {d_xonly["id"], d_xy["id"]}
        assert state.datasets[d_xonly["id"]].cluster_fit_id == state.datasets[d_xy["id"]].cluster_fit_id
        tf_xonly_reads = set(tf_data["results"][d_xonly["id"]]["assignments"].keys())
        tf_xy_reads = set(tf_data["results"][d_xy["id"]]["assignments"].keys())
        assert tf_xonly_reads == set(groups["xonly"])
        assert tf_xy_reads == set(groups["xy"])
        assert tf_xonly_reads.isdisjoint(parent_only_set)
        assert tf_xy_reads.isdisjoint(parent_only_set)
        assert tf_xonly_reads.isdisjoint(tf_xy_reads)

        # 4. Downstream consumer checks — ZERO parent-only reads anywhere!
        # (a) /api/reads/compact
        for did, expected_names in ((d_xonly["id"], set(groups["xonly"])), (d_xy["id"], set(groups["xy"]))):
            cr = client.get(f"/api/reads/compact?chrom=chr1&start=10000&end=11400&dataset_id={did}&spanning=false&min_footprints=5")
            assert cr.status_code == 200
            got = {r["id"] for r in cr.json()["reads"]}
            assert got == expected_names

        # (b) /api/meta (metaprofile) + /api/coverage
        for did, expected_n in ((d_xonly["id"], len(groups["xonly"])), (d_xy["id"], len(groups["xy"]))):
            mr = client.get(f"/api/meta?chrom=chr1&start=10000&end=11400&dataset_id={did}&spanning=false&min_footprints=5")
            assert mr.status_code == 200
            assert mr.json().get("dataset_id") == did
            assert len(mr.json().get("nucleosome_profile") or []) > 0
            cov = client.get(f"/api/coverage?chrom=chr1&start=10000&end=11400&dataset_id={did}&spanning=false&min_footprints=5")
            assert cov.status_code == 200
            assert max(cov.json().get("coverage") or [0]) == expected_n

        # (c) /api/reads/stats
        sr = client.post(
            "/api/reads/stats?chrom=chr1&start=10000&end=11400&spanning=false&min_footprints=5",
            json={
                "read_ids_by_dataset": {
                    d_xonly["id"]: list(groups["xonly"]) + list(groups["closed"]),
                    d_xy["id"]: list(groups["xy"]) + list(groups["closed"]),
                },
            },
        )
        assert sr.status_code == 200, sr.text
        stats_reads = {r["read_id"] for r in sr.json().get("per_read", [])}
        assert stats_reads == set(groups["xonly"]) | set(groups["xy"])
        assert stats_reads.isdisjoint(parent_only_set)

        # (d) /api/meta_locus/quantify (Window Quantify: two separate dataset groups, zero parent-only reads!)
        qr = client.post(
            "/api/meta_locus/quantify?min_footprints=5",
            json={
                "region": "chr1:10000-11400",
                "dataset_ids": [d_xonly["id"], d_xy["id"]],
                "window_genomic": [10_000, 11_400],
                "min_footprints": 5,
                "spec": {
                    "comparison": "datasets",
                    "measures": ["layer:tf", "layer:msp"],
                    "readSource": "fetch",
                },
            },
        )
        assert qr.status_code == 200, qr.text
        qdata = qr.json()
        qgroups = (qdata.get("result") or {}).get("groups") or []
        assert len(qgroups) == 2
        assert {g["id"] for g in qgroups} == {f"ds:{d_xonly['id']}", f"ds:{d_xy['id']}"}
        counts_seen = sorted(int(v["used"]) for v in (qdata.get("sampled") or {}).values())
        assert counts_seen == [len(groups["xonly"]), len(groups["xy"])]

        # (e) /api/reads/export_bam on pop-out
        er = client.post(
            "/api/reads/export_bam?min_footprints=5",
            json={
                "dataset_id": d_xonly["id"],
                "chrom": "chr1",
                "start": 10_000,
                "end": 11_400,
                "read_ids": list(groups["xonly"]) + list(groups["closed"]),  # even naming parent-only reads cannot leak them!
            },
        )
        assert er.status_code == 200, er.text
        exp_bam = tmp_path / "exported_xonly.bam"
        exp_bam.write_bytes(er.content)
        with pysam.AlignmentFile(str(exp_bam), "rb") as fh:
            exp_names = {r.query_name for r in fh.fetch(until_eof=True)}
        assert exp_names == set(groups["xonly"])
        assert exp_names.isdisjoint(parent_only_set)

        # (f) Hub scan planning: distinct content_ids for the two pop-outs and parent
        from services.scan.planning import _dataset_inputs
        scan_inputs = _dataset_inputs(state, [ds.id, d_xonly["id"], d_xy["id"]])
        cids = [inp["content_ids"][0] for inp in scan_inputs]
        assert len(set(cids)) == 3

        # (g) Consensus shared-molecule protection: disjoint pop-outs pass, overlapping pop-out vs parent refuses!
        from services.consensus_molecules import resolve_shared_molecules
        disjoint_payload = [
            {"dataset_id": d_xonly["id"], "paths": state.datasets[d_xonly["id"]].paths},
            {"dataset_id": d_xy["id"], "paths": state.datasets[d_xy["id"]].paths},
        ]
        removed_disjoint, warning = resolve_shared_molecules(state, disjoint_payload, {"chrom": "chr1", "start": 10_000, "end": 11_400})
        assert removed_disjoint == {} and warning is None
        overlap_payload = [
            {"dataset_id": ds.id, "paths": ds.paths},
            {"dataset_id": d_xonly["id"], "paths": state.datasets[d_xonly["id"]].paths},
        ]
        with pytest.raises(ValueError, match="same molecules"):
            resolve_shared_molecules(state, overlap_payload, {"chrom": "chr1", "start": 10_000, "end": 11_400})

        # 5. Alias deletion cleans up pool registry cleanly.
        del_resp = client.delete(f"/api/datasets/{d_xy['id']}")
        assert del_resp.status_code == 200 and del_resp.json()["success"] is True
        assert d_xy["id"] not in state.datasets
        assert client.get(f"/api/datasets/{d_xy['id']}/read_pool").status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_linked_two_dataset_popout_and_union_vs_separate(tmp_path, isolated_pool_env):
    """Linked two-dataset co-clustering: popping cluster N pops it out of WT and KO as separate datasets
    ('WT · Cluster N' and 'KO · Cluster N'), never pooled."""
    wt_bam = tmp_path / "wt.bam"
    ko_bam = tmp_path / "ko.bam"
    wt_groups = _write_synthetic_cluster_bam(wt_bam, prefix="wt")
    ko_groups = _write_synthetic_cluster_bam(ko_bam, prefix="ko")

    state = BrowserState(None, reference_only=True)
    wt = state.add_dataset("wt", str(wt_bam), label="WT")
    ko = state.add_dataset("ko", str(ko_bam), label="KO")
    client = _make_client_with_state(state)
    try:
        fit = client.post(
            "/api/cluster_all?chrom=chr1&start=10000&end=11450&spanning=false&min_footprints=5",
            json={
                "dataset_ids": [wt.id, ko.id],
                "method": "combinatorial",
                "peak_regions": [
                    {"start": 10_400, "end": 10_700, "mode": "accessibility"},
                    {"start": 11_200, "end": 11_400, "mode": "accessibility"},
                ],
                "sample_seed": "linked-seed",
            },
        ).json()
        cid_x = fit["results"][wt.id]["assignments"][wt_groups["xonly"][0]]
        cid_xy = fit["results"][wt.id]["assignments"][wt_groups["xy"][0]]
        assert fit["results"][ko.id]["assignments"][ko_groups["xonly"][0]] == cid_x

        # Linked pop-out of cid_x from WT and KO -> two separate datasets!
        resp = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [
                    {"source_dataset_id": wt.id, "cluster_ids": [cid_x], "combine": "union", "origin": {"chrom": "chr1", "start": 10_000, "end": 11_400}},
                    {"source_dataset_id": ko.id, "cluster_ids": [cid_x], "combine": "union", "origin": {"chrom": "chr1", "start": 10_000, "end": 11_400}},
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        created = resp.json()["datasets"]
        assert [d["label"] for d in created] == [f"WT · Cluster {cid_x}", f"KO · Cluster {cid_x}"]
        assert created[0]["read_pool"]["membership_digest"] == membership_digest(wt_groups["xonly"])
        assert created[1]["read_pool"]["membership_digest"] == membership_digest(ko_groups["xonly"])

        # Union of two clusters on WT -> single dataset holding union, with collision-free naming on repeat.
        u_resp = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [
                    {"source_dataset_id": wt.id, "cluster_ids": [cid_x, cid_xy], "combine": "union", "origin": {"chrom": "chr1", "start": 10_000, "end": 11_400}},
                ]
            },
        )
        assert u_resp.status_code == 200
        u_ds = u_resp.json()["datasets"][0]
        assert u_ds["read_pool"]["count"] == len(wt_groups["xonly"]) + len(wt_groups["xy"])
        assert u_ds["read_pool"]["membership_digest"] == membership_digest(wt_groups["xonly"] + wt_groups["xy"])
    finally:
        app.dependency_overrides.clear()


def test_follow_vs_freeze_and_outside_fitted_region_and_fit_vs_refill(tmp_path, isolated_pool_env):
    """Verify Follow grows on zoom-out via refill, Freeze does not, outside-fitted-region keeps frozen
    molecules without parent reads, and fit-only vs current (with refill) membership counts."""
    bam_path = tmp_path / "wt.bam"
    groups = _write_synthetic_cluster_bam(bam_path, prefix="wt")

    state = BrowserState(None, reference_only=True)
    wt = state.add_dataset("wt", str(bam_path), label="WT")
    client = _make_client_with_state(state)
    try:
        # Fit on 10_000..11_600 over peak Y (11_200..11_500), then pop out from narrower origin 10_000..11_250
        # (where outer_xy starting at 11_260 is NOT yet in view!).
        fit_resp = client.post(
            "/api/cluster_all?chrom=chr1&start=10000&end=11600&spanning=false&min_footprints=5",
            json={
                "dataset_ids": [wt.id],
                "method": "combinatorial",
                "peak_regions": [
                    {"start": 11_200, "end": 11_500, "mode": "accessibility"},
                ],
                "sample_seed": "follow-seed",
            },
        )
        assert fit_resp.status_code == 200
        fit = fit_resp.json()
        assigns = fit["results"][wt.id]["assignments"]
        cid_open_y = assigns[groups["xy"][0]]
        origin_assigns = {r: c for r, c in assigns.items() if r not in groups["outer_xy"]}

        # Simulate active refill by using a subset as fit_assignments vs origin_assigns as assignments.
        fit_subset = {r: origin_assigns[r] for r in groups["xy"][:8]}
        current_full = dict(origin_assigns)

        # (1) Membership 'fit' vs 'current' breakdown.
        pop_fit = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [{
                    "source_dataset_id": wt.id,
                    "cluster_ids": [cid_open_y],
                    "combine": "union",
                    "mode": "freeze",
                    "membership": "fit",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 11_000},
                    "assignments": current_full,
                    "fit_assignments": fit_subset,
                }]
            },
        ).json()["datasets"][0]
        assert pop_fit["read_pool"]["count"] == 8
        assert pop_fit["read_pool"]["fit_count"] == 8
        assert pop_fit["read_pool"]["refill_count"] == 0

        pop_follow = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [{
                    "source_dataset_id": wt.id,
                    "cluster_ids": [cid_open_y],
                    "combine": "union",
                    "mode": "follow",
                    "membership": "current",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 11_000},
                    "assignments": current_full,
                    "fit_assignments": fit_subset,
                }]
            },
        ).json()["datasets"][0]
        assert pop_follow["read_pool"]["count"] == len(groups["xy"])
        assert pop_follow["read_pool"]["fit_count"] == 8
        assert pop_follow["read_pool"]["refill_count"] == len(groups["xy"]) - 8

        # (2) Freeze mode refuses refresh.
        fr_ref = client.post(
            f"/api/datasets/{pop_fit['id']}/read_pool/refresh?min_footprints=5",
            json={"chrom": "chr1", "start": 10_000, "end": 12_500},
        )
        assert fr_ref.status_code == 409

        # (3) Follow mode zooms out to 10_000..12_500 (still overlaps fitted peak 11_200..11_500):
        # refill assigns outer_xy reads -> pop-out grows and retains all starting reads!
        ref_resp = client.post(
            f"/api/datasets/{pop_follow['id']}/read_pool/refresh?min_footprints=5",
            json={"chrom": "chr1", "start": 10_000, "end": 12_500},
        )
        assert ref_resp.status_code == 200, ref_resp.text
        ref_data = ref_resp.json()
        assert ref_data["changed"] is True
        assert ref_data["added"] == len(groups["outer_xy"])
        assert ref_data["read_pool"]["count"] == len(groups["xy"]) + len(groups["outer_xy"])
        assert ref_data["read_pool"]["generation"] == 2
        detail = client.get(f"/api/datasets/{pop_follow['id']}/read_pool?include_members=true").json()
        assert set(detail["members"]) == set(groups["xy"]) | set(groups["outer_xy"])
        assert set(detail["starting_members"]) == set(groups["xy"])

        # (4) Outside fitted region (chr1:30_000-35_000): Follow keeps frozen molecules, adds 0 reads!
        away_resp = client.post(
            f"/api/datasets/{pop_follow['id']}/read_pool/refresh?min_footprints=5",
            json={"chrom": "chr1", "start": 30_000, "end": 35_000},
        )
        assert away_resp.status_code == 200
        assert away_resp.json()["outside_fitted_region"] is True
        assert away_resp.json()["changed"] is False

        # (5) Freezing a Follow pop-out switches mode to freeze.
        freeze_resp = client.post(f"/api/datasets/{pop_follow['id']}/read_pool/freeze")
        assert freeze_resp.status_code == 200
        assert freeze_resp.json()["read_pool"]["mode"] == "freeze"
        assert client.post(
            f"/api/datasets/{pop_follow['id']}/read_pool/refresh?min_footprints=5",
            json={"chrom": "chr1", "start": 9_000, "end": 13_000},
        ).status_code == 409
    finally:
        app.dependency_overrides.clear()


def test_popout_scopes_hidden_notebook_and_capability_refusals(tmp_path, isolated_pool_env):
    """Hidden reads, notebook read filters, BigBed/meta:/live-lift refusals, and atomic batch failure."""
    bam_path = tmp_path / "wt.bam"
    groups = _write_synthetic_cluster_bam(bam_path, prefix="wt")

    state = BrowserState(None, reference_only=True)
    wt = state.add_dataset("wt", str(bam_path), label="WT")
    jstate = JupyterState()
    # Restrict notebook filter to first 8 xonly reads; also exclude 2 of them via exclude_read_ids -> 6 survive!
    jstate.read_filter = {wt.id: list(groups["xonly"][:8])}
    client = _make_client_with_state(state, jstate)
    try:
        assigns = {r: 0 for r in groups["xonly"]}
        resp = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [{
                    "source_dataset_id": wt.id,
                    "cluster_ids": [0],
                    "combine": "union",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 11_400},
                    "assignments": assigns,
                    "exclude_read_ids": list(groups["xonly"][:2]),
                }]
            },
        )
        assert resp.status_code == 200, resp.text
        pool = resp.json()["pools"][0]
        expected = groups["xonly"][2:8]
        assert pool["count"] == len(expected)
        assert pool["membership_digest"] == membership_digest(expected)

        # Refusal: meta: chrom
        r_meta = client.post(
            "/api/datasets/pop_out_clusters",
            json={"sources": [{"source_dataset_id": wt.id, "cluster_ids": [0], "origin": {"chrom": "meta:abc", "start": 0, "end": 1000}, "assignments": assigns}]},
        )
        assert r_meta.status_code == 400 and "meta-locus" in r_meta.json()["detail"].lower()

        # Refusal: BigBed dataset
        bb = state.datasets["fake_bb"] = SimpleNamespace(
            id="fake_bb", label="BB", data_type="bigbed", paths=[str(tmp_path / "x.bb")],
            to_dict=lambda: {"source_identity": "bb1"},
        )
        state.dataset_order.append("fake_bb")
        r_bb = client.post(
            "/api/datasets/pop_out_clusters",
            json={"sources": [{"source_dataset_id": "fake_bb", "cluster_ids": [0], "origin": {"chrom": "chr1", "start": 10_000, "end": 11_400}, "assignments": {"r1": 0}}]},
        )
        assert r_bb.status_code == 400 and "native bam" in r_bb.json()["detail"].lower()

        # Refusal: live-lift dataset
        state.datasets["fake_lift"] = SimpleNamespace(
            id="fake_lift", label="Lifted", data_type="bam_livelift", live_lift=object(), paths=[str(bam_path)],
            to_dict=lambda: {"source_identity": "ll1"},
        )
        state.dataset_order.append("fake_lift")
        r_lift = client.post(
            "/api/datasets/pop_out_clusters",
            json={"sources": [{"source_dataset_id": "fake_lift", "cluster_ids": [0], "origin": {"chrom": "chr1", "start": 10_000, "end": 11_400}, "assignments": {"r1": 0}}]},
        )
        assert r_lift.status_code == 409

        # Atomic batch failure: second source has empty eligible reads -> first source NOT published!
        before_ids = list(state.dataset_order)
        r_batch = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [
                    {"source_dataset_id": wt.id, "cluster_ids": [0], "origin": {"chrom": "chr1", "start": 10_000, "end": 11_400}, "assignments": assigns},
                    {"source_dataset_id": wt.id, "cluster_ids": [99], "origin": {"chrom": "chr1", "start": 10_000, "end": 11_400}, "assignments": assigns},
                ]
            },
        )
        assert r_batch.status_code == 400
        assert list(state.dataset_order) == before_ids
    finally:
        app.dependency_overrides.clear()


def test_session_export_import_roundtrip_and_fingerprint_block(tmp_path, isolated_pool_env):
    """Session v2.1 saves deduplicated read_pools without scratch paths, round-trips exact membership
    even when source BAM was closed or relinked, and blocks if the source BAM was modified."""
    bam_path = tmp_path / "wt.bam"
    groups = _write_synthetic_cluster_bam(bam_path, prefix="wt")

    state = BrowserState(None, reference_only=True)
    wt = state.add_dataset("wt", str(bam_path), label="WT")
    client = _make_client_with_state(state)
    try:
        assigns = {r: 0 for r in groups["xonly"]} | {r: 1 for r in groups["xy"]}
        pop = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [{
                    "source_dataset_id": wt.id,
                    "cluster_ids": [0, 1],
                    "combine": "separate",
                    "mode": "freeze",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 11_400},
                    "assignments": assigns,
                }]
            },
        ).json()
        p0, p1 = pop["datasets"]
        # Close source dataset BEFORE exporting session to prove pop-out still restores from provenance!
        assert client.delete(f"/api/datasets/{wt.id}").status_code == 200

        exp = client.post(
            "/api/session/export",
            json={"chrom": "chr1", "start": 10_000, "end": 11_400, "frontend_state": {"panels": []}},
        )
        assert exp.status_code == 200, exp.text
        session = exp.json()
        assert session["version"] == "2.1"
        assert "read_pools" in session
        # Scratch BAM paths never appear in exported session datasets!
        for d in session["datasets"]:
            assert d["paths"] == []
            assert str(isolated_pool_env) not in json.dumps(d)
            assert d["read_pool"]["source_paths"] == [str(bam_path)]

        # Round-trip import into a fresh BrowserState!
        state2 = BrowserState(None, reference_only=True)
        client2 = _make_client_with_state(state2)
        imp = client2.post("/api/session/import", json={"session": session})
        assert imp.status_code == 200, imp.text
        imp_data = imp.json()
        assert imp_data["success"] is True
        assert imp_data["results"]["datasets_loaded"] == 2
        assert not imp_data["results"]["datasets_failed"]
        assert state2.datasets[p0["id"]].read_pool["membership_digest"] == p0["read_pool"]["membership_digest"]
        assert state2.datasets[p1["id"]].read_pool["membership_digest"] == p1["read_pool"]["membership_digest"]

        # Relinking a moved source BAM works via path_mapping.
        moved_bam = tmp_path / "moved_wt.bam"
        moved_bam.write_bytes(bam_path.read_bytes())
        (tmp_path / "moved_wt.bam.bai").write_bytes((tmp_path / "wt.bam.bai").read_bytes())
        state3 = BrowserState(None, reference_only=True)
        client3 = _make_client_with_state(state3)
        imp_rel = client3.post(
            "/api/session/import",
            json={"session": session, "path_mapping": {str(bam_path): str(moved_bam)}},
        )
        assert imp_rel.status_code == 200 and imp_rel.json()["results"]["datasets_loaded"] == 2

        # Modifying the source BAM (fingerprint mismatch) BLOCKS restoring the pool (never widens!).
        tampered_bam = tmp_path / "tampered.bam"
        _write_synthetic_cluster_bam(tampered_bam, prefix="other")
        state4 = BrowserState(None, reference_only=True)
        client4 = _make_client_with_state(state4)
        imp_bad = client4.post(
            "/api/session/import",
            json={"session": session, "path_mapping": {str(bam_path): str(tampered_bam)}},
        )
        assert imp_bad.status_code == 200
        assert imp_bad.json()["results"]["datasets_loaded"] == 0
        assert len(imp_bad.json()["results"]["datasets_failed"]) == 2
        assert "changed" in imp_bad.json()["results"]["datasets_failed"][0]["error"].lower()
    finally:
        app.dependency_overrides.clear()


def test_popout_edge_case_and_boundary_regressions(tmp_path, isolated_pool_env):
    """Regression coverage for literal QNAME collisions, verbatim SAM tags, cache repair,
    Follow scope/spanning/concurrency isolation, session pool_ref/fingerprint checks,
    metadata sanitization, boundary guards, panel genome inheritance, and server limits."""
    from services.cluster_popout import restore_read_pool_dataset
    from services.clustering_endpoint import fit_assignments
    from services.dataset_endpoint import merge_datasets_for_request, unmerge_dataset_for_request
    from services.read_pools import materialize_read_pool_bams
    from models.requests import MergeDatasetsRequest, UnmergeDatasetsRequest

    # 1. H1 (literal `r` vs `r_0` collision) + H10 (distinct SAM records with same coords & different tags)
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chr1", "LN": 50_000}]}
    col_bam = tmp_path / "collide.bam"

    def _rec(name: str, start: int, length: int = 1200, extra_tag: str | None = None) -> pysam.AlignedSegment:
        a = pysam.AlignedSegment()
        a.query_name = name
        a.query_sequence = "A" * length
        a.flag = 0
        a.reference_id = 0
        a.reference_start = start
        a.mapping_quality = 60
        a.cigar = ((0, length),)
        a.query_qualities = pysam.qualitystring_to_array("I" * length)
        nucs = [(p, p + 150) for p in range(30, length - 180, 190)]
        a.set_tag("ns", [s for s, _ in nucs])
        a.set_tag("nl", [e - s for s, e in nucs])
        a.set_tag("MA", f"{length};nuc.:" + ",".join(f"{s + 1}-{e - s}" for s, e in nucs), "Z")
        if extra_tag is not None:
            a.set_tag("zz", extra_tag, "Z")
        return a

    with pysam.AlignmentFile(str(col_bam), "wb", header=header) as out:
        out.write(_rec("r", 10_000))
        out.write(_rec("r_0", 10_000, extra_tag="copy1"))
        out.write(_rec("r_0", 10_000, extra_tag="copy2"))
    pysam.index(str(col_bam))

    mat = materialize_read_pool_bams(
        None,
        [str(col_bam)],
        [{"chrom": "chr1", "start": 10_000, "end": 11_000}],
        ["r_0"],
    )
    with pysam.AlignmentFile(mat["paths"][0], "rb") as fh:
        kept = [(r.query_name, r.get_tag("zz") if r.has_tag("zz") else None) for r in fh.fetch(until_eof=True)]
    assert kept == [("r_0", "copy1"), ("r_0", "copy2")]  # `r` excluded (H1); both `zz` variants kept (H10)

    # 2. M12: corrupt cache (missing .bai with stale ready.json) repairs itself cleanly.
    bai_path = Path(mat["paths"][0] + ".bai")
    bai_path.unlink()
    assert not bai_path.exists()
    repaired = materialize_read_pool_bams(
        None,
        [str(col_bam)],
        [{"chrom": "chr1", "start": 10_000, "end": 11_000}],
        ["r_0"],
    )
    assert os.path.isfile(repaired["paths"][0] + ".bai")

    # 3. H2 (notebook filter + exclude_read_ids + nested pool boundary on Follow refresh),
    #    H3 (widening Follow viewport with spanning=True preserves starting reads),
    #    H8 (identical members from different windows/fit_counts don't collide in session export),
    #    H9 (replacement BAM without fingerprint refused),
    #    H11 + H12 (no scratch path leak in chemistry_metadata; merge/unmerge/persist refused),
    #    M2 (empty current selection doesn't fall back to fit),
    #    M7 (fork_for_session preserves fit vs refill),
    #    M8 (panel_genomes assignment copied to pop-out),
    #    M9 (max_created clamped to server cap 8),
    #    M10 (restore rejects circular Follow dependency),
    #    L1 (closing source immediately pauses Follow pop-out).
    bam_path = tmp_path / "wt.bam"
    groups = _write_synthetic_cluster_bam(bam_path, prefix="wt")
    state = BrowserState(None, reference_only=True)
    wt = state.add_dataset("wt", str(bam_path), label="WT")

    # Attach a panel genome context to wt (M8).
    from services import panel_genomes
    with panel_genomes._LOCK:
        panel_genomes.contexts(state)["ref_alt"] = SimpleNamespace(key="ref_alt")
        panel_genomes.assignments(state)[wt.id] = "ref_alt"

    # M7: fork_for_session preserves fit vs refill separation.
    wt.cluster_assignments = {groups["xy"][0]: 0, groups["xy"][1]: 0}
    wt.cluster_refill_added = (wt.cluster_assignments, {groups["xy"][1]: 0})
    forked = BrowserState.fork_for_session(state)
    assert fit_assignments(forked.datasets[wt.id]) == {groups["xy"][0]: 0}

    jstate = JupyterState()
    jstate.read_filter = {wt.id: [groups["xy"][0]]}
    client = _make_client_with_state(state, jupyter=jstate)
    try:
        # M9: caller cannot raise max_created above server cap 8.
        over_cap = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "max_created": 9,
                "sources": [{
                    "source_dataset_id": wt.id,
                    "cluster_ids": list(range(9)),
                    "combine": "separate",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 11_000},
                    "assignments": {groups["xy"][0]: 0, **{f"fake_{i}": i for i in range(1, 9)}},
                }],
            },
        )
        assert over_cap.status_code == 400 and "limit is 8" in over_cap.text

        # M2: empty current assignments for cluster 0 must fail, not fall back to fit_assignments.
        empty_cur = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [{
                    "source_dataset_id": wt.id,
                    "cluster_ids": [0],
                    "membership": "current",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 11_000},
                    "assignments": {groups["xy"][0]: 1},
                    "fit_assignments": {groups["xy"][0]: 0},
                }],
            },
        )
        assert empty_cur.status_code == 400

        # Create Follow pop-out under notebook filter [xy[0]], spanning=True on origin 10_000..11_000.
        wt.cluster_model = {
            "chrom": "chr1",
            "start": 10_000,
            "end": 11_600,
            "patterns": {"0": [1], "1": [0]},
            "peak_regions": [{"start": 11_200, "end": 11_500, "mode": "accessibility"}],
            "subnucleosomal_threshold": 90,
            "accessibility_threshold": 0.5,
        }
        p_resp = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5&spanning=true",
            json={
                "sources": [{
                    "source_dataset_id": wt.id,
                    "cluster_ids": [0],
                    "mode": "follow",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 11_000},
                    "assignments": {r: 0 for r in groups["xy"]},
                    "fit_assignments": {groups["xy"][0]: 0},
                }],
            },
        )
        assert p_resp.status_code == 200, p_resp.text
        child = p_resp.json()["datasets"][0]
        assert child["read_pool"]["count"] == 1
        # M8: panel genome inherited by pop-out.
        assert panel_genomes.dataset_genome(state, child["id"]) == "ref_alt"
        # H11: no scratch read_pools path anywhere in Dataset.to_dict().
        assert str(isolated_pool_env) not in json.dumps(child)

        # H12: merge, unmerge, and persist=True chemistry edit are refused on pop-out datasets.
        assert merge_datasets_for_request(state, MergeDatasetsRequest(dataset_ids=[wt.id, child["id"]]))["success"] is False
        assert unmerge_dataset_for_request(state, UnmergeDatasetsRequest(dataset_id=child["id"]))["success"] is False
        chem_resp = client.post(
            f"/api/datasets/{child['id']}/chemistry",
            json={"chemistry": "ddda", "persist": True, "platform": "pacbio"},
        )
        assert chem_resp.status_code == 200 and chem_resp.json()["success"] is False

        # H2 + H3: widening Follow viewport to 10_000..13_000 with spanning=True (where xy[0] ends at 12_300!)
        # MUST keep starting molecule xy[0] AND notebook filter MUST prevent adding xy[1..11] or outer_xy!
        ref = client.post(
            f"/api/datasets/{child['id']}/read_pool/refresh?min_footprints=5&spanning=true",
            json={
                "chrom": "chr1",
                "start": 10_000,
                "end": 13_000,
                "added_members": list(groups["xy"]) + list(groups["outer_xy"]),
                "exclude_read_ids": [groups["xy"][1]],
            },
        )
        assert ref.status_code == 200, ref.text
        assert ref.json()["read_pool"]["count"] == 1
        assert client.get(f"/api/datasets/{child['id']}/read_pool?include_members=true").json()["members"] == [groups["xy"][0]]

        # H8: Create a second pop-out with IDENTICAL member [xy[0]] from a DIFFERENT window (10_200..11_200)
        # and verify session export preserves BOTH independently (distinct pool_ref)!
        p2 = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [{
                    "source_dataset_id": wt.id,
                    "cluster_ids": [0],
                    "mode": "freeze",
                    "origin": {"chrom": "chr1", "start": 10_200, "end": 11_200},
                    "assignments": {groups["xy"][0]: 0},
                    "fit_assignments": {},
                }],
            },
        ).json()["datasets"][0]
        exp_sess = client.post("/api/session/export", json={"chrom": "chr1", "start": 10_000, "end": 12_000}).json()
        pool_entries = {d["id"]: d for d in exp_sess["datasets"] if d.get("read_pool")}
        assert pool_entries[child["id"]]["read_pool"]["pool_ref"] != pool_entries[p2["id"]]["read_pool"]["pool_ref"]
        assert len(exp_sess["read_pools"]) == 2

        # M10: restore_read_pool_dataset rejects circular Follow self-dependency.
        with pytest.raises(ReadPoolError, match="Circular"):
            restore_read_pool_dataset(
                state,
                {
                    "id": "self_loop",
                    "label": "Loop",
                    "read_pool": {
                        **child["read_pool"],
                        "mode": "follow",
                        "source_dataset_id": "self_loop",
                    },
                    "read_pool_payload": {
                        "members": [groups["xy"][0]],
                        "windows": [{"chrom": "chr1", "start": 10_000, "end": 11_000}],
                    },
                },
                verify_fingerprints=False,
            )

        # H9: restore rejects unverified replacement BAM path without matching fingerprint.
        other_bam = tmp_path / "other.bam"
        other_bam.write_bytes(bam_path.read_bytes())
        (tmp_path / "other.bam.bai").write_bytes((tmp_path / "wt.bam.bai").read_bytes())
        with pytest.raises(ReadPoolError, match="Source BAM list changed|missing source file fingerprints"):
            restore_read_pool_dataset(
                state,
                {
                    "id": "bad_fp",
                    "label": "BadFP",
                    "read_pool": {**p2["read_pool"], "source_paths": [str(other_bam)]},
                    "read_pool_payload": {
                        "members": [groups["xy"][0]],
                        "windows": [{"chrom": "chr1", "start": 10_200, "end": 11_200}],
                        "source_fingerprints": [{"path": str(bam_path), "size": 1, "sha256": "deadbeef"}],
                    },
                },
                verify_fingerprints=True,
            )

        # L1: closing source dataset immediately marks Follow pop-out paused.
        state.remove_dataset(wt.id)
        assert state.datasets[child["id"]].read_pool["follow_status"] == "paused"
    finally:
        app.dependency_overrides.clear()


def _write_large_two_cluster_bam(path: Path, *, n_per_cluster: int = 30, chrom: str = "chr1", chrom_len: int = 50_000) -> dict:
    """Create an indexed BAM with two well-separated clusters larger than both display cap and fit sample."""
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}

    def _make(name: str, msps: list[tuple[int, int]]) -> pysam.AlignedSegment:
        rstart, rlen = 9_800, 2_500
        a = pysam.AlignedSegment()
        a.query_name = name
        a.query_sequence = "A" * rlen
        a.flag = 0
        a.reference_id = 0
        a.reference_start = rstart
        a.mapping_quality = 60
        a.cigar = ((0, rlen),)
        a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
        nucs: list[tuple[int, int]] = []
        pos = rstart + 30
        while pos + 150 < rstart + rlen - 30:
            if not any(pos < e and pos + 150 > s for s, e in msps):
                nucs.append((pos, pos + 150))
            pos += 190
        a.set_tag("ns", [s - rstart for s, _ in nucs])
        a.set_tag("nl", [e - s for s, e in nucs])
        if msps:
            a.set_tag("as", [s - rstart for s, _ in msps])
            a.set_tag("al", [e - s for s, e in msps])
        ma_parts = []
        if nucs:
            ma_parts.append("nuc.:" + ",".join(f"{s - rstart + 1}-{e - s}" for s, e in nucs))
        if msps:
            ma_parts.append("msp.:" + ",".join(f"{s - rstart + 1}-{e - s}" for s, e in msps))
        a.set_tag("MA", f"{rlen};" + ";".join(ma_parts), "Z")
        return a

    records = []
    open_ids, closed_ids = [], []
    for i in range(n_per_cluster):
        n_open = f"open_{i:03d}"
        n_closed = f"closed_{i:03d}"
        records.append(_make(n_open, [(10_400, 10_700), (11_200, 11_500)]))
        records.append(_make(n_closed, []))
        open_ids.append(n_open)
        closed_ids.append(n_closed)
    records.sort(key=lambda r: (r.reference_id, r.reference_start, r.query_name))
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for r in records:
            out.write(r)
    pysam.index(str(path))
    return {"open": open_ids, "closed": closed_ids}


def test_popout_sampled_fit_resolves_full_working_set_and_lazy_parity(tmp_path: Path, monkeypatch):
    """Pop-out membership on a sampled fit must equal the full refill-assigned working set
    (never the displayed subset or fit sample), while keeping fit-only optional and lazy BAM
    materialization bit-exact with materialized reads/coverage."""
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools"))
    bam_path = tmp_path / "deep.bam"
    groups = _write_large_two_cluster_bam(bam_path, n_per_cluster=30)

    state = BrowserState(None, reference_only=True)
    ds = state.add_dataset("deep", str(bam_path), label="Deep")
    client = _make_client_with_state(state)

    peaks = [
        {"start": 10_400, "end": 10_700, "mode": "accessibility"},
        {"start": 11_200, "end": 11_500, "mode": "accessibility"},
    ]
    try:
        # 1. Preview-only fit (display cap = 10 reads) is refused for pop-out by default.
        preview_ids = groups["open"][:5] + groups["closed"][:5]
        prev_resp = client.post(
            "/api/cluster_all?chrom=chr1&start=10000&end=12000&spanning=false&min_footprints=5",
            json={
                "dataset_ids": [ds.id],
                "peak_regions": peaks,
                "k": 2,
                "method": "kmeans",
                "read_ids": {ds.id: preview_ids},
                "is_preview": True,
            },
        )
        assert prev_resp.status_code == 200
        assert ds.cluster_is_preview is True
        refused = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [{
                    "source_dataset_id": ds.id,
                    "cluster_ids": [0],
                    "mode": "follow",
                    "membership": "current",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 12_000},
                }],
            },
        )
        assert refused.status_code == 409
        assert "preview" in refused.json()["detail"].lower()
        # Even with explicit assignments supplied, preview-only fits are rejected without allow_preview=True.
        refused_explicit = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5",
            json={
                "sources": [{
                    "source_dataset_id": ds.id,
                    "cluster_ids": [0],
                    "mode": "follow",
                    "membership": "current",
                    "assignments": {rid: 0 for rid in preview_ids},
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 12_000},
                }],
            },
        )
        assert refused_explicit.status_code == 409

        # 2. Sampled full fit (preparation_sample_count=12 out of 60 reads; display cap=10 < cluster size 30).
        fit_resp = client.post(
            "/api/cluster_all?chrom=chr1&start=10000&end=12000&spanning=false&min_footprints=5",
            json={
                "dataset_ids": [ds.id],
                "peak_regions": peaks,
                "k": 2,
                "method": "kmeans",
                "preparation_sample_count": 12,
                "sample_seed": "popout-full-test",
            },
        )
        assert fit_resp.status_code == 200
        fit_json = fit_resp.json()
        fit_assigns = fit_json["results"][ds.id]["assignments"]
        assert len(fit_assigns) == 12
        assert ds.cluster_is_preview is False
        assert ds.cluster_preparation_sampling is not None
        assert ds.cluster_preparation_sampling["total_alignments"] == 60

        open_cid = next(cid for rid, cid in fit_assigns.items() if rid.startswith("open_"))
        fit_open_count = sum(1 for cid in fit_assigns.values() if cid == open_cid)
        assert fit_open_count < 12

        # 3. Pop out with membership="current" (without pre-running refill or sending explicit assignments):
        #    server resolves full refill across all 60 reads -> all 30 open reads, NOT fit sample or display cap!
        pop_resp = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5&max_terminal_gap=500",
            json={
                "sources": [{
                    "source_dataset_id": ds.id,
                    "cluster_ids": [open_cid],
                    "mode": "follow",
                    "membership": "current",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 12_000},
                }],
            },
        )
        assert pop_resp.status_code == 200, pop_resp.text
        pop_ds = pop_resp.json()["datasets"][0]
        pop_id = pop_ds["id"]
        assert pop_ds["read_pool"]["count"] == 30
        assert pop_ds["read_pool"]["fit_count"] == fit_open_count
        assert pop_ds["read_pool"]["refill_count"] == 30 - fit_open_count

        # Verify lazy pool serves compact reads & coverage BEFORE materializing its private BAM.
        pop_obj = state.datasets[pop_id]
        assert pop_obj.is_unmaterialized_pool() is True
        src_id_before = pop_obj.to_dict()["source_identity"]

        compact_before = client.get(
            f"/api/reads/compact?chrom=chr1&start=10000&end=12000&dataset_id={pop_id}&max_reads=10&min_footprints=5&max_terminal_gap=500"
        ).json()
        assert len(compact_before["reads"]) == 10  # maxes out the display cap!
        assert compact_before["total_in_scope"] == 30
        assert all(r["id"].startswith("open_") for r in compact_before["reads"])

        cov_before = client.get(
            f"/api/coverage?chrom=chr1&start=10000&end=12000&dataset_id={pop_id}&bins=20&min_footprints=5&max_terminal_gap=500"
        ).json()
        assert max(cov_before["coverage"]) == 30
        # Routine metadata, status, heartbeat, and first-paint batch read routes must NOT materialize the lazy BAM.
        assert client.get("/api/status").status_code == 200
        assert client.get("/api/genome/check").status_code == 200
        assert client.post("/api/tabs/heartbeat?tab=lazy-check").status_code == 200
        batch_before = client.get(
            f"/api/reads/compact_all?chrom=chr1&start=10000&end=12000&dataset_ids={pop_id}&max_reads=10&first_paint=true&min_footprints=5&max_terminal_gap=500"
        )
        assert batch_before.status_code == 200
        batch_ds = batch_before.json()["datasets"][pop_id]
        assert len(batch_ds["reads"]) == 10
        assert batch_ds.get("first_paint") is None
        assert pop_obj.is_unmaterialized_pool() is True  # still unmaterialized!

        # 4. Accessing .paths transparently materializes the indexed subset BAM with identical content & identity.
        mat_paths = pop_obj.paths
        assert len(mat_paths) == 1 and os.path.isfile(mat_paths[0])
        assert pop_obj.is_unmaterialized_pool() is False
        assert pop_obj.to_dict()["source_identity"] == src_id_before
        with pysam.AlignmentFile(mat_paths[0], "rb") as bam:
            bam_qnames = sorted(r.query_name for r in bam.fetch("chr1", 10_000, 12_000))
        assert bam_qnames == sorted(groups["open"])

        state.clear_cache()
        cov_after = client.get(
            f"/api/coverage?chrom=chr1&start=10000&end=12000&dataset_id={pop_id}&bins=20&min_footprints=5&max_terminal_gap=500"
        ).json()
        assert cov_after["coverage"] == cov_before["coverage"]

        # 5. Fit-only option still returns ONLY the sampled fit members.
        pop_fit_resp = client.post(
            "/api/datasets/pop_out_clusters?min_footprints=5&max_terminal_gap=500",
            json={
                "sources": [{
                    "source_dataset_id": ds.id,
                    "cluster_ids": [open_cid],
                    "mode": "freeze",
                    "membership": "fit",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 12_000},
                }],
            },
        )
        assert pop_fit_resp.status_code == 200
        pop_fit = pop_fit_resp.json()["datasets"][0]
        assert pop_fit["read_pool"]["count"] == fit_open_count
        assert pop_fit["read_pool"]["refill_count"] == 0
    finally:
        app.dependency_overrides.clear()


def test_vectorized_assign_reads_to_centroids_parity():
    """Vectorized centroid assignment matches per-read Euclidean distance with masking and max_distance."""
    import numpy as np
    from services.dynamic_clustering import UNASSIGNED_CLUSTER_ID, assign_reads_to_centroids
    from services.clustering_features import extract_features_from_compact
    from services.read_selection import read_body_spans

    peaks = [[100, 200], [400, 500]]
    reads = [
        {"id": "full_open_both", "intervals": [[0, 600, 0]]},
        {"id": "full_closed_both", "intervals": [[0, 600, 600]]},
        {"id": "open_p1_only", "intervals": [[0, 300, 0], [300, 600, 300]]},
        {"id": "partial_p1", "intervals": [[130, 180, 0]]},
        {"id": "partial_p2_closed", "intervals": [[420, 480, 120]]},
        {"id": "no_overlap", "intervals": [[700, 900, 0]]},
        {"id": "empty_iv", "intervals": []},
        {"id": "far_read", "intervals": [[100, 200, 0], [400, 500, 100]]},
    ]
    centroids = {
        0: [1.0] * 10 + [1.0] * 10,
        1: [0.0] * 10 + [0.0] * 10,
    }
    peak_widths = [10, 10]

    for overlap_mode in ("aggressive", "conservative"):
        for max_dist in (None, 0.5, 0.49, 0.2):
            got = assign_reads_to_centroids(
                reads, peaks, centroids, peak_widths,
                region_start=0, subnucleosomal_threshold=90,
                overlap_mode=overlap_mode, max_distance=max_dist,
            )
            features, rids, _, _ = extract_features_from_compact(
                reads, peaks, 0, step=10, subnucleosomal_threshold=90,
            )
            cmat = np.array([centroids[0], centroids[1]], dtype=np.float32)
            expected = {}
            for idx, rid in enumerate(rids):
                spans = read_body_spans(reads[idx])
                overlaps = [any(a < pe and b > ps for a, b in spans) for ps, pe in peaks]
                if not any(overlaps) or (overlap_mode == "conservative" and not all(overlaps)):
                    expected[rid] = UNASSIGNED_CLUSTER_ID
                    continue
                cols = []
                for pi, (ps, _pe) in enumerate(peaks):
                    if not overlaps[pi]:
                        continue
                    off = pi * 10
                    cols.extend(off + j for j in range(10) if any(a <= ps + j * 10 < b for a, b in spans))
                if not cols:
                    expected[rid] = UNASSIGNED_CLUSTER_ID
                    continue
                diff = cmat[:, cols] - features[idx, cols][None, :]
                dist2 = np.sum(diff * diff, axis=1, dtype=np.float64)
                nearest = int(np.argmin(dist2))
                if max_dist is not None and float(dist2[nearest]) / len(cols) > max_dist:
                    expected[rid] = UNASSIGNED_CLUSTER_ID
                else:
                    expected[rid] = nearest
            assert got["assignments"] == expected, f"mismatch for mode={overlap_mode}, max_dist={max_dist}"

    # Verify exact float64 boundary parity for [0.6, 0.8] against all-zero read at default max_distance=0.5
    # (0.6^2 + 0.8^2 = 1.0 -> mean squared distance 0.5 <= 0.5 -> must assign cluster 0, not -1).
    boundary = assign_reads_to_centroids(
        [{"id": "zero_read", "intervals": [[100, 120, 120]]}],
        [[100, 120]],
        {0: [0.6, 0.8]},
        [2],
        region_start=0,
        subnucleosomal_threshold=90,
        overlap_mode="aggressive",
        max_distance=0.5,
    )
    assert boundary["assignments"]["zero_read"] == 0

