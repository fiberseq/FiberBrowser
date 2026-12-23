"""Regression tests for pan/zoom working-set reuse without full reload.

Covers:
1. Multi-dataset ``compact_all`` caches a bounded pan margin on full load so 5 small
   pans and a slight zoom reuse the cached working set with 0 BAM decodes and 0 partial
   first-paint responses, while real scope changes (filters, outside span, dataset
   reload) still reload.
2. ``first_paint.view_is_cached`` short-circuits on a broad-cache hit without projecting
   or repacking the full working set.
3. ``compact_all_dataset_result`` fast ``ReadDisplayIndex`` path matches the full
   ``_viewport_reads_from_broad`` path field-for-field across coverage sampling, stable
   sampling, spanning mode, pinned reads, and default quality filters.
4. Direct-cache containment and edge-extension reuse ignore ``viewport_start``/
   ``viewport_end`` for plain BAM datasets (only live-lift uses ``detail_view``).
5. ``sv_summary_for_reads(..., fast=True)`` matches ``fast=False`` bit-for-bit on
   realistic BAM reads carrying ``aligned_blocks`` and ``sv_segments`` while counting
   non-candidate single-block reads vectorially.
"""
from __future__ import annotations

import copy
import json
import pysam
import pytest

from services import first_paint as FP
from services import sv_events
from services import working_sets
from services.analysis_query import AnalysisReadQuery
from services.byte_cache import ByteCache
from services.packed_reads import PackedReads
from services.read_endpoint import compact_all_dataset_result, compact_reads_payload_for_request
from services.read_pins import pinned_reads
from state.browser_state import BrowserState


def _make_synthetic_bam(path, *, chrom="chrS", chrom_len=120_000, n_reads=120, with_sv=False):
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}
    records = []
    # Spread reads across 35,000..95,000 with dense footprints spanning the full read
    # so every read passes min_footprints=5 & terminal_gap_threshold=500 across the whole contig.
    for i in range(n_reads):
        rstart = 36_000 + int((i * 52_000) / max(1, n_reads))
        rlen = 9_000 + (i % 7) * 600
        ns = list(range(40, rlen - 180, 220))
        nl = [150] * len(ns)
        nq = [220] * len(ns)
        ma_body = ",".join(f"{off + 1}-150" for off in ns)
        ma_val = f"{rlen};nuc.:{ma_body}"
        a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header))
        a.query_name = f"read_{i:04d}"
        a.flag = 0
        a.reference_id = 0
        a.reference_start = rstart
        a.mapping_quality = 60
        a.query_sequence = "A" * rlen
        a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
        if with_sv and i % 4 == 0:
            a.cigar = [(0, 2_000), (2, 200), (0, rlen - 2_000)]
        else:
            a.cigar = [(0, rlen)]
        a.set_tag("ns", ns)
        a.set_tag("nl", nl)
        a.set_tag("nq", nq)
        a.set_tag("MA", ma_val, "Z")
        records.append(a)
    records.sort(key=lambda r: (r.reference_start, r.query_name))
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for rec in records:
            out.write(rec)
    pysam.index(str(path))
    return str(path)


def _strip_timing_keys(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if k not in ("server_timings", "server_elapsed_ms", "first_paint")}


def test_compact_all_pan_and_zoom_reuse_broad_cache_without_reload(client, tmp_path, monkeypatch):
    import server as srv

    bam_a = _make_synthetic_bam(tmp_path / "ds_a.bam", n_reads=90)
    bam_b = _make_synthetic_bam(tmp_path / "ds_b.bam", n_reads=60)
    monkeypatch.setitem(srv.state.performance, "decode_workers", 1)
    monkeypatch.setattr(FP, "MIN_MARGIN", 1)
    monkeypatch.setattr(FP, "MARGIN_FRACTION", 0.0)
    monkeypatch.setattr(FP, "MIN_DEPTH_FACTOR", 1.5)
    monkeypatch.setattr(FP, "FULL_DECODE_FRACTION", 1.0)
    # Prevent held background jobs from racing with deterministic assertions.
    from routers import reads as reads_router
    monkeypatch.setattr(reads_router, "start_held", lambda *a, **k: type("H", (), {"release": lambda self: None})())

    r1 = client.post("/api/datasets/add", json={"path": bam_a, "label": "Dataset A"})
    r2 = client.post("/api/datasets/add", json={"path": bam_b, "label": "Dataset B"})
    assert r1.status_code == 200 and r2.status_code == 200
    ds_a = r1.json()["dataset"]["id"]
    ds_b = r2.json()["dataset"]["id"]
    srv.state.clear_cache()

    load_calls = []
    orig_load = working_sets._load_broad_reads

    def tracked_load(**kwargs):
        load_calls.append((kwargs["dataset_id"], kwargs["broad_start"], kwargs["broad_end"]))
        return orig_load(**kwargs)

    monkeypatch.setattr(working_sets, "_load_broad_reads", tracked_load)

    def fetch(start, end, **extra):
        params = {
            "chrom": "chrS",
            "start": start,
            "end": end,
            "viewport_start": start,
            "viewport_end": end,
            "dataset_ids": f"{ds_a},{ds_b}",
            "max_reads": 20,
            "include_layers": "true",
            "layer_names": "nuc,tf",
            "coverage_sample": "true",
            "include_metaprofile": "false",
            "min_footprints": 5,
            **extra,
        }
        resp = client.get("/api/reads/compact_all", params=params)
        assert resp.status_code == 200, resp.text
        return resp.json()["datasets"]

    try:
        # Initial cold full load settles.
        initial = fetch(50_000, 60_000, background="true")
        assert initial[ds_a]["reads"] and initial[ds_b]["reads"]
        assert len(load_calls) == 2
        load_calls.clear()

        # 5 small pans (~5-20%) + 1 slight zoom in + 1 slight zoom out within the cached margin:
        # must trigger 0 BAM reloads, 0 partial first-paint responses, and 0 BAM handle acquisitions
        # (so an in-flight background prefetch holding the shared reader lease cannot stall a cached pan).
        from services import bam_handles
        small_moves = [
            (50_500, 60_500),   # +5%
            (51_500, 61_500),   # +10%
            (50_000, 60_000),   # -15%
            (49_000, 59_000),   # -10%
            (50_800, 60_800),   # +18%
            (51_500, 59_500),   # zoom in (-20%)
            (49_500, 61_500),   # zoom out (+20%)
        ]
        with monkeypatch.context() as mp:
            mp.setattr(
                bam_handles, "get_bam_handle",
                lambda *a, **k: pytest.fail("cached pan must not acquire shared BAM reader handle"),
            )
            for s, e in small_moves:
                body = fetch(s, e, first_paint="true")
                for did in (ds_a, ds_b):
                    assert "first_paint" not in body[did], f"unexpected partial first_paint on pan {s}-{e}"
                    assert body[did]["reads"], f"empty reads on pan {s}-{e}"
                    assert body[did]["server_timings"].get("broad_cache_hit") == 1.0, body[did]["server_timings"]
        assert load_calls == [], f"small pans/zooms triggered full broad reloads: {load_calls}"

        # Real working-set changes MUST reload:
        # 1) Filter change (min_footprints=0)
        load_calls.clear()
        fetch(50_500, 60_500, min_footprints=0)
        assert len(load_calls) == 2, "filter change must reload broad cache"

        # 2) Region outside the cached span
        load_calls.clear()
        fetch(80_000, 90_000)
        assert len(load_calls) == 2, "jump outside cached span must reload"
    finally:
        client.delete(f"/api/datasets/{ds_a}")
        client.delete(f"/api/datasets/{ds_b}")
        srv.state.clear_cache()


def test_view_is_cached_does_not_project_on_broad_cache_hit(tmp_path, monkeypatch):
    bam_path = _make_synthetic_bam(tmp_path / "probe.bam", n_reads=40)
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="Probe")

    # Populate broad cache covering [40_000, 70_000] via one broad load.
    q_init = AnalysisReadQuery.from_request(
        state, capability="compact_all", chrom="chrS", start=50_000, end=60_000,
        dataset_id="ds1", dataset_ids=None, spanning=False, sample_seed="seed",
        min_footprints=5, include_methylation=False, include_layers=True,
        requested_layers=("nuc",), include_layer_qualities=True,
        infer_legacy_layers=True, legacy_nuc_min_size=90,
    )
    q_init.build_working_set(state, "ds1", broad_prefetch_multiplier=3)
    state._working_set_cache.clear()
    assert state._broad_cache, "broad cache should be populated"

    # Now probe a panned view inside [40_000, 70_000]: must return True WITHOUT projecting or repacking.
    q_pan = AnalysisReadQuery.from_request(
        state, capability="compact_all", chrom="chrS", start=51_000, end=61_000,
        dataset_id="ds1", dataset_ids=None, spanning=False, sample_seed="seed",
        min_footprints=5, include_methylation=False, include_layers=True,
        requested_layers=("nuc",), include_layer_qualities=True,
        infer_legacy_layers=True, legacy_nuc_min_size=90,
    )
    monkeypatch.setattr(
        working_sets, "_viewport_reads_from_broad",
        lambda *a, **k: pytest.fail("view_is_cached must not project broad reads on a cache hit"),
    )
    monkeypatch.setattr(
        working_sets, "_store_working_set",
        lambda *a, **k: pytest.fail("view_is_cached must not store/repack a working set on a cache hit"),
    )
    assert FP.view_is_cached(
        state, q_pan, "ds1", include_layers=True, requested_layers=("nuc",), include_layer_qualities=True,
    ) is True


def test_compact_all_display_index_fast_path_matches_full_working_set(tmp_path, monkeypatch):
    """Fast ReadDisplayIndex path must match build_working_set field-for-field across all display modes."""
    bam_path = _make_synthetic_bam(tmp_path / "parity.bam", n_reads=10)
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="Parity")
    state._broad_cache = ByteCache(256 * 1024 * 1024)
    state._working_set_cache = ByteCache(256 * 1024 * 1024)
    working_sets.ensure_broad_cache_schema(state)

    # Build >= 4096 realistic synthetic broad-cache rows covering broad=[40_000, 70_000)
    # including primary intervals, gaps, tf/fire layers with qualities, a layer-only row,
    # single-block and multi-block aligned_blocks, and SV events.
    bc_start, bc_end = 40_000, 70_000
    rows = []
    for i in range(4200):
        lo = (i * 37) % 18_000  # relative to bc_start
        length = 4_000 + (i % 13) * 700
        hi = min(30_000, lo + length)
        abs_lo, abs_hi = bc_start + lo, bc_start + hi
        if i == 17:
            # Layer-only row inside viewport [50_000, 60_000): primary intervals lie outside view.
            intervals = [[100, 300, 200], [300, 500, 200]]
            layers = {
                "tf": {
                    "intervals": [[12_000, 12_120, 120]],
                    "quality_names": ["aq"],
                    "qualities": [[250]],
                },
                "fire": {
                    "intervals": [[12_000, 12_150, 150]],
                    "quality_names": ["aq"],
                    "qualities": [[245]],
                    "quality_source": "fire",
                },
            }
        else:
            step = max(200, (hi - lo) // 6)
            intervals = []
            pos = lo
            while pos + 150 <= hi:
                intervals.append([pos, pos + 140, 140])
                if pos + step <= hi:
                    intervals.append([pos + 140, pos + step, -(step - 140)])
                pos += step
            if not intervals:
                intervals = [[lo, hi, hi - lo]]
            layers = {
                "nuc": {
                    "intervals": [iv for iv in intervals if iv[2] > 0],
                    "quality_names": ["nq"],
                    "qualities": [[220 for iv in intervals if iv[2] > 0]],
                },
                "tf": {
                    "intervals": [[lo + 50, min(hi, lo + 110), min(hi, lo + 110) - (lo + 50)]],
                    "quality_names": ["aq"],
                    "qualities": [[240 if i % 2 == 0 else 100]],
                },
                "fire": {
                    "intervals": [[lo + 20, min(hi, lo + 100), min(hi, lo + 100) - (lo + 20)]],
                    "quality_names": ["aq"],
                    "qualities": [[240 if i % 3 != 0 else 50]],
                    "quality_source": "fire",
                },
            }
        sv = []
        aligned_blocks = [[abs_lo, abs_hi]]
        if i % 97 == 0 and abs_lo < 54_000 and abs_hi > 56_000:
            sv.append({"t": "D", "ref": 55_000, "len": 120, "q": 55_000})
            aligned_blocks = [[abs_lo, 55_000], [55_120, abs_hi]]
        elif i % 131 == 0 and abs_lo < 52_000 and abs_hi > 53_000:
            sv.append({"t": "I", "ref": 52_500, "len": 90, "q": 52_500})
        row = {
            "id": f"sim_{i:05d}",
            "intervals": intervals,
            "layers": layers,
            "reference_start": abs_lo,
            "reference_end": abs_hi,
            "aligned_blocks": aligned_blocks,
            "sv_segments": [{"chrom": "chrS", "pos": abs_lo, "cigar_ref_len": abs_hi - abs_lo, "mapq": 60, "strand": "+", "q_start": 0, "q_end": abs_hi - abs_lo}],
            "file_chrom": "chrS",
        }
        if sv:
            row["sv"] = sv
        rows.append(row)

    packed = PackedReads(rows, display_index=True)
    assert packed._display_index is not None

    # Test with and without default FIRE quality filter, across coverage/stable/spanning/pinned modes.
    modes = [
        dict(coverage_sample=True, spanning=False, qfilters=[], pins=()),
        dict(coverage_sample=False, spanning=False, qfilters=[], pins=()),
        dict(coverage_sample=True, spanning=True, qfilters=[], pins=()),
        dict(coverage_sample=True, spanning=False, qfilters=[], pins=("sim_00017", "sim_04199")),
        dict(
            coverage_sample=True, spanning=False,
            qfilters=[{"layer": "fire", "quality_name": "aq", "min_value": 230}],
            pins=(),
        ),
    ]
    start, end = 50_000, 60_000
    for mode in modes:
        state.set_quality_filters(mode["qfilters"])
        state._broad_cache.clear()
        state._working_set_cache.clear()
        layer_key = working_sets.layer_key_for_quality_filters(
            working_sets.make_layer_key(True, ("nuc", "tf")),
            mode["qfilters"],
            expand_wildcard=True,
        )
        topology = working_sets.read_load_token(state, "chrS")
        broad_key = (
            "ds1", "chrS", bc_start, bc_end, False, layer_key, True, True, 90, 0, topology, True,
        )
        import time as _time
        state._broad_cache[broad_key] = (packed, _time.time())

        q = AnalysisReadQuery.from_request(
            state, capability="compact_all", chrom="chrS", start=start, end=end,
            dataset_id="ds1", dataset_ids=None, spanning=mode["spanning"], sample_seed="parity-seed",
            min_footprints=0, include_methylation=False, include_layers=True,
            requested_layers=("nuc", "tf"), include_layer_qualities=True,
            infer_legacy_layers=True, legacy_nuc_min_size=90,
        )
        call_kwargs = dict(
            state=state, query=q, dataset_id="ds1", chrom="chrS", start=start, end=end,
            region_width=end - start, spanning=mode["spanning"], max_reads=25, downsample=None,
            include_methylation=False, include_layers=True, requested_layers=("nuc", "tf"),
            include_layer_qualities=True, ml_threshold=125, fill_gap_size=None,
            min_fp_quality=0, min_footprints=0, include_metaprofile=False, profile_max_reads=100,
            coverage_sample=mode["coverage_sample"], hide_terminal_gaps=True, terminal_gap_threshold=500,
            infer_legacy_layers=True, legacy_nuc_min_size=90, sample_seed="parity-seed",
            include_sv_summary=True,
        )

        # Reference: force full _viewport_reads_from_broad by hiding _display_index temporarily.
        saved_index = packed._display_index
        packed._display_index = None
        try:
            with pinned_reads(mode["pins"]):
                _, expected = compact_all_dataset_result(**call_kwargs)
        finally:
            packed._display_index = saved_index
        state._working_set_cache.clear()

        # Fast path: must NOT call _viewport_reads_from_broad, and must match field-for-field.
        with monkeypatch.context() as mp:
            mp.setattr(
                working_sets, "_viewport_reads_from_broad",
                lambda *a, **k: pytest.fail(f"fast display-index path fell back unexpectedly for mode={mode}"),
            )
            with pinned_reads(mode["pins"]):
                _, actual = compact_all_dataset_result(**call_kwargs)

        assert actual["server_timings"].get("broad_cache_hit") == 1.0
        assert _strip_timing_keys(actual) == _strip_timing_keys(expected), f"mismatch in mode={mode}"


def test_direct_cache_containment_and_edge_reuse_ignore_viewport_bounds_for_plain_bam(tmp_path, monkeypatch):
    """Plain BAM direct loads must hit containment and edge reuse across pans even when viewport_start/end vary."""
    bam_path = _make_synthetic_bam(tmp_path / "direct.bam", n_reads=40)
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="Direct")
    state._methylation_cache = {}

    load_spans = []
    orig_load = working_sets._load_broad_reads

    def tracked_load(**kwargs):
        load_spans.append((kwargs["broad_start"], kwargs["broad_end"]))
        return orig_load(**kwargs)

    monkeypatch.setattr(working_sets, "_load_broad_reads", tracked_load)

    from services.read_binary import binary_read_context
    base = dict(
        chrom="chrS", dataset_id="ds1", max_reads=0, spanning=False,
        include_methylation=False, include_layers=True, layer_names="nuc,tf",
        include_layer_qualities=False, hide_terminal_gaps=False, terminal_gap_threshold=0,
        min_fp_quality=0, min_footprints=0, include_cigar=False,
        include_metaprofile=False, include_sv_summary=False, full_working_set=True,
    )
    token = binary_read_context.set(True)
    try:
        # Initial wide load [45_000, 65_000]
        first = compact_reads_payload_for_request(
            state, start=45_000, end=65_000, viewport_start=45_000, viewport_end=65_000, **base,
        )
        assert first["reads"] and load_spans == [(45_000, 65_000)]

        # Contained pan [48_000, 58_000] with different viewport_start/viewport_end -> containment hit, 0 BAM loads.
        contained = compact_reads_payload_for_request(
            state, start=48_000, end=58_000, viewport_start=48_000, viewport_end=58_000, **base,
        )
        assert contained["reads"]
        assert "direct_containment_ms" in contained["server_timings"], contained["server_timings"]
        assert load_spans == [(45_000, 65_000)]

        # Edge-extending pan [58_000, 68_000] with different viewport_start/viewport_end -> edge reuse (only loads [65_000, 68_000]).
        extended = compact_reads_payload_for_request(
            state, start=58_000, end=68_000, viewport_start=58_000, viewport_end=68_000, **base,
        )
        assert extended["reads"]
        assert "direct_edge_load_ms" in extended["server_timings"], extended["server_timings"]
        assert extended["server_timings"].get("direct_reused_span_bases", 0) > 0
    finally:
        binary_read_context.reset(token)


def test_sv_summary_fast_matches_reference_on_realistic_bam_reads(monkeypatch):
    """Vectorized SV reference counting must match fast=False bit-for-bit on reads with aligned_blocks & sv_segments."""
    reads = []
    # 200 realistic single-block reads with 1-element sv_segments (the exact shape real BAMs produce)
    for i in range(200):
        rs = 10_000 + (i % 20) * 10
        re_ = 20_000 - (i % 20) * 10
        r = {
            "id": f"plain_{i}",
            "reference_start": rs,
            "reference_end": re_,
            "aligned_blocks": [[rs, re_]],
            "sv_segments": [{"chrom": "chr1", "pos": rs, "cigar_ref_len": re_ - rs, "mapq": 60, "strand": "+", "q_start": 0, "q_end": re_ - rs}],
            "file_chrom": "chr1",
        }
        # Give many reads a distant small clip so read["sv"] is non-empty (matches real BAMs).
        if i % 2 == 0:
            r["sv"] = [{"t": "S", "side": "R", "ref": re_, "len": 60, "q": re_ - rs}]
        reads.append(r)

    # Deletion carriers with normalized ref_len != len and uncertainty interval
    for i in range(4):
        reads.append({
            "id": f"del_carrier_{i}",
            "reference_start": 10_000,
            "reference_end": 20_000,
            "aligned_blocks": [[10_000, 14_000], [14_250, 20_000]],
            "sv": [{"t": "D", "ref": 14_000, "len": 200, "ref_len": 250, "alt_len": 50, "uncertainty": [13_980, 14_030], "q": 4000}],
            "sv_segments": [{"chrom": "chr1", "pos": 10_000, "cigar_ref_len": 10_000, "mapq": 60, "strand": "+", "q_start": 0, "q_end": 9800}],
            "file_chrom": "chr1",
        })
    # Deletion left-clip putative read at ref + len (distinct from ref + ref_len)
    reads.append({
        "id": "del_left_clip",
        "reference_start": 14_200,
        "reference_end": 20_000,
        "aligned_blocks": [[14_200, 20_000]],
        "sv": [{"t": "S", "side": "L", "ref": 14_200, "len": 80, "q": 0}],
        "sv_segments": [{"chrom": "chr1", "pos": 14_200, "cigar_ref_len": 5800, "mapq": 60, "strand": "+", "q_start": 80, "q_end": 5880}],
        "file_chrom": "chr1",
    })
    # Insertion carriers + competing other-length insertion at same site
    for i in range(3):
        reads.append({
            "id": f"ins_carrier_{i}",
            "reference_start": 10_000,
            "reference_end": 20_000,
            "aligned_blocks": [[10_000, 20_000]],
            "sv": [{"t": "I", "ref": 16_000, "len": 150, "q": 6000}],
            "sv_segments": [{"chrom": "chr1", "pos": 10_000, "cigar_ref_len": 10_000, "mapq": 60, "strand": "+", "q_start": 0, "q_end": 10_150}],
            "file_chrom": "chr1",
        })
    reads.append({
        "id": "ins_other",
        "reference_start": 10_000,
        "reference_end": 20_000,
        "aligned_blocks": [[10_000, 20_000]],
        "sv": [{"t": "I", "ref": 16_005, "len": 400, "q": 6005}],
        "sv_segments": [{"chrom": "chr1", "pos": 10_000, "cigar_ref_len": 10_000, "mapq": 60, "strand": "+", "q_start": 0, "q_end": 10_400}],
        "file_chrom": "chr1",
    })
    # Multi-segment junction carrier
    reads.append({
        "id": "junction_del",
        "reference_start": 10_000,
        "reference_end": 14_000,
        "aligned_blocks": [[10_000, 14_000]],
        "sv_segments": [
            {"chrom": "chr1", "pos": 10_000, "cigar_ref_len": 4000, "mapq": 60, "strand": "+", "q_start": 0, "q_end": 4000, "query_length": 9800},
            {"chrom": "chr1", "pos": 14_200, "cigar_ref_len": 5800, "mapq": 60, "strand": "+", "q_start": 4000, "q_end": 9800, "query_length": 9800},
        ],
        "file_chrom": "chr1",
    })
    # Read with empty aligned_blocks (must never be counted as spanning)
    reads.append({
        "id": "empty_blocks",
        "reference_start": 10_000,
        "reference_end": 20_000,
        "aligned_blocks": [],
        "sv_segments": [{"chrom": "chr1", "pos": 10_000, "cigar_ref_len": 10_000, "mapq": 60, "strand": "+", "q_start": 0, "q_end": 10_000}],
        "file_chrom": "chr1",
    })
    # Legacy read without aligned_blocks that has a large deletion overlapping the target
    reads.append({
        "id": "legacy_large_del",
        "reference_start": 10_000,
        "reference_end": 20_000,
        "sv": [{"t": "D", "ref": 15_900, "len": 250, "q": 5900}],
    })
    # Multi-row molecule (2 rows sharing same id)
    reads.append({
        "id": "multi_row_mol",
        "reference_start": 10_000,
        "reference_end": 13_000,
        "aligned_blocks": [[10_000, 13_000]],
        "file_chrom": "chr1",
    })
    reads.append({
        "id": "multi_row_mol",
        "reference_start": 13_000,
        "reference_end": 20_000,
        "aligned_blocks": [[13_000, 20_000]],
        "file_chrom": "chr1",
    })

    ref_summary = sv_events.sv_summary_for_reads(copy.deepcopy(reads), 10_000, 20_000, 50, chrom="chr1", fast=False)
    assert ref_summary is not None and len(ref_summary["clusters"]) >= 2

    # Count Python classify_allele_evidence calls during fast=True: plain single-block reads without nearby
    # events must be counted vectorially, NOT classified one-by-one in Python.
    classify_calls = 0
    orig_classify = sv_events.classify_allele_evidence

    def counted_classify(*args, **kwargs):
        nonlocal classify_calls
        classify_calls += 1
        return orig_classify(*args, **kwargs)

    monkeypatch.setattr(sv_events, "classify_allele_evidence", counted_classify)
    fast_summary = sv_events.sv_summary_for_reads(copy.deepcopy(reads), 10_000, 20_000, 50, chrom="chr1", fast=True)
    assert fast_summary == ref_summary
    # 200 plain reads × 3 clusters = 600 calls if NOT vectorized; vectorized path should make far fewer calls.
    assert classify_calls < 100, f"expected vectorized reference counting, got {classify_calls} Python classify calls"


def test_parallel_bam_reads_publishes_complete_signal_window_for_pans(tmp_path, monkeypatch):
    """Partitioned worker decodes (parallel_bam_reads) must merge and publish a complete SignalWindow so
    subsequent pans compute signal_counts without rescanning the BAM; standalone partitions must not publish."""
    from services import bam_handles, signal_windows
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.packed_reads import decode_partition
    from services.parallel_reads import parallel_bam_reads
    from services.signal_counts import signal_counts

    bam_path = _make_synthetic_bam(tmp_path / "par_sig.bam", n_reads=80)
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="ParSig")

    # Baseline direct BAM scan counts for two panned subwindows inside [40_000, 70_000].
    signal_windows._windows.clear()
    signal_windows._sources.clear()
    expected_a = signal_counts(state, "ds1", "chrS", 50_500, 60_500, min_footprints=5)
    expected_b = signal_counts(state, "ds1", "chrS", 48_000, 58_000, min_footprints=5, spanning=True)

    # Standalone partition without signal_window_sink must NEVER publish a partial window.
    signal_windows._windows.clear()
    signal_windows._sources.clear()
    tok = decode_partition.set((0, 2))
    try:
        build_compact_reads_from_bam(bam_path, "chrS", 40_000, 70_000, min_footprints=5)
    finally:
        decode_partition.reset(tok)
    assert signal_windows.find_signal_window(bam_path, "chrS", 50_500, 60_500) is None

    # Partitioned worker decode across 2 workers must combine and publish a complete window.
    state._signal_counts_cache.clear()
    reads = parallel_bam_reads(
        bam_path, "chrS", 40_000, 70_000,
        dict(spanning_only=False, min_footprints=5, hide_terminal_gaps=True, terminal_gap_threshold=500),
        workers=2,
    )
    assert len(reads) > 0
    assert signal_windows.find_signal_window(bam_path, "chrS", 50_500, 60_500) is not None

    monkeypatch.setattr(bam_handles, "get_bam_handle", lambda *a, **k: pytest.fail("signal_counts rescanned BAM on pan"))
    assert signal_counts(state, "ds1", "chrS", 50_500, 60_500, min_footprints=5) == expected_a
    assert signal_counts(state, "ds1", "chrS", 48_000, 58_000, min_footprints=5, spanning=True) == expected_b


def _make_split_molecule_bam(path, *, chrom="chrS", chrom_len=20_000, primary_span=(2200, 2800), supp_span=(1200, 1800)):
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}

    def _seg(qname, start, end, is_supp):
        rlen = end - start
        ns = list(range(20, max(30, rlen - 120), 160))
        nl = [100] * len(ns)
        nq = [220] * len(ns)
        a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header))
        a.query_name = qname
        a.flag = 2048 if is_supp else 0
        a.reference_id = 0
        a.reference_start = start
        a.mapping_quality = 60
        a.query_sequence = "A" * rlen
        a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
        a.cigar = [(0, rlen)]
        a.set_tag("ns", ns)
        a.set_tag("nl", nl)
        a.set_tag("nq", nq)
        a.set_tag("MA", f"{rlen};nuc.:" + ",".join(f"{o + 1}-100" for o in ns), "Z")
        return a

    recs = [
        _seg("split", supp_span[0], supp_span[1], True),
        _seg("split", primary_span[0], primary_span[1], False),
        _seg("normal_in", 1100, 1900, False),
    ]
    recs.sort(key=lambda r: (r.reference_start, r.query_name, r.flag))
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for r in recs:
            out.write(r)
    pysam.index(str(path))
    return str(path)


def test_dataset_replacement_during_estimation_does_not_poison_cache(tmp_path, monkeypatch):
    """HIGH #1: replacing dataset A with B during estimate_dataset_reads must never cache A under B's generation."""
    bam_a = _make_synthetic_bam(tmp_path / "fileA.bam", n_reads=15)
    bam_b = _make_synthetic_bam(tmp_path / "fileB.bam", n_reads=15)
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_a, label="A")
    state._broad_cache = ByteCache(64 * 1024 * 1024)
    state._working_set_cache = ByteCache(64 * 1024 * 1024)

    from services import read_sampling
    swapped = {"done": False}

    def swapping_estimate(st, ds, chrom, s, e):
        if not swapped["done"]:
            swapped["done"] = True
            st.remove_dataset("ds1")
            st.add_dataset("ds1", bam_b, label="B")
        return 100

    monkeypatch.setattr(read_sampling, "estimate_dataset_reads", swapping_estimate)

    q = AnalysisReadQuery.from_request(
        state, capability="compact_all", chrom="chrS", start=50_000, end=60_000,
        dataset_id="ds1", dataset_ids=None, spanning=False, sample_seed="seed",
        min_footprints=0, include_methylation=False, include_layers=True,
        requested_layers=("nuc",), include_layer_qualities=True,
        infer_legacy_layers=True, legacy_nuc_min_size=90,
    )
    _, res = compact_all_dataset_result(
        state=state, query=q, dataset_id="ds1", chrom="chrS", start=50_000, end=60_000,
        region_width=10_000, spanning=False, max_reads=20, downsample=None,
        include_methylation=False, include_layers=True, requested_layers=("nuc",),
        include_layer_qualities=True, ml_threshold=125, fill_gap_size=None,
        min_fp_quality=0, min_footprints=0, include_metaprofile=False, profile_max_reads=0,
        coverage_sample=True, hide_terminal_gaps=True, terminal_gap_threshold=500,
        infer_legacy_layers=True, legacy_nuc_min_size=90, sample_seed="seed",
        include_sv_summary=False,
    )
    assert swapped["done"]
    assert res["reads"], "expected reads from replacement dataset B"
    for r in res["reads"]:
        assert r.get("library_id") == bam_b, f"stale dataset A read leaked under dataset B: {r.get('library_id')}"
    # A subsequent cached lookup must also serve dataset B (never poisoned with A).
    _, res2 = compact_all_dataset_result(
        state=state, query=q, dataset_id="ds1", chrom="chrS", start=50_000, end=60_000,
        region_width=10_000, spanning=False, max_reads=20, downsample=None,
        include_methylation=False, include_layers=True, requested_layers=("nuc",),
        include_layer_qualities=True, ml_threshold=125, fill_gap_size=None,
        min_fp_quality=0, min_footprints=0, include_metaprofile=False, profile_max_reads=0,
        coverage_sample=True, hide_terminal_gaps=True, terminal_gap_threshold=500,
        infer_legacy_layers=True, legacy_nuc_min_size=90, sample_seed="seed",
        include_sv_summary=False,
    )
    assert res2["reads"]
    for r in res2["reads"]:
        assert r.get("library_id") == bam_b, f"cached lookup returned stale dataset A: {r.get('library_id')}"


def test_widened_bam_load_preserves_visible_supplementary_when_primary_offscreen(tmp_path):
    """HIGH #2: widened 3x broad cache must rescue a supplementary alignment whose primary is offscreen."""
    bam_path = _make_split_molecule_bam(tmp_path / "split.bam", primary_span=(2200, 2800), supp_span=(1200, 1800))

    def _run(prefetch_mult: int, force_pack: bool = False):
        state = BrowserState(None, reference_only=True)
        state.config["prefetch_multiplier"] = prefetch_mult
        state.add_dataset("ds1", bam_path, label="Split")
        state._broad_cache = ByteCache(64 * 1024 * 1024)
        state._working_set_cache = ByteCache(64 * 1024 * 1024)
        q = AnalysisReadQuery.from_request(
            state, capability="compact_all", chrom="chrS", start=1000, end=2000,
            dataset_id="ds1", dataset_ids=None, spanning=False, sample_seed="seed",
            min_footprints=0, include_methylation=False, include_layers=False,
            requested_layers=(), include_layer_qualities=False,
            infer_legacy_layers=True, legacy_nuc_min_size=90,
        )
        if force_pack:
            # Pre-populate a PackedReads broad cache covering [0, 3000) to test the ReadDisplayIndex path.
            from services.compact_read_loader import build_compact_reads_from_bam
            raw = build_compact_reads_from_bam(
                bam_path, "chrS", 0, 3000, spanning_only=False, include_methylation=False, include_layers=False,
            )
            packed = PackedReads(raw, display_index=True)
            working_sets.ensure_broad_cache_schema(state)
            lkey = working_sets.make_layer_key(False, ())
            topo = working_sets.read_load_token(state, "chrS")
            bkey = ("ds1", "chrS", 0, 3000, False, lkey, False, True, 90, 0, topo, True)
            import time as _t
            state._broad_cache[bkey] = (packed, _t.time())
        _, res = compact_all_dataset_result(
            state=state, query=q, dataset_id="ds1", chrom="chrS", start=1000, end=2000,
            region_width=1000, spanning=False, max_reads=50, downsample=None,
            include_methylation=False, include_layers=False, requested_layers=(),
            include_layer_qualities=False, ml_threshold=125, fill_gap_size=None,
            min_fp_quality=0, min_footprints=0, include_metaprofile=False, profile_max_reads=0,
            coverage_sample=True, hide_terminal_gaps=True, terminal_gap_threshold=500,
            infer_legacy_layers=True, legacy_nuc_min_size=90, sample_seed="seed",
            include_sv_summary=False,
        )
        return res

    exact_1x = _run(prefetch_mult=1)
    widened_plain = _run(prefetch_mult=3)
    widened_packed = _run(prefetch_mult=3, force_pack=True)

    exact_ids = {r["id"] for r in exact_1x["reads"]}
    assert "split" in exact_ids
    assert {r["id"] for r in widened_plain["reads"]} == exact_ids
    assert {r["id"] for r in widened_packed["reads"]} == exact_ids
    assert _strip_timing_keys(widened_plain) == _strip_timing_keys(exact_1x)
    assert _strip_timing_keys(widened_packed) == _strip_timing_keys(exact_1x)


def test_direct_edge_extension_falls_back_on_split_molecule_qname_collision(tmp_path):
    """HIGH #3: edge extension must fall back to full fetch rather than duplicating a split molecule."""
    bam_path = _make_split_molecule_bam(tmp_path / "edge_split.bam", primary_span=(400, 1000), supp_span=(1700, 2200))
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="EdgeSplit")
    state._methylation_cache = {}

    from services.read_binary import binary_read_context
    base = dict(
        chrom="chrS", dataset_id="ds1", max_reads=0, spanning=False,
        include_methylation=False, include_layers=False, layer_names=None,
        include_layer_qualities=False, hide_terminal_gaps=False, terminal_gap_threshold=0,
        min_fp_quality=0, min_footprints=0, include_cigar=False,
        include_metaprofile=False, include_sv_summary=False, full_working_set=True,
    )
    tok = binary_read_context.set(True)
    try:
        # Cached [0, 1500) contains only primary; right edge [1500, 2500) contains supplementary of same QNAME.
        compact_reads_payload_for_request(state, start=0, end=1500, viewport_start=0, viewport_end=1500, **base)
        extended = compact_reads_payload_for_request(state, start=200, end=2500, viewport_start=200, viewport_end=2500, **base)
        state._methylation_cache.clear()
        fresh = compact_reads_payload_for_request(state, start=200, end=2500, viewport_start=200, viewport_end=2500, **base)
    finally:
        binary_read_context.reset(tok)

    ext_split_rows = [r for r in extended["reads"] if r["id"] == "split"]
    fresh_split_rows = [r for r in fresh["reads"] if r["id"] == "split"]
    assert len(ext_split_rows) == len(fresh_split_rows) == 1


def test_compact_all_broad_multiplier_cap_and_molecule_budget_retry(tmp_path, monkeypatch):
    """HIGH #4 & LOW #24: respect configured prefetch_multiplier cap, avoid MoleculeBudgetError, retry at 1x."""
    from services import read_sampling
    from services.sv_molecules import MoleculeBudgetError

    bam_path = _make_synthetic_bam(tmp_path / "budget.bam", n_reads=20)
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="Budget")
    ds = state.get_dataset("ds1")

    # LOW #24: --prefetch 2 must clamp multiplier <= 2.0 even for shallow/unknown BAMs.
    state.config["prefetch_multiplier"] = 2
    monkeypatch.setattr(read_sampling, "estimate_dataset_reads", lambda *a, **k: 500)
    assert working_sets.compact_all_broad_multiplier(state, ds, "chrS", 50_000, 60_000) == 2.0
    monkeypatch.setattr(read_sampling, "estimate_dataset_reads", lambda *a, **k: None)
    assert working_sets.compact_all_broad_multiplier(state, ds, "chrS", 50_000, 60_000) == 2.0

    # HIGH #4: 180k viewport where 1.5x -> 270k exceeds group_limit * 1.15 must fall back to 1.0.
    state.config["prefetch_multiplier"] = 10
    monkeypatch.setattr(
        read_sampling, "estimate_dataset_reads",
        lambda _st, _ds, _c, s, e: 180_000.0 * ((e - s) / 10_000.0),
    )
    assert working_sets.compact_all_broad_multiplier(state, ds, "chrS", 50_000, 60_000) == 1.0

    # HIGH #4 retry: if widened load still raises MoleculeBudgetError, retry exact [start, end) without failing.
    monkeypatch.setattr(read_sampling, "estimate_dataset_reads", lambda *a, **k: 100)
    orig_load = working_sets._load_broad_reads
    attempted_spans = []

    def flaky_load(**kwargs):
        span = (kwargs["broad_start"], kwargs["broad_end"])
        attempted_spans.append(span)
        if span[1] - span[0] > 10_000:
            raise MoleculeBudgetError("too many molecules in widened window")
        return orig_load(**kwargs)

    monkeypatch.setattr(working_sets, "_load_broad_reads", flaky_load)
    q = AnalysisReadQuery.from_request(
        state, capability="compact_all", chrom="chrS", start=50_000, end=60_000,
        dataset_id="ds1", dataset_ids=None, spanning=False, sample_seed="seed",
        min_footprints=0, include_methylation=False, include_layers=False,
        requested_layers=(), include_layer_qualities=False,
        infer_legacy_layers=True, legacy_nuc_min_size=90,
    )
    _, res = compact_all_dataset_result(
        state=state, query=q, dataset_id="ds1", chrom="chrS", start=50_000, end=60_000,
        region_width=10_000, spanning=False, max_reads=20, downsample=None,
        include_methylation=False, include_layers=False, requested_layers=(),
        include_layer_qualities=False, ml_threshold=125, fill_gap_size=None,
        min_fp_quality=0, min_footprints=0, include_metaprofile=False, profile_max_reads=0,
        coverage_sample=True, hide_terminal_gaps=True, terminal_gap_threshold=500,
        infer_legacy_layers=True, legacy_nuc_min_size=90, sample_seed="seed",
        include_sv_summary=False,
    )
    assert res["reads"]
    assert attempted_spans[-1] == (50_000, 60_000) and len(attempted_spans) == 2


def test_methylation_projection_fallback_and_lost_mod_reparse(tmp_path):
    """HIGH #5: cropping m6A away must promote m5C into generic methyl; losing all mods on BAM triggers exact reload."""
    # Part 1: generic methyl fallback m6a -> m5c -> deam
    read = {
        "id": "m1",
        "intervals": [[0, 100, 100]],
        "methyl": [5],
        "methyl_m6a": [5],
        "methyl_m5c": [30],
    }
    cropped, _ = working_sets.project_broad_read_to_viewport(
        read, viewport_offset=10, region_width=90, include_methylation=True, layer_key=(),
    )
    assert cropped is not None
    assert "methyl_m6a" not in cropped
    assert cropped["methyl_m5c"] == [20]
    assert cropped["methyl"] == [20]

    # Part 2: losing all modification calls from a broader BAM cache triggers exact reload.
    bam_path = _make_synthetic_bam(tmp_path / "meth.bam", n_reads=5)
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="Meth")
    calls = []

    def stub_bam(_path, _chrom, s, e, **_kwargs):
        calls.append((s, e))
        if s < 1000:
            # Broad load [0, 3000): m6a at offset 100 (outside [1000, 2000)), so cropping loses all mods.
            return [{"id": "r1", "intervals": [[0, 3000, 3000]], "methyl": [100], "methyl_m6a": [100]}]
        # Exact [1000, 2000): mismatch fallback discovers deamination in view!
        return [{"id": "r1", "intervals": [[0, 1000, 1000]], "deam": [[50, 0]], "methyl": [50]}]

    ws = working_sets.build_working_set(
        state, "ds1", "chrS", 1000, 2000,
        include_methylation=True, include_layers=False,
        build_bam_reads=stub_bam, build_bigbed_reads=lambda *a, **k: [], load_bigbed_marks=lambda *a, **k: {},
        stable_sampler=lambda r, n, **k: r[:n], broad_prefetch_multiplier=3,
    )
    assert len(calls) == 2 and calls[1] == (1000, 2000)
    assert ws.reads[0].get("deam") == [[50, 0]]
    assert ws.reads[0].get("methyl") == [50]


def test_undersized_broad_cache_and_working_set_revisit_no_double_decode(tmp_path, monkeypatch):
    """HIGH #6: undersized broad ByteCache must decode once on cold and zero times on working-set revisit."""
    bam_path = _make_synthetic_bam(tmp_path / "tinycache.bam", n_reads=25)
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="TinyCache")
    state._broad_cache = ByteCache(1024)  # Too small to retain cohort
    state._working_set_cache = ByteCache(64 * 1024 * 1024)

    decodes = []
    orig_load = working_sets._load_broad_reads

    def spy_load(**kwargs):
        decodes.append((kwargs["broad_start"], kwargs["broad_end"]))
        return orig_load(**kwargs)

    monkeypatch.setattr(working_sets, "_load_broad_reads", spy_load)

    def _call():
        q = AnalysisReadQuery.from_request(
            state, capability="compact_all", chrom="chrS", start=50_000, end=60_000,
            dataset_id="ds1", dataset_ids=None, spanning=False, sample_seed="seed",
            min_footprints=0, include_methylation=False, include_layers=False,
            requested_layers=(), include_layer_qualities=False,
            infer_legacy_layers=True, legacy_nuc_min_size=90,
        )
        return compact_all_dataset_result(
            state=state, query=q, dataset_id="ds1", chrom="chrS", start=50_000, end=60_000,
            region_width=10_000, spanning=False, max_reads=15, downsample=None,
            include_methylation=False, include_layers=False, requested_layers=(),
            include_layer_qualities=False, ml_threshold=125, fill_gap_size=None,
            min_fp_quality=0, min_footprints=0, include_metaprofile=False, profile_max_reads=0,
            coverage_sample=True, hide_terminal_gaps=True, terminal_gap_threshold=500,
            infer_legacy_layers=True, legacy_nuc_min_size=90, sample_seed="seed",
            include_sv_summary=False,
        )[1]

    first = _call()
    assert first["reads"] and len(decodes) == 1, f"cold request decoded {len(decodes)} times (expected 1)"
    second = _call()
    assert second["reads"] and len(decodes) == 1, f"revisit with cached working set decoded again ({len(decodes)})"
    assert second["server_timings"].get("broad_cache_hit") == 1.0


def test_sv_summary_uncertainty_empty_evidence_special_prefilter_and_repeated_host(monkeypatch):
    """MED #7, MED #18, LOW #22, LOW #23: authoritative uncertainty, empty sv_evidence, special prefilter, cached host."""
    # MED #7: min_len=100, carrier with two nearby insertions (80 bp + 100 bp w/ wide uncertainty [1000, 1250])
    # and a reference read [500, 1200] that stops short of 1250 -> support=1, informative=1 on BOTH fast and scalar.
    reads_u = [
        {
            "id": "carrier",
            "reference_start": 500,
            "reference_end": 1600,
            "aligned_blocks": [[500, 1600]],
            "sv": [
                {"t": "I", "ref": 980, "len": 80, "ref_len": 0, "alt_len": 80, "uncertainty": [980, 980], "q": 480},
                {"t": "I", "ref": 1000, "len": 100, "ref_len": 0, "alt_len": 100, "uncertainty": [1000, 1250], "q": 580},
            ],
            "file_chrom": "chr1",
        },
        {
            "id": "ref_short",
            "reference_start": 500,
            "reference_end": 1200,
            "aligned_blocks": [[500, 1200]],
            "file_chrom": "chr1",
        },
    ]
    ref_u = sv_events.sv_summary_for_reads(copy.deepcopy(reads_u), 400, 1700, 100, chrom="chr1", fast=False)
    fast_u = sv_events.sv_summary_for_reads(copy.deepcopy(reads_u), 400, 1700, 100, chrom="chr1", fast=True)
    assert fast_u == ref_u
    assert fast_u["clusters"][0]["support"] == 1 and fast_u["clusters"][0]["informative"] == 1

    # LOW #23: explicit empty sv_evidence=[] vs non-empty sv must agree between fast and scalar.
    reads_e = [
        {
            "id": "carrier",
            "reference_start": 500,
            "reference_end": 1600,
            "aligned_blocks": [[500, 1600]],
            "sv": [{"t": "I", "ref": 1000, "len": 120, "q": 500}],
            "file_chrom": "chr1",
        },
        {
            "id": "empty_ev",
            "reference_start": 500,
            "reference_end": 1600,
            "aligned_blocks": [[500, 1600]],
            "sv_evidence": [],
            "sv": [{"t": "I", "ref": 1002, "len": 400, "q": 502}],
            "file_chrom": "chr1",
        },
    ]
    assert sv_events.sv_summary_for_reads(copy.deepcopy(reads_e), 400, 1700, 50, chrom="chr1", fast=True) == \
        sv_events.sv_summary_for_reads(copy.deepcopy(reads_e), 400, 1700, 50, chrom="chr1", fast=False)

    # MED #18 & LOW #22: distant multi-block special reads make 0 read_spans() calls; repeated _cohort_cache_host matches.
    host = type("Host", (), {})()
    reads_dist = [
        {
            "id": "ins_c",
            "reference_start": 50_000,
            "reference_end": 55_000,
            "aligned_blocks": [[50_000, 55_000]],
            "sv": [{"t": "I", "ref": 52_000, "len": 150, "q": 2000}],
            "file_chrom": "chr1",
        },
    ]
    for i in range(400):
        reads_dist.append({
            "id": f"distant_mb_{i}",
            "reference_start": 10_000,
            "reference_end": 12_000,
            "aligned_blocks": [[10_000, 10_900], [11_100, 12_000]],
            "file_chrom": "chr1",
        })
    spans_calls = 0
    orig_spans = sv_events.read_spans

    def counted_spans(*args, **kwargs):
        nonlocal spans_calls
        spans_calls += 1
        return orig_spans(*args, **kwargs)

    monkeypatch.setattr(sv_events, "read_spans", counted_spans)
    for vs, ve in [(49_000, 56_000), (50_500, 57_500), (49_500, 55_500)]:
        f = sv_events.sv_summary_for_reads(reads_dist, vs, ve, 50, chrom="chr1", fast=True, _cohort_cache_host=host)
        s = sv_events.sv_summary_for_reads(reads_dist, vs, ve, 50, chrom="chr1", fast=False)
        assert f == s
    assert spans_calls == 0, f"distant multi-block reads called read_spans {spans_calls} times"


def test_compact_all_strand_sv_summary_isolated_and_query_read_ids_respected(tmp_path):
    """MED #8 (CT vs GA SV summary memo isolation) and MED #9 (AnalysisReadQuery.read_ids_for_dataset)."""
    bam_path = _make_synthetic_bam(tmp_path / "strand_qids.bam", n_reads=5)
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="StrandQids")
    state._broad_cache = ByteCache(64 * 1024 * 1024)
    state._working_set_cache = ByteCache(64 * 1024 * 1024)
    working_sets.ensure_broad_cache_schema(state)

    rows = [
        {
            "id": "ct_ins",
            "intervals": [[0, 1000, 1000]],
            "reference_start": 1000,
            "reference_end": 2000,
            "aligned_blocks": [[1000, 2000]],
            "strand": "CT",
            "sv": [{"t": "I", "ref": 1500, "len": 120, "q": 500}],
            "file_chrom": "chrS",
        },
        {
            "id": "ga_ref",
            "intervals": [[0, 1000, 1000]],
            "reference_start": 1000,
            "reference_end": 2000,
            "aligned_blocks": [[1000, 2000]],
            "strand": "GA",
            "file_chrom": "chrS",
        },
    ]
    packed = PackedReads(rows, display_index=True)
    lkey = working_sets.make_layer_key(False, ())
    topo = working_sets.read_load_token(state, "chrS")
    import time as _t
    state._broad_cache[("ds1", "chrS", 1000, 2000, False, lkey, False, True, 90, 0, topo, True)] = (packed, _t.time())

    def _run(*, strand=None, read_ids_by_dataset=None):
        q = AnalysisReadQuery.from_request(
            state, capability="compact_all", chrom="chrS", start=1000, end=2000,
            dataset_id="ds1", dataset_ids=None, spanning=False, sample_seed="seed",
            min_footprints=0, include_methylation=False, include_layers=False,
            requested_layers=(), include_layer_qualities=False,
            infer_legacy_layers=True, legacy_nuc_min_size=90,
            read_ids_by_dataset=read_ids_by_dataset,
        )
        return compact_all_dataset_result(
            state=state, query=q, dataset_id="ds1", chrom="chrS", start=1000, end=2000,
            region_width=1000, spanning=False, max_reads=10, downsample=None,
            include_methylation=False, include_layers=False, requested_layers=(),
            include_layer_qualities=False, ml_threshold=125, fill_gap_size=None,
            min_fp_quality=0, min_footprints=0, include_metaprofile=False, profile_max_reads=0,
            coverage_sample=True, hide_terminal_gaps=True, terminal_gap_threshold=500,
            infer_legacy_layers=True, legacy_nuc_min_size=90, sample_seed="seed",
            include_sv_summary=True, strand=strand,
        )[1]

    # MED #8: CT has insertion; GA (same length=1 on shared working set) must NOT inherit CT's SV summary.
    ct_res = _run(strand="CT")
    ga_res = _run(strand="GA")
    assert [r["id"] for r in ct_res["reads"]] == ["ct_ins"]
    assert [r["id"] for r in ga_res["reads"]] == ["ga_ref"]
    assert ct_res.get("sv_summary") and ct_res["sv_summary"]["clusters"]
    assert not ga_res.get("sv_summary")

    # MED #9: read_ids_by_dataset=[] returns 0 reads; read_ids_by_dataset=["ga_ref"] returns only ga_ref.
    empty_res = _run(read_ids_by_dataset={"ds1": []})
    only_ga = _run(read_ids_by_dataset={"ds1": ["ga_ref"]})
    assert empty_res["reads"] == []
    assert [r["id"] for r in only_ga["reads"]] == ["ga_ref"]


def test_nested_primary_intervals_sv_evidence_file_chrom_and_qfilter_snapshot(tmp_path, monkeypatch):
    """MED #10 (qfilter snapshot), MED #11 (nested primary coverage parity), MED #12 (sv_evidence/file_chrom)."""
    bam_path = _make_synthetic_bam(tmp_path / "nested.bam", n_reads=5)
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="Nested")
    state._broad_cache = ByteCache(64 * 1024 * 1024)
    state._working_set_cache = ByteCache(64 * 1024 * 1024)
    working_sets.ensure_broad_cache_schema(state)

    # MED #11 + MED #12: read A has nested primary [[0,100,100],[20,40,20]] (last end=40),
    # read B has [[0,80,80]] (last end=80) and sv_evidence without sv + aliased file_chrom.
    rows = [
        {"id": "A", "intervals": [[0, 100, 100], [20, 40, 20]], "reference_start": 1000, "reference_end": 1100},
        {
            "id": "B",
            "intervals": [[0, 80, 80]],
            "reference_start": 1000,
            "reference_end": 1080,
            "aligned_blocks": [[1000, 1080]],
            "sv_evidence": [{"t": "I", "ref": 1040, "len": 90, "q": 40}],
            "file_chrom": "alias_chrS",
        },
    ]
    packed = PackedReads(rows, display_index=True)
    assert packed._display_index.has_nested_primary is True

    # MED #12: project_broad_read_to_viewport preserves sv_evidence and file_chrom.
    proj_b, _ = working_sets.project_broad_read_to_viewport(
        rows[1], viewport_offset=0, region_width=100, include_methylation=False, layer_key=(),
    )
    assert proj_b["sv_evidence"] == rows[1]["sv_evidence"]
    assert proj_b["file_chrom"] == "alias_chrS"

    lkey = working_sets.make_layer_key(False, ())
    topo = working_sets.read_load_token(state, "chrS")
    import time as _t
    state._broad_cache[("ds1", "chrS", 1000, 1100, False, lkey, False, True, 90, 0, topo, True)] = (packed, _t.time())

    q = AnalysisReadQuery.from_request(
        state, capability="compact_all", chrom="chrS", start=1000, end=1100,
        dataset_id="ds1", dataset_ids=None, spanning=False, sample_seed="seed",
        min_footprints=0, include_methylation=False, include_layers=False,
        requested_layers=(), include_layer_qualities=False,
        infer_legacy_layers=True, legacy_nuc_min_size=90,
    )
    # Capped (max_reads=1) and uncapped (max_reads=0) must agree on both selected read (B) and sv_summary.
    _, capped = compact_all_dataset_result(
        state=state, query=q, dataset_id="ds1", chrom="chrS", start=1000, end=1100,
        region_width=100, spanning=False, max_reads=1, downsample=None,
        include_methylation=False, include_layers=False, requested_layers=(),
        include_layer_qualities=False, ml_threshold=125, fill_gap_size=None,
        min_fp_quality=0, min_footprints=0, include_metaprofile=False, profile_max_reads=0,
        coverage_sample=True, hide_terminal_gaps=True, terminal_gap_threshold=500,
        infer_legacy_layers=True, legacy_nuc_min_size=90, sample_seed="seed",
        include_sv_summary=True,
    )
    assert [r["id"] for r in capped["reads"]] == ["B"]
    assert capped.get("sv_summary") and capped["sv_summary"]["clusters"]

    # MED #10: mutating state.quality_filters mid-request after initial snapshot does not drop selected rows.
    state._working_set_cache.clear()
    rows_q = [
        {"id": "low_q", "intervals": [[0, 100, 100]], "qualities": [50], "reference_start": 1000, "reference_end": 1100},
        {"id": "high_q", "intervals": [[0, 80, 80]], "qualities": [240], "reference_start": 1000, "reference_end": 1080},
    ]
    packed_q = PackedReads(rows_q, display_index=True)
    state._broad_cache[("ds1", "chrS", 1000, 1100, False, lkey, False, True, 90, 0, topo, True)] = (packed_q, _t.time())
    orig_find = working_sets.find_broad_cache_entry

    def mutating_find(*args, **kwargs):
        state.set_quality_filters([{"layer": "nuc", "quality_name": "nq", "min_value": 200}])
        return orig_find(*args, **kwargs)

    monkeypatch.setattr(working_sets, "find_broad_cache_entry", mutating_find)
    _, snap_res = compact_all_dataset_result(
        state=state, query=q, dataset_id="ds1", chrom="chrS", start=1000, end=1100,
        region_width=100, spanning=False, max_reads=1, downsample=None,
        include_methylation=False, include_layers=False, requested_layers=(),
        include_layer_qualities=False, ml_threshold=125, fill_gap_size=None,
        min_fp_quality=0, min_footprints=0, include_metaprofile=False, profile_max_reads=0,
        coverage_sample=True, hide_terminal_gaps=True, terminal_gap_threshold=500,
        infer_legacy_layers=True, legacy_nuc_min_size=90, sample_seed="seed",
        include_sv_summary=False,
    )
    assert len(snap_res["reads"]) == 1 and snap_res["working_count"] == 2


def test_first_paint_sampler_and_mixed_parallel_signal_windows(tmp_path):
    """MED #17 & LOW #22: full-scan first-paint sampler publishes SignalWindow; capped/named does not;
    mixed uncalled/duplicate/qcfail/supplementary records match across 2 parallel workers."""
    from services import signal_windows
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.parallel_reads import parallel_bam_reads
    from services.read_sampling import Sampler, named_decode, sampling
    from services.signal_counts import signal_counts

    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chrS", "LN": 50_000}]}
    bam_path = str(tmp_path / "mixed_sig.bam")
    recs = []
    for i in range(60):
        a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header))
        a.query_name = f"m_{i:03d}"
        a.reference_id = 0
        a.reference_start = 10_000 + i * 80
        a.mapping_quality = 60
        a.query_sequence = "A" * 2000
        a.query_qualities = pysam.qualitystring_to_array("I" * 2000)
        a.cigar = [(0, 2000)]
        flag = 0
        if i % 7 == 0:
            flag |= 0x400  # duplicate
        if i % 11 == 0:
            flag |= 0x200  # qcfail
        if i % 13 == 0:
            flag |= 0x800  # supplementary
        a.flag = flag
        if i % 5 != 0:  # every 5th read is uncalled (no ns/nl)
            ns = list(range(50, 1800, 220))
            a.set_tag("ns", ns)
            a.set_tag("nl", [140] * len(ns))
            a.set_tag("nq", [220] * len(ns))
        recs.append(a)
    recs.sort(key=lambda r: (r.reference_start, r.query_name))
    with pysam.AlignmentFile(bam_path, "wb", header=header) as out:
        for r in recs:
            out.write(r)
    pysam.index(bam_path)

    # MED #17: uncapped full-scan first-paint sampler (named_decode=False) publishes SignalWindow.
    signal_windows._windows.clear()
    signal_windows._sources.clear()
    with sampling(Sampler(0, only_ids=frozenset({"m_001", "m_002"}), exact_ids=True)):
        build_compact_reads_from_bam(bam_path, "chrS", 8_000, 20_000, spanning_only=False, min_footprints=3)
    assert signal_windows.find_signal_window(bam_path, "chrS", 10_000, 15_000) is not None

    # Named-only seeking (named_decode=True) or capped sampler (max_records) must NOT publish SignalWindow.
    signal_windows._windows.clear()
    signal_windows._sources.clear()
    named_tok = named_decode.set(True)
    try:
        with sampling(Sampler(0, only_ids=frozenset({"m_001", "m_002"}), raw_aliases=frozenset({"m_001", "m_002"}))):
            build_compact_reads_from_bam(bam_path, "chrS", 8_000, 20_000, spanning_only=False, min_footprints=3)
    finally:
        named_decode.reset(named_tok)
    assert signal_windows.find_signal_window(bam_path, "chrS", 10_000, 15_000) is None
    with sampling(Sampler(0, only_ids=frozenset({"m_001", "m_002"}), max_records=1)):
        build_compact_reads_from_bam(bam_path, "chrS", 8_000, 20_000, spanning_only=False, min_footprints=3)
    assert signal_windows.find_signal_window(bam_path, "chrS", 10_000, 15_000) is None

    # Mixed records parity: parallel_bam_reads(workers=2) SignalWindow matches direct BAM scan.
    state = BrowserState(None, reference_only=True)
    state.add_dataset("ds1", bam_path, label="Mixed")
    signal_windows._windows.clear()
    signal_windows._sources.clear()
    expected_default = signal_counts(state, "ds1", "chrS", 10_500, 14_500, min_footprints=3)
    expected_all = signal_counts(
        state, "ds1", "chrS", 10_500, 14_500, min_footprints=3,
        include_duplicates=True, include_qcfail=True, spanning=True,
    )
    signal_windows._windows.clear()
    signal_windows._sources.clear()
    state._signal_counts_cache.clear()
    parallel_bam_reads(
        bam_path, "chrS", 8_000, 20_000,
        dict(spanning_only=False, min_footprints=3, hide_terminal_gaps=True, terminal_gap_threshold=500),
        workers=2,
    )
    assert signal_windows.find_signal_window(bam_path, "chrS", 10_500, 14_500) is not None
    assert signal_counts(state, "ds1", "chrS", 10_500, 14_500, min_footprints=3) == expected_default
    assert signal_counts(
        state, "ds1", "chrS", 10_500, 14_500, min_footprints=3,
        include_duplicates=True, include_qcfail=True, spanning=True,
    ) == expected_all


def test_spanning_toggle_reuses_named_rows_cache_without_redecoding(tmp_path, standalone_app, monkeypatch):
    """Toggling All reads (spanning=False) <-> Full-length (spanning=True) over real HTTP
    (with SignalFilterMiddleware populating current_read_policy) must reuse _named_rows_cache
    and _methylation_cache with 0 BAM re-decodes and match broad-cache/clipped spanning parity."""
    from services import read_endpoint
    from tests.test_cluster_refill import state_client

    bam_path = str(tmp_path / "span_mix.bam")
    header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrS", "LN": 50_000}]}
    with pysam.AlignmentFile(bam_path, "wb", header=header) as out:
        for i in range(6):
            a = pysam.AlignedSegment()
            a.query_name = f"span_{i}"
            a.flag = 0
            a.reference_id = 0
            a.reference_start = 9_500
            a.mapping_quality = 60
            a.cigar = ((0, 6_000),)  # covers 9500..15500 -> spans 10000..15000
            a.query_sequence = "A" * 6_000
            a.query_qualities = pysam.qualitystring_to_array("I" * 6_000)
            a.set_tag("ns", [100, 1500, 3000, 4500, 5700])
            a.set_tag("nl", [150, 150, 150, 150, 150])
            out.write(a)
        # Terminal-clipped read (at 9800, before 11000 partials so BAM stays coordinate-sorted):
        # alignment spans 9800..15200 (covering 10000..15000) with 400 bp terminal gaps (<= 500 bp
        # threshold so the read is kept), while visible footprints cover 10200..14800 (not spanning).
        clipped = pysam.AlignedSegment()
        clipped.query_name = "clipped_0"
        clipped.flag = 0
        clipped.reference_id = 0
        clipped.reference_start = 9_800
        clipped.mapping_quality = 60
        clipped.cigar = ((0, 5_400),)
        clipped.query_sequence = "A" * 5_400
        clipped.query_qualities = pysam.qualitystring_to_array("I" * 5_400)
        clipped.set_tag("ns", [400, 1600, 2800, 4000, 4850])
        clipped.set_tag("nl", [150, 150, 150, 150, 150])
        out.write(clipped)
        for i in range(4):
            a = pysam.AlignedSegment()
            a.query_name = f"partial_{i}"
            a.flag = 0
            a.reference_id = 0
            a.reference_start = 11_000
            a.mapping_quality = 60
            a.cigar = ((0, 3_000),)  # covers 11000..14000 -> overlaps, not spanning
            a.query_sequence = "A" * 3_000
            a.query_qualities = pysam.qualitystring_to_array("I" * 3_000)
            a.set_tag("ns", [100, 900, 1800, 2700])
            a.set_tag("nl", [150, 150, 150, 150])
            out.write(a)
    pysam.index(bam_path)

    monkeypatch.setattr(read_endpoint, "NAMED_DECODE_MIN_IDS", 1)
    all_ids = [f"span_{i}" for i in range(6)] + [f"partial_{i}" for i in range(4)] + ["clipped_0"]
    sub_ids = [f"span_{i}" for i in range(3)] + ["partial_0", "clipped_0"]
    base_q = "chrom=chrS&start=10000&end=15000&dataset_id=ds1&max_reads=100&include_layers=true&hide_terminal_gaps=true&terminal_gap_threshold=500"

    with state_client(standalone_app, {"ds1": bam_path}) as (client, state):
        r_all = client.get(f"/api/reads/compact?{base_q}&spanning=false&filter_ids={','.join(all_ids)}").json()
        assert r_all["server_timings"]["named_decoded_ids"] == 11
        assert len(state.__dict__.get("_named_rows_cache", {})) == 1
        assert r_all["working_count"] == 11
        assert r_all["total_overlapping"] == 11
        assert r_all["total_spanning"] == 6

        # Toggle to Full-length on a previously-decoded subset: 0 BAM decodes, still 1 cache entry,
        # and terminal-clipped read is excluded (matching broad-cache geometry).
        r_span = client.get(f"/api/reads/compact?{base_q}&spanning=true&filter_ids={','.join(sub_ids)}").json()
        assert r_span["server_timings"]["named_decoded_ids"] == 0
        assert len(state.__dict__.get("_named_rows_cache", {})) == 1
        assert r_span["working_count"] == 3
        assert r_span["total_overlapping"] == 5
        assert r_span["total_spanning"] == 3
        assert r_span["total_in_scope"] == 3
        assert {r["id"] for r in r_span["reads"]} == {f"span_{i}" for i in range(3)}

        # Direct/methylation path also shares _methylation_cache across spanning toggles.
        dir_q = "chrom=chrS&start=10000&end=15000&dataset_id=ds1&max_reads=100&include_layers=true&include_methylation=true&hide_terminal_gaps=false&terminal_gap_threshold=0"
        d_all = client.get(f"/api/reads/compact?{dir_q}&spanning=false").json()
        assert d_all["working_count"] == 11
        d_span = client.get(f"/api/reads/compact?{dir_q}&spanning=true").json()
        assert d_span["server_timings"].get("direct_cache_hit") == 1.0
        assert d_span["working_count"] == 7  # 6 span + clipped_0 (terminal gaps not hidden)

    # _row_identity must distinguish records by library_id, record_sha256, and alignment_occurrence.
    base_row = {"id": "r1", "reference_start": 100, "reference_end": 500, "strand": "+", "segment": None, "flag": 0, "is_supplementary": False}
    assert read_endpoint._row_identity({**base_row, "library_id": "libA"}) != read_endpoint._row_identity({**base_row, "library_id": "libB"})
    assert read_endpoint._row_identity({**base_row, "record_sha256": "aaa"}) != read_endpoint._row_identity({**base_row, "record_sha256": "bbb"})
    assert read_endpoint._row_identity({**base_row, "alignment_occurrence": 0}) != read_endpoint._row_identity({**base_row, "alignment_occurrence": 1})


def test_clustering_and_sort_reuse_broad_cache_without_layer_qualities(tmp_path, standalone_app, monkeypatch):
    """Clustering, dynamic reassignment, and sorting hit a display-warmed broad cache
    built with include_layer_qualities=False instead of re-decoding the BAM."""
    import pysam
    from services import clustering_inputs, working_sets
    from tests.test_cluster_refill import state_client

    assert not clustering_inputs.cluster_modes_need_layer_qualities(["accessibility", "tf", "nuc", "msp", "fire", "mod"])
    assert clustering_inputs.cluster_modes_need_layer_qualities(["nuc.size.mono"])
    assert clustering_inputs.cluster_modes_need_layer_qualities(["nuc.seg.regular"])
    assert clustering_inputs.cluster_modes_need_layer_qualities(["nuc.reg"])
    assert clustering_inputs.cluster_modes_need_layer_qualities(["nuc.reg.pattern"])
    assert clustering_inputs.cluster_modes_need_layer_qualities(["cluster_rule:missing"], [])
    assert not clustering_inputs.cluster_modes_need_layer_qualities(
        ["cluster_rule:r1"],
        [{"id": "r1", "terms": [{"source": "layer", "layer": "tf", "sizeMin": 20, "sizeMax": 80}]}],
    )
    assert clustering_inputs.cluster_modes_need_layer_qualities(
        ["cluster_rule:r2"],
        [{"id": "r2", "terms": [{"source": "layer", "layer": "tf", "qualityGates": [{"qualityName": "tq", "minValue": 100}]}]}],
    )
    assert clustering_inputs.cluster_modes_need_layer_qualities(
        ["cluster_rule:r3"],
        [{"id": "r3", "terms": [{"source": "label_rule", "rule": {"nucCoarse": [2]}}]}],
    )
    assert clustering_inputs.cluster_modes_need_layer_qualities(
        ["cluster_rule:r4"],
        [{"id": "r4", "terms": [{"source": "molecule_metric", "metric": "nuc.reg.max"}]}],
    )
    assert clustering_inputs.cluster_modes_need_layer_qualities(
        ["cluster_rule:r5"],
        [{"id": "r5", "terms": [{"source": "footprint_group", "group": {"qualityGates": [{"qualityName": "nq", "minValue": 200}]}}]}],
    )

    bam_path = str(tmp_path / "cluster_reuse.bam")
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chrC", "LN": 50_000}]}
    with pysam.AlignmentFile(bam_path, "wb", header=header) as out:
        for i in range(16):
            a = pysam.AlignedSegment()
            a.query_name = f"read_{i}"
            a.flag = 0
            a.reference_id = 0
            a.reference_start = 9_500
            a.mapping_quality = 60
            a.cigar = ((0, 6_000),)
            a.query_sequence = "A" * 6_000
            a.query_qualities = pysam.qualitystring_to_array("I" * 6_000)
            if i % 2 == 0:
                a.set_tag("ns", [100, 600, 1200, 1700, 2200, 2800, 3500, 4500, 5500])
                a.set_tag("nl", [150] * 9)
            else:
                a.set_tag("ns", [100, 600, 1600, 2200, 2800, 3200, 3800, 4500, 5500])
                a.set_tag("nl", [150] * 9)
            out.write(a)
    pysam.index(bam_path)

    load_calls: list[tuple[int, int, bool]] = []
    orig_load = working_sets._load_broad_reads

    def spy_load(*args, **kwargs):
        load_calls.append((kwargs["broad_start"], kwargs["broad_end"], bool(kwargs.get("include_layer_qualities", True))))
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(working_sets, "_load_broad_reads", spy_load)

    with state_client(standalone_app, {"ds1": bam_path}) as (client, state):
        state.config = {**(getattr(state, "config", None) or {}), "prefetch_multiplier": 3}
        # Warm _broad_cache via display with include_layer_qualities=False, min_footprints=5, and msp layer.
        r = client.get(
            "/api/reads/compact?chrom=chrC&start=10000&end=15000&dataset_id=ds1"
            "&max_reads=100&min_footprints=5&include_layers=true&layer_names=msp"
            "&include_layer_qualities=false&hide_terminal_gaps=true&terminal_gap_threshold=500"
            "&full_working_set=true"
        )
        assert r.status_code == 200
        assert len(load_calls) == 1
        assert load_calls[0][2] is False

        # cluster_all (accessibility) must reuse the warm _broad_cache entry (0 BAM reloads).
        c = client.post(
            "/api/cluster_all?chrom=chrC&start=10000&end=15000",
            json={
                "dataset_ids": ["ds1"],
                "k": 2,
                "method": "kmeans",
                "peak_regions": [{"start": 10600, "end": 11000, "mode": "accessibility"}],
            },
        )
        assert c.status_code == 200
        assert len(load_calls) == 1, f"cluster_all missed warm _broad_cache: {load_calls}"
        res_ds = c.json()["results"]["ds1"]
        assert len(res_ds["assignments"]) == 16

        # assign_to_clusters on a small pan inside the cached broad window must also reuse _broad_cache.
        a = client.post(
            "/api/assign_to_clusters?chrom=chrC&start=10200&end=15200",
            json={
                "dataset_ids": ["ds1"],
                "peak_regions": [{"start": 10600, "end": 11000, "mode": "accessibility"}],
                "cluster_patterns": {},
                "cluster_centroids": c.json().get("cluster_centroids") or {"0": [0.0], "1": [1.0]},
                "cluster_peak_widths": c.json().get("cluster_peak_widths") or [40],
            },
        )
        assert a.status_code == 200
        assert len(load_calls) == 1, f"assign_to_clusters missed warm _broad_cache: {load_calls}"

        # sort_reads (accessibility) must also reuse _broad_cache.
        s = client.post(
            "/api/sort_reads?chrom=chrC&start=10000&end=15000",
            json={
                "dataset_ids": ["ds1"],
                "sort_by": "accessibility",
                "peak_regions": [[600, 1000]],
            },
        )
        assert s.status_code == 200
        assert len(load_calls) == 1, f"sort_reads missed warm _broad_cache: {load_calls}"

        # Explicit nuc clustering and nuc sorting must preserve layers['nuc'] intervals
        # even when include_layer_qualities=False (no server-side derived_layers elision).
        sn = client.post(
            "/api/sort_reads?chrom=chrC&start=10000&end=15000",
            json={
                "dataset_ids": ["ds1"],
                "sort_by": "footprint_count",
                "layer": "nuc",
            },
        )
        assert sn.status_code == 200
        assert len(sn.json()["results"]["ds1"]["read_sort_order"]) == 16

        # Quality-filtered named spanning preserves exact pre-quality totals cold vs warm.
        from services import read_endpoint
        monkeypatch.setattr(read_endpoint, "NAMED_DECODE_MIN_IDS", 1)
        state.quality_filters = [{"layer": "*", "quality_name": "nq", "min_value": 1}]
        state.__dict__.pop("_named_rows_cache", None)
        state._broad_cache.clear()
        state._working_set_cache.clear()
        # Add one partial read alongside a spanning read in a fresh BAM with nq tags so quality filtering runs.
        qf_bam = str(tmp_path / "qf_span.bam")
        with pysam.AlignmentFile(qf_bam, "wb", header=header) as out:
            s_read = pysam.AlignedSegment()
            s_read.query_name = "qf_span"
            s_read.flag = 0
            s_read.reference_id = 0
            s_read.reference_start = 9_500
            s_read.mapping_quality = 60
            s_read.cigar = ((0, 6_000),)
            s_read.query_sequence = "A" * 6_000
            s_read.query_qualities = pysam.qualitystring_to_array("I" * 6_000)
            s_read.set_tag("ns", [100, 600, 1200, 2000, 3000, 4500, 5500])
            s_read.set_tag("nl", [150] * 7)
            s_read.set_tag("nq", [10, 220, 220, 220, 220, 220, 10])  # endpoints filtered out, middle kept
            out.write(s_read)
            p_read = pysam.AlignedSegment()
            p_read.query_name = "qf_part"
            p_read.flag = 0
            p_read.reference_id = 0
            p_read.reference_start = 11_000
            p_read.mapping_quality = 60
            p_read.cigar = ((0, 3_000),)
            p_read.query_sequence = "A" * 3_000
            p_read.query_qualities = pysam.qualitystring_to_array("I" * 3_000)
            p_read.set_tag("ns", [100, 600, 1100, 1600, 2100, 2600])
            p_read.set_tag("nl", [150] * 6)
            p_read.set_tag("nq", [220] * 6)
            out.write(p_read)
        pysam.index(qf_bam)
        state.add_dataset("ds_qf", qf_bam)
        state.quality_filters = [{"layer": "*", "quality_name": "nq", "min_value": 100}]
        q_qf = (
            "/api/reads/compact?chrom=chrC&start=10000&end=15000&dataset_id=ds_qf"
            "&max_reads=100&min_footprints=5&include_layers=true&hide_terminal_gaps=true"
            "&terminal_gap_threshold=500&filter_ids=qf_span,qf_part"
        )
        cold_span = client.get(f"{q_qf}&spanning=true").json()
        assert cold_span["working_count"] == 1
        assert cold_span["total_overlapping"] == 2
        assert cold_span["total_spanning"] == 1
        assert [row["id"] for row in cold_span["reads"]] == ["qf_span"]
        warm_all = client.get(f"{q_qf}&spanning=false").json()
        assert warm_all["server_timings"]["named_decoded_ids"] == 0
        assert warm_all["working_count"] == 2
        assert warm_all["total_overlapping"] == 2
        assert warm_all["total_spanning"] == 1
        # Evict _named_rows_cache while keeping _working_set_cache warm: cached WorkingSet must
        # still replay pre-quality spanning status (not recompute from filtered geometry).
        state.__dict__.pop("_named_rows_cache", None)
        evicted_span = client.get(f"{q_qf}&spanning=true").json()
        assert evicted_span["working_count"] == 1
        assert evicted_span["total_overlapping"] == 2
        assert evicted_span["total_spanning"] == 1
        assert [row["id"] for row in evicted_span["reads"]] == ["qf_span"]


def test_unsampled_working_set_uses_bounded_prefetch_for_deep_bam(tmp_path, standalone_app, monkeypatch):
    """Unsampled (level=0) working-set loads bound a 20x high-performance prefetch
    down to MIN_PREFETCH on deep BAMs instead of decoding 20x at full depth."""
    import pysam
    from services import read_sampling, working_sets
    from tests.test_cluster_refill import state_client

    bam_path = str(tmp_path / "deep_prefetch.bam")
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chrD", "LN": 500_000}]}
    with pysam.AlignmentFile(bam_path, "wb", header=header) as out:
        a = pysam.AlignedSegment()
        a.query_name = "r0"
        a.flag = 0
        a.reference_id = 0
        a.reference_start = 100_000
        a.mapping_quality = 60
        a.cigar = ((0, 5_000),)
        a.query_sequence = "A" * 5_000
        a.query_qualities = pysam.qualitystring_to_array("I" * 5_000)
        a.set_tag("ns", [100, 600, 1200, 1800, 2400, 3000, 3600, 4200, 4750])
        a.set_tag("nl", [150] * 9)
        out.write(a)
    pysam.index(bam_path)

    observed_widths: list[int] = []
    orig_load = working_sets._load_broad_reads

    def spy_load(*args, **kwargs):
        observed_widths.append(int(kwargs["broad_end"]) - int(kwargs["broad_start"]))
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(working_sets, "_load_broad_reads", spy_load)
    # Simulate a very deep locus (>200k reads in any window).
    monkeypatch.setattr(read_sampling, "estimate_dataset_reads", lambda *a, **k: 250_000.0)

    with state_client(standalone_app, {"ds1": bam_path}) as (_client, state):
        state.config = {**(getattr(state, "config", None) or {}), "prefetch_multiplier": 20}
        state.performance = {**getattr(state, "performance", {}), "effective": "high", "sample_target": 4000}
        ws = state.build_working_set(
            "ds1", "chrD", 100_000, 110_000,
            include_methylation=False, include_layers=False, include_layer_qualities=False,
        )
        assert len(ws.reads) == 1
        assert observed_widths == [10_000 * read_sampling.MIN_PREFETCH]


def test_compact_all_deep_bam_sampled_display_pan_reuse_and_full_working_set(tmp_path, standalone_app, monkeypatch):
    """Deep BAMs served through /api/reads/compact_all use sampled display with a 3x pan buffer,
    skip first_paint, report sv_summary.scope='loaded', cap by max_working_reads, reuse the warm
    sampled broad cache on small pans with 0 BAM decodes/probes, and honor full_working_set=true."""
    from services import read_sampling, working_sets
    from tests.test_cluster_refill import state_client

    bam_a = _make_synthetic_bam(tmp_path / "deep_a.bam", n_reads=140, with_sv=True)
    bam_b = _make_synthetic_bam(tmp_path / "deep_b.bam", n_reads=80, with_sv=True)

    # Force level=1 display sampling on ds_a/ds_b by reporting ~2.5x sample_target.
    monkeypatch.setattr(read_sampling, "estimate_dataset_reads", lambda *a, **k: 2_500.0)
    monkeypatch.setattr(read_sampling, "name_hash", lambda _name: 0)

    load_calls: list[tuple[str, int, int, int]] = []
    orig_load = working_sets._load_broad_reads

    def spy_load(*args, **kwargs):
        load_calls.append((
            kwargs["dataset_id"],
            int(kwargs["broad_start"]),
            int(kwargs["broad_end"]),
            int(kwargs.get("sample_level", 0)),
        ))
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(working_sets, "_load_broad_reads", spy_load)

    with state_client(standalone_app, {"ds_a": bam_a, "ds_b": bam_b}) as (client, state):
        state.performance = {
            **getattr(state, "performance", {}),
            "effective": "balanced",
            "sample_target": 1000,
            "decode_workers": 1,
            "max_working_reads": 0,
        }
        # 1. Cold compact_all with first_paint=true on a deep BAM: returns sampled display in 1 step
        # (no partial first_paint), caches >= 3x pan margin, and marks sv_summary.scope='loaded'.
        r1 = client.get(
            "/api/reads/compact_all",
            params={
                "chrom": "chrS", "start": 50_000, "end": 60_000,
                "viewport_start": 50_000, "viewport_end": 60_000,
                "dataset_ids": "ds_a,ds_b", "max_reads": 20,
                "include_layers": "true", "layer_names": "nuc",
                "include_sv_summary": "true", "first_paint": "true",
                "min_footprints": 5,
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()["datasets"]
        for ds_id in ("ds_a", "ds_b"):
            assert "first_paint" not in d1[ds_id]
            ws_meta = d1[ds_id].get("working_sampling")
            assert ws_meta and ws_meta["level"] > 0
            assert d1[ds_id]["sv_summary"]["scope"] == "loaded"
        assert len(load_calls) == 2
        assert all(lvl > 0 and (be - bs) >= 30_000 for _ds, bs, be, lvl in load_calls)

        # 2. Small +2 kb pan hits the 3x sampled broad cache with 0 reloads.
        r2 = client.get(
            "/api/reads/compact_all",
            params={
                "chrom": "chrS", "start": 52_000, "end": 62_000,
                "viewport_start": 52_000, "viewport_end": 62_000,
                "dataset_ids": "ds_a,ds_b", "max_reads": 20,
                "include_layers": "true", "layer_names": "nuc",
                "include_sv_summary": "true", "first_paint": "true",
                "min_footprints": 5,
            },
        )
        assert r2.status_code == 200
        assert len(load_calls) == 2, f"small pan unexpectedly reloaded: {load_calls}"
        assert r2.json()["datasets"]["ds_a"]["working_sampling"]["level"] > 0

        # 3. max_working_reads cap is enforced on the sampled display path too.
        state.max_working_reads = 12
        r_cap = client.get(
            "/api/reads/compact_all",
            params={
                "chrom": "chrS", "start": 52_000, "end": 62_000,
                "viewport_start": 52_000, "viewport_end": 62_000,
                "dataset_ids": "ds_a", "max_reads": 50,
                "include_layers": "true", "layer_names": "nuc",
                "include_sv_summary": "false", "min_footprints": 5,
            },
        )
        assert r_cap.status_code == 200
        assert len(r_cap.json()["datasets"]["ds_a"]["reads"]) <= 12
        state.max_working_reads = 0

        # 4. full_working_set=true bypasses display sampling and loads level=0 unsampled reads.
        r_full = client.get(
            "/api/reads/compact_all",
            params={
                "chrom": "chrS", "start": 50_000, "end": 60_000,
                "viewport_start": 50_000, "viewport_end": 60_000,
                "dataset_ids": "ds_a", "max_reads": 20,
                "include_layers": "true", "layer_names": "nuc",
                "include_sv_summary": "true", "full_working_set": "true",
                "min_footprints": 5,
            },
        )
        assert r_full.status_code == 200
        ds_full = r_full.json()["datasets"]["ds_a"]
        assert "working_sampling" not in ds_full
        assert ds_full["sv_summary"]["scope"] == "all"
        assert load_calls[-1][0] == "ds_a" and load_calls[-1][3] == 0

        # 5. Once unsampled broad cache covers the locus, subsequent compact_all without
        # full_working_set reuses the unsampled cache with 0 BAM handle / estimate probes.
        est_calls = []
        monkeypatch.setattr(
            read_sampling,
            "estimate_dataset_reads",
            lambda *a, **k: (est_calls.append(a), 40_000.0)[1],
        )
        before_loads = len(load_calls)
        r_warm = client.get(
            "/api/reads/compact_all",
            params={
                "chrom": "chrS", "start": 50_000, "end": 60_000,
                "viewport_start": 50_000, "viewport_end": 60_000,
                "dataset_ids": "ds_a", "max_reads": 20,
                "include_layers": "true", "layer_names": "nuc",
                "include_sv_summary": "true", "min_footprints": 5,
            },
        )
        assert r_warm.status_code == 200
        assert len(load_calls) == before_loads
        assert est_calls == []
        assert "working_sampling" not in r_warm.json()["datasets"]["ds_a"]


def test_sampled_display_budget_fallback_split_rescue_and_generation_guard(tmp_path, standalone_app, monkeypatch):
    """Verify H1 (dataset-replacement guard), H2 (MoleculeBudgetError exact-viewport retry),
    and H3 (split-read rescue with PackedReads hydration + metaprofile projection)."""
    from services import read_sampling, working_sets
    from services.sv_molecules import MoleculeBudgetError
    from tests.test_cluster_refill import state_client

    # Build a BAM containing normal reads + a split molecule whose primary is offscreen
    # (12_000..15_000) and supplementary is inside the viewport (52_000..56_000).
    bam_path = str(tmp_path / "split_sampled.bam")
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chrS", "LN": 120_000}]}
    records = []
    for i in range(40):
        rstart = 48_000 + i * 250
        rlen = 6_000
        ns = list(range(40, rlen - 180, 220))
        nl = [150] * len(ns)
        a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header))
        a.query_name = f"norm_{i:04d}"
        a.flag = 0
        a.reference_id = 0
        a.reference_start = rstart
        a.mapping_quality = 60
        a.query_sequence = "A" * rlen
        a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
        a.cigar = [(0, rlen)]
        a.set_tag("ns", ns)
        a.set_tag("nl", nl)
        records.append(a)
    # Split molecule: primary at 42_000..45_000 (inside 3x widened 40k..70k, outside 50k..60k)
    # and supplementary at 52_000..55_000 (inside 50k..60k).
    prim = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header))
    prim.query_name = "split_mol_0"
    prim.flag = 0
    prim.reference_id = 0
    prim.reference_start = 42_000
    prim.mapping_quality = 60
    prim.query_sequence = "A" * 3_000
    prim.query_qualities = pysam.qualitystring_to_array("I" * 3_000)
    prim.cigar = [(0, 3_000)]
    prim.set_tag("ns", [100, 500, 900, 1300, 1700, 2100, 2500])
    prim.set_tag("nl", [150] * 7)
    prim.set_tag("SA", "chrS,52001,+,3000M,60,0;")
    records.append(prim)

    supp = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header))
    supp.query_name = "split_mol_0"
    supp.flag = 2048  # supplementary
    supp.reference_id = 0
    supp.reference_start = 52_000
    supp.mapping_quality = 60
    supp.query_sequence = "A" * 3_000
    supp.query_qualities = pysam.qualitystring_to_array("I" * 3_000)
    supp.cigar = [(0, 3_000)]
    supp.set_tag("ns", [100, 500, 900, 1300, 1700, 2100, 2500])
    supp.set_tag("nl", [150] * 7)
    supp.set_tag("SA", "chrS,42001,+,3000M,60,0;")
    records.append(supp)

    records.sort(key=lambda r: (r.reference_start, r.query_name))
    with pysam.AlignmentFile(bam_path, "wb", header=header) as out:
        for rec in records:
            out.write(rec)
    pysam.index(bam_path)

    # Pick sample_level=1 and ensure split_mol_0 is kept by level-1 sampling.
    monkeypatch.setattr(read_sampling, "estimate_dataset_reads", lambda *a, **k: 2_500.0)
    monkeypatch.setattr(read_sampling, "name_hash", lambda _name: 0)

    from services.read_endpoint import (
        build_direct_bam_reads,
        build_direct_bigbed_reads,
        display_bam_loader,
        load_direct_bigbed_marks,
    )

    with state_client(standalone_app, {"ds1": bam_path}) as (_client, state):
        state.performance = {**getattr(state, "performance", {}), "sample_target": 1000, "decode_workers": 1}
        loader_kw = {
            "build_bam_reads": display_bam_loader(state, build_direct_bam_reads),
            "build_bigbed_reads": build_direct_bigbed_reads,
            "load_bigbed_marks": load_direct_bigbed_marks,
        }
        # H3: Widened 3x sampled load rescues split_mol_0, hydrates PackedReads cleanly, and builds profile.
        ws, level = working_sets.build_sampled_display_working_set(
            state, "ds1", "chrS", 50_000, 60_000,
            max_reads=100, min_footprints=5,
            include_layers=True, requested_layers=("nuc",),
            profile_requested_layers=("nuc",), profile_max_reads=100,
            min_broad_multiplier=3,
            **loader_kw,
        )
        assert level > 0
        ids = {str(r["id"]) for r in ws.reads}
        assert "split_mol_0" in ids
        assert ws.profile_metaprofile is not None

        # H2: MoleculeBudgetError on widened load falls back to exact viewport [50_000, 60_000).
        state.clear_cache()
        orig_load = working_sets._load_broad_reads
        attempted_spans: list[tuple[int, int]] = []

        def fail_wide(*args, **kwargs):
            bs, be = int(kwargs["broad_start"]), int(kwargs["broad_end"])
            attempted_spans.append((bs, be))
            if be - bs > 10_000:
                raise MoleculeBudgetError("too many split records on widened span")
            return orig_load(*args, **kwargs)

        monkeypatch.setattr(working_sets, "_load_broad_reads", fail_wide)
        ws_fallback, level_fb = working_sets.build_sampled_display_working_set(
            state, "ds1", "chrS", 50_000, 60_000,
            max_reads=100, min_footprints=5,
            min_broad_multiplier=3,
            **loader_kw,
        )
        assert level_fb > 0
        assert len(ws_fallback.reads) > 0
        assert attempted_spans[0][1] - attempted_spans[0][0] >= 30_000
        assert attempted_spans[-1] == (50_000, 60_000)

        # H1: Dataset replacement mid-load must not publish stale cache and retries on new generation.
        monkeypatch.setattr(working_sets, "_load_broad_reads", orig_load)
        state.clear_cache()
        swapped = {"done": False}
        orig_singleflight = working_sets._load_and_cache_broad_reads_singleflight

        def swap_once(*args, **kwargs):
            if not swapped["done"]:
                swapped["done"] = True
                state.add_dataset("ds1", bam_path)
            return orig_singleflight(*args, **kwargs)

        monkeypatch.setattr(working_sets, "_load_and_cache_broad_reads_singleflight", swap_once)
        ws_gen, level_gen = working_sets.build_sampled_display_working_set(
            state, "ds1", "chrS", 50_000, 60_000,
            max_reads=50, min_footprints=5,
            min_broad_multiplier=3,
            **loader_kw,
        )
        assert swapped["done"] is True
        assert level_gen > 0
        assert len(ws_gen.reads) > 0


def test_assign_to_clusters_reuses_sampled_display_and_respects_full_pin_and_refill(tmp_path, standalone_app, monkeypatch):
    """Dynamic pan reassignment (refill=False) reuses the sampled display broad cache with 0
    extra BAM decodes, respects pin_ids and full_working_set=True, and refill=True scans level=0."""
    from services import read_sampling, working_sets
    from tests.test_cluster_refill import state_client

    bam_path = _make_synthetic_bam(tmp_path / "dyn_assign.bam", n_reads=100)
    monkeypatch.setattr(read_sampling, "estimate_dataset_reads", lambda *a, **k: 2_500.0)
    monkeypatch.setattr(read_sampling, "name_hash", lambda _name: 0)

    load_calls: list[tuple[int, int, int]] = []
    orig_load = working_sets._load_broad_reads

    def spy_load(*args, **kwargs):
        load_calls.append((int(kwargs["broad_start"]), int(kwargs["broad_end"]), int(kwargs.get("sample_level", 0))))
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(working_sets, "_load_broad_reads", spy_load)

    with state_client(standalone_app, {"ds1": bam_path}) as (client, state):
        state.performance = {**getattr(state, "performance", {}), "sample_target": 1000, "decode_workers": 1}

        # Warm the 3x sampled broad cache via compact_all at 50k..60k (matching AnalysisReadQuery default min_footprints=5).
        r0 = client.get(
            "/api/reads/compact_all",
            params={
                "chrom": "chrS", "start": 50_000, "end": 60_000,
                "viewport_start": 50_000, "viewport_end": 60_000,
                "dataset_ids": "ds1", "max_reads": 20,
                "include_layers": "true",
                "min_footprints": 5,
            },
        )
        assert r0.status_code == 200
        assert len(load_calls) == 1 and load_calls[0][2] > 0

        # Fit real clusters on the displayed reads returned by compact_all (0 extra BAM decodes!).
        shown_ids = [str(r["id"]) for r in r0.json()["datasets"]["ds1"]["reads"]]
        assert len(shown_ids) > 0
        fit = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=60000",
            json={
                "dataset_ids": ["ds1"],
                "peak_regions": [{"start": 53_000, "end": 54_000, "mode": "nuc"}],
                "k": 2,
                "method": "kmeans",
                "read_ids": {"ds1": shown_ids},
            },
        )
        assert fit.status_code == 200
        fit_data = fit.json()
        assert len(fit_data["results"]["ds1"]["assignments"]) > 0

        # 1. Dynamic pan reassignment (+2 kb) with no max_distance (not a refill) reuses
        # the sampled broad cache with 0 extra BAM decodes.
        loads_before_pan = len(load_calls)
        base_body = {
            "dataset_ids": ["ds1"],
            "peak_regions": fit_data["peak_regions"],
            "cluster_patterns": {},
            "cluster_centroids": fit_data["cluster_centroids"],
            "cluster_peak_widths": fit_data["cluster_peak_widths"],
        }
        a1 = client.post("/api/assign_to_clusters?chrom=chrS&start=52000&end=62000", json=base_body)
        assert a1.status_code == 200
        assert len(load_calls) == loads_before_pan, f"dynamic assign unexpectedly reloaded BAM: {load_calls}"
        res1 = a1.json()["results"]["ds1"]
        assert len(res1["assignments"]) > 0

        # 2. pin_ids forces a pinned read excluded from the sample to fall back to level=0
        # so pinned reads are never silently dropped during dynamic reassignment (H4).
        pinned_id = next(iter(res1["assignments"].keys()))
        monkeypatch.setattr(read_sampling, "name_hash", lambda n: (1 << 64) - 1 if n == pinned_id else 0)
        a_pin = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=52000&end=62000",
            json={**base_body, "pin_ids": [pinned_id]},
        )
        assert a_pin.status_code == 200
        assert load_calls[-1][2] == 0
        assert pinned_id in a_pin.json()["results"]["ds1"]["assignments"]
        monkeypatch.setattr(read_sampling, "name_hash", lambda _n: 0)
        state.clear_cache()
        load_calls.clear()

        # 3. full_working_set=True loads unsampled level=0 reads.
        a_full = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=52000&end=62000",
            json={**base_body, "full_working_set": True},
        )
        assert a_full.status_code == 200
        assert load_calls[-1][2] == 0

        # 4. Refill (max_distance set) always scans unsampled level=0 (on a fresh cache).
        state.clear_cache()
        load_calls.clear()
        a_refill = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=52000&end=62000",
            json={**base_body, "max_distance": 0.5},
        )
        assert a_refill.status_code == 200
        assert load_calls and all(lvl == 0 for _bs, _be, lvl in load_calls)


def test_round10_exact_read_ids_pin_cap_priority_and_per_dataset_full_working_set(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for Codex Round 10:
    - M6: cap_working_reads_preserving_pins reserves exact pinned QNAME before numeric-suffix aliases.
    - H1: exact_read_ids=True on ClusterViewport excludes numeric-suffix siblings (r_4/r_9 when only r requested).
    - M9: full_working_set_datasets overrides sampling per dataset without forcing sibling datasets full."""
    from services import read_sampling, working_sets
    from services.read_pins import pinned_reads
    from tests.test_cluster_refill import state_client

    # M6: Exact pinned match r_9 must win over numeric-suffix sibling r_4 when cap=1.
    with pinned_reads(["r_9"]):
        capped = working_sets.cap_working_reads_preserving_pins(
            [{"id": "r_4"}, {"id": "r_9"}, {"id": "other"}],
            1,
            seed="seed",
        )
    assert [r["id"] for r in capped] == ["r_9"]

    # H1: BAM containing r, r_4, r_9, other, other2 — exact_read_ids=True keeps only r, other, other2.
    bam_exact = str(tmp_path / "exact_ids.bam")
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chrS", "LN": 120_000}]}
    with pysam.AlignmentFile(bam_exact, "wb", header=header) as out:
        for i, qn in enumerate(["r", "r_4", "r_9", "other", "other2"]):
            a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header))
            a.query_name = qn
            a.flag = 0
            a.reference_id = 0
            a.reference_start = 49_500 + i * 10
            a.mapping_quality = 60
            a.query_sequence = "A" * 7_000
            a.query_qualities = pysam.qualitystring_to_array("I" * 7_000)
            a.cigar = [(0, 7_000)]
            ns = list(range(40 + (i % 2) * 80, 7_000 - 180, 220))
            nl = [150] * len(ns)
            nq = [220] * len(ns)
            ma_body = ",".join(f"{off + 1}-150" for off in ns)
            a.set_tag("ns", ns)
            a.set_tag("nl", nl)
            a.set_tag("nq", nq)
            a.set_tag("MA", f"7000;nuc.:{ma_body}", "Z")
            out.write(a)
    pysam.index(bam_exact)

    bam_b = _make_synthetic_bam(tmp_path / "sibling_b.bam", n_reads=60)
    monkeypatch.setattr(read_sampling, "estimate_dataset_reads", lambda *a, **k: 2_500.0)
    monkeypatch.setattr(read_sampling, "name_hash", lambda _n: 0)

    load_levels: list[tuple[str, int]] = []
    orig_load = working_sets._load_broad_reads

    def spy_load(*args, **kwargs):
        load_levels.append((kwargs["dataset_id"], int(kwargs.get("sample_level", 0))))
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(working_sets, "_load_broad_reads", spy_load)

    with state_client(standalone_app, {"ds_a": bam_exact, "ds_b": bam_b}) as (client, state):
        state.performance = {**getattr(state, "performance", {}), "sample_target": 1000, "decode_workers": 1}
        fit = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"],
                "peak_regions": [{"start": 51_000, "end": 52_000, "mode": "nuc"}],
                "k": 2,
                "method": "kmeans",
                "viewports": [{
                    "dataset_id": "ds_a",
                    "result_key": "ds_a",
                    "chrom": "chrS",
                    "start": 50_000,
                    "end": 56_000,
                    "read_ids": ["r", "other", "other2"],
                    "exact_read_ids": True,
                }],
            },
        )
        assert fit.status_code == 200
        assigned = set(fit.json()["results"]["ds_a"]["assignments"].keys())
        assert assigned == {"r", "other", "other2"}

        # M9: full_working_set_datasets=["ds_a"] loads ds_a at level=0 while ds_b stays sampled (level>0).
        state.clear_cache()
        load_levels.clear()
        fit_data = fit.json()
        assign = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a", "ds_b"],
                "peak_regions": fit_data["peak_regions"],
                "cluster_patterns": {},
                "cluster_centroids": fit_data["cluster_centroids"],
                "cluster_peak_widths": fit_data["cluster_peak_widths"],
                "full_working_set": False,
                "full_working_set_datasets": ["ds_a"],
            },
        )
        assert assign.status_code == 200
        by_ds = {ds: lvl for ds, lvl in load_levels}
        assert by_ds["ds_a"] == 0
        assert by_ds["ds_b"] > 0


def test_round11_direct_sampling_info_packed_identity_publish_and_figure_parity(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for Codex Round 11:
    - H1: /api/reads/compact_all direct path calls sampling_info without NameError.
    - H2: native multi-library datasets with alignment-record:... analysis_ids survive cold scoped clustering.
    - M1: ReadDisplayIndex preserves library_id/record_sha256/alignment_occurrence for split-rescue dedup.
    - M3: publish=False leaves server cluster_assignments untouched; publish_assignments updates compatible fits.
    - M6: headless figure reads track forwards full_working_set in All mode and mirrors unfilteredDynamic.
    - M7: _compact_all_dataset_result_tracked generation retry preserves original include_metaprofile & include_sv_summary."""
    from services import packed_reads, read_endpoint, working_sets
    from services.differences import native as native_diff
    from services.first_paint import FirstPaintSet
    from services.figure.tracks import reads as fig_reads
    from tests.test_cluster_refill import state_client

    bam_a = _make_synthetic_bam(tmp_path / "r11_a.bam", n_reads=40)
    bam_b = _make_synthetic_bam(tmp_path / "r11_b.bam", n_reads=30)

    # M1: Packed ReadDisplayIndex retains library_id, record_sha256, alignment_occurrence.
    row_a = {
        "id": "dup_q",
        "library_id": "libA",
        "record_sha256": "aaa",
        "alignment_occurrence": 0,
        "intervals": [[10, 200, 190]],
    }
    row_b = {
        "id": "dup_q",
        "library_id": "libB",
        "record_sha256": "bbb",
        "alignment_occurrence": 0,
        "intervals": [[10, 200, 190]],
    }
    idx = packed_reads.ReadDisplayIndex([row_a, row_b])
    assert working_sets._row_match_key(idx.metadata[0]) == working_sets._row_match_key(row_a)
    assert working_sets._row_match_key(idx.metadata[1]) == working_sets._row_match_key(row_b)
    assert working_sets._row_match_key(idx.metadata[0]) != working_sets._row_match_key(idx.metadata[1])

    # H2 / Round 31 M2: _has_unresolved_qualified_ids catches opaque alignment-record:... IDs
    # while allowing plain QNAMEs on datasets with molecule_groups to pre-filter directly in BAM.
    class _DummyDs:
        data_type = "bam"
        molecule_groups = None
    assert working_sets._has_unresolved_qualified_ids(["alignment-record:v1:abc"], _DummyDs()) is True
    assert working_sets._has_unresolved_qualified_ids(["plain_qname"], _DummyDs()) is False
    ds_mg = _DummyDs()
    ds_mg.molecule_groups = {"g1": ["libA"]}
    assert working_sets._has_unresolved_qualified_ids(["plain_qname"], ds_mg) is False
    assert working_sets._has_unresolved_qualified_ids(["alignment-record:v1:abc"], ds_mg) is True

    with state_client(standalone_app, {"ds_a": bam_a, "ds_b": bam_b}) as (client, state):
        # H1: Direct load branch on /api/reads/compact_all succeeds without NameError on sampling_info.
        r_direct = client.get(
            "/api/reads/compact_all?chrom=chrS&start=50000&end=56000"
            "&dataset_ids=ds_a,ds_b&include_duplicates=true&include_qcfail=true"
        )
        assert r_direct.status_code == 200
        assert "ds_a" in r_direct.json()["datasets"]

        # M3 & Round 12 H2: publish=False does not mutate dataset.cluster_assignments;
        # publish_assignments requires a valid publish_token and rejects stale tokens after replacement.
        ds_obj = state.get_dataset("ds_a")
        ds_obj.cluster_assignments = {"read_0001": 0}
        ds_obj.cluster_fit_id = "fit-1"
        r_unpub = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"],
                "peak_regions": [{"start": 51_000, "end": 52_000, "mode": "nuc"}],
                "cluster_patterns": {0: [1], 1: [0]},
                "label_space": "fit-1",
                "publish": False,
            },
        )
        assert r_unpub.status_code == 200
        assert ds_obj.cluster_assignments == {"read_0001": 0}
        tok = r_unpub.json()["results"]["ds_a"]["publish_token"]
        assert tok
        unpub_assign = r_unpub.json()["results"]["ds_a"]["assignments"]
        other_pairs = [(k, v) for k, v in unpub_assign.items() if k != "read_0001"]
        other_rid, other_label = other_pairs[0]
        wrong_rid, wrong_label = other_pairs[1]

        r_pub = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"],
                "peak_regions": [],
                "cluster_patterns": {},
                "label_space": "fit-1",
                "publish": True,
                "publish_assignments": {"ds_a": {other_rid: other_label}},
                "publish_tokens": {"ds_a": tok},
            },
        )
        assert r_pub.status_code == 200
        assert ds_obj.cluster_assignments == {"read_0001": 0, other_rid: other_label}

        # Incompatible fit does not overwrite ds_obj.cluster_assignments.
        r_wrong = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"],
                "peak_regions": [],
                "cluster_patterns": {},
                "label_space": "other-fit",
                "publish": True,
                "publish_assignments": {"ds_a": {wrong_rid: wrong_label}},
                "publish_tokens": {"ds_a": tok},
            },
        )
        assert r_wrong.status_code == 200
        assert wrong_rid not in ds_obj.cluster_assignments

        # H2: Replacing dataset under same ID (empty assignments + no fit_id) rejects stale publish_token.
        state.datasets["ds_a"] = copy.copy(ds_obj)
        state.datasets["ds_a"].cluster_assignments = {}
        state.datasets["ds_a"].cluster_fit_id = None
        state.datasets["ds_a"].cluster_fit_revision = 0
        r_stale = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"],
                "peak_regions": [],
                "cluster_patterns": {},
                "label_space": "fit-1",
                "publish": True,
                "publish_assignments": {"ds_a": {"read_0009": 1}},
                "publish_tokens": {"ds_a": tok},
            },
        )
        assert r_stale.status_code == 200
        assert state.datasets["ds_a"].cluster_assignments == {}
        assert state.datasets["ds_a"].cluster_fit_id is None
        # Restore ds_obj for remaining checks.
        state.datasets["ds_a"] = ds_obj

        # H3 / Round 31 M2: named_decode_scope returns None for unresolved native qualified IDs,
        # while allowing plain QNAMEs on datasets with molecule_groups to pre-filter in BAM.
        assert read_endpoint.named_decode_scope(ds_obj, "alignment-record:v1:abc,alignment-record:v1:def") is None
        assert read_endpoint.named_decode_scope(ds_mg, "alignment-record:v1:abc") is None
        assert read_endpoint.named_decode_scope(ds_mg, "readA,readB") is not None

        # M7: Generation retry after first_paint preserves original include_metaprofile & include_sv_summary.
        seen_retry_flags: list[tuple[bool, bool, bool]] = []
        orig_tracked = read_endpoint._compact_all_dataset_result_tracked

        def spy_tracked(*args, **kwargs):
            seen_retry_flags.append((
                bool(kwargs.get("_generation_retry", False)),
                bool(kwargs.get("include_metaprofile", False)),
                bool(kwargs.get("include_sv_summary", False)),
            ))
            return orig_tracked(*args, **kwargs)

        # Simulate a dataset replacement mid-call: first_paint validates against initial generation,
        # mutates include_metaprofile/include_sv_summary to False, then generation changes before retry.
        gen0 = working_sets.dataset_generation(state, "ds_a")
        from models.domain import WorkingSet
        fp = FirstPaintSet(
            working_set=WorkingSet([], 5, 5, "chrS", 50000, 56000),
            total_overlapping=5,
            total_spanning=5,
            decoded_names=0,
            rounds=1,
            timings={},
            generation=gen0,
        )
        call_count = {"n": 0}
        orig_gen = working_sets.dataset_generation

        def flaky_gen(st, did):
            call_count["n"] += 1
            if did == "ds_a" and call_count["n"] >= 2:
                return gen0 + 1
            return orig_gen(st, did)

        monkeypatch.setattr(working_sets, "dataset_generation", flaky_gen)
        monkeypatch.setattr(read_endpoint, "_compact_all_dataset_result_tracked", spy_tracked)
        from services.analysis_query import AnalysisReadQuery
        q = AnalysisReadQuery.from_request(
            state, capability="display", chrom="chrS", start=50000, end=56000,
            spanning=False, dataset_ids=["ds_a"],
        )
        res = read_endpoint._compact_all_dataset_result_tracked(
            state=state, dataset_id="ds_a", query=q, chrom="chrS", start=50000, end=56000,
            region_width=6000, spanning=False, max_reads=100, downsample=None, coverage_sample=True,
            include_methylation=False, ml_threshold=125, min_fp_quality=0, hide_terminal_gaps=True,
            terminal_gap_threshold=500, include_layers=True, requested_layers=["nuc"],
            include_layer_qualities=False, include_metaprofile=True, profile_max_reads=500,
            min_footprints=5, fill_gap_size=None, infer_legacy_layers=True, legacy_nuc_min_size=90,
            sample_seed="seed", include_sv_summary=True, first_paint=fp,
        )
        assert res is not None
        assert (True, True, True) in seen_retry_flags, f"retry lost metaprofile/sv flags: {seen_retry_flags}"

        # M6: figure/tracks/reads.py forwards full_working_set=True in All mode and skips stale
        # clustered filter_ids for unfocused dynamic panels (except at displayed_only_v1 saved viewport).
        captured_calls: list[dict] = []
        monkeypatch.setattr(
            fig_reads,
            "_fetch",
            lambda ctx, plan, max_reads, filter_param, server_meta, profile_cap, full_working_set_override=False, use_compact_all_sampling=False, **_kw: (
                captured_calls.append({
                    "max_reads": max_reads,
                    "filter_param": filter_param,
                    "full_working_set_override": full_working_set_override,
                    "use_compact_all_sampling": use_compact_all_sampling,
                }) or {"reads": []}
            ),
        )
        from types import SimpleNamespace
        class _DummyData:
            def get(self, _k, fn):
                return fn()
        panel = SimpleNamespace(
            id="p1", state_key="ds_a", dataset_id="ds_a", strand=None, region=None,
            dataset={"data_type": "bam", "available_layers": {"footprint": True}},
        )
        spec = SimpleNamespace(panels=[panel], max_reads=None, panel_max_reads=lambda _p: None)
        fe_base = {
            "readDisplayMode": "all",
            "dynamicClustering": True,
            "clusterCentroids": {"0": [1.0], "1": [0.0]},
            "clusterPeakRegions": [{"start": 51000, "end": 52000, "mode": "nuc"}],
            "clusterAssignments": {"ds_a": {"readA": 0, "readB": 1}},
            "clusterLabelSpace": {"ds_a": "fit-1"},
            "clusterModelLabelSpace": "fit-1",
            "panels": [{"id": "p1", "datasetId": "ds_a", "stateKey": "ds_a"}],
        }
        ctx_pan = SimpleNamespace(
            fe=fe_base, spec=spec, panel=panel, state=state, data=_DummyData(),
            chrom="chrS", start=52000, end=58000, region=("chrS", 52000, 58000),
        )
        fig_reads._compute_display(ctx_pan)
        assert captured_calls[-1]["filter_param"] == ""

        fe_fit = {
            **fe_base,
            "clusterPreparationSamples": {
                "ds_a": {"method": "displayed_only_v1", "chrom": "chrS", "start": 50000, "end": 56000},
            },
        }
        ctx_fit = SimpleNamespace(
            fe=fe_fit, spec=spec, panel=panel, state=state, data=_DummyData(),
            chrom="chrS", start=50000, end=56000, region=("chrS", 50000, 56000),
        )
        fig_reads._compute_display(ctx_fit)
        assert captured_calls[-1]["filter_param"] == "readA,readB"

        # M8: unselected panel keeps its clustered filter_ids on pan in headless figure.
        fe_unselected = {
            **fe_base,
            "panels": [
                {"id": "p1", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"},
                {"id": "p2", "contentType": "dataset", "datasetId": "ds_b", "stateKey": "ds_b"},
            ],
            "selectedDatasets": ["p2"],
        }
        ctx_unselected = SimpleNamespace(
            fe=fe_unselected, spec=spec, panel=panel, state=state, data=_DummyData(),
            chrom="chrS", start=52000, end=58000, region=("chrS", 52000, 58000),
        )
        fig_reads._compute_display(ctx_unselected)
        assert captured_calls[-1]["filter_param"] == "readA,readB"


def test_round13_staged_fit_dissolve_revision_and_figure_qualified_identity(tmp_path, standalone_app):
    """Regression coverage for Codex Round 13:
    - H1: ordinary dissolve (assemble_assignment_array_results) advances cluster_fit_revision,
      invalidating pre-dissolve publish_token.
    - H4: cluster_all(publish=False) stages fit without mutating dataset.cluster_assignments,
      and commit_staged_fit validates original tokens before committing.
    - M6/M8: _fit_cohort_key_matches_fe rejects malformed keys & policy mismatches;
      read_cluster_for resolves analysis_id for qualified multi-library rows.
    - M10: _dedup_rescued_raw drops pre-existing records before spanning/overlap accounting."""
    from services import clustering_endpoint, clustering_results, working_sets
    from services.figure.tracks import reads as fig_reads
    from tests.test_cluster_refill import state_client

    bam_a = _make_synthetic_bam(tmp_path / "r13_a.bam", n_reads=40)

    # M6: malformed key or changed policy returns False.
    assert fig_reads._fit_cohort_key_matches_fe("not-json", {}, "ds_a") is False
    assert fig_reads._fit_cohort_key_matches_fe("[1,2]", {}, "ds_a") is False
    fe_default = {
        "readDisplayMode": "sample", "loadAllReads": {}, "pinnedReadIds": [],
        "svMinLen": 50, "fillSmallGaps": False, "fillGapSize": 0,
        "downsampleCount": None, "allReadsDisplayCap": 500,
        "minFootprints": 5, "minFpQuality": 0, "spanningOnly": False,
        "showDuplicateReads": False, "showQcFailReads": False,
        "hideTerminalGaps": True, "terminalGapThreshold": 500,
    }
    valid_key = json.dumps(["sample", False, [], {}, 50, False, 0, None, 500, None, "5|0|0|0|0|0000|"])
    assert fig_reads._fit_cohort_key_matches_fe(valid_key, fe_default, "ds_a") is True
    assert fig_reads._fit_cohort_key_matches_fe(valid_key, {**fe_default, "spanningOnly": True}, "ds_a") is False
    assert fig_reads._fit_cohort_key_matches_fe(valid_key, {**fe_default, "downsampleCount": 200}, "ds_a") is False
    assert fig_reads._fit_cohort_key_matches_fe(valid_key, {**fe_default, "pinnedReadIds": ["r1"]}, "ds_a") is False

    # M8: row-aware cluster lookup resolves analysis_id over shared QNAME.
    assigns = {"alignment-record:v1:libA": 0, "alignment-record:v1:libB": 1}
    assert fig_reads.read_cluster_for(assigns, {"id": "shared", "analysis_id": "alignment-record:v1:libA"}) == 0
    assert fig_reads.read_cluster_for(assigns, {"id": "shared", "analysis_id": "alignment-record:v1:libB"}) == 1

    # M10: _dedup_rescued_raw drops pre-existing non-spanning record before counting.
    existing = {working_sets._row_match_key({"id": "q", "library_id": "libB", "record_sha256": "b", "alignment_occurrence": 0})}
    deduped = working_sets._dedup_rescued_raw([
        {"id": "q", "library_id": "libA", "record_sha256": "a", "alignment_occurrence": 0},
        {"id": "q", "library_id": "libB", "record_sha256": "b", "alignment_occurrence": 0},
    ], existing)
    assert [r["library_id"] for r in deduped] == ["libA"]

    with state_client(standalone_app, {"ds_a": bam_a}) as (client, state):
        ds_obj = state.get_dataset("ds_a")
        ds_obj.cluster_assignments = {"read_0001": 1}
        ds_obj.cluster_fit_id = "fit-orig"
        tok_before = clustering_endpoint._dataset_publish_token(state, "ds_a")

        # H1: ordinary dissolve via assemble_assignment_array_results bumps revision and invalidates tok_before.
        clustering_results.assemble_assignment_array_results(
            all_read_ids=[("ds_a", "read_0001")],
            assignments=[0],
            dataset_ids=["ds_a"],
            state=state,
        )
        tok_after = clustering_endpoint._dataset_publish_token(state, "ds_a")
        assert tok_after != tok_before
        r_stale_pub = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"],
                "peak_regions": [],
                "cluster_patterns": {},
                "label_space": "fit-orig",
                "publish": True,
                "publish_assignments": {"ds_a": {"read_0001": 1}},
                "publish_tokens": {"ds_a": tok_before},
            },
        )
        assert r_stale_pub.status_code == 200
        assert ds_obj.cluster_assignments == {"read_0001": 0}

        # H4: cluster_all(publish=False) does not mutate dataset.cluster_assignments until commit_staged_fit.
        fit_staged = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"],
                "peak_regions": [{"start": 51_000, "end": 52_000, "mode": "nuc"}],
                "k": 2,
                "method": "kmeans",
                "label_space": "fit-staged",
                "publish": False,
            },
        )
        assert fit_staged.status_code == 200
        staged_id = fit_staged.json().get("staged_fit_id")
        assert staged_id
        # Server state must remain untouched before commit!
        assert ds_obj.cluster_assignments == {"read_0001": 0}
        assert ds_obj.cluster_fit_id == "fit-orig"

        # Commit staged fit succeeds when dataset token is still unchanged.
        committed = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000",
            json={"commit_staged_fits": [staged_id]},
        )
        assert committed.status_code == 200
        assert committed.json()["committed"] is True
        assert ds_obj.cluster_fit_id == "fit-staged"
        assert len(ds_obj.cluster_assignments) > 1

        # Round 14 H3: secondary-genome shallow view shares staged bucket with base workspace.
        from types import SimpleNamespace
        secondary_view = SimpleNamespace(**dict(state.__dict__), _genome_base=state)
        secondary_view.get_dataset = state.get_dataset
        sid_sec = clustering_endpoint._stage_cluster_fit(
            secondary_view, {"ds_a": clustering_endpoint._dataset_publish_token(state, "ds_a")}, lambda: None,
        )
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_sec])["committed"] is True

        # Round 14 M6/M7/M10: strict 10-field cohort check handles CIGAR & malformed null cleanly;
        # _keep_pinned_reads restores missing pin in pool order; sample_reads_for_fit hashes analysis_id.
        fe_cigar = {**fe_default, "enabledCigarTypes": {"insertions": True}}
        assert fig_reads._fit_cohort_key_matches_fe(valid_key, fe_cigar, "ds_a") is False
        null_sv_key = json.dumps(["sample", False, [], {}, None, False, 0, None, 500, None, "5|0|0|0|0|0000|"])
        assert fig_reads._fit_cohort_key_matches_fe(null_sv_key, fe_default, "ds_a") is False
        extra_field_key = json.dumps(["sample", False, [], {}, 50, False, 0, None, 500, None, "5|0|0|0|0|0000|", "extra"])
        assert fig_reads._fit_cohort_key_matches_fe(extra_field_key, fe_default, "ds_a") is False
        pool_rows = [{"id": "rA"}, {"id": "rB"}]
        assert [r["id"] for r in fig_reads._keep_pinned_reads([pool_rows[0]], pool_rows, ("rB",))] == ["rA", "rB"]


def test_round15_run_grouped_staging_idempotent_commit_exact_cache_and_figure_parity(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for Codex Round 15:
    - H1: idempotent commit receipt reconciles repeated commit_staged_fits; checkpoint runs inside lock.
    - M4: 9+ rounds sharing one staged_run_id do not evict earlier handles of the same run.
    - M5: exact_read_ids=True suppresses numeric-suffix alias acceptance in _sampled_entry_with_reads.
    - M7/M8/M9/M10/M11/M12: strict finite cohort-key validation, workspace signal fallback,
      dataset-grouped fallback model-space ordering, segment-alias filter expansion, same-locus
      viewportOverride dynamic eligibility, and compact_all sampling parity in headless figures."""
    import time
    from types import SimpleNamespace
    from services import clustering_endpoint, read_sampling, working_sets
    from services.figure.tracks import reads as fig_reads
    from tests.test_cluster_refill import state_client

    # M7: reject float truncation, non-finite OverflowError literal, non-string pins, non-bool CIGAR.
    fe_default = {
        "readDisplayMode": "sample", "loadAllReads": {}, "pinnedReadIds": [],
        "svMinLen": 50, "fillSmallGaps": False, "fillGapSize": 0,
        "downsampleCount": None, "allReadsDisplayCap": 500,
        "minFootprints": 5, "minFpQuality": 0, "spanningOnly": False,
        "showDuplicateReads": False, "showQcFailReads": False,
        "hideTerminalGaps": True, "terminalGapThreshold": 500,
    }
    assert fig_reads._fit_cohort_key_matches_fe(
        json.dumps(["sample", False, [], {}, 50.9, False, 0, None, 500, None, "5|0|0|0|0|0000|"]), fe_default, "ds_a",
    ) is False
    assert fig_reads._fit_cohort_key_matches_fe(
        '["sample", false, [], {}, 1e400, false, 0, null, 500, null, "5|0|0|0|0|0000|"]', fe_default, "ds_a",
    ) is False
    assert fig_reads._fit_cohort_key_matches_fe(
        json.dumps(["sample", False, [123], {}, 50, False, 0, None, 500, None, "5|0|0|0|0|0000|"]), fe_default, "ds_a",
    ) is False
    assert fig_reads._fit_cohort_key_matches_fe(
        json.dumps(["sample", False, [], {"insertions": "yes"}, 50, False, 0, None, 500, None, "5|0|0|0|0|0000|"]), fe_default, "ds_a",
    ) is False
    # M4: backgroundReadCap mismatch rejects saved cohort key.
    assert fig_reads._fit_cohort_key_matches_fe(
        json.dumps(["sample", False, [], {}, 50, False, 0, None, 500, 100, "5|0|0|0|0|0000|"]),
        {**fe_default, "backgroundReadCap": 200}, "ds_a",
    ) is False
    assert fig_reads._fit_cohort_key_matches_fe(
        json.dumps(["sample", False, [], {}, 50, False, 0, None, 500, 100, "5|0|0|0|0|0000|"]),
        {**fe_default, "backgroundReadCap": 100}, "ds_a",
    ) is True
    # M9: comma-containing QNAMEs are unsafe for CSV filter_ids.
    assert fig_reads._has_lossy_normalized_ids({"movie,pass1"}) is True
    assert fig_reads.request_filter_param({"movie,pass1"}) == ""

    # M8: older snapshot without datasets[].signal_tags falls back to state_carries_signal(state),
    # while explicit signal_tags=False is respected.
    dummy_state_sig = SimpleNamespace(datasets={"ds_a": SimpleNamespace(has_signal_tags=True)})
    fe_old_sig = {**fe_default, "datasets": [{"id": "ds_a"}], "signalFilters": {"hideBackground": True}}
    assert "|1000|" in fig_reads._read_policy_key_from_fe(fe_old_sig, state=dummy_state_sig)
    fe_explicit_false = {**fe_default, "datasets": [{"id": "ds_a", "signal_tags": False}], "signalFilters": {"hideBackground": True}}
    assert "|0000|" in fig_reads._read_policy_key_from_fe(fe_explicit_false, state=dummy_state_sig)

    bam_a = _make_synthetic_bam(tmp_path / "r15_a.bam", n_reads=40)
    bam_b = _make_synthetic_bam(tmp_path / "r15_b.bam", n_reads=40)
    with state_client(standalone_app, {"ds_a": bam_a, "ds_b": bam_b}) as (client, state):
        # M4 + H1: 10 rounds under one staged_run_id all survive and commit atomically;
        # repeating commit_staged_fits returns committed=True idempotently without double-apply.
        tok = clustering_endpoint._dataset_publish_token(state, "ds_a")
        applied = []
        sids = [
            clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok}, lambda i=i: applied.append(i), run_id="action:99")
            for i in range(10)
        ]
        res1 = clustering_endpoint._commit_staged_cluster_fits(state, sids)
        assert res1["committed"] is True
        assert applied == list(range(10))
        res2 = clustering_endpoint._commit_staged_cluster_fits(state, sids)
        assert res2["committed"] is True
        assert applied == list(range(10))  # Not applied a second time.

        # M5: _sampled_entry_with_reads must NOT accept sampled entry containing r3_1 when exact_read_ids=True asks for r3.
        working_sets.ensure_broad_cache_schema(state)
        monkeypatch.setattr(read_sampling, "sample_level", lambda *a, **k: 1)
        layer_key = working_sets.make_layer_key(True, ("nuc",))
        tok_s1 = working_sets.read_load_token(state, "chrS", 500, sample_level=1)
        key_s1 = (
            "ds_a", "chrS", 50_000, 56_000, False, layer_key,
            False, True, 90, 5, tok_s1, True,
        )
        state._broad_cache[key_s1] = ([{"id": "r3_1"}], time.time())
        ds_obj = state.get_dataset("ds_a")
        # Round 19 H3: Display-sample caches must NOT serve alias-aware (exact_read_ids=False)
        # scopes where r3_1 could falsely satisfy ["r3"] while r3 was excluded by sampling;
        # exact_read_ids=True only hits when the exact asked ID ("r3_1") is present.
        hit_relaxed, _ = working_sets._sampled_entry_with_reads(
            state, ds_obj, "ds_a", "chrS", 50_000, 56_000, ["r3"], False, layer_key, time.time(),
            include_layer_qualities=False, infer_legacy_layers=True, legacy_nuc_min_size=90,
            min_footprints=5, terminal_bp=500, hide_uncalled=True, exact_read_ids=False,
        )
        assert hit_relaxed is None
        hit_exact_miss, _ = working_sets._sampled_entry_with_reads(
            state, ds_obj, "ds_a", "chrS", 50_000, 56_000, ["r3"], False, layer_key, time.time(),
            include_layer_qualities=False, infer_legacy_layers=True, legacy_nuc_min_size=90,
            min_footprints=5, terminal_bp=500, hide_uncalled=True, exact_read_ids=True,
        )
        assert hit_exact_miss is None
        hit_exact_match, _ = working_sets._sampled_entry_with_reads(
            state, ds_obj, "ds_a", "chrS", 50_000, 56_000, ["r3_1"], False, layer_key, time.time(),
            include_layer_qualities=False, infer_legacy_layers=True, legacy_nuc_min_size=90,
            min_footprints=5, terminal_bp=500, hide_uncalled=True, exact_read_ids=True,
        )
        assert hit_exact_match is not None

        # M9/M10/M11/M12: Figure parity checks via _compute_display.
        captured: list[dict] = []
        monkeypatch.setattr(
            fig_reads,
            "_fetch",
            lambda ctx, plan, max_reads, filter_param, server_meta, profile_cap, full_working_set_override=False, use_compact_all_sampling=False, **_kw: (
                captured.append({
                    "filter_param": filter_param,
                    "use_compact_all_sampling": use_compact_all_sampling,
                }) or {
                    "reads": [
                        {"id": "m", "start": 50_100, "end": 55_900, "intervals": [[50_100, 50_250, 150]]},
                        {"id": "m_1", "start": 50_100, "end": 55_900, "intervals": [[50_100, 50_250, 150]]},
                        {"id": "m_2", "start": 50_100, "end": 55_900, "intervals": [[50_100, 50_250, 150]]},
                    ]
                }
            ),
        )
        class _DummyData:
            def get(self, _k, fn):
                return fn()

        # M11 + M12: copy panel with viewportOverride equal to main coordinates stays dynamically
        # eligible (unfiltered) and routes multi-dataset requests via compact_all sampling.
        panel_copy = SimpleNamespace(
            id="p_copy", state_key="ds_a:copy", dataset_id="ds_a", strand=None, region=("chrS", 52_000, 58_000),
            dataset={"id": "ds_a", "data_type": "bam", "available_layers": {"footprint": True}},
        )
        spec_multi = SimpleNamespace(panels=[panel_copy], max_reads=None, panel_max_reads=lambda _p: 100)
        fe_copy = {
            "chrom": "chrS", "start": 52_000, "end": 58_000,
            "datasets": [{"id": "ds_a", "data_type": "bam"}, {"id": "ds_b", "data_type": "bam"}],
            "dynamicClustering": True, "spanningOnly": True,
            "clusterCentroids": {"0": [1.0], "1": [0.0]},
            "clusterPeakRegions": [{"start": 53_000, "end": 54_000, "mode": "nuc"}],
            "clusterAssignments": {"ds_a:copy": {"r1": 0}, "ds_b": {"r2": 1}},
            "clusterLabelSpace": {"ds_a:copy": "fit-X", "ds_b": "fit-Y"},
            "panels": [
                {"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"},
                {"id": "p_b", "contentType": "dataset", "datasetId": "ds_b", "stateKey": "ds_b"},
                {"id": "p_copy", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a:copy",
                 "viewportOverride": {"chrom": "chrS", "start": 52_000, "end": 58_000}},
            ],
        }
        # M9: fallback model_space groups by dataset -> [ds_a, ds_a:copy, ds_b] -> tie breaks to fit-X (ds_a:copy)!
        ctx_copy = SimpleNamespace(
            fe=fe_copy, spec=spec_multi, panel=panel_copy, state=state, data=_DummyData(),
            chrom="chrS", start=52_000, end=58_000, region=("chrS", 52_000, 58_000),
        )
        fig_reads._compute_display(ctx_copy)
        assert captured[-1]["filter_param"] == ""
        assert captured[-1]["use_compact_all_sampling"] is True

        # M10: segment filter ["m_1"] retains m, m_1, m_2 in figure display.
        fe_seg = {
            **fe_copy,
            "dynamicClustering": False,
            "clusterAssignments": {},
            "filteredReadIds": {"ds_a:copy": ["m_1"]},
        }
        ctx_seg = SimpleNamespace(
            fe=fe_seg, spec=spec_multi, panel=panel_copy, state=state, data=_DummyData(),
            chrom="chrS", start=52_000, end=58_000, region=("chrS", 52_000, 58_000),
        )
        out_seg = fig_reads._compute_display(ctx_seg)
        # Round 34 H5: single-level non-sibling ordinary matching (m_1 -> {m, m_1}, never sibling m_2).
        assert {r["id"] for r in out_seg["reads"]} == {"m", "m_1"}

        # Round 16 M8: high performance tier with fetch_cap >= 2000 disables compact_all batching.
        spec_high = SimpleNamespace(panels=[panel_copy], max_reads=None, panel_max_reads=lambda _p: 2000)
        ctx_high = SimpleNamespace(
            fe={**fe_copy, "browserPerformanceTier": "high"}, spec=spec_high, panel=panel_copy,
            state=state, data=_DummyData(), chrom="chrS", start=52_000, end=58_000, region=("chrS", 52_000, 58_000),
        )
        fig_reads._compute_display(ctx_high)
        assert captured[-1]["use_compact_all_sampling"] is False


def test_round16_real_figure_compact_all_fetch_local_only_publish_low_mem_exact_and_staging_budget(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for Codex Round 16:
    - H1: real fig_reads._compute_display -> _fetch -> compact_all_dataset_result unpacks tuple and renders reads.
    - H4: publish_assignments checkpoints inside state_lock so aborted queued publication cannot mutate server state.
    - M1: publish_assignments with valid token + different stored fit reports local_only_datasets without mutating server.
    - M5: low-memory Sampler with exact_ids=True skips stripped alias r so exact requested reads fit within max_records.
    - M7: workspace-wide staging budget bounds retained handles even if a run_id is reused or many runs are abandoned."""
    from types import SimpleNamespace
    from services import background_work, clustering_endpoint, read_sampling
    from services.figure.tracks import reads as fig_reads
    from tests.test_cluster_refill import state_client

    # M5: exact_ids=True enforces exact identity before counting against max_records.
    sampler = read_sampling.Sampler(1, only_ids={"r_9", "a", "b"}, raw_aliases=set(), max_records=3, exact_ids=True)
    kept = []
    for name in ["r", "r_9", "a", "b"]:
        if sampler.keep(name):
            sampler.kept(100, 200)
            kept.append(name)
    assert kept == ["r_9", "a", "b"]

    bam_a = _make_synthetic_bam(tmp_path / "r16_a.bam", n_reads=40)
    bam_b = _make_synthetic_bam(tmp_path / "r16_b.bam", n_reads=40)
    with state_client(standalone_app, {"ds_a": bam_a, "ds_b": bam_b}) as (client, state):
        # H1: REAL _fetch (unmocked!) on multi-dataset unfiltered dynamic figure returns reads cleanly (no tuple.get crash).
        class _DummyData:
            def __init__(self):
                self._cache = {}
            def get(self, k, fn):
                if k not in self._cache:
                    self._cache[k] = fn()
                return self._cache[k]
        panel_a = SimpleNamespace(
            id="p_a", state_key="ds_a", dataset_id="ds_a", strand=None, region=None,
            dataset={"id": "ds_a", "data_type": "bam", "available_layers": {"footprint": True}},
        )
        spec = SimpleNamespace(panels=[panel_a], max_reads=None, panel_max_reads=lambda _p: 20)
        fe_real = {
            "chrom": "chrS", "start": 50_000, "end": 56_000,
            "datasets": [{"id": "ds_a", "data_type": "bam"}, {"id": "ds_b", "data_type": "bam"}],
            "dynamicClustering": True, "spanningOnly": True,
            "clusterCentroids": {"0": [1.0], "1": [0.0]},
            "clusterPeakRegions": [{"start": 51_000, "end": 52_000, "mode": "nuc"}],
            "clusterAssignments": {"ds_a": {"read_0001": 0}},
            "clusterLabelSpace": {"ds_a": "fit-1"},
            "clusterModelLabelSpace": "fit-1",
            "panels": [
                {"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"},
                {"id": "p_b", "contentType": "dataset", "datasetId": "ds_b", "stateKey": "ds_b"},
            ],
        }
        ctx_real = SimpleNamespace(
            fe=fe_real, spec=spec, panel=panel_a, state=state, data=_DummyData(),
            chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
        )
        disp = fig_reads._compute_display(ctx_real)
        assert isinstance(disp["payload"], dict)
        assert len(disp["reads"]) > 0

        # M1: valid publish_token with different stored_fit returns local_only_datasets without mutating server.
        ds_obj = state.get_dataset("ds_a")
        ds_obj.cluster_assignments = {"read_0001": 0}
        ds_obj.cluster_fit_id = "fit-B"
        tok_b = clustering_endpoint._dataset_publish_token(state, "ds_a")
        tok_b_dyn = clustering_endpoint._register_dynamic_publish_token_locked(
            state, "ds_a", clustering_endpoint._dataset_scope_publish_token(state, "ds_a"), {"read_0002": 1},
            label_space="fit-A",
        )
        r_local = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"], "peak_regions": [], "cluster_patterns": {},
                "label_space": "fit-A", "publish": True,
                "publish_assignments": {"ds_a": {"read_0002": 1}},
                "publish_tokens": {"ds_a": tok_b_dyn},
            },
        )
        assert r_local.status_code == 200
        body_local = r_local.json()
        assert body_local["published_datasets"] == []
        assert body_local["local_only_datasets"] == ["ds_a"]
        assert ds_obj.cluster_assignments == {"read_0001": 0}

        # H4: aborted publish_assignments raises Cancelled via checkpoint() before mutating dataset.
        import threading
        cancel_ev = threading.Event()
        cancel_ev.set()
        prev_cancel = getattr(background_work._local, "cancel", None)
        background_work._local.cancel = cancel_ev
        try:
            from models.requests import AssignToClustersRequest
            req = AssignToClustersRequest(
                dataset_ids=["ds_a"], peak_regions=[], cluster_patterns={},
                label_space="fit-B", publish=True,
                publish_assignments={"ds_a": {"read_0009": 1}},
                publish_tokens={"ds_a": tok_b},
            )
            try:
                clustering_endpoint.run_assign_to_clusters_endpoint(
                    state=state, req=req, chrom="chrS", start=50_000, end=56_000, spanning=False,
                )
                assert False, "expected Cancelled"
            except background_work.Cancelled:
                pass
            assert "read_0009" not in ds_obj.cluster_assignments
        finally:
            background_work._local.cancel = prev_cancel

        # M7: workspace-wide staging budget caps reused run_ids and evicts oldest complete runs.
        for _ in range(10):
            clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_b}, lambda: None, run_id="reused:1")
        runs = state.__dict__["_staged_cluster_runs"]
        assert len(runs["reused:1"]) == 10
        # Active multi-round run with 33 handles retains all 33 handles without evicting handle #1 (Round 17 M5).
        sids_33 = [
            clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_b}, lambda: None, run_id="active:33")
            for _ in range(33)
        ]
        assert len(runs["active:33"]) == 33
        assert clustering_endpoint._commit_staged_cluster_fits(state, sids_33)["committed"] is True
        # Round 17 H3: receipt records post-commit tokens and reports superseded=True once a newer fit replaces it.
        check_before = clustering_endpoint._check_staged_commit_receipt(state, sids_33)
        assert check_before["committed"] is True and check_before["superseded"] is False
        ds_obj.cluster_fit_id = "fit-newer"
        ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
        check_after = clustering_endpoint._check_staged_commit_receipt(state, sids_33)
        assert check_after["committed"] is False and check_after["superseded"] is True
        assert clustering_endpoint._commit_staged_cluster_fits(state, sids_33)["committed"] is False

        # Round 17 H4: dynamic publish records non-fitted labels in cluster_refill_added so strict refill
        # (max_distance=0) reclassifies them consistently instead of protecting them as fitted labels.
        ds_obj.cluster_assignments = {"read_0001": 0}
        ds_obj.cluster_fit_id = "fit-comb"
        ds_obj.cluster_refill_added = None
        tok_comb = clustering_endpoint._register_dynamic_publish_token_locked(
            state, "ds_a", clustering_endpoint._dataset_scope_publish_token(state, "ds_a"), {"read_0002": 0},
            label_space="fit-comb",
        )
        r_dyn_pub = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"], "peak_regions": [], "cluster_patterns": {},
                "label_space": "fit-comb", "publish": True,
                "publish_assignments": {"ds_a": {"read_0002": 0}},
                "publish_tokens": {"ds_a": tok_comb},
            },
        )
        assert r_dyn_pub.status_code == 200
        assert ds_obj.cluster_assignments["read_0002"] == 0
        assert ds_obj.cluster_refill_added is not None
        assert ds_obj.cluster_refill_added[1].get("read_0002") == 0

        # Round 17 M1/M2/M8/M10: removed dataset during compact_all figure fetch returns empty reads cleanly;
        # combined notebook QNAME + qualified panel filter keeps qualified row; comma-bearing pin_ids survive;
        # sv_conflict_options propagates through figure fetch.
        from services.read_pins import parse_pin_ids
        assert parse_pin_ids('["movie,pass1", "plain"]') == frozenset({"movie,pass1", "plain"})
        st_combo = fig_reads._panel_state({
            "panels": [{"id": "p_a", "datasetId": "ds_a", "stateKey": "ds_a", "contentType": "dataset"}],
            "filteredReadIds": {"ds_a": ["alignment-record:v1:libA:shared", "alignment-record:v1:libB:other"]},
            "jupyterReadFilter": {"ds_a": ["shared", "alignment-record:v1:libB:other"]},
        }, "ds_a")
        assert len(st_combo["filter_sets"]) == 2
        assert st_combo["has_opaque_combo"] is True
        assert st_combo["filter"] is None

        # M1: removed dataset returns empty reads cleanly (no TypeError unpacking None).
        panel_gone = SimpleNamespace(
            id="p_gone", state_key="ds_gone", dataset_id="ds_gone", strand=None, region=None,
            dataset={"id": "ds_gone", "data_type": "bam", "available_layers": {"footprint": True}},
        )
        ctx_gone = SimpleNamespace(
            fe={
                **fe_real,
                "datasets": [{"id": "ds_gone", "data_type": "bam"}, {"id": "ds_b", "data_type": "bam"}],
                "clusterAssignments": {"ds_gone": {"r1": 0}},
                "clusterLabelSpace": {"ds_gone": "fit-1"},
                "panels": [
                    {"id": "p_gone", "contentType": "dataset", "datasetId": "ds_gone", "stateKey": "ds_gone"},
                    {"id": "p_b", "contentType": "dataset", "datasetId": "ds_b", "stateKey": "ds_b"},
                ],
                "svConflictOptions": {"enabled": False},
            },
            spec=SimpleNamespace(panels=[panel_gone], max_reads=None, panel_max_reads=lambda _p: 20),
            panel=panel_gone, state=state, data=_DummyData(),
            chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
        )
        disp_gone = fig_reads._compute_display(ctx_gone)
        assert disp_gone["reads"] == []

        # Round 17 H1: scoped working_set cache separates exact_read_ids=True from exact_read_ids=False.
        from services import working_sets
        bam_ex = str(tmp_path / "r17_exact_cache.bam")
        header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chrS", "LN": 120_000}]}
        with pysam.AlignmentFile(bam_ex, "wb", header=header) as out:
            for i, qn in enumerate(["r", "r_9"]):
                a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header))
                a.query_name = qn
                a.flag = 0
                a.reference_id = 0
                a.reference_start = 49_500 + i * 10
                a.mapping_quality = 60
                a.query_sequence = "A" * 7_000
                a.query_qualities = pysam.qualitystring_to_array("I" * 7_000)
                a.cigar = [(0, 7_000)]
                ns = list(range(40, 7_000 - 180, 220))
                a.set_tag("ns", ns)
                a.set_tag("nl", [150] * len(ns))
                a.set_tag("nq", [220] * len(ns))
                out.write(a)
        pysam.index(bam_ex)
        state.add_dataset("ds_ex", bam_ex)
        from services.scoped_read_analysis import selected_analysis
        tok_sa = selected_analysis.set(True)
        try:
            ws_exact = state.build_working_set("ds_ex", "chrS", 50_000, 56_000, read_ids=["r"], exact_read_ids=True)
            assert {str(r["id"]) for r in ws_exact.reads} == {"r"}
            ws_relaxed = state.build_working_set("ds_ex", "chrS", 50_000, 56_000, read_ids=["r"], exact_read_ids=False)
            assert {str(r["id"]) for r in ws_relaxed.reads} == {"r", "r_9"}
            # Round 18 H2: alias-aware cluster_all (allow_sampled_cache=False) bypasses incomplete display sample cache.
            ws_no_samp = state.build_working_set("ds_ex", "chrS", 50_000, 56_000, read_ids=["r"], exact_read_ids=False, allow_sampled_cache=False)
            assert {str(r["id"]) for r in ws_no_samp.reads} == {"r", "r_9"}
        finally:
            selected_analysis.reset(tok_sa)

        # Round 18 H1: dynamic publish_assignments never mutates existing immutable fitted labels.
        ds_obj.cluster_assignments = {"read_0001": 0}
        ds_obj.cluster_fit_id = "fit-immut"
        ds_obj.cluster_refill_added = None
        tok_immut = clustering_endpoint._register_dynamic_publish_token_locked(
            state, "ds_a", clustering_endpoint._dataset_scope_publish_token(state, "ds_a"), {"read_0001": 3, "read_0002": 1},
            label_space="fit-immut",
        )
        r_immut = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"], "peak_regions": [], "cluster_patterns": {},
                "label_space": "fit-immut", "publish": True,
                "publish_assignments": {"ds_a": {"read_0001": 3, "read_0002": 1}},
                "publish_tokens": {"ds_a": tok_immut},
            },
        )
        assert r_immut.status_code == 200
        assert ds_obj.cluster_assignments["read_0001"] == 0  # Fitted label immutable!
        assert ds_obj.cluster_assignments["read_0002"] == 1  # New pan read projected!

        # Round 18 M3: individual compact display honors state.max_working_reads cap instead of bypassing via pre-projection.
        prev_cap = getattr(state, "max_working_reads", 0)
        state.max_working_reads = 3
        try:
            r_capped = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_a&max_reads=100&spanning=true")
            assert r_capped.status_code == 200
            assert len(r_capped.json()["reads"]) <= 3
        finally:
            state.max_working_reads = prev_cap

        # Round 19 H3: warm display-sample cache with r_9 must not poison alias-aware refill or filtered compact display for ["r"].
        state.clear_cache()
        from services import read_sampling as _rs19
        monkeypatch.setattr(_rs19, "sample_level", lambda st, ds, c, s, e: 1 if getattr(ds, "id", None) == "ds_ex" or str(getattr(ds, "path", "")).endswith("r17_exact_cache.bam") else 0)
        # Warm sampled display cache on ds_ex (keeps r_9, drops r because keeps("r", 1) is False / keeps("r_9", 1) is True or vice versa).
        r_samp_ex = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_ex&max_reads=100&min_footprints=0")
        assert r_samp_ex.status_code == 200
        # Filtered compact display asking for alias-aware "r" must return BOTH r and r_9 despite warm display sample!
        r_filt_ex = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_ex&max_reads=100&min_footprints=0&filter_ids=r")
        assert r_filt_ex.status_code == 200
        assert {rd["id"] for rd in r_filt_ex.json()["reads"]} == {"r", "r_9"}
        # Focused refill asking for alias-aware viewports.read_ids=["r"] must also score BOTH r and r_9!
        r_refill_ex = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["ds_ex"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": {"0": [1]},
                "max_distance": 1.0,
                "publish": False,
                "viewports": [{"dataset_id": "ds_ex", "result_key": "ds_ex", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["r"]}],
            },
        )
        assert r_refill_ex.status_code == 200
        assert set(r_refill_ex.json()["results"]["ds_ex"]["assignments"]) == {"r", "r_9"}

        # Round 19 M2: figure _compute_display with has_opaque_combo (mixed qualified + QNAME filters) fetches uncapped (max_reads=0)
        # so finite display caps do not drop valid matching rows before filter_sets evaluation.
        captured_m2: list[dict] = []
        orig_fetch_m2 = fig_reads._fetch
        monkeypatch.setattr(
            fig_reads,
            "_fetch",
            lambda ctx, plan, max_reads, filter_param, server_meta, profile_cap, full_working_set_override=False, use_compact_all_sampling=False, exact_filter_ids=False, filter_groups=None: (
                captured_m2.append({"max_reads": max_reads, "full_working_set_override": full_working_set_override, "filter_param": filter_param, "filter_groups": filter_groups, "server_meta": server_meta})
                or {"reads": []}
            ),
        )
        panel_m2 = SimpleNamespace(id="p_a", dataset_id="ds_a", state_key="ds_a", strand=None, region=None,
                                   dataset={"id": "ds_a", "data_type": "bam", "available_layers": {"nuc": True}})
        ctx_m2 = SimpleNamespace(
            fe={
                "datasets": [{"id": "ds_a", "data_type": "bam", "available_layers": {"nuc": True}}],
                "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
                "allReadsDisplayCap": 10,
                "backgroundReadCap": 10,
                "readDisplayMode": "sample",
                "downsampleCount": 10,
                "filteredReadIds": {"ds_a": ["alignment-record:v1 [\"lib1\",\"read_0001\",0]", "read_0002"]},
                "jupyterReadFilter": {"ds_a": ["read_0001", "read_0002"]},
            },
            spec=SimpleNamespace(panels=[panel_m2], max_reads=None, panel_max_reads=lambda _p: 10),
            panel=panel_m2, state=state, data=_DummyData(),
            chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
        )
        fig_reads._compute_display(ctx_m2)
        monkeypatch.setattr(fig_reads, "_fetch", orig_fetch_m2)
        assert captured_m2 and captured_m2[-1]["max_reads"] == 0
        assert captured_m2[-1]["full_working_set_override"] is True

        # Round 19 M4: deep sampling + max_working_reads cap keeps consistent cohort across compact_all display & refill
        # and preserves in-scope fitted members during refill.
        state.clear_cache()
        monkeypatch.setattr(_rs19, "sample_level", lambda *a, **k: 1)
        prev_cap_m4 = getattr(state, "max_working_reads", 0)
        state.max_working_reads = 3
        try:
            r_all_cap = client.get("/api/reads/compact_all?chrom=chrS&start=50000&end=56000&dataset_ids=ds_a,ds_b&max_reads=100&spanning=true&sample_seed=42")
            assert r_all_cap.status_code == 200
            disp_ids = [rd["id"] for rd in r_all_cap.json()["datasets"]["ds_a"]["reads"]]
            assert len(disp_ids) == 3
            # Fit with a minority read explicitly assigned to C1 (pick a read outside the default top-3 if needed, or disp_ids[-1]).
            ds_obj.cluster_assignments = {disp_ids[0]: 0, disp_ids[1]: 0, disp_ids[2]: 1}
            ds_obj.cluster_fit_id = "fit-m4"
            ds_obj.cluster_refill_added = None
            r_ref_m4 = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=true",
                json={
                    "dataset_ids": ["ds_a"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1], "1": [0]},
                    "label_space": "fit-m4",
                    "sample_seed": "42",
                    "max_distance": 1.0,
                    "publish": False,
                },
            )
            assert r_ref_m4.status_code == 200
            ref_ids = set(r_ref_m4.json()["results"]["ds_a"]["assignments"])
            assert set(disp_ids) <= ref_ids
        finally:
            state.max_working_reads = prev_cap_m4

        # Round 19 M5: empty single-dataset /api/cluster invalidates publish token so stale staged fits cannot commit.
        ds_obj.cluster_assignments = {"read_0001": 0}
        ds_obj.cluster_fit_id = "fit-m5-old"
        ds_obj.cluster_fit_revision = 5
        tok_before_empty = clustering_endpoint._dataset_publish_token(state, "ds_a")
        sid_stale = clustering_endpoint._stage_cluster_fit(
            state,
            {"ds_a": tok_before_empty},
            lambda: setattr(ds_obj, "cluster_assignments", {"read_0001": 9}),
            run_id="m5-stale-run",
        )
        r_empty_cluster = client.post(
            "/api/cluster?chrom=chrS&start=1&end=50&dataset_id=ds_a",
            json={"k": 2, "peak_indices": [0]},
        )
        assert r_empty_cluster.status_code == 200
        assert ds_obj.cluster_assignments == {}
        assert clustering_endpoint._dataset_publish_token(state, "ds_a") != tok_before_empty
        commit_stale = clustering_endpoint._commit_staged_cluster_fits(state, [sid_stale])
        assert commit_stale["committed"] is False
        assert ds_obj.cluster_assignments == {}

        # Round 20 H1: warm broad-cache & direct_scan_counts peak scans preserve qualified analysis_id read scopes.
        import time as _time20
        state.clear_cache()
        working_sets.ensure_broad_cache_schema(state)
        monkeypatch.setattr(_rs19, "sample_level", lambda *a, **k: 0)
        qual_aid = 'alignment-record:v1 ["libA","read_0001",0]'
        from services.analysis_query import AnalysisReadQuery
        q_h1 = AnalysisReadQuery.from_request(
            state, chrom="chrS", start=50_000, end=56_000, spanning=False,
            dataset_ids=["ds_a"], read_ids_by_dataset={"ds_a": [qual_aid]},
            include_methylation=False, include_layers=False, include_layer_qualities=False,
            min_footprints=0, capability="peaks",
        )
        layer_key_h1 = working_sets.make_layer_key(q_h1.include_layers, q_h1.requested_layers)
        tok_h1 = working_sets.read_load_token(state, "chrS", sample_level=0)
        key_h1 = (
            "ds_a", "chrS", 50_000, 56_000, q_h1.include_methylation, layer_key_h1,
            q_h1.include_layer_qualities, q_h1.infer_legacy_layers, q_h1.legacy_nuc_min_size,
            int(q_h1.min_footprints or 0), tok_h1, working_sets.effective_hide_uncalled(ds_obj, q_h1.hide_uncalled),
        )
        state._broad_cache[key_h1] = ([{"id": "read_0001", "analysis_id": qual_aid, "intervals": [(100, 500, 400), (700, 1200, 500)], "strand": "+"}], _time20.time())
        bc_h1 = clustering_endpoint._compute_scan_counts_from_broad_cache(
            state=state, query=q_h1, dataset_id="ds_a", signal_source="accessibility", region_width=6_000,
        )
        assert bc_h1 is not None and bc_h1[2] == 1

        # Round 20 M3: figure _compute_display treats focused qualified cluster IDs + notebook QNAME filter as mixed opaque scope.
        captured_m3: list[dict] = []
        orig_fetch_m3 = fig_reads._fetch
        monkeypatch.setattr(
            fig_reads,
            "_fetch",
            lambda ctx, plan, max_reads, filter_param, server_meta, profile_cap, full_working_set_override=False, use_compact_all_sampling=False, exact_filter_ids=False, filter_groups=None: (
                captured_m3.append({"max_reads": max_reads, "filter_param": filter_param, "full_working_set_override": full_working_set_override, "filter_groups": filter_groups, "server_meta": server_meta})
                or {"reads": []}
            ),
        )
        ctx_m3 = SimpleNamespace(
            fe={
                "datasets": [{"id": "ds_a", "data_type": "bam", "available_layers": {"nuc": True}}],
                "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
                "clusterRefill": False,
                "clusterAssignments": {"ds_a": {qual_aid: 0, "read_0002": 0}},
                "clusterFocus": {"ds_a": [0]},
                "jupyterReadFilter": {"ds_a": ["read_0001", "read_0002"]},
            },
            spec=SimpleNamespace(panels=[panel_m2], max_reads=None, panel_max_reads=lambda _p: 10),
            panel=panel_m2, state=state, data=_DummyData(),
            chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
        )
        fig_reads._compute_display(ctx_m3)
        monkeypatch.setattr(fig_reads, "_fetch", orig_fetch_m3)
        # Round 24 M2: genuinely mixed opaque + QNAME scopes pass both groups to the server for
        # cross-namespace row-identity intersection before working-set caps, with server_meta disabled.
        assert captured_m3 and len(captured_m3[-1]["filter_groups"] or []) == 2
        assert captured_m3[-1]["max_reads"] == 0 and captured_m3[-1]["full_working_set_override"] is True
        assert captured_m3[-1]["server_meta"] is False

        # Round 20 M4: live figure refill_model accepts a dynamically populated panel with empty fitted base when clusterRefillInfo marks it owned.
        fe_m4_live = {
            "datasets": [{"id": "ds_a", "data_type": "bam"}],
            "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
            "clusterRefill": True,
            "clusterRefillInfo": {"ds_a": True},
            "clusterAssignments": {"ds_a": {}},
            "clusterFocus": {"ds_a": [0]},
            "clusterModelSignature": "sig-m4-live",
            "clusterModelLabelSpace": "fit-m4-live",
            "clusterLabelSpace": {"ds_a": "fit-m4-live"},
            "clusterPatterns": {"0": [1]},
            "clusterPeakRegions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
        }
        st_m4_live = fig_reads._panel_state(fe_m4_live, "ds_a")
        assert fig_reads.refill_model(fe_m4_live, panel_m2, "chrS", 50_000, 56_000, st_m4_live) is not None

        # Round 20 M5 + M6: cap_working_reads_preserving_pins preserves exact qualified analysis_id AND exact raw IDs ahead of numeric-suffix aliases,
        # and copied-panel refill preserves fitted_read_ids supplied on the viewport even under a changed seed.
        rows_m6 = [
            {"id": "r", "analysis_id": 'alignment-record:v1 ["lib1","r",0]'},
            {"id": "r_9", "analysis_id": 'alignment-record:v1 ["lib1","r_9",0]'},
            {"id": "other", "analysis_id": 'alignment-record:v1 ["lib1","other",0]'},
        ]
        with working_sets.preserving_refill_fitted_ids(['alignment-record:v1 ["lib1","r",0]', 'alignment-record:v1 ["lib1","other",0]']):
            kept_q = working_sets.cap_working_reads_preserving_pins(rows_m6, 2, seed="45:working_set:a:chrS")
        assert {r["analysis_id"] for r in kept_q} == {'alignment-record:v1 ["lib1","r",0]', 'alignment-record:v1 ["lib1","other",0]'}
        rows_m6_raw = [{"id": "r"}, {"id": "r_9"}, {"id": "other"}]
        with working_sets.preserving_refill_fitted_ids(["r", "other"]):
            kept_raw = working_sets.cap_working_reads_preserving_pins(rows_m6_raw, 2, seed="45:working_set:a:chrS")
        assert {r["id"] for r in kept_raw} == {"r", "other"}
        # M5 copy panel refill with explicit fitted_read_ids under working cap 3 and changed seed:
        state.clear_cache()
        ds_obj.cluster_assignments = {}
        prev_cap_m5 = getattr(state, "max_working_reads", 0)
        state.max_working_reads = 3
        try:
            copy_fitted = list(disp_ids)
            r_copy_refill = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=true",
                json={
                    "dataset_ids": ["ds_a"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1], "1": [0]},
                    "sample_seed": "seed-changed-99",
                    "max_distance": 1.0,
                    "publish": False,
                    "viewports": [{
                        "dataset_id": "ds_a", "result_key": "copy",
                        "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "fitted_read_ids": copy_fitted,
                    }],
                },
            )
            assert r_copy_refill.status_code == 200
            assert set(copy_fitted) <= set(r_copy_refill.json()["results"]["copy"]["assignments"])
        finally:
            state.max_working_reads = prev_cap_m5

        # Round 21 H1: warm broad-cache peak scans match numeric-suffix aliases (r -> r_1..r_6) just like cold scans.
        state.clear_cache()
        working_sets.ensure_broad_cache_schema(state)
        monkeypatch.setattr(_rs19, "sample_level", lambda *a, **k: 0)
        q_h1_alias = AnalysisReadQuery.from_request(
            state, chrom="chrS", start=50_000, end=56_000, spanning=False,
            dataset_ids=["ds_a"], read_ids_by_dataset={"ds_a": ["r"]},
            include_methylation=False, include_layers=False, include_layer_qualities=False,
            min_footprints=0, capability="peaks",
        )
        lk_h1a = working_sets.make_layer_key(q_h1_alias.include_layers, q_h1_alias.requested_layers)
        tk_h1a = working_sets.read_load_token(state, "chrS", sample_level=0)
        k_h1a = (
            "ds_a", "chrS", 50_000, 56_000, q_h1_alias.include_methylation, lk_h1a,
            q_h1_alias.include_layer_qualities, q_h1_alias.infer_legacy_layers, q_h1_alias.legacy_nuc_min_size,
            int(q_h1_alias.min_footprints or 0), tk_h1a, working_sets.effective_hide_uncalled(ds_obj, q_h1_alias.hide_uncalled),
        )
        state._broad_cache[k_h1a] = (
            [{"id": f"r_{i}", "intervals": [(100, 500, 400), (700, 1200, 500)], "strand": "+"} for i in range(1, 7)],
            _time20.time(),
        )
        bc_h1_alias = clustering_endpoint._compute_scan_counts_from_broad_cache(
            state=state, query=q_h1_alias, dataset_id="ds_a", signal_source="accessibility", region_width=6_000,
        )
        assert bc_h1_alias is not None and bc_h1_alias[2] == 6

        # Round 21 M2: Low-memory preselection and Sampler keep_ids preserve fitted members during refill.
        prev_perf = getattr(state, "performance", None)
        prev_cap_m2 = getattr(state, "max_working_reads", 0)
        state.clear_cache()
        monkeypatch.setattr(_rs19, "sample_level", lambda *a, **k: 2)
        state.performance = {"effective": "low", "sample_target": 100}
        state.max_working_reads = 3
        try:
            # Explicit-scope Low-memory refill with 10 candidate IDs and 3 fitted IDs retains all 3 fitted IDs.
            cand_ids = [f"read_{i:04d}" for i in range(40)]
            r_low_exp = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=true",
                json={
                    "dataset_ids": ["ds_a"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1], "1": [0]},
                    "sample_seed": "low-mem-seed",
                    "max_distance": 1.0,
                    "publish": False,
                    "viewports": [{
                        "dataset_id": "ds_a", "result_key": "copy",
                        "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "read_ids": cand_ids,
                        "fitted_read_ids": copy_fitted,
                    }],
                },
            )
            assert r_low_exp.status_code == 200
            assert set(copy_fitted) <= set(r_low_exp.json()["results"]["copy"]["assignments"])
            # Unfiltered Low-memory refill also keeps all 3 fitted IDs past Sampler hash thinning.
            r_low_unf = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=true",
                json={
                    "dataset_ids": ["ds_a"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1], "1": [0]},
                    "sample_seed": "low-mem-seed-2",
                    "max_distance": 1.0,
                    "publish": False,
                    "viewports": [{
                        "dataset_id": "ds_a", "result_key": "copy",
                        "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "fitted_read_ids": copy_fitted,
                    }],
                },
            )
            assert r_low_unf.status_code == 200
            assert set(copy_fitted) <= set(r_low_unf.json()["results"]["copy"]["assignments"])
        finally:
            state.performance = prev_perf
            state.max_working_reads = prev_cap_m2

        # Round 21 M3 + M6: focused qualified clusters without conflicting filter send exact filter_param (tuple),
        # and large standalone panel filters (>32KB) use large_request_filter_ids in figure _compute_display.
        captured_r21: list[dict] = []
        orig_fetch_r21 = fig_reads._fetch
        monkeypatch.setattr(
            fig_reads,
            "_fetch",
            lambda ctx, plan, max_reads, filter_param, server_meta, profile_cap, full_working_set_override=False, use_compact_all_sampling=False, exact_filter_ids=False, filter_groups=None: (
                captured_r21.append({"max_reads": max_reads, "filter_param": filter_param, "full_working_set_override": full_working_set_override, "exact_filter_ids": exact_filter_ids, "filter_groups": filter_groups})
                or {"reads": []}
            ),
        )
        # M3: focused qualified C0 without conflicting filter -> exact qualified tuple in filter_param (NOT unrestricted!).
        ctx_r21_m3 = SimpleNamespace(
            fe={
                "datasets": [{"id": "ds_a", "data_type": "bam", "available_layers": {"nuc": True}}],
                "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
                "clusterRefill": False,
                "clusterAssignments": {"ds_a": {qual_aid: 0, 'alignment-record:v1 ["libA","read_0002",0]': 0, 'alignment-record:v1 ["libA","read_0003",0]': 1}},
                "clusterFocus": {"ds_a": [0]},
            },
            spec=SimpleNamespace(panels=[panel_m2], max_reads=None, panel_max_reads=lambda _p: 10),
            panel=panel_m2, state=state, data=_DummyData(),
            chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
        )
        fig_reads._compute_display(ctx_r21_m3)
        assert captured_r21 and isinstance(captured_r21[-1]["filter_param"], tuple)
        assert set(captured_r21[-1]["filter_param"]) == {qual_aid, 'alignment-record:v1 ["libA","read_0002",0]'}
        # M6: large standalone 500-ID qualified panel filter (>32KB) uses large_request_filter_ids tuple.
        large_500 = [f'alignment-record:v1 ["libA","read_{i:04d}_long_qname_identifier_padding",0]' for i in range(500)]
        ctx_r21_m6 = SimpleNamespace(
            fe={
                "datasets": [{"id": "ds_a", "data_type": "bam", "available_layers": {"nuc": True}}],
                "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
                "allReadsDisplayCap": 10,
                "backgroundReadCap": 10,
                "filteredReadIds": {"ds_a": large_500},
            },
            spec=SimpleNamespace(panels=[panel_m2], max_reads=None, panel_max_reads=lambda _p: 10),
            panel=panel_m2, state=state, data=_DummyData(),
            chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
        )
        fig_reads._compute_display(ctx_r21_m6)
        monkeypatch.setattr(fig_reads, "_fetch", orig_fetch_r21)
        assert isinstance(captured_r21[-1]["filter_param"], tuple) and len(captured_r21[-1]["filter_param"]) == 500

        # Round 22 H1: exact_read_ids=False never reuses sampled peak-scan cache (even when req_set == vp_ids),
        # and exact_read_ids=True propagates through cold scan filtering so warm and cold match identically.
        state.clear_cache()
        working_sets.ensure_broad_cache_schema(state)
        monkeypatch.setattr(_rs19, "sample_level", lambda *a, **k: 1)
        q_r22_leg = AnalysisReadQuery.from_request(
            state, chrom="chrS", start=50_000, end=56_000, spanning=False,
            dataset_ids=["ds_a"], read_ids_by_dataset={"ds_a": ["u", "w"]},
            include_methylation=False, include_layers=False, include_layer_qualities=False,
            min_footprints=0, capability="peaks",
        )
        lk_r22 = working_sets.make_layer_key(q_r22_leg.include_layers, q_r22_leg.requested_layers)
        tk_r22_s1 = working_sets.read_load_token(state, "chrS", sample_level=1)
        k_r22_s1 = (
            "ds_a", "chrS", 50_000, 56_000, q_r22_leg.include_methylation, lk_r22,
            q_r22_leg.include_layer_qualities, q_r22_leg.infer_legacy_layers, q_r22_leg.legacy_nuc_min_size,
            int(q_r22_leg.min_footprints or 0), tk_r22_s1, working_sets.effective_hide_uncalled(ds_obj, q_r22_leg.hide_uncalled),
        )
        state._broad_cache[k_r22_s1] = (
            [
                {"id": "u", "intervals": [(100, 500, 400)], "strand": "+"},
                {"id": "w", "intervals": [(100, 500, 400)], "strand": "+"},
            ],
            _time20.time(),
        )
        # Non-exact scan must NOT reuse the sampled cache even though {"u", "w"} == vp_ids!
        assert clustering_endpoint._compute_scan_counts_from_broad_cache(
            state=state, query=q_r22_leg, dataset_id="ds_a", signal_source="accessibility", region_width=6_000, exact_read_ids=False,
        ) is None
        # Explicit exact scan DOES reuse the sampled cache!
        hit_r22_ex = clustering_endpoint._compute_scan_counts_from_broad_cache(
            state=state, query=q_r22_leg, dataset_id="ds_a", signal_source="accessibility", region_width=6_000, exact_read_ids=True,
        )
        assert hit_r22_ex is not None and hit_r22_ex[2] == 2
        # Cold exact scan on r17_exact_cache.bam (contains r and r_9) with exact_read_ids=True counts ONLY r (1), not r_9 (2)!
        monkeypatch.setattr(_rs19, "sample_level", lambda *a, **k: 0)
        state.clear_cache()
        r_scan_exact = client.post(
            "/api/scan_peaks?chrom=chrS&start=50000&end=56000&dataset_id=ds_ex",
            json={"dataset_ids": ["ds_ex"], "read_ids_by_dataset": {"ds_ex": ["r"]}, "exact_read_ids": True, "execution_engine": "legacy"},
        )
        assert r_scan_exact.status_code == 200 and r_scan_exact.json()["n_reads"] == 1
        r_scan_alias = client.post(
            "/api/scan_peaks?chrom=chrS&start=50000&end=56000&dataset_id=ds_ex",
            json={"dataset_ids": ["ds_ex"], "read_ids_by_dataset": {"ds_ex": ["r"]}, "exact_read_ids": False, "execution_engine": "legacy"},
        )
        assert r_scan_alias.status_code == 200 and r_scan_alias.json()["n_reads"] == 2

        # Round 22 M5: Sampler reserves decode slots for outstanding fitted/pinned IDs before admitting alias matches.
        samp_m5 = _rs19.Sampler(1, only_ids={"r", "z"}, raw_aliases={"r", "z"}, max_records=2, exact_ids=False, reserved_ids=("z",))
        admitted_m5 = []
        for qn in ["r", "r_1", "z"]:
            if samp_m5.keep(qn):
                samp_m5.kept(100, 200)
                admitted_m5.append(qn)
        assert admitted_m5 == ["r", "z"]

        # Round 22 M6 + M7: _has_lossy_normalized_ids does NOT drop native alignment-record IDs,
        # while numeric-suffix focus (r_99) forces full_pool (max_reads=0) so display caps never truncate r_99.
        assert fig_reads._has_lossy_normalized_ids({'alignment-record:v1:deadbeef'}) is False
        assert fig_reads._has_numeric_suffix_ids({'r_99'}) is True
        captured_r22_m7: list[dict] = []
        monkeypatch.setattr(
            fig_reads,
            "_fetch",
            lambda ctx, plan, max_reads, filter_param, server_meta, profile_cap, full_working_set_override=False, use_compact_all_sampling=False, exact_filter_ids=False, filter_groups=None: (
                captured_r22_m7.append({"max_reads": max_reads, "filter_param": filter_param, "exact_filter_ids": exact_filter_ids}) or {"reads": []}
            ),
        )
        ctx_r22_m7 = SimpleNamespace(
            fe={
                "datasets": [{"id": "ds_a", "data_type": "bam", "available_layers": {"nuc": True}}],
                "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
                "allReadsDisplayCap": 10,
                "backgroundReadCap": 10,
                "clusterRefill": False,
                "clusterAssignments": {"ds_a": {"r_99": 0}},
                "clusterFocus": {"ds_a": [0]},
            },
            spec=SimpleNamespace(panels=[panel_m2], max_reads=None, panel_max_reads=lambda _p: 10),
            panel=panel_m2, state=state, data=_DummyData(),
            chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
        )
        fig_reads._compute_display(ctx_r22_m7)
        monkeypatch.setattr(fig_reads, "_fetch", orig_fetch_r21)
        assert captured_r22_m7 and captured_r22_m7[-1]["max_reads"] == 0 and captured_r22_m7[-1]["filter_param"] == "r_99"

        # Round 23 H1: Low-memory unfiltered scan must reject an unthinned (level=0) broad cache populated
        # by an earlier qualified scan and produce the exact same read count as a cold level-k scan.
        state.clear_cache()
        working_sets.ensure_broad_cache_schema(state)
        prev_perf_r23 = dict(getattr(state, "performance", {}) or {})
        prev_cap_r23 = getattr(state, "max_working_reads", 0)
        state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
        state.max_working_reads = 2000
        monkeypatch.setattr(_rs19, "sample_level", lambda *a, **k: 2)
        try:
            r_cold_h1 = client.post(
                "/api/scan_peaks?chrom=chrS&start=50000&end=56000&dataset_id=ds_a&spanning=true",
                json={"dataset_ids": ["ds_a"], "signal_source": "nuc_layer", "min_width": 80, "min_reads": 1},
            )
            assert r_cold_h1.status_code == 200
            cold_n = r_cold_h1.json()["n_reads"]
            state.clear_cache()
            # Populate level-0 unthinned broad cache via an exact qualified scan (unresolved qualified ID -> level=0).
            q_unres = AnalysisReadQuery.from_request(
                state, chrom="chrS", start=50_000, end=56_000, spanning=True,
                dataset_ids=["ds_a"], read_ids_by_dataset={"ds_a": ['alignment-record:v1 ["libA","read_0001",0]']},
                include_methylation=False, include_layers=True, requested_layers=None,
                include_layer_qualities=False, min_footprints=0, capability="peaks",
            )
            lk_nuc = working_sets.make_layer_key(q_unres.include_layers, q_unres.requested_layers)
            tok_l0 = working_sets.read_load_token(state, "chrS", sample_level=0)
            k_l0 = (
                "ds_a", "chrS", 50_000, 56_000, q_unres.include_methylation, lk_nuc,
                q_unres.include_layer_qualities, q_unres.infer_legacy_layers, q_unres.legacy_nuc_min_size,
                int(q_unres.min_footprints or 0), tok_l0, working_sets.effective_hide_uncalled(ds_obj, q_unres.hide_uncalled),
            )
            # Put 14 unthinned synthetic reads into level-0 broad cache; unfiltered level-2 scan must NOT reuse it!
            state._broad_cache[k_l0] = (
                [{"id": f"unthinned_{i}", "intervals": [(0, 6000, 6000)], "layers": {"nuc": {"intervals": [(100, 250, 150)]}}, "strand": "+"} for i in range(14)],
                _time20.time(),
            )
            r_warm_h1 = client.post(
                "/api/scan_peaks?chrom=chrS&start=50000&end=56000&dataset_id=ds_a&spanning=true",
                json={"dataset_ids": ["ds_a"], "signal_source": "nuc_layer", "min_width": 80, "min_reads": 1},
            )
            assert r_warm_h1.status_code == 200
            assert r_warm_h1.json()["n_reads"] == cold_n
        finally:
            state.performance = prev_perf_r23
            state.max_working_reads = prev_cap_r23
            monkeypatch.setattr(_rs19, "sample_level", lambda *a, **k: 0)

        # Round 23 H2: conditional rollback restores pre-commit server fit when still on committed revision,
        # and refuses to clobber a newer fit that superseded it.
        ds_obj.cluster_assignments = {"orig_read": 0}
        ds_obj.cluster_fit_id = "fit-orig"
        ds_obj.cluster_fit_revision = 10
        ds_obj.cluster_peak_regions = [{"start": 50_100, "end": 50_200, "mode": "accessibility"}]
        tok_r23 = clustering_endpoint._dataset_publish_token(state, "ds_a")
        def _apply_new_fit():
            ds_obj.cluster_assignments = {"new_read": 1}
            ds_obj.cluster_fit_id = "fit-new"
            ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
            ds_obj.cluster_peak_regions = [{"start": 51_000, "end": 51_200, "mode": "accessibility"}]
        sid_rb = clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_r23}, _apply_new_fit, run_id="r23-rb")
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_rb])["committed"] is True
        assert ds_obj.cluster_assignments == {"new_read": 1}
        rb_res = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_rb])
        assert rb_res["rolled_back"] is True
        assert ds_obj.cluster_assignments == {"orig_read": 0}
        assert ds_obj.cluster_fit_id == "fit-orig"
        assert ds_obj.cluster_peak_regions == [{"start": 50_100, "end": 50_200, "mode": "accessibility"}]
        assert clustering_endpoint._check_staged_commit_receipt(state, [sid_rb])["committed"] is False
        # Rollback must NOT clobber a newer fit that superseded the committed revision!
        tok_r23_2 = clustering_endpoint._dataset_publish_token(state, "ds_a")
        sid_rb2 = clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_r23_2}, _apply_new_fit, run_id="r23-rb2")
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_rb2])["committed"] is True
        ds_obj.cluster_assignments = {"newer_fit_read": 2}
        ds_obj.cluster_fit_id = "fit-newer"
        ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
        assert clustering_endpoint._rollback_staged_cluster_fits(state, [sid_rb2])["rolled_back"] is False
        assert ds_obj.cluster_assignments == {"newer_fit_read": 2}

        # Round 23 M2: real BAM molecule collection (r, r_1, z) through /api/assign_to_clusters under Low memory cap 2
        # with explicit scope ["r", "z"] and fitted member "z" retains {"r", "z"} instead of {"r", "r_1"}.
        bam_m2 = str(tmp_path / "r23_m2_order.bam")
        header_m2 = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": "chrS", "LN": 120_000}]}
        with pysam.AlignmentFile(bam_m2, "wb", header=header_m2) as out:
            for idx_m2, qn in enumerate(["r", "r_1", "z"]):
                a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header_m2))
                a.query_name = qn
                a.flag = 0
                a.reference_id = 0
                a.reference_start = 49_500 + idx_m2 * 10
                a.mapping_quality = 60
                a.query_sequence = "A" * 7_000
                a.query_qualities = pysam.qualitystring_to_array("I" * 7_000)
                a.cigar = [(0, 7_000)]
                ns = list(range(40, 7_000 - 180, 220))
                a.set_tag("ns", ns)
                a.set_tag("nl", [150] * len(ns))
                a.set_tag("nq", [220] * len(ns))
                out.write(a)
        pysam.index(bam_m2)
        state.add_dataset("ds_m2", bam_m2)
        ds_m2 = state.get_dataset("ds_m2")
        ds_m2.cluster_assignments = {"z": 0}
        ds_m2.cluster_fit_id = "fit-m2"
        state.clear_cache()
        state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
        state.max_working_reads = 2
        try:
            r_m2_refill = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_m2"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1]},
                    "label_space": "fit-m2",
                    "max_distance": 1.0,
                    "publish": False,
                    "viewports": [{
                        "dataset_id": "ds_m2", "result_key": "ds_m2",
                        "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "read_ids": ["r", "z"],
                        "fitted_read_ids": ["z"],
                    }],
                },
            )
            assert r_m2_refill.status_code == 200
            got_m2 = set(r_m2_refill.json()["results"]["ds_m2"]["assignments"])
            assert "z" in got_m2 and len(got_m2) == 2 and got_m2 <= {"r", "r_1", "z"}

            # Round 23 M3: numeric-suffix focus (read_0014 in r16_a.bam) under Low memory cap 2 (refill disabled)
            # preserves exact focused identity read_0014 instead of loading read_0003/read_0004 and displaying zero.
            state.clear_cache()
            ctx_r23_m3 = SimpleNamespace(
                fe={
                    "datasets": [{"id": "ds_a", "data_type": "bam", "available_layers": {"nuc": True}}],
                    "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
                    "allReadsDisplayCap": 20,
                    "backgroundReadCap": 20,
                    "readDisplayMode": "sample",
                    "clusterRefill": False,
                    "clusterAssignments": {"ds_a": {"read_0011": 1, "read_0014": 0}},
                    "clusterFocus": {"ds_a": [0]},
                },
                spec=SimpleNamespace(panels=[panel_m2], max_reads=None, panel_max_reads=lambda _p: 20),
                panel=panel_m2, state=state, data=_DummyData(),
                chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
            )
            disp_r23_m3 = fig_reads._compute_display(ctx_r23_m3)
            assert [rd["id"] for rd in disp_r23_m3["reads"]] == ["read_0014"]
        finally:
            state.performance = prev_perf_r23
            state.max_working_reads = prev_cap_r23

        # Round 23 M4: combined qualified cluster (2,400 reads) + 1-read notebook/panel filter selects the
        # 1-read filter (smallest representable restriction) instead of the 2,400-read cluster cohort.
        captured_r23_m4: list[dict] = []
        monkeypatch.setattr(
            fig_reads,
            "_fetch",
            lambda ctx, plan, max_reads, filter_param, server_meta, profile_cap, full_working_set_override=False, use_compact_all_sampling=False, exact_filter_ids=False, filter_groups=None: (
                captured_r23_m4.append({"max_reads": max_reads, "filter_param": filter_param, "exact_filter_ids": exact_filter_ids}) or {"reads": []}
            ),
        )
        big_c0 = {f'alignment-record:v1 ["libA","q_{i}",0]': 0 for i in range(2400)}
        target_member = 'alignment-record:v1 ["libA","q_2399",0]'
        ctx_r23_m4 = SimpleNamespace(
            fe={
                "datasets": [{"id": "ds_a", "data_type": "bam", "available_layers": {"nuc": True}}],
                "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
                "clusterRefill": False,
                "clusterAssignments": {"ds_a": big_c0},
                "clusterFocus": {"ds_a": [0]},
                "jupyterReadFilter": {"ds_a": [target_member]},
            },
            spec=SimpleNamespace(panels=[panel_m2], max_reads=None, panel_max_reads=lambda _p: 20),
            panel=panel_m2, state=state, data=_DummyData(),
            chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
        )
        fig_reads._compute_display(ctx_r23_m4)
        monkeypatch.setattr(fig_reads, "_fetch", orig_fetch_r21)
        assert captured_r23_m4 and captured_r23_m4[-1]["filter_param"] == (target_member,)

        # Round 23 M5: headless figure peak scan paths (peaks._scan_rule and reads._load_peaks) pass exact_read_ids=True
        # so displaying only "r" on r17_exact_cache.bam (r, r_9) never scans hidden numeric-suffix sibling r_9.
        from services.figure.tracks import TrackContext
        from services.figure.tracks import peaks as fig_peaks
        seen_scan_reqs: list = []
        seen_scan_n_reads: list[int] = []
        orig_run_scan = clustering_endpoint.run_scan_peaks_endpoint
        def _spy_scan(*, state, req, chrom, start, end, dataset_id, spanning):
            seen_scan_reqs.append(req)
            out = orig_run_scan(state=state, req=req, chrom=chrom, start=start, end=end, dataset_id=dataset_id, spanning=spanning)
            seen_scan_n_reads.append(int(out.get("n_reads", -1)))
            return out
        monkeypatch.setattr(clustering_endpoint, "run_scan_peaks_endpoint", _spy_scan)
        panel_ex = SimpleNamespace(id="p_ex", dataset_id="ds_ex", state_key="ds_ex", strand=None, region=None,
                                   dataset={"id": "ds_ex", "data_type": "bam", "available_layers": {"nuc": True}})
        fe_m5 = {
            "datasets": [{"id": "ds_ex", "data_type": "bam", "available_layers": {"nuc": True}}],
            "panels": [{"id": "p_ex", "contentType": "dataset", "datasetId": "ds_ex", "stateKey": "ds_ex"}],
            "excludedReadIds": {"ds_ex": ["r_9"]},
            "peakRules": [{"id": "nuc", "enabled": True, "source": "nuc_layer", "minPeakWidth": 80, "minReads": 1, "smoothWidth": 20, "thresholds": [0.5, 0.3, 0.15, 0.08]}],
        }
        spec_m5 = SimpleNamespace(chrom="chrS", start=50_000, end=56_000, panels=[panel_ex], max_reads=None, panel_max_reads=lambda _p: 20, fe=fe_m5)
        ctx_m5 = TrackContext(state=state, spec=spec_m5, panel=panel_ex, data=_DummyData(), width=800.0)
        fig_peaks._scan_rule(ctx_m5, fe_m5["peakRules"][0])
        fig_reads._load_peaks(ctx_m5)
        monkeypatch.setattr(clustering_endpoint, "run_scan_peaks_endpoint", orig_run_scan)
        assert len(seen_scan_reqs) == 2
        assert all(r.read_ids_by_dataset == {"ds_ex": ["r"]} for r in seen_scan_reqs)
        assert all(bool(getattr(r, "exact_read_ids", False)) for r in seen_scan_reqs)
        assert seen_scan_n_reads == [1, 1]

        # Round 24 H1: successful rollback restores cluster_refill_added object-identity ownership so
        # temporary dynamic pan labels are NOT promoted to permanent assignments on session export.
        ds_obj.cluster_assignments = {"read_0009": 0}
        ds_obj.cluster_fit_id = "fit-r24-h1"
        ds_obj.cluster_fit_revision = 20
        ds_obj.cluster_refill_added = None
        tok_h1_dyn = clustering_endpoint._register_dynamic_publish_token_locked(
            state, "ds_a", clustering_endpoint._dataset_scope_publish_token(state, "ds_a"), {"read_0010": 1},
            label_space="fit-r24-h1",
        )
        r_dyn_h1 = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000",
            json={
                "dataset_ids": ["ds_a"], "peak_regions": [], "cluster_patterns": {},
                "label_space": "fit-r24-h1", "publish": True,
                "publish_assignments": {"ds_a": {"read_0010": 1}},
                "publish_tokens": {"ds_a": tok_h1_dyn},
            },
        )
        assert r_dyn_h1.status_code == 200
        assert clustering_endpoint.fit_assignments(ds_obj) == {"read_0009": 0}
        tok_before_r24_h1 = clustering_endpoint._dataset_publish_token(state, "ds_a")
        def _replace_r24_h1():
            ds_obj.cluster_assignments = {"read_0001": 2}
            ds_obj.cluster_fit_id = "fit-r24-repl"
            ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
            ds_obj.cluster_refill_added = None
        sid_r24_h1 = clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_before_r24_h1}, _replace_r24_h1, run_id="r24-h1")
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_r24_h1])["committed"] is True
        rb_h1 = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_r24_h1])
        assert rb_h1["rolled_back"] is True and rb_h1["clean"] is True
        assert ds_obj.cluster_assignments == {"read_0009": 0, "read_0010": 1}
        assert clustering_endpoint.fit_assignments(ds_obj) == {"read_0009": 0}

        # Round 24 H2: partial supersession (ds_b removed/refitted) reports partially_current=True and
        # rollback restores unaffected ds_a without clobbering ds_b.
        ds_b = state.get_dataset("ds_b")
        ds_obj.cluster_assignments = {"orig_a": 0}
        ds_obj.cluster_fit_id = "fit-orig-a"
        ds_obj.cluster_refill_added = None
        ds_b.cluster_assignments = {"orig_b": 0}
        ds_b.cluster_fit_id = "fit-orig-b"
        ds_b.cluster_refill_added = None
        toks_ab = {
            "ds_a": clustering_endpoint._dataset_publish_token(state, "ds_a"),
            "ds_b": clustering_endpoint._dataset_publish_token(state, "ds_b"),
        }
        def _apply_ab():
            ds_obj.cluster_assignments = {"repl_a1": 0, "repl_a2": 1}
            ds_obj.cluster_fit_id = "fit-repl-ab"
            ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
            ds_b.cluster_assignments = {"repl_b1": 0}
            ds_b.cluster_fit_id = "fit-repl-ab"
            ds_b.cluster_fit_revision = int(getattr(ds_b, "cluster_fit_revision", 0) or 0) + 1
        sid_ab = clustering_endpoint._stage_cluster_fit(state, toks_ab, _apply_ab, run_id="r24-h2-ab")
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_ab])["committed"] is True
        # Independently refit ds_b while ds_a still holds the rejected commit.
        ds_b.cluster_assignments = {"newer_b": 3}
        ds_b.cluster_fit_id = "fit-newer-b"
        ds_b.cluster_fit_revision = int(getattr(ds_b, "cluster_fit_revision", 0) or 0) + 1
        rcpt_ab = clustering_endpoint._check_staged_commit_receipt(state, [sid_ab])
        assert rcpt_ab["committed"] is False and rcpt_ab["partially_current"] is True
        assert rcpt_ab["still_current_datasets"] == ["ds_a"] and rcpt_ab["superseded_datasets"] == ["ds_b"]
        rb_ab = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_ab])
        assert rb_ab["rolled_back"] is True and rb_ab["clean"] is True
        assert rb_ab["rolled_back_datasets"] == ["ds_a"] and rb_ab["skipped_datasets"] == ["ds_b"]
        assert ds_obj.cluster_assignments == {"orig_a": 0}
        assert ds_b.cluster_assignments == {"newer_b": 3}
        # Idempotent retry confirms clean state without touching either dataset.
        rb_ab_retry = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_ab])
        assert rb_ab_retry["already_rolled_back"] is True and rb_ab_retry["clean"] is True

        # Round 24 H3: headless figure disables server metaprofile whenever notebook/opaque/multi-restriction filters apply.
        ctx_r24_h3 = SimpleNamespace(
            fe={
                "datasets": [{"id": "ds_a", "data_type": "bam", "available_layers": {"nuc": True}}],
                "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
                "filteredReadIds": {"ds_a": [qual_aid]},
                "jupyterReadFilter": {"ds_a": ["read_0001"]},
                "showMetaprofile": True,
            },
            spec=SimpleNamespace(panels=[panel_m2], max_reads=None, panel_max_reads=lambda _p: 20),
            panel=panel_m2, state=state, data=_DummyData(),
            chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
        )
        disp_h3 = fig_reads._compute_display(ctx_r24_h3)
        assert disp_h3["use_server_meta"] is False

        # Round 24 M1: focusing C0 = {"r_1", "z"} on r23_m2_order.bam (BAM order r, r_1, z) under Low memory cap 2
        # with refill disabled propagates exact_filter_ids=True and displays BOTH r_1 and z (r never steals a slot).
        state.clear_cache()
        state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
        state.max_working_reads = 2
        try:
            panel_m2_ord = SimpleNamespace(id="p_m2", dataset_id="ds_m2", state_key="ds_m2", strand=None, region=None,
                                           dataset={"id": "ds_m2", "data_type": "bam", "available_layers": {"nuc": True}})
            ctx_r24_m1 = SimpleNamespace(
                fe={
                    "datasets": [{"id": "ds_m2", "data_type": "bam", "available_layers": {"nuc": True}}],
                    "panels": [{"id": "p_m2", "contentType": "dataset", "datasetId": "ds_m2", "stateKey": "ds_m2"}],
                    "allReadsDisplayCap": 20, "backgroundReadCap": 20, "readDisplayMode": "sample",
                    "clusterRefill": False,
                    "clusterAssignments": {"ds_m2": {"r": 1, "r_1": 0, "z": 0}},
                    "clusterFocus": {"ds_m2": [0]},
                },
                spec=SimpleNamespace(panels=[panel_m2_ord], max_reads=None, panel_max_reads=lambda _p: 20),
                panel=panel_m2_ord, state=state, data=_DummyData(),
                chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
            )
            disp_r24_m1 = fig_reads._compute_display(ctx_r24_m1)
            assert {rd["id"] for rd in disp_r24_m1["reads"]} == {"r_1", "z"}

            # Round 24 M3: warm broad-cache filtered request under Low memory cap must enforce max_working_reads identically to cold.
            state.clear_cache()
            # Cold filtered request with 5 overlapping reads under cap 2 -> must return 2 reads.
            r_m3_cold = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_a&max_reads=20&filter_ids=read_0010,read_0011,read_0012,read_0013,read_0014")
            assert r_m3_cold.status_code == 200 and len(r_m3_cold.json()["reads"]) == 2
            # Warm level-0 broad cache manually, then issue identical filtered request -> must STILL cap to 2!
            _ = state.build_working_set("ds_a", "chrS", 50_000, 56_000, read_ids=[qual_aid])
            r_m3_warm = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_a&max_reads=20&filter_ids=read_0010,read_0011,read_0012,read_0013,read_0014")
            assert r_m3_warm.status_code == 200 and len(r_m3_warm.json()["reads"]) == 2

            # Round 24 M2 (mixed-namespace conjunctive filter_set via comma-separated registered sets):
            # 2 groups each larger than cap=2 with 1 common member (read_0014) retain read_0014 before cap!
            from services import read_sets as _rsets
            s1_id = _rsets.register(state, ["read_0010", "read_0011", "read_0014"])["set_id"]
            s2_id = _rsets.register(state, ["read_0012", "read_0013", "read_0014"])["set_id"]
            r_m2_mix = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_a&max_reads=20&filter_set={s1_id},{s2_id}")
            assert r_m2_mix.status_code == 200
            assert [rd["id"] for rd in r_m2_mix.json()["reads"]] == ["read_0014"]
        finally:
            state.performance = prev_perf_r23
            state.max_working_reads = prev_cap_r23

        # Round 24 M2 (same-namespace pure-qualified intersection): 3 qualified sets each > cap with 1 common member
        # intersect to that exact 1 member before sampling!
        captured_r24_m2: list[dict] = []
        monkeypatch.setattr(
            fig_reads,
            "_fetch",
            lambda ctx, plan, max_reads, filter_param, server_meta, profile_cap, full_working_set_override=False, use_compact_all_sampling=False, exact_filter_ids=False, filter_groups=None: (
                captured_r24_m2.append({"filter_param": filter_param, "exact_filter_ids": exact_filter_ids}) or {"reads": []}
            ),
        )
        t_qual = 'alignment-record:v1 ["libA","target_t",0]'
        q_panel = [t_qual] + [f'alignment-record:v1 ["libA","p_{i}",0]' for i in range(10)]
        q_nb = [t_qual] + [f'alignment-record:v1 ["libA","n_{i}",0]' for i in range(10)]
        q_c0 = {t_qual: 0, **{f'alignment-record:v1 ["libA","c_{i}",0]': 0 for i in range(10)}}
        ctx_r24_m2 = SimpleNamespace(
            fe={
                "datasets": [{"id": "ds_a", "data_type": "bam", "available_layers": {"nuc": True}}],
                "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
                "clusterRefill": False,
                "filteredReadIds": {"ds_a": q_panel},
                "jupyterReadFilter": {"ds_a": q_nb},
                "clusterAssignments": {"ds_a": q_c0},
                "clusterFocus": {"ds_a": [0]},
            },
            spec=SimpleNamespace(panels=[panel_m2], max_reads=None, panel_max_reads=lambda _p: 20),
            panel=panel_m2, state=state, data=_DummyData(),
            chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
        )
        fig_reads._compute_display(ctx_r24_m2)
        monkeypatch.setattr(fig_reads, "_fetch", orig_fetch_r21)
        assert captured_r24_m2 and captured_r24_m2[-1]["filter_param"] == (t_qual,) and captured_r24_m2[-1]["exact_filter_ids"] is True

        # Round 25 H2: overlapping rollbacks (X then Y, AND Y then X) both restore the original fit
        # without ever resurrecting cancelled fit X.
        for order in ("XY", "YX"):
            ds_obj.cluster_assignments = {"orig_h2": 0}
            ds_obj.cluster_fit_id = f"fit-orig-{order}"
            ds_obj.cluster_fit_revision = 100
            ds_obj.cluster_refill_added = None
            tok_orig = clustering_endpoint._dataset_publish_token(state, "ds_a")
            def _apply_x(o=order):
                ds_obj.cluster_assignments = {"fit_x": 1}
                ds_obj.cluster_fit_id = f"fit-x-{o}"
                ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
            sid_x = clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_orig}, _apply_x, run_id=f"r25-x-{order}")
            assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_x])["committed"] is True
            tok_x = clustering_endpoint._dataset_publish_token(state, "ds_a")
            def _apply_y(o=order):
                ds_obj.cluster_assignments = {"fit_y": 2}
                ds_obj.cluster_fit_id = f"fit-y-{o}"
                ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
            sid_y = clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_x}, _apply_y, run_id=f"r25-y-{order}")
            assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_y])["committed"] is True
            if order == "XY":
                assert clustering_endpoint._rollback_staged_cluster_fits(state, [sid_x])["clean"] is True
                assert clustering_endpoint._rollback_staged_cluster_fits(state, [sid_y])["rolled_back"] is True
            else:
                assert clustering_endpoint._rollback_staged_cluster_fits(state, [sid_y])["rolled_back"] is True
                assert clustering_endpoint._rollback_staged_cluster_fits(state, [sid_x])["rolled_back"] is True
            assert ds_obj.cluster_assignments == {"orig_h2": 0}
            assert ds_obj.cluster_fit_id == f"fit-orig-{order}"

        # Round 25 M4: 20 staged commits on ds_b never evict ds_a's still-owned receipt; and a genuinely
        # missing/unknown receipt reports unknown=True, clean=False (never clean=True).
        ds_obj.cluster_assignments = {"orig_m4": 0}
        ds_obj.cluster_fit_id = "fit-orig-m4"
        ds_obj.cluster_fit_revision = 200
        tok_a_m4 = clustering_endpoint._dataset_publish_token(state, "ds_a")
        def _apply_a_m4():
            ds_obj.cluster_assignments = {"repl_a_m4": 1}
            ds_obj.cluster_fit_id = "fit-repl-a-m4"
            ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
        sid_a_m4 = clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_a_m4}, _apply_a_m4, run_id="r25-m4-a")
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_a_m4])["committed"] is True
        for k_b in range(20):
            tok_b_m4 = clustering_endpoint._dataset_publish_token(state, "ds_b")
            def _apply_b_m4(idx=k_b):
                ds_b.cluster_assignments = {f"b_{idx}": 0}
                ds_b.cluster_fit_id = f"fit-b-{idx}"
                ds_b.cluster_fit_revision = int(getattr(ds_b, "cluster_fit_revision", 0) or 0) + 1
            sid_b_m4 = clustering_endpoint._stage_cluster_fit(state, {"ds_b": tok_b_m4}, _apply_b_m4, run_id=f"r25-m4-b-{k_b}")
            assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_b_m4])["committed"] is True
        rb_a_m4 = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_a_m4])
        assert rb_a_m4["rolled_back"] is True and rb_a_m4["clean"] is True
        assert ds_obj.cluster_assignments == {"orig_m4": 0}
        # Unknown / missing receipt returns unknown=True, clean=False:
        unk_rcpt = clustering_endpoint._check_staged_commit_receipt(state, ["nonexistent-handle-r25"])
        assert unk_rcpt["unknown"] is True and unk_rcpt["found"] is False
        unk_rb = clustering_endpoint._rollback_staged_cluster_fits(state, ["nonexistent-handle-r25"])
        assert unk_rb["unknown"] is True and unk_rb["clean"] is False

        # Round 25 M1: focusing C0 = {"r", "z"} (NO numeric suffix!) on r23_m2_order.bam (r, r_1, z) under Low memory cap 2
        # with refill disabled still sets exact_filter_ids=True so r_1 does not displace z.
        state.clear_cache()
        state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
        state.max_working_reads = 2
        try:
            ctx_r25_m1 = SimpleNamespace(
                fe={
                    "datasets": [{"id": "ds_m2", "data_type": "bam", "available_layers": {"nuc": True}}],
                    "panels": [{"id": "p_m2", "contentType": "dataset", "datasetId": "ds_m2", "stateKey": "ds_m2"}],
                    "allReadsDisplayCap": 20, "backgroundReadCap": 20, "readDisplayMode": "sample",
                    "clusterRefill": False,
                    "clusterAssignments": {"ds_m2": {"r": 0, "z": 0, "r_1": 1}},
                    "clusterFocus": {"ds_m2": [0]},
                },
                spec=SimpleNamespace(panels=[panel_m2_ord], max_reads=None, panel_max_reads=lambda _p: 20),
                panel=panel_m2_ord, state=state, data=_DummyData(),
                chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
            )
            disp_r25_m1 = fig_reads._compute_display(ctx_r25_m1)
            assert {rd["id"] for rd in disp_r25_m1["reads"]} == {"r", "z"}
        finally:
            state.performance = prev_perf_r23
            state.max_working_reads = prev_cap_r23

        # Round 25 M2: headless figure _panel_state intersects pure-qualified panel + notebook filters immediately
        # so cluster_refill_state sends the exact intersection instead of an unrestricted refill.
        q_r3 = 'alignment-record:v1 ["lib1","read_0003",0]'
        q_r4 = 'alignment-record:v1 ["lib1","read_0004",0]'
        q_r5 = 'alignment-record:v1 ["lib1","read_0005",0]'
        q_r6 = 'alignment-record:v1 ["lib1","read_0006",0]'
        fe_r25_m2 = {
            "datasets": [{"id": "ds_a", "data_type": "bam"}],
            "panels": [{"id": "p_a", "contentType": "dataset", "datasetId": "ds_a", "stateKey": "ds_a"}],
            "filteredReadIds": {"ds_a": [q_r4, q_r5]},
            "jupyterReadFilter": {"ds_a": [q_r5, q_r6]},
            "clusterAssignments": {"ds_a": {q_r3: 0, q_r4: 0}},
            "clusterFocus": {"ds_a": [0]},
        }
        st_r25_m2 = fig_reads._panel_state(fe_r25_m2, "ds_a")
        assert st_r25_m2["has_opaque_combo"] is False
        assert st_r25_m2["filter"] == {q_r5}

        # Round 34 H5: filter groups stay unexpanded ({"r_1"}) and evaluate with single-level
        # non-sibling matching (matching r and r_1 without cross-matching r_2).
        assert fig_reads._expand_filter_group({"r_1"}, exact=False) == frozenset({"r_1"})
        assert fig_reads._expand_filter_group({"r_1"}, exact=True) == frozenset({"r_1"})
        state.clear_cache()
        s_r = _rsets.register(state, ["r"])["set_id"]
        s_z = _rsets.register(state, ["z"])["set_id"]
        r_m5_empty = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_m2&max_reads=20&min_footprints=100&filter_set={s_r},{s_z}")
        assert r_m5_empty.status_code == 200
        body_m5 = r_m5_empty.json()
        assert body_m5["reads"] == []
        assert body_m5.get("total_in_scope", 0) == 0
        assert body_m5.get("total_overlapping", 0) == 0
        assert body_m5.get("hidden_by_min_footprints", 0) == 0
        # Direct load path (include_duplicates=true) also reports 0 totals / 0 hidden for empty mixed intersection:
        r_m5_dir = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_m2&max_reads=20&min_footprints=100&include_duplicates=true&filter_set={s_r},{s_z}")
        assert r_m5_dir.status_code == 200
        body_m5_dir = r_m5_dir.json()
        assert body_m5_dir["reads"] == []
        assert body_m5_dir.get("total_in_scope", 0) == 0
        assert body_m5_dir.get("total_overlapping", 0) == 0
        assert body_m5_dir.get("hidden_by_min_footprints", 0) == 0

        # Round 26 H2: an intervening copy-panel commit (validating ds_a without mutating ds_a)
        # must NOT break the rollback predecessor chain between X and Y on ds_a.
        ds_obj.cluster_assignments = {"orig_r26_h2": 0}
        ds_obj.cluster_fit_id = "fit-orig-r26-h2"
        ds_obj.cluster_fit_revision = 300
        ds_obj.cluster_refill_added = None
        tok_r26_orig = clustering_endpoint._dataset_publish_token(state, "ds_a")
        def _apply_r26_x():
            ds_obj.cluster_assignments = {"fit_x_r26": 1}
            ds_obj.cluster_fit_id = "fit-x-r26"
            ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
        sid_r26_x = clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_r26_orig}, _apply_r26_x, run_id="r26-h2-x")
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_r26_x])["committed"] is True
        tok_r26_x = clustering_endpoint._dataset_publish_token(state, "ds_a")
        # Copy-panel commit validates ds_a token but does NOT mutate ds_a!
        sid_r26_copy = clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_r26_x}, lambda: None, run_id="r26-h2-copy")
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_r26_copy])["committed"] is True
        def _apply_r26_y():
            ds_obj.cluster_assignments = {"fit_y_r26": 2}
            ds_obj.cluster_fit_id = "fit-y-r26"
            ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
        sid_r26_y = clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_r26_x}, _apply_r26_y, run_id="r26-h2-y")
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_r26_y])["committed"] is True
        assert clustering_endpoint._rollback_staged_cluster_fits(state, [sid_r26_x])["clean"] is True
        assert clustering_endpoint._rollback_staged_cluster_fits(state, [sid_r26_y])["rolled_back"] is True
        assert ds_obj.cluster_assignments == {"orig_r26_h2": 0}
        assert ds_obj.cluster_fit_id == "fit-orig-r26-h2"

        # Round 26 M7: 41 sequential commits on one dataset stay strictly bounded (<= 16 receipts/snapshots),
        # and finalize_staged_fits immediately frees the snapshot of an accepted fit.
        for k_seq in range(41):
            tok_seq = clustering_endpoint._dataset_publish_token(state, "ds_a")
            def _apply_seq(idx=k_seq):
                ds_obj.cluster_assignments = {f"seq_{idx}": 0}
                ds_obj.cluster_fit_id = f"fit-seq-{idx}"
                ds_obj.cluster_fit_revision = int(getattr(ds_obj, "cluster_fit_revision", 0) or 0) + 1
            sid_seq = clustering_endpoint._stage_cluster_fit(state, {"ds_a": tok_seq}, _apply_seq, run_id=f"r26-m7-{k_seq}")
            assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_seq])["committed"] is True
        retained_rcpts = state.__dict__.get("_committed_staged_fit_receipts") or {}
        assert len(retained_rcpts) <= 16
        assert sum(1 for e in retained_rcpts.values() if isinstance(e, dict) and e.get("snapshots")) <= 16
        assert clustering_endpoint._finalize_staged_cluster_fits(state, [sid_seq])["finalized"] is True
        assert retained_rcpts[(sid_seq,)]["snapshots"] is None

        # Round 26 M2 + M4:
        # - M2: focus C0={r,z} + redundant panel filter {r,z} keeps exact_filter_ids=True and displays BOTH r and z at cap 2.
        # - M4: excluded fitted C0 reads {r_1, z} must NOT consume cap=2 slots during refill so eligible read r is scored.
        state.clear_cache()
        state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
        state.max_working_reads = 2
        try:
            ctx_r26_m2 = SimpleNamespace(
                fe={
                    "datasets": [{"id": "ds_m2", "data_type": "bam", "available_layers": {"nuc": True}}],
                    "panels": [{"id": "p_m2", "contentType": "dataset", "datasetId": "ds_m2", "stateKey": "ds_m2"}],
                    "allReadsDisplayCap": 20, "backgroundReadCap": 20, "readDisplayMode": "sample",
                    "clusterRefill": False,
                    "clusterAssignments": {"ds_m2": {"r": 0, "z": 0, "r_1": 1}},
                    "clusterFocus": {"ds_m2": [0]},
                    "filteredReadIds": {"ds_m2": ["r", "z"]},
                },
                spec=SimpleNamespace(panels=[panel_m2_ord], max_reads=None, panel_max_reads=lambda _p: 20),
                panel=panel_m2_ord, state=state, data=_DummyData(),
                chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
            )
            disp_r26_m2 = fig_reads._compute_display(ctx_r26_m2)
            assert {rd["id"] for rd in disp_r26_m2["reads"]} == {"r", "z"}

            # M4: excluded fitted reads r_1 and z must NOT consume cap=2 slots during refill!
            ds_m2.cluster_assignments = {"r_1": 0, "z": 0}
            ds_m2.cluster_fit_id = "fit-r26-m4"
            state.clear_cache()
            r_r26_m4 = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_m2"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1]},
                    "label_space": "fit-r26-m4",
                    "max_distance": 1.0,
                    "publish": False,
                    "viewports": [{
                        "dataset_id": "ds_m2", "result_key": "ds_m2",
                        "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "exclude_read_ids": ["r_1", "z"],
                        "fitted_read_ids": ["r_1", "z"],
                    }],
                },
            )
            assert r_r26_m4.status_code == 200
            assert set(r_r26_m4.json()["results"]["ds_m2"]["assignments"]) == {"r"}

            # M3 (backend viewport filter_groups on /api/assign_to_clusters):
            r_r26_m3 = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_m2"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1]},
                    "max_distance": 1.0,
                    "publish": False,
                    "viewports": [{
                        "dataset_id": "ds_m2", "result_key": "ds_m2",
                        "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "filter_groups": [["z"], ["r_1", "z"]],
                    }],
                },
            )
            assert r_r26_m3.status_code == 200
            assert set(r_r26_m3.json()["results"]["ds_m2"]["assignments"]) == {"z"}
        finally:
            state.performance = prev_perf_r23
            state.max_working_reads = prev_cap_r23

        # Round 26 M5: exact_filter_ids=true on Standard memory reports total=2 BOTH cold AND after warming broad cache.
        state.clear_cache()
        r_m5_exact_cold = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_m2&max_reads=20&filter_ids=r,z&exact_filter_ids=true")
        assert r_m5_exact_cold.status_code == 200 and r_m5_exact_cold.json()["total_overlapping"] == 2
        # Populate unrestricted broad cache:
        assert client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_m2&max_reads=20").status_code == 200
        r_m5_exact_warm = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_m2&max_reads=20&filter_ids=r,z&exact_filter_ids=true")
        assert r_m5_exact_warm.status_code == 200 and r_m5_exact_warm.json()["total_overlapping"] == 2

        # Round 26 M6: mixed spanning filter on an overlapping-but-not-spanning read preserves total_overlapping=1, total_spanning=0.
        state.clear_cache()
        s_z_m6 = _rsets.register(state, ["z"])["set_id"]
        s_zr1_m6 = _rsets.register(state, ["z", "r_1"])["set_id"]
        # z spans [49520, 56520]; viewport [49000, 56000] overlaps z without z spanning [49000, 56000]!
        r_m6_span = client.get(f"/api/reads/compact?chrom=chrS&start=49000&end=56000&dataset_id=ds_m2&max_reads=20&spanning=true&filter_set={s_z_m6},{s_zr1_m6}")
        assert r_m6_span.status_code == 200
        b_m6 = r_m6_span.json()
        assert b_m6["reads"] == []
        assert b_m6["total_overlapping"] == 1
        assert b_m6["total_spanning"] == 0

        # ---- Round 27 regressions (H1, H2, M1, M2, M3, M4, M5, M6) ----
        # H1a: normal publishing cluster_all rejects stale publication if dataset is replaced before assembly.
        state.add_dataset("ds_r27_h1", bam_a)
        orig_assemble = clustering_endpoint.assemble_cluster_all_results
        replaced_h1 = {"done": False}
        def _swap_before_assemble(*args, **kwargs):
            if not replaced_h1["done"]:
                replaced_h1["done"] = True
                state.remove_dataset("ds_r27_h1")
                state.add_dataset("ds_r27_h1", bam_m2)
            return orig_assemble(*args, **kwargs)
        orig_cluster_compact = clustering_endpoint.cluster_compact_reads
        def _swap_after_fit(*args, **kwargs):
            res_fit = orig_cluster_compact(*args, **kwargs)
            if not replaced_h1["done"]:
                replaced_h1["done"] = True
                state.remove_dataset("ds_r27_h1")
                state.add_dataset("ds_r27_h1", bam_m2)
            return res_fit
        monkeypatch.setattr(clustering_endpoint, "cluster_compact_reads", _swap_after_fit)
        try:
            r_h1_ca = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_r27_h1"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2,
                    "method": "kmeans",
                    "publish": True,
                },
            )
            assert r_h1_ca.status_code == 200
            b_h1_ca = r_h1_ca.json()
            assert b_h1_ca.get("stale") is True and b_h1_ca.get("published") is False
            assert b_h1_ca.get("results") == {}
            assert (state.get_dataset("ds_r27_h1").cluster_assignments or {}) == {}
        finally:
            monkeypatch.setattr(clustering_endpoint, "cluster_compact_reads", orig_cluster_compact)

        # H1b: joint 2-dataset publishing cluster_all validates ALL datasets before writing ANY dataset.
        state.add_dataset("ds_r27_j1", bam_a)
        state.add_dataset("ds_r27_j2", bam_a)
        state.get_dataset("ds_r27_j1").cluster_assignments = {"keep_j1": 0}
        state.get_dataset("ds_r27_j2").cluster_assignments = {"keep_j2": 0}
        swapped_j = {"done": False}
        def _swap_j2_after_fit(*args, **kwargs):
            res_fit = orig_cluster_compact(*args, **kwargs)
            if not swapped_j["done"]:
                swapped_j["done"] = True
                state.remove_dataset("ds_r27_j2")
                state.add_dataset("ds_r27_j2", bam_m2)
            return res_fit
        monkeypatch.setattr(clustering_endpoint, "cluster_compact_reads", _swap_j2_after_fit)
        try:
            r_h1_joint = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_r27_j1", "ds_r27_j2"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2,
                    "method": "kmeans",
                    "publish": True,
                },
            )
            assert r_h1_joint.status_code == 200
            assert r_h1_joint.json().get("stale") is True
            assert state.get_dataset("ds_r27_j1").cluster_assignments == {"keep_j1": 0}
            assert (state.get_dataset("ds_r27_j2").cluster_assignments or {}) == {}
        finally:
            monkeypatch.setattr(clustering_endpoint, "cluster_compact_reads", orig_cluster_compact)

        # H1c: publishing focused refill (assign_to_clusters, publish=True) never writes stale labels into replacement dataset.
        state.add_dataset("ds_r27_ref", bam_a)
        state.get_dataset("ds_r27_ref").cluster_fit_id = "fit-old-r27"
        orig_assign_pat = clustering_endpoint.assign_reads_to_cluster_patterns
        swapped_ref = {"done": False}
        def _swap_during_refill(*args, **kwargs):
            out_a = orig_assign_pat(*args, **kwargs)
            if not swapped_ref["done"]:
                swapped_ref["done"] = True
                state.remove_dataset("ds_r27_ref")
                state.add_dataset("ds_r27_ref", bam_m2)
            return out_a
        monkeypatch.setattr(clustering_endpoint, "assign_reads_to_cluster_patterns", _swap_during_refill)
        try:
            r_h1_ref = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_r27_ref"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1]},
                    "label_space": "fit-old-r27",
                    "max_distance": 1.0,
                    "publish": True,
                },
            )
            assert r_h1_ref.status_code == 200
            assert r_h1_ref.json().get("results") == {}
            assert (state.get_dataset("ds_r27_ref").cluster_assignments or {}) == {}
            assert state.get_dataset("ds_r27_ref").cluster_fit_id is None
        finally:
            monkeypatch.setattr(clustering_endpoint, "assign_reads_to_cluster_patterns", orig_assign_pat)

        # H2: revoking unconsumed staged handle via rollback_staged_fits blocks a delayed commit_staged_fits
        # and stays idempotent on retry.
        state.add_dataset("ds_r27_h2", bam_a)
        ds_h2 = state.get_dataset("ds_r27_h2")
        ds_h2.cluster_assignments = {"orig_0": 0, "orig_1": 0, "orig_2": 1, "orig_3": 1}
        ds_h2.cluster_fit_id = "fit-h2-orig"
        tok_h2 = clustering_endpoint._dataset_publish_token(state, "ds_r27_h2")
        def _apply_h2_replacement():
            ds_cur = state.get_dataset("ds_r27_h2")
            ds_cur.cluster_assignments = {f"new_{i}": 0 for i in range(5)}
            ds_cur.cluster_fit_id = "fit-h2-new"
            ds_cur.cluster_fit_revision = int(getattr(ds_cur, "cluster_fit_revision", 0) or 0) + 1
        sid_h2 = clustering_endpoint._stage_cluster_fit(state, {"ds_r27_h2": tok_h2}, _apply_h2_replacement, run_id="r27-h2")
        rb_h2 = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_h2])
        assert rb_h2["clean"] is True and rb_h2["never_committed"] is True and rb_h2["revoked"] is True
        # Delayed commit arrives AFTER revocation: must NOT publish!
        delayed_commit_h2 = clustering_endpoint._commit_staged_cluster_fits(state, [sid_h2])
        assert delayed_commit_h2["committed"] is False and delayed_commit_h2["revoked"] is True
        assert ds_h2.cluster_assignments == {"orig_0": 0, "orig_1": 0, "orig_2": 1, "orig_3": 1}
        # Retry of rollback after revocation remains clean & idempotent (not unknown):
        rb_h2_retry = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_h2])
        assert rb_h2_retry["clean"] is True and rb_h2_retry["already_rolled_back"] is True and rb_h2_retry["unknown"] is False

        # M1: mixed main-panel (d -> d) + copy-panel (e -> e:copy) receipt detects replacement of e
        # while restricting rollback ownership to mutated d.
        state.add_dataset("ds_r27_m1_d", bam_a)
        state.add_dataset("ds_r27_m1_e", bam_a)
        ds_m1_d = state.get_dataset("ds_r27_m1_d")
        ds_m1_d.cluster_assignments = {"d_orig": 0}
        ds_m1_d.cluster_fit_id = "fit-d-orig"
        tok_d = clustering_endpoint._dataset_publish_token(state, "ds_r27_m1_d")
        tok_e = clustering_endpoint._dataset_publish_token(state, "ds_r27_m1_e")
        def _apply_m1_mixed():
            ds_cur = state.get_dataset("ds_r27_m1_d")
            ds_cur.cluster_assignments = {"d_new": 1}
            ds_cur.cluster_fit_id = "fit-d-new"
            ds_cur.cluster_fit_revision = int(getattr(ds_cur, "cluster_fit_revision", 0) or 0) + 1
            # e is copy-only: validated but NOT mutated!
        sid_m1 = clustering_endpoint._stage_cluster_fit(
            state, {"ds_r27_m1_d": tok_d, "ds_r27_m1_e": tok_e}, _apply_m1_mixed, run_id="r27-m1",
        )
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_m1])["committed"] is True
        # Replace copy-panel dataset e:
        state.remove_dataset("ds_r27_m1_e")
        state.add_dataset("ds_r27_m1_e", bam_m2)
        state.get_dataset("ds_r27_m1_e").cluster_assignments = {"e_replacement": 0}
        retry_m1 = clustering_endpoint._commit_staged_cluster_fits(state, [sid_m1])
        rcpt_m1 = clustering_endpoint._check_staged_commit_receipt(state, [sid_m1])
        assert retry_m1["committed"] is False and retry_m1["still_current"] is False and retry_m1["partially_current"] is True
        assert rcpt_m1["committed"] is False and rcpt_m1["still_current"] is False and rcpt_m1["partially_current"] is True
        assert "ds_r27_m1_d" in rcpt_m1["still_current_datasets"] and "ds_r27_m1_e" in rcpt_m1["superseded_datasets"]
        rb_m1 = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_m1])
        assert rb_m1["clean"] is True and rb_m1["rolled_back_datasets"] == ["ds_r27_m1_d"]
        assert state.get_dataset("ds_r27_m1_d").cluster_assignments == {"d_orig": 0}
        assert state.get_dataset("ds_r27_m1_e").cluster_assignments == {"e_replacement": 0}

        # M2: finalized receipts explicitly reject rollback and preserve committed status.
        state.add_dataset("ds_r27_m2", bam_a)
        ds_r27_m2 = state.get_dataset("ds_r27_m2")
        ds_r27_m2.cluster_assignments = {"m2_orig": 0}
        tok_m2 = clustering_endpoint._dataset_publish_token(state, "ds_r27_m2")
        def _apply_r27_m2():
            ds_cur = state.get_dataset("ds_r27_m2")
            ds_cur.cluster_assignments = {"m2_new": 1}
            ds_cur.cluster_fit_id = "fit-r27-m2"
            ds_cur.cluster_fit_revision = int(getattr(ds_cur, "cluster_fit_revision", 0) or 0) + 1
        sid_r27_m2 = clustering_endpoint._stage_cluster_fit(state, {"ds_r27_m2": tok_m2}, _apply_r27_m2, run_id="r27-m2")
        assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_r27_m2])["committed"] is True
        assert clustering_endpoint._finalize_staged_cluster_fits(state, [sid_r27_m2])["finalized"] is True
        rb_fin1 = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_r27_m2])
        assert rb_fin1["clean"] is False and rb_fin1["rolled_back"] is False and rb_fin1["finalized"] is True
        rcpt_fin = clustering_endpoint._check_staged_commit_receipt(state, [sid_r27_m2])
        assert rcpt_fin["committed"] is True and rcpt_fin["still_current"] is True and rcpt_fin["rolled_back"] is False and rcpt_fin["finalized"] is True
        rb_fin2 = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_r27_m2])
        assert rb_fin2["clean"] is False and rb_fin2["already_rolled_back"] is False and rb_fin2["finalized"] is True
        assert ds_r27_m2.cluster_assignments == {"m2_new": 1}

        # M3: sampled dynamic assignment disables sampled fast path when conjunctive filter_groups are present.
        state.clear_cache()
        state.add_dataset("ds_r27_m3", bam_a)
        monkeypatch.setattr("services.read_sampling.sample_level", lambda *a, **kw: 2)
        try:
            r_r27_m3 = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_r27_m3"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1]},
                    "publish": True,
                    "viewports": [{
                        "dataset_id": "ds_r27_m3", "result_key": "ds_r27_m3",
                        "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "filter_groups": [["read_0003"], ["read_0004"]],
                    }],
                },
            )
            assert r_r27_m3.status_code == 200
            assert r_r27_m3.json()["results"].get("ds_r27_m3", {}).get("assignments", {}) == {}
            assert (state.get_dataset("ds_r27_m3").cluster_assignments or {}) == {}
        finally:
            monkeypatch.undo()

        # M4 + M5 + M6 under Low memory caps:
        # Build BAM with 2 offscreen reads (read_0000, read_0002) and 2 overlapping reads (read_0006, read_0007).
        bam_m5 = str(tmp_path / "r27_m5_offscreen.bam")
        with pysam.AlignmentFile(bam_m5, "wb", header=header_m2) as out:
            for qn, rstart in [("read_0000", 10_000), ("read_0002", 20_000), ("read_0006", 49_500), ("read_0007", 49_510)]:
                a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header_m2))
                a.query_name = qn
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.query_sequence = "A" * 7_000
                a.query_qualities = pysam.qualitystring_to_array("I" * 7_000)
                a.cigar = [(0, 7_000)]
                ns = list(range(40, 7_000 - 180, 220))
                a.set_tag("ns", ns)
                a.set_tag("nl", [150] * len(ns))
                a.set_tag("nq", [220] * len(ns))
                out.write(a)
        pysam.index(bam_m5)
        state.add_dataset("ds_r27_m5", bam_m5)
        state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
        try:
            # M4: headless figure refill passes filter_groups in viewport so mixed qualified+QNAME
            # restrictions survive Low memory working caps 1 and 2 on a real 2-library native dataset!
            bam_m4_lib2 = str(tmp_path / "r27_m4_lib2.bam")
            with pysam.AlignmentFile(bam_m4_lib2, "wb", header=header_m2) as out:
                a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header_m2))
                a.query_name = "other_lib2"
                a.flag = 0
                a.reference_id = 0
                a.reference_start = 49_530
                a.mapping_quality = 60
                a.query_sequence = "A" * 7_000
                a.query_qualities = pysam.qualitystring_to_array("I" * 7_000)
                a.cigar = [(0, 7_000)]
                ns = list(range(40, 7_000 - 180, 220))
                a.set_tag("ns", ns)
                a.set_tag("nl", [150] * len(ns))
                a.set_tag("nq", [220] * len(ns))
                out.write(a)
            pysam.index(bam_m4_lib2)
            state.add_dataset("ds_r27_m4", [bam_m2, bam_m4_lib2])
            ds_m4 = state.get_dataset("ds_r27_m4")
            ds_m4.molecule_groups = [[bam_m2, "lib1"], [bam_m4_lib2, "lib2"]]
            state.max_working_reads = 0
            state.clear_cache()
            r_m4_ids = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_r27_m4&max_reads=20").json()["reads"]
            by_qname_m4 = {rd["id"]: rd["analysis_id"] for rd in r_m4_ids if rd.get("analysis_id")}
            qual_r_m4 = by_qname_m4["r"]
            qual_z_m4 = by_qname_m4["z"]
            for cap_m4 in (1, 2):
                state.clear_cache()
                state.max_working_reads = cap_m4
                fe_m4 = {
                    "chrom": "chrS", "start": 50_000, "end": 56_000,
                    "datasets": [{"id": "ds_r27_m4", "data_type": "bam", "available_layers": {"nuc": True}}],
                    "panels": [{"id": "p_m4", "contentType": "dataset", "datasetId": "ds_r27_m4", "stateKey": "ds_r27_m4"}],
                    "allReadsDisplayCap": 20, "backgroundReadCap": 20, "readDisplayMode": "sample",
                    "spanningOnly": False, "minFootprints": 0, "hideUncalled": False,
                    "filteredReadIds": {"ds_r27_m4": [qual_r_m4]},
                    "jupyterReadFilter": {"ds_r27_m4": ["r_1"]},
                    "clusterAssignments": {"ds_r27_m4": {qual_z_m4: 0}},
                    "clusterFocus": {"ds_r27_m4": [0]},
                    "clusterPatterns": {"0": [1]},
                    "clusterPeakRegions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "clusterModelSignature": "sig-m4",
                    "clusterRefill": True,
                    "clusterRefillMaxDistance": 1.0,
                }
                panel_m4 = SimpleNamespace(
                    id="p_m4", state_key="ds_r27_m4", dataset_id="ds_r27_m4", strand=None, region=None,
                    dataset={"id": "ds_r27_m4", "data_type": "bam", "available_layers": {"nuc": True}},
                )
                ctx_m4 = SimpleNamespace(
                    fe=fe_m4, spec=SimpleNamespace(panels=[panel_m4], max_reads=None, panel_max_reads=lambda _p: 20),
                    panel=panel_m4, state=state, data=_DummyData(),
                    chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
                )
                disp_m4 = fig_reads._compute_display(ctx_m4)
                assert {rd["id"] for rd in disp_m4["reads"]} == {"r"}

            # M5: offscreen fitted reads read_0000, read_0002 do NOT consume cap=2 slots;
            # both eligible overlapping reads read_0006 and read_0007 are returned!
            state.clear_cache()
            state.max_working_reads = 2
            r_m5 = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_r27_m5"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1]},
                    "max_distance": 1.0,
                    "publish": False,
                    "viewports": [{
                        "dataset_id": "ds_r27_m5", "result_key": "ds_r27_m5",
                        "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "read_ids": ["read_0000", "read_0002", "read_0006", "read_0007"],
                        "fitted_read_ids": ["read_0000", "read_0002"],
                    }],
                },
            )
            assert r_m5.status_code == 200
            assert set(r_m5.json()["results"]["ds_r27_m5"]["assignments"]) == {"read_0006", "read_0007"}

            # M6a: ordinary filter r,z under Low memory cap=2 with fitted r_1->C0, z->C1 preserves fitted r_1!
            state.clear_cache()
            state.max_working_reads = 2
            fe_m6a = {
                "chrom": "chrS", "start": 50_000, "end": 56_000,
                "datasets": [{"id": "ds_m2", "data_type": "bam", "available_layers": {"nuc": True}}],
                "panels": [{"id": "p_m2", "contentType": "dataset", "datasetId": "ds_m2", "stateKey": "ds_m2"}],
                "allReadsDisplayCap": 20, "backgroundReadCap": 20, "readDisplayMode": "sample",
                "spanningOnly": False, "minFootprints": 0, "hideUncalled": False,
                "jupyterReadFilter": {"ds_m2": ["r", "z"]},
                "clusterAssignments": {"ds_m2": {"r_1": 0, "z": 1}},
                "clusterFocus": {"ds_m2": [0]},
                "clusterPatterns": {"0": [1], "1": [0]},
                "clusterPeakRegions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "clusterModelSignature": "sig-m6a",
                "clusterRefill": True,
                "clusterRefillMaxDistance": 1.0,
            }
            panel_m6 = SimpleNamespace(
                id="p_m2", state_key="ds_m2", dataset_id="ds_m2", strand=None, region=None,
                dataset={"id": "ds_m2", "data_type": "bam", "available_layers": {"nuc": True}},
            )
            ctx_m6a = SimpleNamespace(
                fe=fe_m6a, spec=SimpleNamespace(panels=[panel_m6], max_reads=None, panel_max_reads=lambda _p: 20),
                panel=panel_m6, state=state, data=_DummyData(),
                chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
            )
            disp_m6a = fig_reads._compute_display(ctx_m6a)
            assert {rd["id"] for rd in disp_m6a["reads"]} == {"r_1"}

            # M6b: ordinary numeric-suffix restriction r_1 admits fitted r when refill is enabled (cap=1 and cap=2)!
            state.clear_cache()
            state.max_working_reads = 1
            fe_m6b = {
                **fe_m6a,
                "jupyterReadFilter": {"ds_m2": ["r_1"]},
                "clusterAssignments": {"ds_m2": {"r": 0, "z": 1}},
                "clusterModelSignature": "sig-m6b",
            }
            ctx_m6b = SimpleNamespace(
                fe=fe_m6b, spec=SimpleNamespace(panels=[panel_m6], max_reads=None, panel_max_reads=lambda _p: 20),
                panel=panel_m6, state=state, data=_DummyData(),
                chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
            )
            disp_m6b = fig_reads._compute_display(ctx_m6b)
            assert {rd["id"] for rd in disp_m6b["reads"]} == {"r"}

            # ---- Round 28 regressions (H1, H2, H3, M1, M2, M4, M5, M6, M7, M8, M9) ----
            # H1: dissolve_cluster and auto_cull_clusters reject stale publication after mid-flight replacement.
            state.performance = prev_perf_r23
            state.max_working_reads = prev_cap_r23
            for ep_name, ep_url, patch_attr, extra_body in [
                ("dissolve", "/api/dissolve_cluster?chrom=chrS&start=50000&end=56000&spanning=false",
                 "dissolve_cluster_to_nearest", {"cluster_to_dissolve": 0}),
                ("autocull", "/api/auto_cull_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                 "run_autocull_on", {"min_fraction": 0.51, "max_cosine_similarity": 0.99}),
            ]:
                ds_h1_id = f"ds_r28_{ep_name}"
                state.add_dataset(ds_h1_id, bam_a)
                r_seed = client.post(
                    "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={"dataset_ids": [ds_h1_id], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                          "k": 2, "method": "kmeans", "publish": True},
                )
                assert r_seed.status_code == 200
                cur_map = r_seed.json()["results"][ds_h1_id]["assignments"]
                assert len(cur_map) > 0
                orig_fn = getattr(clustering_endpoint, patch_attr)
                swapped_flag = {"done": False}
                def _swap_mid_edit(*a, _orig=orig_fn, _did=ds_h1_id, _sw=swapped_flag, **kw):
                    out_v = _orig(*a, **kw)
                    if not _sw["done"]:
                        _sw["done"] = True
                        state.remove_dataset(_did)
                        state.add_dataset(_did, bam_m2)
                    return out_v
                monkeypatch.setattr(clustering_endpoint, patch_attr, _swap_mid_edit)
                try:
                    r_ed = client.post(ep_url, json={
                        "dataset_ids": [ds_h1_id],
                        "current_assignments": {ds_h1_id: cur_map},
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        **extra_body,
                    })
                    assert r_ed.status_code == 200
                    assert r_ed.json().get("stale") is True and r_ed.json().get("results") == {}
                    assert (state.get_dataset(ds_h1_id).cluster_assignments or {}) == {}
                finally:
                    monkeypatch.setattr(clustering_endpoint, patch_attr, orig_fn)

            # H2: performance mode switch or release_caches (cache invalidation) does NOT break staged rollback!
            from services import performance as perf_svc
            state.add_dataset("ds_r28_h2", bam_a)
            ds_r28_h2 = state.get_dataset("ds_r28_h2")
            ds_r28_h2.cluster_assignments = {f"f4_{i}": 0 for i in range(4)}
            ds_r28_h2.cluster_fit_id = "fit-4"
            tok_r28_h2 = clustering_endpoint._dataset_publish_token(state, "ds_r28_h2")
            def _apply_fit5():
                ds_cur = state.get_dataset("ds_r28_h2")
                ds_cur.cluster_assignments = {f"f5_{i}": 1 for i in range(5)}
                ds_cur.cluster_fit_id = "fit-5"
                ds_cur.cluster_fit_revision = int(getattr(ds_cur, "cluster_fit_revision", 0) or 0) + 1
            sid_r28_h2 = clustering_endpoint._stage_cluster_fit(state, {"ds_r28_h2": tok_r28_h2}, _apply_fit5, run_id="r28-h2")
            assert clustering_endpoint._commit_staged_cluster_fits(state, [sid_r28_h2])["committed"] is True
            # Cache invalidation via release_caches bumps dataset_generation without replacing ds_r28_h2:
            perf_svc.release_caches(state)
            rb_r28_h2 = clustering_endpoint._rollback_staged_cluster_fits(state, [sid_r28_h2])
            assert rb_r28_h2["clean"] is True and rb_r28_h2["rolled_back"] is True
            assert rb_r28_h2["rolled_back_datasets"] == ["ds_r28_h2"]
            assert ds_r28_h2.cluster_assignments == {f"f4_{i}": 0 for i in range(4)}
            assert ds_r28_h2.cluster_fit_id == "fit-4"

            # H3a: joint clustering of "d" and "d::copy" never leaks copy::r into "d".
            state.add_dataset("d_r28", bam_a)
            state.add_dataset("d_r28::copy", bam_m2)
            r_h3a = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d_r28", "d_r28::copy"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "kmeans", "publish": True,
                },
            )
            assert r_h3a.status_code == 200
            d_asgn = state.get_dataset("d_r28").cluster_assignments
            dc_asgn = state.get_dataset("d_r28::copy").cluster_assignments
            assert set(dc_asgn.keys()) == {"r", "r_1", "z"}
            assert not any("copy::" in k for k in d_asgn)
            assert set(d_asgn.keys()).isdisjoint({"r", "r_1", "z"})

            # H3b: viewport with dataset_id="e" and result_key="d" is rejected and cannot overwrite "d".
            state.add_dataset("ds_r28_e", bam_m2)
            orig_d_asgn = dict(d_asgn)
            r_h3b = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d_r28", "ds_r28_e"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "kmeans", "publish": True,
                    "viewports": [{"dataset_id": "ds_r28_e", "result_key": "d_r28", "chrom": "chrS", "start": 50_000, "end": 56_000}],
                },
            )
            assert r_h3b.status_code == 400
            assert state.get_dataset("d_r28").cluster_assignments == orig_d_asgn

            # M1: empty-fit publication does not overwrite imported session's cluster_preparation_sampling outside state_lock.
            state.add_dataset("ds_r28_m1", bam_a)
            orig_pub_empty = clustering_endpoint._publish_empty_fit
            def _import_after_empty(*a, **kw):
                out_emp = orig_pub_empty(*a, **kw)
                state.get_dataset("ds_r28_m1").cluster_preparation_sampling = {"method": "bottom_k_qname_v1", "fingerprint": "imported-fp"}
                return out_emp
            monkeypatch.setattr(clustering_endpoint, "_publish_empty_fit", _import_after_empty)
            try:
                r_r28_m1 = client.post(
                    "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={
                        "dataset_ids": ["ds_r28_m1"],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        "read_ids": {"ds_r28_m1": []},
                        "k": 2, "method": "kmeans", "publish": True,
                    },
                )
                assert r_r28_m1.status_code == 200
                assert state.get_dataset("ds_r28_m1").cluster_preparation_sampling == {"method": "bottom_k_qname_v1", "fingerprint": "imported-fp"}
            finally:
                monkeypatch.setattr(clustering_endpoint, "_publish_empty_fit", orig_pub_empty)

            # M2: cluster_all enforces conjunctive viewport filter_groups (matching assign_to_clusters).
            r_r28_m2 = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_r27_m4"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "kmeans", "publish": False,
                    "viewports": [{
                        "dataset_id": "ds_r27_m4", "result_key": "ds_r27_m4",
                        "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "filter_groups": [[qual_r_m4], ["z"]],
                    }],
                },
            )
            assert r_r28_m2.status_code == 200
            assert r_r28_m2.json()["results"]["ds_r27_m4"]["assignments"] == {}

            # M4: Low-memory sampling does not drop eligible reads before conjunctive filter_groups.
            state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 1}
            state.max_working_reads = 20
            state.clear_cache()
            monkeypatch.setattr("services.read_sampling.sample_level", lambda *a, **kw: 4)
            try:
                s_r28_m4_a = _rsets.register(state, ["r"])["set_id"]
                s_r28_m4_b = _rsets.register(state, ["r", "unused_xyz"])["set_id"]
                r_m4_low = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_m2&max_reads=20&filter_set={s_r28_m4_a},{s_r28_m4_b}")
                assert r_m4_low.status_code == 200
                assert any(rd["id"] == "r" for rd in r_m4_low.json()["reads"])
            finally:
                monkeypatch.undo()

            # M5: single-level suffix expansion (r_1_2 -> r_1, never r) AND exact_read_ids=True respected in Low/Standard.
            state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
            state.max_working_reads = 1
            state.clear_cache()
            fe_r28_m5 = {
                **fe_m6a,
                "jupyterReadFilter": {"ds_m2": ["r_1_2"]},
                "clusterAssignments": {"ds_m2": {"z": 0}},
                "clusterPatterns": {"0": [1]},
                "clusterModelSignature": "sig-r28-m5",
            }
            ctx_r28_m5 = SimpleNamespace(
                fe=fe_r28_m5, spec=SimpleNamespace(panels=[panel_m6], max_reads=None, panel_max_reads=lambda _p: 20),
                panel=panel_m6, state=state, data=_DummyData(),
                chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
            )
            disp_r28_m5 = fig_reads._compute_display(ctx_r28_m5)
            assert {rd["id"] for rd in disp_r28_m5["reads"]} == {"r_1"}
            for mode_m5, cap_m5 in [("low", 1), ("standard", 0)]:
                state.performance = {**prev_perf_r23, "effective": mode_m5, "sample_target": 100}
                state.max_working_reads = cap_m5
                state.clear_cache()
                r_m5_exact = client.post(
                    "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={
                        "dataset_ids": ["ds_m2"],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        "cluster_patterns": {"0": [1]},
                        "max_distance": 1.0, "publish": False,
                        "viewports": [{
                            "dataset_id": "ds_m2", "result_key": "ds_m2",
                            "chrom": "chrS", "start": 50_000, "end": 56_000,
                            "read_ids": ["r_1"], "exact_read_ids": True,
                        }],
                    },
                )
                assert r_m5_exact.status_code == 200
                assert set(r_m5_exact.json()["results"]["ds_m2"]["assignments"]) == {"r_1"}

            # M6: non-spanning reads do NOT consume the Low-memory named refill cap when spanning=True.
            bam_r28_m6 = str(tmp_path / "r28_m6_span.bam")
            with pysam.AlignmentFile(bam_r28_m6, "wb", header=header_m2) as out:
                for qn, rstart, rlen in [
                    ("read_0000", 10_000, 7_000),   # offscreen fitted
                    ("read_0002", 20_000, 7_000),   # offscreen fitted
                    ("read_0003", 49_000, 2_000),   # overlapping [50000,56000), NON-spanning, arrives FIRST in BAM!
                    ("read_0004", 49_100, 2_000),   # overlapping [50000,56000), NON-spanning, arrives SECOND in BAM!
                    ("read_0009", 49_500, 7_000),   # spanning [50000,56000)!
                    ("read_0010", 49_510, 7_000),   # spanning [50000,56000)!
                ]:
                    a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header_m2))
                    a.query_name = qn
                    a.flag = 0
                    a.reference_id = 0
                    a.reference_start = rstart
                    a.mapping_quality = 60
                    a.query_sequence = "A" * rlen
                    a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                    a.cigar = [(0, rlen)]
                    ns = list(range(40, rlen - 180, 220))
                    a.set_tag("ns", ns)
                    a.set_tag("nl", [150] * len(ns))
                    a.set_tag("nq", [220] * len(ns))
                    out.write(a)
            pysam.index(bam_r28_m6)
            state.add_dataset("ds_r28_m6", bam_r28_m6)
            state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
            state.max_working_reads = 2
            state.clear_cache()
            r_r28_m6 = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=true",
                json={
                    "dataset_ids": ["ds_r28_m6"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1]},
                    "max_distance": 1.0, "publish": False,
                    "viewports": [{
                        "dataset_id": "ds_r28_m6", "result_key": "ds_r28_m6",
                        "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "read_ids": ["read_0000", "read_0002", "read_0003", "read_0004", "read_0009", "read_0010"],
                        "fitted_read_ids": ["read_0000", "read_0002"],
                    }],
                },
            )
            assert r_r28_m6.status_code == 200
            assert set(r_r28_m6.json()["results"]["ds_r28_m6"]["assignments"]) == {"read_0009", "read_0010"}

            # M7: Low memory preserves opaque qualified pinned reads (alignment-record:...) under sampling.
            state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 1}
            state.max_working_reads = 20
            state.clear_cache()
            monkeypatch.setattr("services.read_sampling.sample_level", lambda *a, **kw: 4)
            try:
                r_m7_pin = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_r27_m4&max_reads=20&pin_ids={qual_r_m4}")
                assert r_m7_pin.status_code == 200
                assert any(rd.get("analysis_id") == qual_r_m4 for rd in r_m7_pin.json()["reads"])
            finally:
                monkeypatch.undo()

            # M8: Low-memory pre-decode tier_cap bounds decoded rows to O(cap) even when fitted_read_ids >> cap!
            state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
            state.max_working_reads = 2
            state.clear_cache()
            all_a_ids = [f"read_{i:04d}" for i in range(40)]
            decoded_counts_m8 = []
            orig_load_broad = working_sets._load_broad_reads
            def _spy_load_broad(*a, **kw):
                rows_b = orig_load_broad(*a, **kw)
                decoded_counts_m8.append(len(rows_b))
                return rows_b
            monkeypatch.setattr(working_sets, "_load_broad_reads", _spy_load_broad)
            try:
                r_r28_m8 = client.post(
                    "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={
                        "dataset_ids": ["ds_a"],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        "cluster_patterns": {"0": [1]},
                        "max_distance": 1.0, "publish": False,
                        "viewports": [{
                            "dataset_id": "ds_a", "result_key": "ds_a",
                            "chrom": "chrS", "start": 50_000, "end": 56_000,
                            "read_ids": all_a_ids,
                            "fitted_read_ids": all_a_ids,
                        }],
                    },
                )
                assert r_r28_m8.status_code == 200
                assert len(r_r28_m8.json()["results"]["ds_a"]["assignments"]) == 2
                assert decoded_counts_m8 and max(decoded_counts_m8) <= 2
            finally:
                monkeypatch.setattr(working_sets, "_load_broad_reads", orig_load_broad)

            # M9: named-row cache bounds retained absent read identities across repeated filters.
            from services import read_endpoint as _re_m9
            state.performance = {**prev_perf_r23, "effective": "standard", "sample_target": 4000}
            state.max_working_reads = 0
            state.clear_cache()
            state.__dict__.pop("_named_rows_cache", None)
            for batch_i in range(12):
                absent_batch = [f"absent_m9_{batch_i}_{j}" for j in range(2_000)]
                sid_m9 = _rsets.register(state, ["r"] + absent_batch)["set_id"]
                resp_m9 = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_m2&max_reads=20&filter_set={sid_m9}")
                assert resp_m9.status_code == 200
            nr_cache = state.__dict__.get("_named_rows_cache") or {}
            total_decoded_ids = sum(len(e.get("decoded") or ()) for e in nr_cache.values())
            assert total_decoded_ids <= _re_m9.NAMED_ROWS_MAX_DECODED_IDS

            # ---- Round 29 regressions (H1, H2, H3, H4, M1, M2, M4, M5, M6, M7, M8, M9, M10, M11, M12) ----
            # H1 + M1:
            # (a) M1: dissolve and auto-cull with multiple loaded datasets & omitted dataset_ids SUCCEED when no replacement occurred!
            state.performance = prev_perf_r23
            state.max_working_reads = prev_cap_r23
            state.add_dataset("ds_r29_m1", bam_a)
            r_m1_fit = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["ds_r29_m1"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                      "k": 2, "method": "kmeans", "publish": True},
            )
            assert r_m1_fit.status_code == 200
            m1_asgn = r_m1_fit.json()["results"]["ds_r29_m1"]["assignments"]
            assert len(m1_asgn) > 0
            r_m1_diss = client.post(
                "/api/dissolve_cluster?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"current_assignments": {"ds_r29_m1": m1_asgn},
                      "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                      "cluster_to_dissolve": 1},
            )
            assert r_m1_diss.status_code == 200 and not r_m1_diss.json().get("stale")
            assert len(r_m1_diss.json()["results"]["ds_r29_m1"]["assignments"]) == len(m1_asgn)

            # (b) H1: queued dissolve while holding _cluster_state_lock rejects replacement dataset after lock release!
            from routers import clustering as cl_router
            state.add_dataset("ds_r29_h1q", bam_a)
            r_h1q_fit = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["ds_r29_h1q"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                      "k": 2, "method": "kmeans", "publish": True},
            )
            h1q_asgn = r_h1q_fit.json()["results"]["ds_r29_h1q"]["assignments"]
            c_lock = cl_router._cluster_state_lock(state)
            c_lock.acquire()
            q_resp_holder = {}
            def _run_queued_dissolve():
                q_resp_holder["resp"] = client.post(
                    "/api/dissolve_cluster?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={"dataset_ids": ["ds_r29_h1q"], "current_assignments": {"ds_r29_h1q": h1q_asgn},
                          "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                          "cluster_to_dissolve": 1},
                )
            t_q = threading.Thread(target=_run_queued_dissolve)
            t_q.start()
            import time as _t29
            _t29.sleep(0.15)
            state.remove_dataset("ds_r29_h1q")
            state.add_dataset("ds_r29_h1q", bam_r28_m6)
            c_lock.release()
            t_q.join(timeout=10)
            assert q_resp_holder["resp"].status_code == 200
            assert q_resp_holder["resp"].json().get("stale") is True
            assert (state.get_dataset("ds_r29_h1q").cluster_assignments or {}) == {}

            # H2: changing molecule_groups provenance invalidates staged commit handle!
            state.add_dataset("ds_r29_h2", [bam_m2, bam_m4_lib2])
            ds_r29_h2 = state.get_dataset("ds_r29_h2")
            ds_r29_h2.molecule_groups = [[bam_m2, "one"], [bam_m4_lib2, "two"]]
            r_h2_stage = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["ds_r29_h2"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                      "k": 2, "method": "kmeans", "publish": False},
            )
            assert r_h2_stage.status_code == 200
            sid_r29_h2 = r_h2_stage.json()["staged_fit_id"]
            # Change provenance in-place:
            ds_r29_h2.molecule_groups = [[bam_m2, "new"], [bam_m4_lib2, "two"]]
            commit_r29_h2 = clustering_endpoint._commit_staged_cluster_fits(state, [sid_r29_h2])
            assert commit_r29_h2["committed"] is False
            assert (ds_r29_h2.cluster_assignments or {}) == {}

            # H3: trailing colon in viewport result_key ("d" vs "d:") never leaks ":r" into "d".
            state.add_dataset("d_r29c", bam_a)
            state.add_dataset("e_r29c", bam_m2)
            r_h3_colon = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d_r29c", "e_r29c"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "kmeans", "publish": True,
                    "viewports": [
                        {"dataset_id": "d_r29c", "result_key": "d_r29c", "chrom": "chrS", "start": 50_000, "end": 56_000},
                        {"dataset_id": "e_r29c", "result_key": "d_r29c:", "chrom": "chrS", "start": 50_000, "end": 56_000},
                    ],
                },
            )
            assert r_h3_colon.status_code == 200
            d_colon_asgn = state.get_dataset("d_r29c").cluster_assignments
            assert not any(k.startswith(":") for k in d_colon_asgn)
            assert set(r_h3_colon.json()["results"]["d_r29c:"]["assignments"]) == {"r", "r_1", "z"}

            # H4: extra_chroms generated result key colliding with an existing dataset ("d_chrS") is rejected (400)!
            state.add_dataset("d_r29x", bam_a)
            state.add_dataset("d_r29x_chrS", bam_m2)
            state.get_dataset("d_r29x_chrS").cluster_assignments = {"preserve_me": 0}
            r_h4_extra = client.post(
                "/api/cluster_all?chrom=chr19&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d_r29x", "d_r29x_chrS"],
                    "extra_chroms": ["chrS"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "kmeans", "publish": True,
                },
            )
            assert r_h4_extra.status_code == 400
            assert state.get_dataset("d_r29x_chrS").cluster_assignments == {"preserve_me": 0}

            # M2: auto-cull and dissolve do NOT add unfitted numeric-suffix sibling r_1 to exact fit {"r":0,"z":1}!
            state.add_dataset("ds_r29_m2", bam_m2)
            state.get_dataset("ds_r29_m2").cluster_assignments = {"r": 0, "z": 1}
            r_r29_m2 = client.post(
                "/api/auto_cull_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_r29_m2"],
                    "current_assignments": {"ds_r29_m2": {"r": 0, "z": 1}},
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "min_fraction": 0.01, "max_cosine_similarity": 1.0,
                },
            )
            assert r_r29_m2.status_code == 200
            assert set(state.get_dataset("ds_r29_m2").cluster_assignments.keys()) == {"r", "z"}

            # M4: per-window peaks are preserved on publication AND used in dynamic assignment!
            state.add_dataset("ds_r29_m4e", bam_m2)
            state.add_dataset("ds_r29_m4d", bam_a)
            r_r29_m4 = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_r29_m4e", "ds_r29_m4d"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "kmeans", "publish": True,
                    "viewports": [
                        {"dataset_id": "ds_r29_m4e", "result_key": "ds_r29_m4e", "chrom": "chrS", "start": 50_000, "end": 56_000},
                        {"dataset_id": "ds_r29_m4d", "result_key": "ds_r29_m4d", "chrom": "chrS", "start": 50_000, "end": 56_000,
                         "peak_regions": [{"start": 55_000, "end": 55_200, "mode": "accessibility"}]},
                    ],
                },
            )
            assert r_r29_m4.status_code == 200
            assert state.get_dataset("ds_r29_m4d").cluster_peak_regions == [{"start": 55_000, "end": 55_200, "mode": "accessibility"}]

            # M5: ordinary read_ids=["r_1"] is consistent across assign_to_clusters, cluster_all, and compact reads (Standard + Low cap 1)!
            for mode_m5, cap_m5, expected_m5 in [("standard", 0, {"r", "r_1"}), ("low", 1, {"r"})]:
                state.performance = {**prev_perf_r23, "effective": mode_m5, "sample_target": 100}
                state.max_working_reads = cap_m5
                state.clear_cache()
                r_m5_cmp = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_m2&max_reads=20&filter_ids=r_1")
                assert r_m5_cmp.status_code == 200
                assert {rd["id"] for rd in r_m5_cmp.json()["reads"]} == expected_m5
                r_m5_ca = client.post(
                    "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={
                        "dataset_ids": ["ds_m2"],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        "k": 1, "method": "combinatorial", "publish": False,
                        "viewports": [{"dataset_id": "ds_m2", "result_key": "ds_m2", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["r_1"]}],
                    },
                )
                assert r_m5_ca.status_code == 200
                assert set(r_m5_ca.json()["results"]["ds_m2"]["assignments"]) == expected_m5

            # M6: hidden viewport reads do NOT consume Low-memory fit cap=1 slot!
            state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
            state.max_working_reads = 1
            state.clear_cache()
            r_r29_m6 = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_a"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 1, "method": "combinatorial", "publish": False,
                    "exclude_read_ids_by_view": {"ds_a": ["read_0003"]},
                    "viewports": [{"dataset_id": "ds_a", "result_key": "ds_a", "chrom": "chrS", "start": 50_000, "end": 56_000,
                                   "read_ids": ["read_0003", "read_0004"], "exact_read_ids": True}],
                },
            )
            assert r_r29_m6.status_code == 200
            assert set(r_r29_m6.json()["results"]["ds_a"]["assignments"]) == {"read_0004"}

            # M7: insufficient-footprint reads do NOT consume Low-memory named refill cap=2 slots!
            bam_r29_m7 = str(tmp_path / "r29_m7_fp.bam")
            with pysam.AlignmentFile(bam_r29_m7, "wb", header=header_m2) as out:
                for qn, rstart, n_fp in [
                    ("read_0000", 10_000, 60),
                    ("read_0002", 20_000, 60),
                    ("read_0003", 49_500, 10),   # too few footprints (< 55)
                    ("read_0004", 49_510, 10),   # too few footprints (< 55)
                    ("read_0006", 49_520, 60),   # eligible!
                    ("read_0013", 49_530, 60),   # eligible!
                ]:
                    a = pysam.AlignedSegment(pysam.AlignmentHeader.from_dict(header_m2))
                    a.query_name = qn; a.flag = 0; a.reference_id = 0; a.reference_start = rstart; a.mapping_quality = 60
                    a.query_sequence = "A" * 7_000; a.query_qualities = pysam.qualitystring_to_array("I" * 7_000); a.cigar = [(0, 7_000)]
                    step_fp = max(20, (7_000 - 200) // n_fp)
                    ns = [40 + i * step_fp for i in range(n_fp)]
                    a.set_tag("ns", ns); a.set_tag("nl", [10] * n_fp); a.set_tag("nq", [220] * n_fp)
                    out.write(a)
            pysam.index(bam_r29_m7)
            state.add_dataset("ds_r29_m7", bam_r29_m7)
            state.min_footprints = 55
            state.max_working_reads = 2
            state.clear_cache()
            try:
                r_r29_m7 = client.post(
                    "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={
                        "dataset_ids": ["ds_r29_m7"],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        "cluster_patterns": {"0": [1]},
                        "max_distance": 1.0, "publish": False,
                        "viewports": [{
                            "dataset_id": "ds_r29_m7", "result_key": "ds_r29_m7",
                            "chrom": "chrS", "start": 50_000, "end": 56_000,
                            "read_ids": ["read_0000", "read_0002", "read_0003", "read_0004", "read_0006", "read_0013"],
                            "fitted_read_ids": ["read_0000", "read_0002"],
                        }],
                    },
                )
                assert r_r29_m7.status_code == 200
                assert set(r_r29_m7.json()["results"]["ds_r29_m7"]["assignments"]) == {"read_0006", "read_0013"}
            finally:
                state.min_footprints = 0

            # M8: unrestricted refill (ONLY fitted_read_ids, NO read_ids) AND ordinary conjunctive filter_groups
            # both strictly respect Low-memory pre-decode cap!
            state.performance = {**prev_perf_r23, "effective": "low", "sample_target": 100}
            state.max_working_reads = 2
            state.clear_cache()
            decoded_m8_unres = []
            orig_lb_m8 = working_sets._load_broad_reads
            def _spy_lb_m8(*a, **kw):
                rows_b = orig_lb_m8(*a, **kw)
                decoded_m8_unres.append(len(rows_b))
                return rows_b
            monkeypatch.setattr(working_sets, "_load_broad_reads", _spy_lb_m8)
            try:
                r_m8_unres = client.post(
                    "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={
                        "dataset_ids": ["ds_a"],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        "cluster_patterns": {"0": [1]},
                        "max_distance": 1.0, "publish": False,
                        "viewports": [{
                            "dataset_id": "ds_a", "result_key": "ds_a",
                            "chrom": "chrS", "start": 50_000, "end": 56_000,
                            "fitted_read_ids": all_a_ids,
                        }],
                    },
                )
                assert r_m8_unres.status_code == 200
                assert len(r_m8_unres.json()["results"]["ds_a"]["assignments"]) == 2
                assert decoded_m8_unres and max(decoded_m8_unres) <= 2

                decoded_m8_unres.clear()
                r_m8_conj = client.post(
                    "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={
                        "dataset_ids": ["ds_a"],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        "cluster_patterns": {"0": [1]},
                        "max_distance": 1.0, "publish": False,
                        "viewports": [{
                            "dataset_id": "ds_a", "result_key": "ds_a",
                            "chrom": "chrS", "start": 50_000, "end": 56_000,
                            "filter_groups": [["read_0005", "read_0006"], ["read_0006", "read_0007"]],
                        }],
                    },
                )
                assert r_m8_conj.status_code == 200
                assert set(r_m8_conj.json()["results"]["ds_a"]["assignments"]) == {"read_0006"}
                assert decoded_m8_unres and max(decoded_m8_unres) == 1
            finally:
                monkeypatch.setattr(working_sets, "_load_broad_reads", orig_lb_m8)

            # M9: concurrent eviction of named-row cache entry during missing-ID build does not lose hit rows!
            state.performance = {**prev_perf_r23, "effective": "standard", "sample_target": 4000}
            state.max_working_reads = 0
            state.clear_cache()
            state.__dict__.pop("_named_rows_cache", None)
            assert client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_m2&max_reads=20&filter_ids=r").status_code == 200
            orig_nr_ws = _re_m9.named_rows_working_set
            evicted_once = {"done": False}
            def _evict_during_build(st_arg, k_arg, ids_arg, build_fn, *rest, **kw):
                def _wrapped_build(target_ids):
                    res_b = build_fn(target_ids)
                    if not evicted_once["done"]:
                        evicted_once["done"] = True
                        st_arg.__dict__.get("_named_rows_cache", {}).pop(k_arg, None)
                    return res_b
                return orig_nr_ws(st_arg, k_arg, ids_arg, _wrapped_build, *rest, **kw)
            monkeypatch.setattr(_re_m9, "named_rows_working_set", _evict_during_build)
            try:
                r_m9_evict = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ds_m2&max_reads=20&filter_ids=r,z")
                assert r_m9_evict.status_code == 200
                assert {rd["id"] for rd in r_m9_evict.json()["reads"]} == {"r", "r_1", "z"}
            finally:
                monkeypatch.setattr(_re_m9, "named_rows_working_set", orig_nr_ws)

            # M10: switching Standard -> Low clears _named_rows_cache immediately!
            assert bool(state.__dict__.get("_named_rows_cache"))
            perf_svc.apply_mode(state, "low")
            assert not state.__dict__.get("_named_rows_cache")

            # M11: legacy /api/cluster clears stale cluster_preparation_sampling from prior cluster_all!
            perf_svc.apply_mode(state, "standard")
            state.add_dataset("ds_r29_m11", bam_a)
            state.get_dataset("ds_r29_m11").cluster_preparation_sampling = {"method": "bottom_k_qname_v1", "target_names": 3}
            state.stored_peaks = {"chrS": {"start": 50_000, "end": 56_000, "peaks": [[100, 300]]}}
            r_m11 = client.post(
                "/api/cluster?chrom=chrS&start=50000&end=56000&spanning=false&dataset_id=ds_r29_m11",
                json={"peak_indices": [0], "k": 2, "filter_mode": "either"},
            )
            assert r_m11.status_code == 200
            assert state.get_dataset("ds_r29_m11").cluster_preparation_sampling is None

            # M12: invalid viewport with all peaks mode:"off" returns HTTP 400 and preserves existing fit!
            state.add_dataset("ds_r29_m12", bam_a)
            state.get_dataset("ds_r29_m12").cluster_assignments = {"keep_m12": 0}
            r_m12_bad = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["ds_r29_m12"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "off"}],
                    "k": 2, "method": "kmeans", "publish": True,
                    "viewports": [{"dataset_id": "ds_m2", "result_key": "ds_m2", "chrom": "chrS", "start": 50_000, "end": 56_000}],
                },
            )
            assert r_m12_bad.status_code == 400
            assert state.get_dataset("ds_r29_m12").cluster_assignments == {"keep_m12": 0}
        finally:
            state.performance = prev_perf_r23
            state.max_working_reads = prev_cap_r23


def test_round30_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for all Codex Round 30 backend findings (H1–H3, M4–M14)."""
    import threading
    import time
    from pathlib import Path
    from services import clustering_endpoint, compact_read_loader, performance as perf_svc, read_endpoint, read_sets as _rsets
    from tests.test_cluster_refill import state_client

    def _replace_ds(st, ds_id, path):
        if ds_id in st.datasets:
            st.remove_dataset(ds_id)
        st.add_dataset(ds_id, path)

    bam_a = _make_synthetic_bam(tmp_path / "r30_a.bam", n_reads=40)
    bam_b = _make_synthetic_bam(tmp_path / "r30_b.bam", n_reads=40)

    # 4-read replacement BAM (r28_m6_span style) and 3-read alias BAM (r, r_1, z) + second lib BAM.
    import pysam
    def _write_bam(path, records_spec):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrS", "LN": 200_000}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for qname, rstart, rlen, ns, nl in records_spec:
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = "A" * rlen
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                a.set_tag("ns", ns)
                a.set_tag("nl", nl)
                out.write(a)
        pysam.index(str(path))
        return str(path)

    bam_repl = _write_bam(tmp_path / "r30_repl.bam", [
        (f"repl_{i}", 49_500, 7_000, [550 + i * 20, 1200, 2200, 3200, 4200, 5200], [100, 100, 100, 100, 100, 100])
        for i in range(4)
    ])
    bam_alias = _write_bam(tmp_path / "r30_alias.bam", [
        ("r",   49_800, 6_200, [100, 1200, 2200, 3200, 4200, 5900], [100, 100, 100, 100, 100, 100]),
        ("r_1", 49_900, 6_550, [100, 1100, 2100, 3100, 4100, 6350], [100, 100, 100, 100, 100, 100]),
        ("z",   49_950, 6_550, [100, 1050, 2050, 3050, 4050, 6350], [100, 100, 100, 100, 100, 100]),
    ])
    bam_lib2 = _write_bam(tmp_path / "r30_lib2.bam", [
        ("z",   49_900, 6_500, [100, 1100, 2100, 3100, 4100, 6200], [100, 100, 100, 100, 100, 100]),
    ])

    with state_client(standalone_app, {"d": bam_a, "e": bam_b}) as (client, state):
        # --- H1: Atomic single-pass token validation under state_lock blocks dataset replacement between checks ---
        r_init = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d", "e"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "publish": True},
        )
        assert r_init.status_code == 200
        orig_tok_fn = clustering_endpoint._dataset_publish_token
        paused = threading.Event()
        resumed = threading.Event()
        repl_done = threading.Event()
        seen_e = {"count": 0}
        def _hook_tok(root_arg, ds_id_arg):
            tok = orig_tok_fn(root_arg, ds_id_arg)
            if ds_id_arg == "e":
                seen_e["count"] += 1
                # Pause on the 2nd check of "e" (inside _capture_initial_publish_tokens, after pre-queue capture).
                if seen_e["count"] == 2:
                    paused.set()
                    resumed.wait(timeout=2.0)
            return tok
        def _replace_d():
            paused.wait(timeout=2.0)
            # Because _capture_initial_publish_tokens holds state_lock(root), replacing "d"
            # waits until the atomic snapshot completes, then replaces "d" BEFORE final publication!
            _replace_ds(state, "d", bam_repl)
            repl_done.set()
        monkeypatch.setattr(clustering_endpoint, "_dataset_publish_token", _hook_tok)
        try:
            t_repl = threading.Thread(target=_replace_d)
            t_repl.start()
            def _release():
                paused.wait(timeout=2.0)
                time.sleep(0.05)
                resumed.set()
            t_rel = threading.Thread(target=_release)
            t_rel.start()
            r_h1 = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d", "e"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "label_space": "inflight", "publish": True},
            )
            t_rel.join(timeout=5.0)
            t_repl.join(timeout=5.0)
        finally:
            monkeypatch.setattr(clustering_endpoint, "_dataset_publish_token", orig_tok_fn)
        assert repl_done.is_set()
        # Either the replacement blocked until after snapshot and final publish rejected as stale,
        # or completed cleanly before replacement — in NEITHER case may the replacement dataset carry "inflight"!
        assert getattr(state.get_dataset("d"), "cluster_fit_id", None) != "inflight"
        assert not state.get_dataset("d").cluster_assignments

        # --- H2: Queued /api/cluster and /api/assign_to_clusters reject replacement dataset while waiting on lock ---
        _replace_ds(state, "d", bam_a)
        r_scan = client.post("/api/scan_peaks?chrom=chrS&start=50000&end=56000&spanning=false", json={"dataset_ids": ["d"], "execution_engine": "legacy"})
        assert r_scan.status_code == 200 and len(r_scan.json()["peaks"]) > 0
        r_fit_old = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "label_space": "old-run", "publish": True},
        )
        assert r_fit_old.status_code == 200
        old_centroids = r_fit_old.json()["cluster_centroids"]
        old_widths = r_fit_old.json()["cluster_peak_widths"]
        lock = state._cluster_state_lock
        for kind in ("cluster", "assign"):
            _replace_ds(state, "d", bam_a)
            assert lock.acquire(timeout=2.0)
            resp_box = {}
            def _run_queued():
                if kind == "cluster":
                    resp_box["r"] = client.post(
                        "/api/cluster?chrom=chrS&start=50000&end=56000&spanning=false&dataset_id=d",
                        json={"peak_indices": [0], "k": 2},
                    )
                else:
                    resp_box["r"] = client.post(
                        "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                        json={
                            "dataset_ids": ["d"],
                            "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                            "cluster_centroids": old_centroids,
                            "cluster_peak_widths": old_widths,
                            "label_space": "old-run",
                            "publish": True,
                        },
                    )
            th = threading.Thread(target=_run_queued)
            th.start()
            time.sleep(0.15)  # allow request to capture pre-queue tokens and block on _cluster_state_lock
            _replace_ds(state, "d", bam_repl)
            lock.release()
            th.join(timeout=10.0)
            assert resp_box["r"].status_code == 200
            body_q = resp_box["r"].json()
            assert body_q.get("stale") is True and body_q.get("published") is False
            assert not state.get_dataset("d").cluster_assignments
            assert getattr(state.get_dataset("d"), "cluster_fit_id", None) is None

        # --- H3: Native provenance changes clear obsolete published assignments (direct + staged/rollback) ---
        state.add_dataset("d_prov", [bam_alias, bam_lib2])
        rp1 = client.post("/api/lift/provenance/d_prov", json={"molecule_groups": [[bam_alias, "one"], [bam_lib2, "two"]], "joint_dedup": "off"})
        assert rp1.status_code == 200
        rs_stage = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d_prov"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "publish": False, "staged_run_id": "r30-h3"},
        )
        assert rs_stage.status_code == 200
        sf_h3 = rs_stage.json()["staged_fit_id"]
        rc_h3 = client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json={"commit_staged_fits": [sf_h3]})
        assert rc_h3.status_code == 200 and rc_h3.json()["committed"] is True
        assert len(state.get_dataset("d_prov").cluster_assignments) == 4
        rp2 = client.post("/api/lift/provenance/d_prov", json={"molecule_groups": [[bam_alias, "new"], [bam_lib2, "two"]], "joint_dedup": "off"})
        assert rp2.status_code == 200
        # Obsolete assignments must be cleared immediately on provenance change!
        assert not state.get_dataset("d_prov").cluster_assignments
        assert state.get_dataset("d_prov").cluster_fit_id is None
        rb_h3 = client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json={"rollback_staged_fits": [sf_h3]})
        assert rb_h3.status_code == 200
        assert not state.get_dataset("d_prov").cluster_assignments

        # --- M4: Disabled-first window ordering returns HTTP 400 and preserves valid joint fits ---
        _replace_ds(state, "d", bam_a)
        _replace_ds(state, "e", bam_b)
        r_m4_ok = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d", "e"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "publish": True},
        )
        assert r_m4_ok.status_code == 200
        orig_d_n = len(state.get_dataset("d").cluster_assignments)
        orig_e_n = len(state.get_dataset("e").cluster_assignments)
        assert orig_d_n > 0 and orig_e_n > 0
        vp_off = {"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "off"}]}
        vp_on = {"dataset_id": "e", "result_key": "e", "chrom": "chrS", "start": 50_000, "end": 56_000, "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}]}
        for order_vps in ([vp_off, vp_on], [vp_on, vp_off]):
            r_m4_bad = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d", "e"], "peak_regions": [], "k": 2, "method": "kmeans", "publish": True, "viewports": order_vps},
            )
            assert r_m4_bad.status_code == 400
            assert len(state.get_dataset("d").cluster_assignments) == orig_d_n
            assert len(state.get_dataset("e").cluster_assignments) == orig_e_n

        # --- M5: Window-only peaks (top-level peak_regions=[]) dynamically reassign cleanly ---
        vp_m5 = [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "peak_regions": [{"start": 55_000, "end": 55_200, "mode": "accessibility"}]}]
        r_m5_fit = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d"], "peak_regions": [], "k": 2, "method": "combinatorial", "publish": False, "viewports": vp_m5},
        )
        assert r_m5_fit.status_code == 200
        m5_pats = r_m5_fit.json()["cluster_patterns"]
        assert len(r_m5_fit.json()["results"]["d"]["assignments"]) > 0
        r_m5_asgn = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d"], "peak_regions": [], "cluster_patterns": m5_pats, "publish": False, "viewports": vp_m5},
        )
        assert r_m5_asgn.status_code == 200
        assert len(r_m5_asgn.json()["results"]["d"]["assignments"]) > 0

        # --- M6: Shifted window without explicit peak_regions publishes & reassigns shifted genomic coordinates ---
        vp_m6 = [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 52_000, "end": 58_000}]
        r_m6_fit = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "publish": True, "viewports": vp_m6},
        )
        assert r_m6_fit.status_code == 200
        assert state.get_dataset("d").cluster_peak_regions == [{"start": 52_100, "end": 52_300, "mode": "accessibility"}]
        r_m6_asgn = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_centroids": r_m6_fit.json()["cluster_centroids"],
                "cluster_peak_widths": r_m6_fit.json()["cluster_peak_widths"],
                "publish": False,
                "viewports": vp_m6,
            },
        )
        assert r_m6_asgn.status_code == 200
        m6_labels = r_m6_asgn.json()["results"]["d"]["assignments"]
        assert any(lbl >= 0 for lbl in m6_labels.values())
        for rid, lbl in r_m6_fit.json()["results"]["d"]["assignments"].items():
            assert m6_labels.get(rid) == lbl

        # --- M7: Per-window peak modes agree between fitting, publication, and reassignment ---
        vp_m7 = [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "nuc"}]}]
        r_m7_fit = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "combinatorial", "publish": True, "viewports": vp_m7},
        )
        assert r_m7_fit.status_code == 200
        m7_pats = r_m7_fit.json()["cluster_patterns"]
        assert state.get_dataset("d").cluster_peak_regions[0]["mode"] == "nuc"
        r_m7_asgn = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": m7_pats,
                "max_distance": 0.1,
                "publish": False,
                "viewports": vp_m7,
            },
        )
        assert r_m7_asgn.status_code == 200
        m7_asgn = r_m7_asgn.json()["results"]["d"]["assignments"]
        m7_fit_asgn = r_m7_fit.json()["results"]["d"]["assignments"]
        assert m7_fit_asgn and all(m7_asgn.get(rid) == lbl and lbl >= 0 for rid, lbl in m7_fit_asgn.items())

        # --- M8: Warming read cache preserves peak-scan results for ordinary alias filters (r_1_2, r_1) ---
        state.add_dataset("d_al", bam_alias)
        for q_id, exp_n in (("r_1_2", 1), ("r_1", 2)):
            state.clear_cache()
            r_cold = client.post(
                "/api/scan_peaks?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d_al"], "execution_engine": "legacy", "read_ids_by_dataset": {"d_al": [q_id]}},
            )
            assert r_cold.status_code == 200 and r_cold.json()["n_reads"] == exp_n
            # Warm unrestricted cache
            r_warm_all = client.post(
                "/api/scan_peaks?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d_al"], "execution_engine": "legacy"},
            )
            assert r_warm_all.status_code == 200
            r_warm = client.post(
                "/api/scan_peaks?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d_al"], "execution_engine": "legacy", "read_ids_by_dataset": {"d_al": [q_id]}},
            )
            assert r_warm.status_code == 200
            assert r_warm.json()["n_reads"] == r_cold.json()["n_reads"] == exp_n
            assert len(r_warm.json()["peaks"]) == len(r_cold.json()["peaks"])

        # --- M9: Direct compact-read loading (include_cigar=true, min_sv_len=10, etc.) preserves ordinary alias membership ---
        for fid, expected in (("r_1", {"r", "r_1"}), ("r_1_2", {"r_1"})):
            r_ord = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d_al&max_reads=20&filter_ids={fid}")
            r_cig = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d_al&max_reads=20&filter_ids={fid}&include_cigar=true")
            assert r_ord.status_code == 200 and r_cig.status_code == 200
            assert {rd["id"] for rd in r_ord.json()["reads"]} == expected
            assert {rd["id"] for rd in r_cig.json()["reads"]} == expected

        # --- M10: Named-cache trimming never promotes unqueried row IDs into completed filter keys ---
        state.clear_cache()
        big_set = _rsets.register(state, ["r_1_2"] + [f"absent_{i}" for i in range(16_000)])["set_id"]
        r_m10_1 = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d_al&max_reads=20&filter_set={big_set}")
        assert r_m10_1.status_code == 200 and {rd["id"] for rd in r_m10_1.json()["reads"]} == {"r_1"}
        r_m10_warm = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d_al&max_reads=20&filter_ids=r_1")
        assert r_m10_warm.status_code == 200 and {rd["id"] for rd in r_m10_warm.json()["reads"]} == {"r", "r_1"}

        # --- M14: In-flight named_rows_working_set cannot recreate _named_rows_cache after switching to Low ---
        perf_svc.apply_mode(state, "standard")
        state.clear_cache()
        orig_sync = read_endpoint._broad_cache_sync
        switched_m14 = {"done": False}
        def _pause_and_switch_low(st_arg):
            res_sync = orig_sync(st_arg)
            if not switched_m14["done"]:
                switched_m14["done"] = True
                perf_svc.apply_mode(st_arg, "low")
            return res_sync
        monkeypatch.setattr(read_endpoint, "_broad_cache_sync", _pause_and_switch_low)
        try:
            r_m14 = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d_al&max_reads=20&filter_ids=r,z")
            assert r_m14.status_code == 200
        finally:
            monkeypatch.setattr(read_endpoint, "_broad_cache_sync", orig_sync)
        assert state.performance.get("effective") == "low"
        assert not state.__dict__.get("_named_rows_cache")

        # --- M11: Low-memory backfill drops non-spanning "r" strictly without excluding exact sibling "r_1" ---
        prev_cap = state.max_working_reads
        try:
            perf_svc.apply_mode(state, "low")
            state.max_working_reads = 1
            r_m11 = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56300&spanning=true",
                json={
                    "dataset_ids": ["d_al"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "combinatorial", "publish": False,
                    "viewports": [{"dataset_id": "d_al", "result_key": "d_al", "chrom": "chrS", "start": 50_000, "end": 56_300, "read_ids": ["r", "r_1"], "exact_read_ids": True}],
                },
            )
            assert r_m11.status_code == 200
            assert list(r_m11.json()["results"]["d_al"]["assignments"].keys()) == ["r_1"]

            # --- M12 & M13: Demo BAM napa_ddda.bam tests ---
            demo_bam = Path(__file__).resolve().parent.parent / "browser" / "data" / "demo" / "napa_ddda.bam"
            if demo_bam.exists():
                state.add_dataset("demo_r30", str(demo_bam))
                # M12: Low-memory refill with spanning=true, max_terminal_gap=1, cap=1 passes >4 rejected candidates!
                m12_qnames = [
                    "m84046_240619_124816_s1/240062573/ccs",
                    "m84046_240619_124816_s1/247271840/ccs",
                    "m84046_240619_124816_s1/247926939/ccs",
                    "m84046_240619_124816_s1/241176558/ccs",
                    "m84046_240619_124816_s1/155588493/ccs",
                ]
                r_m12 = client.post(
                    "/api/assign_to_clusters?chrom=chr19&start=47514500&end=47518500&spanning=true&max_terminal_gap=1",
                    json={
                        "dataset_ids": ["demo_r30"],
                        "peak_regions": [{"start": 47_514_500, "end": 47_514_700, "mode": "accessibility"}],
                        "cluster_patterns": {"0": [1]},
                        "max_distance": 1.0,
                        "publish": False,
                        "viewports": [{
                            "dataset_id": "demo_r30", "result_key": "demo_r30",
                            "chrom": "chr19", "start": 47_514_500, "end": 47_518_500,
                            "read_ids": m12_qnames,
                        }],
                    },
                )
                assert r_m12.status_code == 200
                assert "m84046_240619_124816_s1/155588493/ccs" in r_m12.json()["results"].get("demo_r30", {}).get("assignments", {})

                # M13: Low-memory direct loads (include_cigar=true) enforce pre-decode cap + conjunctive filter and never cache oversized cohorts!
                perf_svc.apply_mode(state, "standard")
                std_rows = compact_read_loader.build_compact_reads_from_bam(
                    str(demo_bam), "chr19", 47_514_000, 47_518_000,
                    spanning_only=False, include_methylation=False, include_layers=False,
                )
                all_ids = [r["id"] for r in std_rows]
                assert len(all_ids) > 2_000
                s_all = _rsets.register(state, all_ids)["set_id"]
                s_one = _rsets.register(state, [all_ids[-1]])["set_id"]
                perf_svc.apply_mode(state, "low")
                state.max_working_reads = 2_000
                decoded_counts: list[int] = []
                orig_direct_loader = read_endpoint.build_direct_bam_reads
                def _counting_direct_loader(*args, **kwargs):
                    res_l = orig_direct_loader(*args, **kwargs)
                    decoded_counts.append(len(res_l))
                    return res_l
                monkeypatch.setattr(read_endpoint, "build_direct_bam_reads", _counting_direct_loader)
                try:
                    state._methylation_cache.clear()
                    r_m13_cap = client.get(f"/api/reads/compact?chrom=chr19&start=47514000&end=47518000&dataset_id=demo_r30&max_reads=20&include_cigar=true&filter_set={s_all}")
                    assert r_m13_cap.status_code == 200
                    assert decoded_counts and decoded_counts[-1] <= 2_000
                    assert not state._methylation_cache

                    decoded_counts.clear()
                    r_m13_inter = client.get(f"/api/reads/compact?chrom=chr19&start=47514000&end=47518000&dataset_id=demo_r30&max_reads=20&include_cigar=true&filter_set={s_all},{s_one}")
                    assert r_m13_inter.status_code == 200
                    assert decoded_counts and decoded_counts[-1] == 1
                    assert [rd["id"] for rd in r_m13_inter.json()["reads"]] == [all_ids[-1]]
                    assert not state._methylation_cache
                finally:
                    monkeypatch.setattr(read_endpoint, "build_direct_bam_reads", orig_direct_loader)
        finally:
            state.max_working_reads = prev_cap
            perf_svc.apply_mode(state, "standard")


def test_round31_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for all Codex Round 31 backend findings (H1–H5, M1–M5, M8–M9)."""
    import threading
    import time
    from pathlib import Path
    from types import SimpleNamespace
    import pysam
    from services import background_work, clustering_endpoint, performance as perf_svc, read_endpoint, read_sets as _rsets
    from services.figure.tracks import reads as fig_reads
    from tests.test_cluster_refill import state_client

    def _replace_ds(st, ds_id, path):
        if ds_id in st.datasets:
            st.remove_dataset(ds_id)
        st.add_dataset(ds_id, path)

    def _write_bam(path, records_spec):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrS", "LN": 200_000}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for qname, rstart, rlen, ns, nl in records_spec:
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = "A" * rlen
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                a.set_tag("ns", ns)
                a.set_tag("nl", nl)
                out.write(a)
        pysam.index(str(path))
        return str(path)

    bam_a = _make_synthetic_bam(tmp_path / "r31_a.bam", n_reads=40)
    bam_b = _make_synthetic_bam(tmp_path / "r31_b.bam", n_reads=40)
    bam_repl = _write_bam(tmp_path / "r31_repl.bam", [
        (f"repl_{i}", 49_500, 7_000, [100 + i * 20, 1200, 2200, 3200, 4200, 6700], [100, 100, 100, 100, 100, 100])
        for i in range(4)
    ])
    # r aligns through 56350 (passes raw alignment bounds for 50000-56300) but its last footprint ends at 56290 (< 56300)!
    # r_1 aligns through 56450 and its last footprint ends at 56350 (>= 56300).
    bam_span = _write_bam(tmp_path / "r31_span.bam", [
        ("r",   49_800, 6_550, [100, 1200, 2200, 3200, 4200, 6390], [100, 100, 100, 100, 100, 100]),
        ("r_1", 49_900, 6_550, [100, 1100, 2100, 3100, 4100, 6350], [100, 100, 100, 100, 100, 100]),
        ("z",   49_950, 6_550, [100, 1050, 2050, 3050, 4050, 6350], [100, 100, 100, 100, 100, 100]),
    ])
    bam_lib2 = _write_bam(tmp_path / "r31_lib2.bam", [
        ("z",   49_900, 6_550, [100, 1100, 2100, 3100, 4100, 6350], [100, 100, 100, 100, 100, 100]),
    ])
    demo_bam = Path(__file__).resolve().parent.parent / "browser" / "data" / "demo" / "napa_ddda.bam"

    with state_client(standalone_app, {"d": bam_span, "e": bam_b}) as (client, state):
        # --- H2: Dataset replacement during needs_direct_read_load must NEVER contaminate _methylation_cache ---
        orig_needs_direct = read_endpoint.needs_direct_read_load
        swapped_h2 = {"done": False}
        def _hook_needs_direct(*args, **kwargs):
            res_nd = orig_needs_direct(*args, **kwargs)
            if not swapped_h2["done"]:
                swapped_h2["done"] = True
                _replace_ds(state, "d", bam_a)
            return res_nd
        monkeypatch.setattr(read_endpoint, "needs_direct_read_load", _hook_needs_direct)
        try:
            r_h2_1 = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d&max_reads=20&include_cigar=true")
            assert r_h2_1.status_code == 200
        finally:
            monkeypatch.setattr(read_endpoint, "needs_direct_read_load", orig_needs_direct)
        r_h2_2 = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d&max_reads=20&include_cigar=true")
        assert r_h2_2.status_code == 200
        h2_ids = {rd["id"] for rd in r_h2_2.json()["reads"]}
        assert "r" not in h2_ids and "r_1" not in h2_ids and len(h2_ids) == 13

        # --- H3 & H4: Queued publish:false cluster_all (staged) and assign_to_clusters (deferred) reject replaced datasets ---
        _replace_ds(state, "d", bam_a)
        _replace_ds(state, "e", bam_b)
        r_fit_base = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d", "e"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "label_space": "old-run", "publish": True},
        )
        assert r_fit_base.status_code == 200
        base_centroids = r_fit_base.json()["cluster_centroids"]
        base_widths = r_fit_base.json()["cluster_peak_widths"]
        # Hold ALL background worker slots to force publish:false requests into the queue!
        from contextlib import ExitStack
        n_bg = background_work._effective_workers()
        with ExitStack() as stack_h3:
            for _ in range(n_bg):
                stack_h3.enter_context(background_work.worker_slot())
            # H3: queued publish:false staged cluster_all
            h3_box = {}
            def _run_h3():
                h3_box["r"] = client.post(
                    "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={"dataset_ids": ["d", "e"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "label_space": "inflight", "publish": False, "staged_run_id": "pending"},
                )
            t_h3 = threading.Thread(target=_run_h3)
            t_h3.start()
            time.sleep(0.15)
            _replace_ds(state, "d", bam_repl)
        t_h3.join(timeout=10.0)
        assert h3_box["r"].status_code == 200
        h3_body = h3_box["r"].json()
        assert h3_body.get("stale") is True and "staged_fit_id" not in h3_body
        assert not state.get_dataset("d").cluster_assignments

        # H4: queued publish:false deferred assign_to_clusters
        _replace_ds(state, "d", bam_a)
        with ExitStack() as stack_h4:
            for _ in range(n_bg):
                stack_h4.enter_context(background_work.worker_slot())
            h4_box = {}
            def _run_h4():
                h4_box["r"] = client.post(
                    "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={"dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "cluster_centroids": base_centroids, "cluster_peak_widths": base_widths, "label_space": "old-run", "publish": False},
                )
            t_h4 = threading.Thread(target=_run_h4)
            t_h4.start()
            time.sleep(0.15)
            _replace_ds(state, "d", bam_repl)
        t_h4.join(timeout=10.0)
        assert h4_box["r"].status_code == 200
        h4_body = h4_box["r"].json()
        assert h4_body.get("stale") is True and not h4_body.get("results")

        # --- H5: Queued primary/omitted dataset requests never re-resolve to another dataset after removal ---
        _replace_ds(state, "e", bam_b)
        state.remove_dataset("d")
        # Ensure dataset_order is ["d", "e"]
        state.remove_dataset("e")
        state.add_dataset("d", bam_a)
        state.add_dataset("e", bam_b)
        assert state.dataset_order[:2] == ["d", "e"]
        r_scan_h5 = client.post("/api/scan_peaks?chrom=chrS&start=50000&end=56000&spanning=false", json={"dataset_ids": ["d"], "execution_engine": "legacy"})
        assert r_scan_h5.status_code == 200 and len(r_scan_h5.json()["peaks"]) > 0
        r_fit_e = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["e"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "label_space": "preserve-e", "publish": True},
        )
        assert r_fit_e.status_code == 200
        e_orig_assign = dict(state.get_dataset("e").cluster_assignments)
        assert len(e_orig_assign) > 0
        lock = state._cluster_state_lock
        for kind in ("cluster_primary", "cluster_omitted", "cluster_all_primary"):
            state.remove_dataset("e")
            if "d" in state.datasets:
                state.remove_dataset("d")
            state.add_dataset("d", bam_a)
            state.add_dataset("e", bam_b)
            state.get_dataset("e").cluster_assignments = dict(e_orig_assign)
            state.get_dataset("e").cluster_fit_id = "preserve-e"
            assert lock.acquire(timeout=2.0)
            h5_box = {}
            def _run_h5():
                if kind == "cluster_primary":
                    h5_box["r"] = client.post("/api/cluster?chrom=chrS&start=50000&end=56000&spanning=false&dataset_id=primary", json={"peak_indices": [0], "k": 2})
                elif kind == "cluster_omitted":
                    h5_box["r"] = client.post("/api/cluster?chrom=chrS&start=50000&end=56000&spanning=false", json={"peak_indices": [0], "k": 2})
                else:
                    h5_box["r"] = client.post(
                        "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                        json={"dataset_ids": ["primary"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "publish": True},
                    )
            t_h5 = threading.Thread(target=_run_h5)
            t_h5.start()
            time.sleep(0.15)
            state.remove_dataset("d")
            lock.release()
            t_h5.join(timeout=10.0)
            assert h5_box["r"].status_code == 200
            assert h5_box["r"].json().get("stale") is True
            assert state.get_dataset("e").cluster_fit_id == "preserve-e"
            assert state.get_dataset("e").cluster_assignments == e_orig_assign

        # --- M3: Direct loads (CIGAR / min_sv_len) preserve alignment-bounds spanning (B1 #1) in Standard & Low cap 1 ---
        state.add_dataset("d_span", bam_span)
        for mode_name, cap_val in (("standard", 0), ("low", 1)):
            perf_svc.apply_mode(state, mode_name)
            state.max_working_reads = cap_val
            r_ord = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56300&dataset_id=d_span&spanning=true&filter_ids=r,r_1&exact_filter_ids=true")
            r_cig = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56300&dataset_id=d_span&spanning=true&filter_ids=r,r_1&exact_filter_ids=true&include_cigar=true")
            r_sv = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56300&dataset_id=d_span&spanning=true&filter_ids=r,r_1&exact_filter_ids=true&min_sv_len=10")
            assert [rd["id"] for rd in r_ord.json()["reads"]] == ["r_1"]
            assert [rd["id"] for rd in r_cig.json()["reads"]] == (["r", "r_1"] if cap_val == 0 else [rd["id"] for rd in r_sv.json()["reads"]])
            assert len(r_cig.json()["reads"]) == (2 if cap_val == 0 else 1)
            assert len(r_sv.json()["reads"]) == (2 if cap_val == 0 else 1)
        perf_svc.apply_mode(state, "standard")
        state.max_working_reads = 0

        # --- M4: Sibling window inheriting another window's peaks is reassigned cleanly in both orders ---
        _replace_ds(state, "d", bam_a)
        _replace_ds(state, "e", bam_b)
        vp_d = {"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "peak_regions": [{"start": 55_000, "end": 55_200, "mode": "nuc"}]}
        vp_e = {"dataset_id": "e", "result_key": "e", "chrom": "chrS", "start": 50_000, "end": 56_000}
        for vps_order in ([vp_d, vp_e], [vp_e, vp_d]):
            r_m4_fit = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d", "e"], "peak_regions": [], "k": 2, "method": "combinatorial", "publish": False, "viewports": vps_order},
            )
            assert r_m4_fit.status_code == 200
            m4_pats = r_m4_fit.json()["cluster_patterns"]
            assert len(r_m4_fit.json()["results"]["d"]["assignments"]) > 0
            assert len(r_m4_fit.json()["results"]["e"]["assignments"]) > 0
            r_m4_asgn = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d", "e"], "peak_regions": [], "cluster_patterns": m4_pats, "max_distance": 0.1, "publish": False, "viewports": vps_order},
            )
            assert r_m4_asgn.status_code == 200
            assert len(r_m4_asgn.json()["results"]["d"]["assignments"]) > 0
            assert len(r_m4_asgn.json()["results"]["e"]["assignments"]) > 0

        # --- M8: Max gap 0 produces gap0 in headless figure policy key matching browser readPolicyKeyOf ---
        fe_gap0 = {"hideTerminalGaps": True, "terminalGapThreshold": 0, "minFootprints": 5, "minFpQuality": 0, "spanningOnly": False}
        assert fig_reads._read_policy_key_from_fe(fe_gap0, state=state).endswith("|gap0")

        # --- M9: Resubmitting unchanged native provenance preserves valid fit and staged rollback ---
        state.add_dataset("d_m9", [bam_span, bam_lib2])
        prov_body = {"molecule_groups": [[bam_span, "one"], [bam_lib2, "two"]], "joint_dedup": "off"}
        assert client.post("/api/lift/provenance/d_m9", json=prov_body).status_code == 200
        r_m9_p1 = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d_m9"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "label_space": "fit-1", "publish": True},
        )
        assert r_m9_p1.status_code == 200 and len(state.get_dataset("d_m9").cluster_assignments) == 4
        r_m9_st = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d_m9"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "label_space": "fit-2", "publish": False, "staged_run_id": "m9"},
        )
        sf_m9 = r_m9_st.json()["staged_fit_id"]
        assert client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json={"commit_staged_fits": [sf_m9]}).json()["committed"] is True
        assert state.get_dataset("d_m9").cluster_fit_id == "fit-2"
        # Resubmit IDENTICAL provenance: must NOT clear fit-2 or invalidate rollback!
        assert client.post("/api/lift/provenance/d_m9", json=prov_body).status_code == 200
        assert state.get_dataset("d_m9").cluster_fit_id == "fit-2"
        assert len(state.get_dataset("d_m9").cluster_assignments) == 4
        rb_m9 = client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json={"rollback_staged_fits": [sf_m9]}).json()
        assert rb_m9["rolled_back"] is True and rb_m9["rolled_back_datasets"] == ["d_m9"]
        assert state.get_dataset("d_m9").cluster_fit_id == "fit-1"
        assert len(state.get_dataset("d_m9").cluster_assignments) == 4

        # --- H1, M1, M2: Demo BAM napa_ddda.bam tests in Low memory ---
        if demo_bam.exists():
            state.add_dataset("demo_r31", str(demo_bam))
            prev_cap = state.max_working_reads
            try:
                perf_svc.apply_mode(state, "low")
                # H1: Reverse-strand legacy BAM read in Low memory (both ordinary and include_cigar=true)
                q_rev = "m84046_240619_124816_s1/254284709/ccs"
                r_h1_ord = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r31&exact_filter_ids=true&filter_ids={q_rev}")
                r_h1_cig = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r31&exact_filter_ids=true&filter_ids={q_rev}&include_cigar=true")
                assert [rd["id"] for rd in r_h1_ord.json()["reads"]] == [q_rev]
                assert [rd["id"] for rd in r_h1_cig.json()["reads"]] == [q_rev]

                # M1: Low memory cap 1 with strand=GA skips CT read before consuming cap slot (compact + cluster_all + assign)
                state.max_working_reads = 1
                q_ct = "m84046_240619_124816_s1/240062573/ccs"
                q_ga = "m84046_240619_124816_s1/211553569/ccs"
                for pair in ([q_ct, q_ga], [q_ga, q_ct]):
                    fstr = ",".join(pair)
                    r_m1_c = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r31&exact_filter_ids=true&filter_ids={fstr}&strand=GA")
                    r_m1_cig = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r31&exact_filter_ids=true&filter_ids={fstr}&strand=GA&include_cigar=true")
                    assert [rd["id"] for rd in r_m1_c.json()["reads"]] == [q_ga]
                    assert [rd["id"] for rd in r_m1_cig.json()["reads"]] == [q_ga]
                    r_m1_fit = client.post(
                        "/api/cluster_all?chrom=chr19&start=47514500&end=47518500&spanning=false",
                        json={
                            "dataset_ids": ["demo_r31"],
                            "peak_regions": [{"start": 47_514_500, "end": 47_514_700, "mode": "accessibility"}],
                            "k": 2, "method": "combinatorial", "publish": False,
                            "viewports": [{"dataset_id": "demo_r31", "result_key": "demo_r31", "chrom": "chr19", "start": 47_514_500, "end": 47_518_500, "read_ids": pair, "exact_read_ids": True, "strand": "GA"}],
                        },
                    )
                    assert list(r_m1_fit.json()["results"]["demo_r31"]["assignments"].keys()) == [q_ga]

                # M2: Native provenance on demo BAM still uses Low-memory direct decode scope for ordinary QNAME filter (1 decoded, not 3199)!
                state.max_working_reads = 2_000
                assert client.post("/api/lift/provenance/demo_r31", json={"molecule_groups": [[str(demo_bam), "one"]], "joint_dedup": "off"}).status_code == 200
                state.clear_cache()
                decoded_m2: list[int] = []
                orig_direct = read_endpoint.build_direct_bam_reads
                def _count_m2(*args, **kwargs):
                    out = orig_direct(*args, **kwargs)
                    decoded_m2.append(len(out))
                    return out
                monkeypatch.setattr(read_endpoint, "build_direct_bam_reads", _count_m2)
                try:
                    r_m2 = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r31&include_cigar=true&filter_ids={q_ct}")
                    assert r_m2.status_code == 200
                    assert len(r_m2.json()["reads"]) == 1
                    assert decoded_m2 and decoded_m2[-1] == 1
                finally:
                    monkeypatch.setattr(read_endpoint, "build_direct_bam_reads", orig_direct)
            finally:
                state.max_working_reads = prev_cap
                perf_svc.apply_mode(state, "standard")


def test_round32_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for all Codex Round 32 findings (H1–H4, M1–M7)."""
    import threading
    import time
    from pathlib import Path
    from types import SimpleNamespace
    import pysam
    from services import performance as perf_svc, read_endpoint
    from services.figure.tracks import reads as fig_reads
    from tests.test_cluster_refill import state_client

    def _write_bam(path, records_spec, *, chrom="chrS", chrom_len=200_000):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for spec in records_spec:
                qname, rstart, rlen, ns, nl = spec[:5]
                extra_tags = spec[5] if len(spec) > 5 else {}
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = "A" * rlen
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                if ns is not None:
                    a.set_tag("ns", ns)
                    a.set_tag("nl", nl)
                for tk, tv in extra_tags.items():
                    a.set_tag(tk, tv)
                out.write(a)
        pysam.index(str(path))
        return str(path)

    bam_a = _make_synthetic_bam(tmp_path / "r32_a.bam", n_reads=40)
    bam_b = _make_synthetic_bam(tmp_path / "r32_b.bam", n_reads=40)
    # r aligns to 56350, last footprint ends at 56290 (< 56300); r_1 & z span [50000, 56300]
    bam_span = _write_bam(tmp_path / "r32_span.bam", [
        ("r",   49_800, 6_550, [100, 1200, 2200, 3200, 4200, 6390], [100, 100, 100, 100, 100, 100]),
        ("r_1", 49_900, 6_550, [100, 1100, 2100, 3100, 4100, 6350], [100, 100, 100, 100, 100, 100]),
        ("z",   49_950, 6_550, [50,  1050, 2050, 3050, 4050, 6350], [100, 100, 100, 100, 100, 100]),
    ])
    bam_lib2 = _write_bam(tmp_path / "r32_lib2.bam", [
        ("z",   49_900, 6_550, [100, 1100, 2100, 3100, 4100, 6350], [100, 100, 100, 100, 100, 100]),
    ])
    # Shallow 3-read DAF BAM (H4)
    bam_daf = _write_bam(tmp_path / "r32_daf.bam", [
        ("ct1",   10, 750, [50, 250, 500], [80, 80, 80], {"st": "CT"}),
        ("ga1",   10, 750, [50, 250, 500], [80, 80, 80], {"st": "GA"}),
        ("plain", 10, 750, [50, 250, 500], [80, 80, 80], {}),
    ], chrom="chrS_MATERNAL", chrom_len=2000)
    demo_bam = Path(__file__).resolve().parent.parent / "browser" / "data" / "demo" / "napa_ddda.bam"

    with state_client(standalone_app, {"d": bam_a, "e": bam_b}) as (client, state):
        # --- H1: Queued assign_to_clusters behind rollback cannot resurrect rolled-back fit ---
        perf_svc.apply_mode(state, "low")
        try:
            r_st = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "kmeans", "label_space": "cancelled", "publish": False, "staged_run_id": "r32-h1"},
            )
            sf_h1 = r_st.json()["staged_fit_id"]
            c_cent = r_st.json()["cluster_centroids"]
            c_wid = r_st.json()["cluster_peak_widths"]
            assert client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json={"commit_staged_fits": [sf_h1]}).json()["committed"] is True
            assert len(state.get_dataset("d").cluster_assignments) > 0
            lock = state._cluster_state_lock
            assert lock.acquire(timeout=2.0)
            rb_box, asgn_box = {}, {}
            def _do_rb():
                rb_box["r"] = client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json={"rollback_staged_fits": [sf_h1]})
            def _do_asgn():
                asgn_box["r"] = client.post(
                    "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={"dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "cluster_centroids": c_cent, "cluster_peak_widths": c_wid, "label_space": "cancelled", "publish": True},
                )
            t_rb = threading.Thread(target=_do_rb)
            t_asgn = threading.Thread(target=_do_asgn)
            t_rb.start()
            time.sleep(0.1)
            t_asgn.start()
            time.sleep(0.15)
            lock.release()
            t_rb.join(timeout=10.0)
            t_asgn.join(timeout=10.0)
            assert rb_box["r"].json()["rolled_back"] is True
            assert asgn_box["r"].json().get("stale") is True
            assert not state.get_dataset("d").cluster_assignments
        finally:
            perf_svc.apply_mode(state, "standard")

        # --- H3: Qualified read_ids + ordinary filter_groups retains z in Low memory (never erases fit) ---
        state.add_dataset("d_h3", [bam_span, bam_lib2])
        assert client.post("/api/lift/provenance/d_h3", json={"molecule_groups": [[bam_span, "one"], [bam_lib2, "two"]], "joint_dedup": "off"}).status_code == 200
        r_h3_base = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d_h3"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 3, "method": "kmeans", "publish": True},
        )
        assert r_h3_base.status_code == 200 and len(state.get_dataset("d_h3").cluster_assignments) == 4
        # Find a qualified z analysis_id from compact reads
        c_rows = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d_h3&max_reads=20").json()["reads"]
        qz = next(r["analysis_id"] for r in c_rows if r["id"] == "z")
        perf_svc.apply_mode(state, "low")
        try:
            r_h3_low = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d_h3"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "kmeans", "publish": False, "staged_run_id": "r32-h3",
                    "viewports": [{"dataset_id": "d_h3", "result_key": "d_h3", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": [qz], "exact_read_ids": True, "filter_groups": [["z"]]}],
                },
            )
            assert r_h3_low.status_code == 200
            assert list(r_h3_low.json()["results"]["d_h3"]["assignments"].keys()) == [qz]
        finally:
            perf_svc.apply_mode(state, "standard")

        # --- H4: Strand-only Low-memory requests on shallow 3-read DAF BAM retain ct1 / ga1 without hash-dropping ---
        state.add_dataset("d_daf", bam_daf)
        perf_svc.apply_mode(state, "low")
        try:
            for st_name, exp_id in (("CT", "ct1"), ("GA", "ga1")):
                r_c = client.get(f"/api/reads/compact?chrom=chrS_MATERNAL&start=0&end=800&dataset_id=d_daf&min_footprints=0&spanning=false&strand={st_name}")
                r_cig = client.get(f"/api/reads/compact?chrom=chrS_MATERNAL&start=0&end=800&dataset_id=d_daf&min_footprints=0&spanning=false&strand={st_name}&include_cigar=true")
                assert [rd["id"] for rd in r_c.json()["reads"]] == [exp_id]
                assert [rd["id"] for rd in r_cig.json()["reads"]] == [exp_id]
            r_daf_fit = client.post(
                "/api/cluster_all?chrom=chrS_MATERNAL&start=0&end=800&spanning=false&min_footprints=0",
                json={
                    "dataset_ids": ["d_daf"],
                    "peak_regions": [{"start": 300, "end": 400, "mode": "accessibility"}],
                    "k": 2, "method": "combinatorial", "publish": False,
                    "viewports": [{"dataset_id": "d_daf", "result_key": "d_daf", "chrom": "chrS_MATERNAL", "start": 0, "end": 800, "strand": "GA"}],
                },
            )
            assert list(r_daf_fit.json()["results"]["d_daf"]["assignments"].keys()) == ["ga1"]
        finally:
            perf_svc.apply_mode(state, "standard")

        # --- M3: Batched /api/reads/compact_all direct load matches single /api/reads/compact alignment-bounds spanning ---
        state.add_dataset("d_m3", bam_span)
        r_single = client.get("/api/reads/compact?dataset_id=d_m3&chrom=chrS&start=50000&end=56300&spanning=true&max_reads=20&min_footprints=5&include_duplicates=true")
        r_batch = client.get("/api/reads/compact_all?dataset_ids=d_m3,e&chrom=chrS&start=50000&end=56300&spanning=true&max_reads=20&min_footprints=5&include_duplicates=true")
        assert r_single.status_code == 200 and r_batch.status_code == 200
        d_m3_res = r_batch.json()["datasets"]["d_m3"]
        assert {rd["id"] for rd in r_single.json()["reads"]} == {"r", "r_1", "z"}
        assert {rd["id"] for rd in d_m3_res["reads"]} == {"r", "r_1", "z"}
        assert d_m3_res["total_spanning"] == r_single.json()["total_spanning"] == 3

        # --- M4: Inherited TF peaks normalize to accessibility identically in combinatorial fit and assign_to_clusters ---
        vp_tf = {"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "peak_regions": [{"start": 50_100, "end": 50_130, "mode": "tf"}]}
        vp_inh = {"dataset_id": "e", "result_key": "e", "chrom": "chrS", "start": 50_000, "end": 56_000}
        r_m4_fit = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d", "e"], "peak_regions": [], "k": 2, "method": "combinatorial", "publish": False, "viewports": [vp_tf, vp_inh]},
        )
        assert r_m4_fit.status_code == 200
        m4_pats = r_m4_fit.json()["cluster_patterns"]
        r_m4_asgn = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d", "e"], "peak_regions": [], "cluster_patterns": m4_pats, "max_distance": 0.1, "publish": False, "viewports": [vp_tf, vp_inh]},
        )
        assert r_m4_asgn.status_code == 200
        for key in ("d", "e"):
            fit_a = r_m4_fit.json()["results"][key]["assignments"]
            asgn_a = r_m4_asgn.json()["results"][key]["assignments"]
            assert fit_a and all(asgn_a.get(rid) == lbl for rid, lbl in fit_a.items())

        # --- M5 (updated for Round 34 H5): Server-side notebook filter preserves single-level ordinary filter_group without sibling widening ---
        r_m5_nb = client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["read_0003"]})
        assert r_m5_nb.status_code == 200
        try:
            r_m5_fit = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "kmeans", "publish": False,
                    "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "filter_groups": [["read_0003"]]}],
                },
            )
            assert r_m5_fit.status_code == 200
            assert list(r_m5_fit.json()["results"]["d"]["assignments"].keys()) == ["read_0003"]
        finally:
            client.delete("/api/jupyter/filter?dataset_id=d")

        # --- M6 (headless): Nested ordinary suffix filters (r_1 AND r_1_2) retain r_1 under Low cap 1 ---
        prev_cap = state.max_working_reads
        try:
            perf_svc.apply_mode(state, "low")
            state.max_working_reads = 1
            class _DummyData:
                def __init__(self):
                    self._c = {}
                def get(self, k, fn):
                    if k not in self._c:
                        self._c[k] = fn()
                    return self._c[k]
            p_m6 = SimpleNamespace(
                id="p_m6", state_key="d_m3", dataset_id="d_m3", strand=None, region=None,
                dataset={"id": "d_m3", "data_type": "bam", "available_layers": {"footprint": True}},
            )
            spec_m6 = SimpleNamespace(panels=[p_m6], max_reads=None, panel_max_reads=lambda _p: 20)
            for pf, nf in ((["r_1"], ["r_1_2"]), (["r_1_2"], ["r_1"])):
                fe_m6 = {
                    "chrom": "chrS", "start": 50_000, "end": 56_000,
                    "datasets": [{"id": "d_m3", "data_type": "bam"}],
                    "panels": [{"id": "p_m6", "contentType": "dataset", "datasetId": "d_m3", "stateKey": "d_m3"}],
                    "filteredReadIds": {"d_m3": pf},
                    "jupyterReadFilter": {"d_m3": nf},
                    "spanningOnly": False,
                }
                ctx_m6 = SimpleNamespace(
                    fe=fe_m6, spec=spec_m6, panel=p_m6, state=state, data=_DummyData(),
                    chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000),
                )
                disp_m6 = fig_reads._compute_display(ctx_m6)
                assert [r["id"] for r in disp_m6["reads"]] == ["r_1"]
        finally:
            state.max_working_reads = prev_cap
            perf_svc.apply_mode(state, "standard")

        # --- H2, M1, M2: Demo BAM Low-memory strand cache isolation, SA-tagged strand skip, and cached strand zoom ---
        if demo_bam.exists():
            state.add_dataset("demo_r32", str(demo_bam))
            prev_cap = state.max_working_reads
            try:
                perf_svc.apply_mode(state, "low")
                # H2: Strand-filtered Low-memory working set must NEVER contaminate unfiltered working-set cache!
                r_u1 = client.get("/api/reads/compact?dataset_id=demo_r32&chrom=chr19&start=47514500&end=47714500&spanning=false&max_reads=5000&include_methylation=true&full_working_set=true")
                n_u1 = len(r_u1.json()["reads"])
                r_ga = client.get("/api/reads/compact?dataset_id=demo_r32&chrom=chr19&start=47514500&end=47714500&spanning=false&max_reads=5000&include_methylation=true&full_working_set=true&strand=GA")
                assert len(r_ga.json()["reads"]) < n_u1
                r_u2 = client.get("/api/reads/compact?dataset_id=demo_r32&chrom=chr19&start=47514500&end=47714500&spanning=false&max_reads=5000&include_methylation=true&full_working_set=true")
                assert len(r_u2.json()["reads"]) == n_u1

                # M1: Wrong-strand SA-tagged primary (110036684 CT+SA) must not consume cap=1 slot ahead of 186583257 (GA)
                state.max_working_reads = 1
                q_sa_ct = "m84046_240619_124816_s1/110036684/ccs"
                q_ok_ga = "m84046_240619_124816_s1/186583257/ccs"
                for pair in ([q_sa_ct, q_ok_ga], [q_ok_ga, q_sa_ct]):
                    fstr = ",".join(pair)
                    r_m1 = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r32&strand=GA&exact_filter_ids=true&include_methylation=true&filter_ids={fstr}")
                    r_m1_c = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r32&strand=GA&exact_filter_ids=true&include_methylation=true&include_cigar=true&filter_ids={fstr}")
                    assert [rd["id"] for rd in r_m1.json()["reads"]] == [q_ok_ga]
                    assert [rd["id"] for rd in r_m1_c.json()["reads"]] == [q_ok_ga]

                # M2: Tight 10bp zoom in Low memory preserves previously established cached GA strand call!
                state.max_working_reads = 2_000
                q_zoom = "m84046_240619_124816_s1/216929201/ccs"
                r_z1 = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r32&strand=GA&exact_filter_ids=true&filter_ids={q_zoom}")
                assert [rd["id"] for rd in r_z1.json()["reads"]] == [q_zoom]
                r_z2 = client.get(f"/api/reads/compact?chrom=chr19&start=47515000&end=47515010&dataset_id=demo_r32&strand=GA&exact_filter_ids=true&filter_ids={q_zoom}")
                r_z2_c = client.get(f"/api/reads/compact?chrom=chr19&start=47515000&end=47515010&dataset_id=demo_r32&strand=GA&exact_filter_ids=true&include_cigar=true&filter_ids={q_zoom}")
                assert [rd["id"] for rd in r_z2.json()["reads"]] == [q_zoom]
                assert [rd["id"] for rd in r_z2_c.json()["reads"]] == [q_zoom]
            finally:
                state.max_working_reads = prev_cap
                perf_svc.apply_mode(state, "standard")


def test_round33_all_backend_regressions(tmp_path, standalone_app):
    """Regression coverage for Codex Round 33 backend findings (H1, H5, H6, M1, M2, M3/M4 headless, M6, M7, L2)."""
    from pathlib import Path
    from types import SimpleNamespace
    import pysam
    from services import clustering_endpoint as ce, performance as perf_svc
    from services.figure.tracks import reads as fig_reads
    from tests.test_cluster_refill import state_client

    def _write_bam(path, records_spec, *, chrom="chrS", chrom_len=120_000):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for qname, rstart, rlen, ns, nl in records_spec:
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = "A" * rlen
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                a.set_tag("ns", ns)
                a.set_tag("nl", nl)
                out.write(a)
        pysam.index(str(path))
        return str(path)

    bam_ord = _write_bam(tmp_path / "r33_ord.bam", [
        ("r",   49_800, 6_500, [100, 1200, 2200, 3200, 4200, 6350], [100, 100, 100, 100, 100, 100]),
        ("r_1", 49_900, 6_500, [100, 1100, 2100, 3100, 4100, 6350], [100, 100, 100, 100, 100, 100]),
        ("z",   49_950, 6_500, [100, 1050, 2050, 3050, 4050, 6350], [100, 100, 100, 100, 100, 100]),
    ])
    bam_other = _make_synthetic_bam(tmp_path / "r33_other.bam", n_reads=12)
    demo_bam = Path(__file__).resolve().parent.parent / "browser" / "data" / "demo" / "napa_ddda.bam"

    with state_client(standalone_app, {"d": bam_ord, "e": bam_other}) as (client, state):
        # --- H1: Empty staged lifecycle requests never fall through to _publish_empty_fit ---
        r_pub = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d", "e"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "combinatorial", "publish": True},
        )
        assert r_pub.status_code == 200
        d_before = (dict(state.get_dataset("d").cluster_assignments), state.get_dataset("d").cluster_fit_id)
        e_before = (dict(state.get_dataset("e").cluster_assignments), state.get_dataset("e").cluster_fit_id)
        assert len(d_before[0]) == 3 and len(e_before[0]) > 0
        for empty_body, flag_key in (
            ({"check_staged_commit_receipts": []}, "committed"),
            ({"commit_staged_fits": []}, "committed"),
            ({"rollback_staged_fits": []}, "rolled_back"),
            ({"finalize_staged_fits": []}, "finalized"),
        ):
            r_emp = client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json=empty_body)
            assert r_emp.status_code == 200 and r_emp.json().get(flag_key) is False
            assert (dict(state.get_dataset("d").cluster_assignments), state.get_dataset("d").cluster_fit_id) == d_before
            assert (dict(state.get_dataset("e").cluster_assignments), state.get_dataset("e").cluster_fit_id) == e_before

        # --- L2: Staged-fit TTL enforced on commit even without staging another fit ---
        r_ttl = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "combinatorial", "publish": False, "staged_run_id": "r33-ttl"},
        )
        sf_ttl = r_ttl.json()["staged_fit_id"]
        root = ce._staged_fits_root(state)
        root._staged_cluster_run_times["r33-ttl"] -= (ce._STAGED_FIT_TTL_SEC + 10.0)
        r_ttl_commit = client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json={"commit_staged_fits": [sf_ttl]})
        assert r_ttl_commit.status_code == 200 and r_ttl_commit.json().get("committed") is False

        # --- M6: Explicit viewport IDs respect active server-side notebook filter in Standard and Low modes ---
        assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
        try:
            for mode in ("standard", "low"):
                perf_svc.apply_mode(state, mode)
                r_m6_exact = client.post(
                    "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={
                        "dataset_ids": ["d"],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        "k": 2, "method": "combinatorial", "publish": False,
                        "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["r_1"], "exact_read_ids": True}],
                    },
                )
                assert r_m6_exact.status_code == 200
                assert r_m6_exact.json()["results"]["d"]["assignments"] == {}
        finally:
            perf_svc.apply_mode(state, "standard")
            client.delete("/api/jupyter/filter?dataset_id=d")

        # --- M7: Public cluster_focus applies BEFORE Low-memory working cap (ordinary, CIGAR, and +exact filter_ids) ---
        state.get_dataset("d").cluster_assignments = {"r": 0, "r_1": 1, "z": 2}
        prev_cap = state.max_working_reads
        try:
            perf_svc.apply_mode(state, "low")
            state.max_working_reads = 1
            for cf, exp_id in ((0, "r"), (1, "r_1"), (2, "z")):
                r_cf = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d&spanning=false&cluster_focus={cf}")
                r_cf_cig = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d&spanning=false&cluster_focus={cf}&include_cigar=true")
                r_cf_filt = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d&spanning=false&cluster_focus={cf}&include_cigar=true&exact_filter_ids=true&filter_ids=r,r_1,z")
                assert [rd["id"] for rd in r_cf.json()["reads"]] == [exp_id]
                assert [rd["id"] for rd in r_cf_cig.json()["reads"]] == [exp_id]
                assert [rd["id"] for rd in r_cf_filt.json()["reads"]] == [exp_id]
        finally:
            state.max_working_reads = prev_cap
            perf_svc.apply_mode(state, "standard")

        # --- M2: Circular working set preserves exact_read_ids under cap=1 ---
        prev_circ = dict(getattr(state, "circular_chroms", {}) or {})
        prev_cap = state.max_working_reads
        try:
            state.circular_chroms = {"chrS": {"size": 120_000}}
            perf_svc.apply_mode(state, "low")
            state.max_working_reads = 1
            r_circ_c = client.get("/api/reads/compact?chrom=chrS&start=119900&end=176000&dataset_id=d&spanning=false&exact_filter_ids=true&filter_ids=r_1")
            assert [rd["id"] for rd in r_circ_c.json()["reads"]] == ["r_1"]
            r_circ_fit = client.post(
                "/api/cluster_all?chrom=chrS&start=119900&end=176000&spanning=false",
                json={
                    "dataset_ids": ["d"],
                    "peak_regions": [{"start": 170_100, "end": 170_300, "mode": "accessibility"}],
                    "k": 2, "method": "combinatorial", "publish": False,
                    "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 119_900, "end": 176_000, "read_ids": ["r_1"], "exact_read_ids": True}],
                },
            )
            assert list(r_circ_fit.json()["results"]["d"]["assignments"].keys()) == ["r_1"]
        finally:
            state.circular_chroms = prev_circ
            state.max_working_reads = prev_cap
            perf_svc.apply_mode(state, "standard")

        # --- M3 & M4 (headless): Single nested filter r_1_2 keeps r_1 under cap=1; focused refill on panel r + notebook r_1_2 refills r_1 ---
        prev_cap = state.max_working_reads
        try:
            perf_svc.apply_mode(state, "low")
            state.max_working_reads = 1
            class _DummyData:
                def __init__(self):
                    self._c = {}
                def get(self, k, fn):
                    if k not in self._c:
                        self._c[k] = fn()
                    return self._c[k]
            p_h = SimpleNamespace(
                id="p_h", state_key="d", dataset_id="d", strand=None, region=None,
                dataset={"id": "d", "data_type": "bam", "available_layers": {"footprint": True}},
            )
            spec_h = SimpleNamespace(panels=[p_h], max_reads=None, panel_max_reads=lambda _p: 20)
            fe_m3 = {
                "chrom": "chrS", "start": 50_000, "end": 56_000,
                "datasets": [{"id": "d", "data_type": "bam"}],
                "panels": [{"id": "p_h", "contentType": "dataset", "datasetId": "d", "stateKey": "d"}],
                "filteredReadIds": {"d": ["r_1_2"]},
                "spanningOnly": False,
            }
            ctx_m3 = SimpleNamespace(fe=fe_m3, spec=spec_h, panel=p_h, state=state, data=_DummyData(),
                                     chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000))
            assert [r["id"] for r in fig_reads._compute_display(ctx_m3)["reads"]] == ["r_1"]

            # M4: Headless focused refill with panel r + notebook r_1_2 + focus cluster {z} refills r_1
            state.max_working_reads = 20
            fe_m4 = {
                "chrom": "chrS", "start": 50_000, "end": 56_000,
                "datasets": [{"id": "d", "data_type": "bam"}],
                "panels": [{"id": "p_h", "contentType": "dataset", "datasetId": "d", "stateKey": "d"}],
                "filteredReadIds": {"d": ["r"]},
                "jupyterReadFilter": {"d": ["r_1_2"]},
                "clusterAssignments": {"d": {"z": 0}},
                "clusterFocus": {"d": [0]},
                "clusterRefill": True,
                "clusterModelSignature": "sig-r33-m4",
                "clusterPatterns": {"0": [1]},
                "clusterPeakRegions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "clusterLabelSpace": {"d": "fit-m4"},
                "clusterModelLabelSpace": "fit-m4",
                "clusterRefillMaxDistance": 1.0,
                "spanningOnly": False,
            }
            ctx_m4 = SimpleNamespace(fe=fe_m4, spec=spec_h, panel=p_h, state=state, data=_DummyData(),
                                     chrom="chrS", start=50_000, end=56_000, region=("chrS", 50_000, 56_000))
            st_m4 = fig_reads.drawn_panel_state(ctx_m4)
            assert "r_1" in st_m4["assignments"]
        finally:
            state.max_working_reads = prev_cap
            perf_svc.apply_mode(state, "standard")

        # --- H5, H6, M1: Multi-library qualified Low-memory strand caching, cap-after-strand, and CIGAR qualified filter ---
        if demo_bam.exists():
            state.add_dataset("demo_ml", [str(demo_bam), bam_other])
            assert client.post(
                "/api/lift/provenance/demo_ml",
                json={"molecule_groups": [[str(demo_bam), "lib1"], [bam_other, "lib2"]], "joint_dedup": "off"},
            ).status_code == 200
            prev_cap = state.max_working_reads
            try:
                perf_svc.apply_mode(state, "low")
                # H5: Wide window establishes cached qualified GA call; 10bp zoom retains it for compact, CIGAR, and fit
                q_zoom = "m84046_240619_124816_s1/216929201/ccs"
                r_w = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_ml&strand=GA&exact_filter_ids=true&filter_ids={q_zoom}")
                assert [rd["id"] for rd in r_w.json()["reads"]] == [q_zoom]
                r_n = client.get(f"/api/reads/compact?chrom=chr19&start=47515000&end=47515010&dataset_id=demo_ml&strand=GA&exact_filter_ids=true&filter_ids={q_zoom}")
                r_nc = client.get(f"/api/reads/compact?chrom=chr19&start=47515000&end=47515010&dataset_id=demo_ml&strand=GA&exact_filter_ids=true&include_cigar=true&filter_ids={q_zoom}")
                assert [rd["id"] for rd in r_n.json()["reads"]] == [q_zoom]
                assert [rd["id"] for rd in r_nc.json()["reads"]] == [q_zoom]
                r_nf = client.post(
                    "/api/cluster_all?chrom=chr19&start=47515000&end=47515010&spanning=false",
                    json={
                        "dataset_ids": ["demo_ml"],
                        "peak_regions": [{"start": 47_515_002, "end": 47_515_008, "mode": "accessibility"}],
                        "k": 2, "method": "combinatorial", "publish": False,
                        "viewports": [{"dataset_id": "demo_ml", "result_key": "demo_ml", "chrom": "chr19", "start": 47_515_000, "end": 47_515_010, "read_ids": [q_zoom], "exact_read_ids": True, "strand": "GA"}],
                    },
                )
                assert len(r_nf.json()["results"]["demo_ml"]["assignments"]) == 1

                # H6 & M1: Qualified 2-ID mixed-strand cohort {GA, CT} with strand=GA and cap=1 retains GA
                target_qnames = [
                    "m84046_240619_124816_s1/211553569/ccs",
                    "m84046_240619_124816_s1/240062573/ccs",
                    "m84046_240619_124816_s1/225185364/ccs",
                ]
                all_rows = client.get(
                    f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_ml&max_reads=50&include_methylation=true&exact_filter_ids=true&filter_ids={','.join(target_qnames)}"
                ).json()["reads"]
                by_id = {rd["id"]: rd["analysis_id"] for rd in all_rows}
                qa_ga = by_id[target_qnames[0]]
                qa_ct = by_id[target_qnames[1]]
                qa_m1 = by_id[target_qnames[2]]
                state.max_working_reads = 1
                rs_pair = client.post("/api/read_sets", json={"ids": [qa_ga, qa_ct]}).json()["set_id"]
                r_h6 = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_ml&strand=GA&exact_filter_ids=true&filter_set={rs_pair}")
                assert [rd["analysis_id"] for rd in r_h6.json()["reads"]] == [qa_ga]
                r_h6_fit = client.post(
                    "/api/cluster_all?chrom=chr19&start=47514500&end=47518500&spanning=false",
                    json={
                        "dataset_ids": ["demo_ml"],
                        "peak_regions": [{"start": 47_515_000, "end": 47_515_200, "mode": "accessibility"}],
                        "k": 2, "method": "combinatorial", "publish": False,
                        "viewports": [{"dataset_id": "demo_ml", "result_key": "demo_ml", "chrom": "chr19", "start": 47_514_500, "end": 47_518_500, "read_ids": [qa_ga, qa_ct], "exact_read_ids": True, "strand": "GA"}],
                    },
                )
                assert list(r_h6_fit.json()["results"]["demo_ml"]["assignments"].keys()) == [qa_ga]

                # M1: Single registered qualified GA ID with strand=GA & cap=1 works on BOTH ordinary and CIGAR
                rs_m1 = client.post("/api/read_sets", json={"ids": [qa_m1]}).json()["set_id"]
                r_m1_ord = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_ml&strand=GA&exact_filter_ids=true&filter_set={rs_m1}")
                r_m1_cig = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_ml&strand=GA&exact_filter_ids=true&include_cigar=true&filter_set={rs_m1}")
                assert [rd["analysis_id"] for rd in r_m1_ord.json()["reads"]] == [qa_m1]
                assert [rd["analysis_id"] for rd in r_m1_cig.json()["reads"]] == [qa_m1]
            finally:
                state.max_working_reads = prev_cap
                perf_svc.apply_mode(state, "standard")


def test_round34_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for Codex Round 34 backend findings (H1, H2, H5, H7, M2, M3, M4, M5, M9, L1)."""
    from pathlib import Path
    import pysam
    from services import performance as perf_svc, read_selection
    from tests.test_cluster_refill import state_client

    def _write_bam(path, records_spec, *, chrom="chrS", chrom_len=120_000):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for qname, rstart, rlen, ns, nl in records_spec:
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = "A" * rlen
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                a.set_tag("ns", ns)
                a.set_tag("nl", nl)
                out.write(a)
        pysam.index(str(path))
        return str(path)

    bam_ord = _write_bam(tmp_path / "r34_ord.bam", [
        ("r",   49_800, 6_500, [100, 1200, 2200, 3200, 4200, 6350], [100]*6),
        ("r_1", 49_900, 6_500, [100, 1100, 2100, 3100, 4100, 6350], [100]*6),
        ("z",   49_950, 6_500, [100, 1050, 2050, 3050, 4050, 6350], [100]*6),
    ])
    bam_sib = _make_synthetic_bam(tmp_path / "r34_sib.bam", n_reads=30)
    demo_bam = Path(__file__).resolve().parent.parent / "browser" / "data" / "demo" / "napa_ddda.bam"

    with state_client(standalone_app, {"d": bam_ord, "s": bam_sib}) as (client, state):
        # --- H1: Explicit null lifecycle fields return 422 and never wipe published fits ---
        r_pub = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "combinatorial", "publish": True},
        )
        assert r_pub.status_code == 200 and len(state.get_dataset("d").cluster_assignments) == 3
        before_d = (dict(state.get_dataset("d").cluster_assignments), state.get_dataset("d").cluster_fit_id)
        for field_name in (
            "commit_staged_fit", "commit_staged_fits", "check_staged_commit_receipts",
            "rollback_staged_fits", "finalize_staged_fits",
        ):
            r_null = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={field_name: None},
            )
            assert r_null.status_code == 422
            assert (dict(state.get_dataset("d").cluster_assignments), state.get_dataset("d").cluster_fit_id) == before_d

        # --- H5: Single numeric-suffix filter read_0003 displays 1 read AND clusters 1 read (never 8 siblings) ---
        r_disp = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=s&spanning=false&filter_ids=read_0003")
        assert [rd["id"] for rd in r_disp.json()["reads"]] == ["read_0003"]
        r_clu = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["s"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "k": 2, "method": "combinatorial", "publish": False,
                "viewports": [{"dataset_id": "s", "result_key": "s", "chrom": "chrS", "start": 50_000, "end": 56_000, "filter_groups": [["read_0003"]]}],
            },
        )
        assert list(r_clu.json()["results"]["s"]["assignments"].keys()) == ["read_0003"]

        # --- H7: MatchedViewPanel respects exact_read_ids and conjunctive filter_groups ---
        r_mv_exact = client.post(
            "/api/cluster_matched_views",
            json={
                "mode": "separate", "method": "combinatorial", "k": 2,
                "views": [
                    {"id": "v1", "chrom": "chrS", "start": 50_000, "end": 56_000, "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                     "panels": [{"dataset_id": "d", "result_key": "d1", "read_ids": ["r"], "exact_read_ids": True}]},
                    {"id": "v2", "chrom": "chrS", "start": 50_000, "end": 56_000, "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                     "panels": [{"dataset_id": "d", "result_key": "d2", "filter_groups": [["r"], ["r_1_2"]]}]},
                ],
            },
        )
        assert r_mv_exact.status_code == 200, r_mv_exact.text
        assert list(r_mv_exact.json()["results"]["d1"]["assignments"].keys()) == ["r"]
        assert list(r_mv_exact.json()["results"]["d2"]["assignments"].keys()) == ["r_1"]

        # --- M3: Empty refill clears prior refill additions on server while preserving fitted base ---
        r_fit_z = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "k": 2, "method": "combinatorial", "label_space": "fit-m3", "publish": True,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["z"], "exact_read_ids": True}],
            },
        )
        assert list(state.get_dataset("d").cluster_assignments.keys()) == ["z"]
        pats = r_fit_z.json()["cluster_patterns"]
        r_refill_all = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "cluster_patterns": pats, "max_distance": 1.0, "label_space": "fit-m3", "publish": True},
        )
        assert r_refill_all.status_code == 200 and set(state.get_dataset("d").cluster_assignments.keys()) == {"r", "r_1", "z"}
        r_refill_empty = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": pats, "max_distance": 1.0, "label_space": "fit-m3", "publish": True,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["nonexistent"]}],
            },
        )
        assert r_refill_empty.status_code == 200
        assert set(state.get_dataset("d").cluster_assignments.keys()) == {"z"}

        # --- M4 & M5: Dataset-level notebook filter & assign_to_clusters respect notebook restriction independently ---
        assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["r_1_2"]}).status_code == 200
        try:
            for req_id in ("r_1", "r"):
                r_m4 = client.post(
                    "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                    json={"dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}], "k": 2, "method": "combinatorial", "publish": False, "read_ids": {"d": [req_id]}},
                )
                assert list(r_m4.json()["results"]["d"]["assignments"].keys()) == ["r_1"]
        finally:
            client.delete("/api/jupyter/filter?dataset_id=d")
        assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
        try:
            r_m5_assign = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"], "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": pats, "max_distance": 1.0, "label_space": "fit-m3", "publish": True,
                    "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["r_1"], "exact_read_ids": True}],
                },
            )
            assert r_m5_assign.status_code == 200
            assert r_m5_assign.json()["results"]["d"]["assignments"] == {}
            assert set(state.get_dataset("d").cluster_assignments.keys()) == {"z"}
        finally:
            client.delete("/api/jupyter/filter?dataset_id=d")

        # --- M9 & L1: Focused filtering does O(1) alias-set builds and reports matching totals in Standard vs Low ---
        state.get_dataset("d").cluster_assignments = {"r": 0, "r_1": 1, "z": 2}
        totals_by_mode = {}
        for mode in ("standard", "low"):
            perf_svc.apply_mode(state, mode)
            r_ord = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d&spanning=false&cluster_focus=1").json()
            r_cig = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d&spanning=false&cluster_focus=1&include_cigar=true").json()
            totals_by_mode[mode] = (
                (len(r_ord["reads"]), r_ord["working_count"], r_ord["total_in_scope"], r_ord["total_overlapping"]),
                (len(r_cig["reads"]), r_cig["working_count"], r_cig["total_in_scope"], r_cig["total_overlapping"]),
            )
        perf_svc.apply_mode(state, "standard")
        assert totals_by_mode["standard"] == ((1, 1, 1, 1), (1, 1, 1, 1))
        assert totals_by_mode["low"] == ((1, 1, 1, 1), (1, 1, 1, 1))

        # M9: 500 focused IDs x 500 filter IDs must call ordinary_filter_aliases O(1) times, not 500+ times
        state.get_dataset("d").cluster_assignments = {f"fake_{i}": 0 for i in range(500)}
        rs_500 = client.post("/api/read_sets", json={"ids": [f"other_{i}" for i in range(500)]}).json()["set_id"]
        orig_aliases = read_selection.ordinary_filter_aliases
        alias_calls = [0]
        def _counting_aliases(fids):
            alias_calls[0] += 1
            return orig_aliases(fids)
        monkeypatch.setattr(read_selection, "ordinary_filter_aliases", _counting_aliases)
        r_m9 = client.get(f"/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d&spanning=false&cluster_focus=0&filter_set={rs_500}")
        assert r_m9.status_code == 200
        assert alias_calls[0] <= 5
        monkeypatch.setattr(read_selection, "ordinary_filter_aliases", orig_aliases)

        # --- H2 & M2: Warm sampled cache + exact multi-library strand fit; Standard cap=1000 GA then CT named rows ---
        if demo_bam.exists():
            state.add_dataset("demo_r34_ml", [str(demo_bam), bam_sib])
            assert client.post(
                "/api/lift/provenance/demo_r34_ml",
                json={"molecule_groups": [[str(demo_bam), "lib1"], [bam_sib, "lib2"]], "joint_dedup": "off"},
            ).status_code == 200
            perf_svc.apply_mode(state, "low")
            try:
                # Warm sampled broad cache with unrestricted GA fit first
                r_unr = client.post(
                    "/api/cluster_all?chrom=chr19&start=47514500&end=47518500&spanning=false",
                    json={
                        "dataset_ids": ["demo_r34_ml"],
                        "peak_regions": [{"start": 47_515_000, "end": 47_515_200, "mode": "accessibility"}],
                        "k": 2, "method": "combinatorial", "publish": False,
                        "viewports": [{"dataset_id": "demo_r34_ml", "result_key": "demo_r34_ml", "chrom": "chr19", "start": 47_514_500, "end": 47_518_500, "strand": "GA"}],
                    },
                )
                assert r_unr.status_code == 200 and len(r_unr.json()["results"]["demo_r34_ml"]["assignments"]) > 0
                # Now exact QNAME GA fit MUST still find the target read (not 0 from warm sampled cache)!
                q_t = "m84046_240619_124816_s1/216929201/ccs"
                r_ex = client.post(
                    "/api/cluster_all?chrom=chr19&start=47514500&end=47518500&spanning=false",
                    json={
                        "dataset_ids": ["demo_r34_ml"],
                        "peak_regions": [{"start": 47_515_000, "end": 47_515_200, "mode": "accessibility"}],
                        "k": 2, "method": "combinatorial", "publish": False,
                        "viewports": [{"dataset_id": "demo_r34_ml", "result_key": "demo_r34_ml", "chrom": "chr19", "start": 47_514_500, "end": 47_518_500, "read_ids": [q_t], "exact_read_ids": True, "strand": "GA"}],
                    },
                )
                assert len(r_ex.json()["results"]["demo_r34_ml"]["assignments"]) == 1
            finally:
                perf_svc.apply_mode(state, "standard")

            # M2: Standard mode with max_working_reads=1000: GA -> CT -> Both must not poison _named_rows_cache
            state.add_dataset("demo_r34_m2", str(demo_bam))
            prev_cap = state.max_working_reads
            try:
                perf_svc.apply_mode(state, "standard")
                state.max_working_reads = 1000
                fpair = "m84046_240619_124816_s1/211553569/ccs,m84046_240619_124816_s1/240062573/ccs"
                r_ga = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r34_m2&include_methylation=true&filter_ids={fpair}&strand=GA")
                r_ct = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r34_m2&include_methylation=true&filter_ids={fpair}&strand=CT")
                r_both = client.get(f"/api/reads/compact?chrom=chr19&start=47514500&end=47518500&dataset_id=demo_r34_m2&include_methylation=true&filter_ids={fpair}")
                assert len(r_ga.json()["reads"]) == 1
                assert len(r_ct.json()["reads"]) == 1
                assert len(r_both.json()["reads"]) == 2
            finally:
                state.max_working_reads = prev_cap


def test_round35_all_backend_regressions(tmp_path, standalone_app):
    """Regression coverage for Codex Round 35 backend findings (H1, H3, H4, M1, M2, M4, M6)."""
    import pysam
    from types import SimpleNamespace
    from models.requests import AnnotationClusterRequest, FrameBlock, PeakRegion, RegionClusterRequest, RegionViewport
    from services import annotations_endpoint, clustering_endpoint, correspondence_clustering
    from services.figure.tracks import reads as fig_reads
    from services.graph_panel import analysis as graph_analysis
    from services.lift.cohort import record_key
    from tests.test_cluster_refill import state_client

    def _write_bam(path, records_spec):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrS", "LN": 200_000}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for qname, rstart, rlen, ns, nl in records_spec:
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = "A" * rlen
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                a.set_tag("ns", ns)
                a.set_tag("nl", nl)
                out.write(a)
        pysam.index(str(path))
        return str(path)

    # r has open peak 50100-50300 (no footprint covering 50100-50300); r_1, r_2, z have footprint covering 50100-50300
    bam_r35 = _write_bam(tmp_path / "r35_ord.bam", [
        ("r",   49_800, 6_500, [100, 1_000, 2_000, 3_000, 4_000, 6_350], [100, 100, 100, 100, 100, 100]),
        ("r_1", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100]),
        ("r_2", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100]),
        ("z",   49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100]),
    ])

    with state_client(standalone_app, {"d": bam_r35}) as (client, state):
        # --- H1: Deferred assign publication & staged commit reject newly activated notebook filter; rollback stays decoupled ---
        r_fit_z = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "k": 2, "method": "combinatorial", "label_space": "f", "publish": True,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["z"], "exact_read_ids": True}],
            },
        )
        assert r_fit_z.status_code == 200
        patterns = r_fit_z.json()["cluster_patterns"]
        assert state.get_dataset("d").cluster_assignments == {"z": 0}

        # Score unpublished assignment for r_1 BEFORE notebook filter activates
        r_unpub = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": patterns, "label_space": "f", "publish": False,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["r_1"], "exact_read_ids": True}],
            },
        )
        assert r_unpub.status_code == 200
        old_tok = r_unpub.json()["results"]["d"]["publish_token"]
        assert "r_1" in r_unpub.json()["results"]["d"]["assignments"]

        # Also stage a cluster_all fit for r_1 BEFORE notebook filter activates
        r_staged = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "k": 2, "method": "combinatorial", "label_space": "f2", "publish": False, "staged_run_id": "r35-h1",
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["r_1"], "exact_read_ids": True}],
            },
        )
        assert r_staged.status_code == 200
        staged_id = r_staged.json()["staged_fit_id"]

        try:
            # Activate notebook filter ["z"]
            assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200

            # Deferred publication with old token MUST be rejected
            r_pub = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"], "label_space": "f", "publish": True,
                    "publish_assignments": {"d": {"r_1": 0}},
                    "publish_tokens": {"d": old_tok},
                },
            )
            assert r_pub.status_code == 200
            assert r_pub.json()["published_datasets"] == []
            assert state.get_dataset("d").cluster_assignments == {"z": 0}

            # Staged commit MUST be rejected
            r_com = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"commit_staged_fits": [staged_id]},
            )
            assert r_com.status_code == 200 and r_com.json()["committed"] is False
            assert state.get_dataset("d").cluster_assignments == {"z": 0}

            # Rollback of an already-committed fit MUST STILL WORK after notebook filter changes!
            r_st2 = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "combinatorial", "label_space": "f3", "publish": False, "staged_run_id": "r35-h1-rb",
                    "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["z"], "exact_read_ids": True}],
                },
            )
            sid2 = r_st2.json()["staged_fit_id"]
            assert client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json={"commit_staged_fits": [sid2]}).json()["committed"] is True
            # Clear notebook filter AFTER commit, then roll back
            assert client.delete("/api/jupyter/filter?dataset_id=d").status_code == 200
            r_rb = client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json={"rollback_staged_fits": [sid2]})
            assert r_rb.status_code == 200 and r_rb.json()["rolled_back"] is True
            assert state.get_dataset("d").cluster_fit_id == "f"

            # --- M6: Similarity sort enforces notebook filter independently of explicit read_ids ---
            assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
            state.get_dataset("d").cluster_assignments = {"r": 0, "r_1": 1, "z": 2}
            state.get_dataset("d").cluster_element_info = {"cluster_patterns": {0: [1], 1: [0], 2: [0]}}
            r_m6_disjoint = client.post(
                "/api/sort_reads?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d"], "sort_by": "similarity", "read_ids": {"d": ["r", "r_1"]}},
            )
            assert r_m6_disjoint.status_code == 200
            assert r_m6_disjoint.json()["results"]["d"]["cluster_order"] == []
            r_m6_overlap = client.post(
                "/api/sort_reads?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d"], "sort_by": "similarity", "read_ids": {"d": ["r", "z"]}},
            )
            assert r_m6_overlap.status_code == 200
            assert r_m6_overlap.json()["results"]["d"]["cluster_order"] == [2]

            # --- M2: Annotation clustering enforces read_scopes (filter_groups & exact_read_ids) + notebook filter ---
            req_m2_fg = AnnotationClusterRequest(
                dataset_ids=["d"], chrom="chrS", start=50_000, end=56_000,
                read_scopes={"d": {"filter_groups": [["r"], ["r_1_2"]]}},
            )
            # Notebook filter is ["z"] -> intersection with [["r"], ["r_1_2"]] is empty!
            _q2, names_nb = annotations_endpoint._per_dataset_read_names(state, "chrS", 50_000, 56_000, ["d"], request=req_m2_fg)
            assert names_nb["d"] == set()
        finally:
            client.delete("/api/jupyter/filter?dataset_id=d")

        # Without notebook filter, filter_groups [["r"], ["r_1_2"]] selects ONLY r_1, and exact ["r"] selects ONLY r
        req_m2_fg2 = AnnotationClusterRequest(
            dataset_ids=["d"], chrom="chrS", start=50_000, end=56_000,
            read_scopes={"d": {"filter_groups": [["r"], ["r_1_2"]]}},
        )
        _q2, names_fg = annotations_endpoint._per_dataset_read_names(state, "chrS", 50_000, 56_000, ["d"], request=req_m2_fg2)
        assert names_fg["d"] == {"r_1"}
        req_m2_ex = AnnotationClusterRequest(
            dataset_ids=["d"], chrom="chrS", start=50_000, end=56_000,
            read_scopes={"d": {"read_ids": ["r"], "exact_read_ids": True}},
        )
        _q3, names_ex = annotations_endpoint._per_dataset_read_names(state, "chrS", 50_000, 56_000, ["d"], request=req_m2_ex)
        assert names_ex["d"] == {"r"}

        # --- H3: Correspondence clustering honors union_scopes disjunction without admitting z or r ---
        vp_h3 = RegionViewport(
            dataset_id="d", result_key="obs1", chrom="chrS", start=50_000, end=56_000,
            union_scopes=[
                {"read_ids": ["r_1"], "exact_read_ids": True},
                {"read_ids": ["r_2"], "exact_read_ids": True},
            ],
            blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
        )
        req_h3 = RegionClusterRequest(
            viewports=[vp_h3],
            peak_regions=[PeakRegion(start=0, end=200, mode="accessibility")],
            method="combinatorial", k=2, dataset_ids=["d"],
        )
        out_h3 = correspondence_clustering.run(state, req_h3)
        assert set(out_h3["results"]["obs1"]["assignments"].keys()) == {"r_1", "r_2"}

        # --- H4: Graph refinement forces exact parent membership & never reassigns reads from another parent ---
        spec_h4 = {
            "target": "T",
            "regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
            "observations": [{
                "id": "obs1", "dataset_id": "d", "kind": "linear", "binding": None,
                "chrom": "chrS", "genome": None, "lift_hap": None,
                "read_ids": None, "exact_read_ids": False, "filter_groups": None,
                "union_scopes": None, "strand": None, "exclude_read_ids": None,
            }],
            "options": {"repeat_columns": "exclude", "carrier_features": "refine", "coverage_rule": "require_all", "insertions": True, "carrier_min_samples": 1},
        }
        feat_h4 = SimpleNamespace(
            kind="ins", region=0, length=200, samples=[10, 50, 100, 150],
            blocks={"obs1": [(0, 200, 50_100, 50_300, False)]},
            public=lambda: {"kind": "ins", "length": 200, "samples": 4, "label": "ins"},
        )
        views_h4, _src_h4 = graph_analysis._windows(spec_h4, [feat_h4], ["obs1"], read_ids={"obs1": ["r_1", "z"]})
        assert views_h4[0].exact_read_ids is True
        plan_h4 = SimpleNamespace(carrier_sets=[{"carriers": ["obs1"], "features": [feat_h4]}])
        labels_h4 = {"obs1": {"r": "1", "r_1": "0", "z": "0"}}
        settings_h4 = {
            "method": "combinatorial", "k": 2, "max_reads": None, "sample_seed": "s",
            "subnucleosomal_threshold": 90, "accessibility_threshold": 0.5,
            "cluster_feature_rules": [], "resolution": 1.0, "balance_windows": True,
        }
        graph_analysis._refine(state, spec_h4, plan_h4, labels_h4, settings_h4, {}, {}, 0, {})
        # Parent 1 read `r` MUST stay "1" (never moved to "0.0" by symmetric alias matching!)
        assert labels_h4["obs1"]["r"] == "1"
        assert labels_h4["obs1"]["r_1"].startswith("0.") and labels_h4["obs1"]["z"].startswith("0.")

        # --- M4: _not_carrier_labels honors filter_groups, exact_read_ids, union_scopes, and exclude_read_ids ---
        spec_m4 = {
            "observations": [{
                "id": "obs_nc", "dataset_id": "d", "kind": "linear", "chrom": "chrS",
                "filter_groups": [["z"]], "exact_read_ids": False, "read_ids": None,
                "union_scopes": None, "exclude_read_ids": None, "strand": None,
            }]
        }
        rc_m4 = SimpleNamespace(start=50_000, end=56_000, carried={"obs_nc": {100: (50_100, False), 300: (50_300, False)}})
        nc_labels = graph_analysis._not_carrier_labels(state, spec_m4, [rc_m4], "obs_nc", {})
        assert nc_labels == {"z": graph_analysis.NOT_CARRIER}

        # --- M1: Headless figure read_cluster_for resolves lifted record_key and folded analysis_ids ---
        lifted_aid = 'lift-cohort:v1 ["d","plus","rec1:0",0,"chain0"]'
        lifted_rk = record_key(lifted_aid)
        assert lifted_rk is not None
        assert fig_reads.read_cluster_for({lifted_rk: 3}, {"id": "plus", "analysis_id": lifted_aid, "live_lift": {}}) == 3
        folded_aid = 'lift-cohort:v1 ["d","plus","rec2:0",0,"chain1"]'
        assert fig_reads.read_cluster_for(
            {folded_aid: 4},
            {"id": "plus", "analysis_id": lifted_aid, "live_lift": {"folded": {"analysis_ids": [folded_aid]}}},
        ) == 4

    # --- M1 backend endpoint: exact lift-record:v1 key in cluster_all AND assign_to_clusters ---
    from live_lift_fixtures import write_bam, write_toy_sidecar
    from test_live_lift_endpoints import _records
    lift_dir = tmp_path / "m1_lift"
    lift_dir.mkdir(parents=True, exist_ok=True)
    manifest_m1 = write_toy_sidecar(lift_dir / "map")
    bam_m1 = write_bam(lift_dir / "src.bam", _records)
    with state_client(standalone_app, {}) as (client_lift, state_lift):
        r_add = client_lift.post("/api/lift/datasets", json={"paths": [str(bam_m1)], "manifest": str(manifest_m1)})
        assert r_add.status_code == 200, r_add.text
        lift_id = r_add.json()["dataset"]["id"]
        r_rd = client_lift.get(f"/api/reads/compact?chrom=chrT&start=3500&end=3900&dataset_id={lift_id}&spanning=false&min_footprints=0")
        assert r_rd.status_code == 200
        plus_row = next(rd for rd in r_rd.json()["reads"] if rd.get("id") == "plus")
        plus_rk = record_key(plus_row["analysis_id"])
        assert plus_rk is not None
        r_m1_fit = client_lift.post(
            "/api/cluster_all?chrom=chrT&start=3500&end=3900&spanning=false&min_footprints=0",
            json={
                "dataset_ids": [lift_id],
                "peak_regions": [{"start": 3600, "end": 3700, "mode": "accessibility"}],
                "k": 2, "method": "combinatorial", "publish": True,
                "viewports": [{"dataset_id": lift_id, "result_key": lift_id, "chrom": "chrT", "start": 3500, "end": 3900, "read_ids": [plus_rk], "exact_read_ids": True}],
            },
        )
        assert r_m1_fit.status_code == 200
        assert len(r_m1_fit.json()["results"][lift_id]["assignments"]) == 1
        r_m1_dyn = client_lift.post(
            "/api/assign_to_clusters?chrom=chrT&start=3500&end=3900&spanning=false&min_footprints=0",
            json={
                "dataset_ids": [lift_id],
                "peak_regions": [{"start": 3600, "end": 3700, "mode": "accessibility"}],
                "cluster_patterns": r_m1_fit.json()["cluster_patterns"], "publish": False,
                "viewports": [{"dataset_id": lift_id, "result_key": lift_id, "chrom": "chrT", "start": 3500, "end": 3900, "read_ids": [plus_rk], "exact_read_ids": True}],
            },
        )
        assert r_m1_dyn.status_code == 200
        assert len(r_m1_dyn.json()["results"][lift_id]["assignments"]) == 1


def test_round36_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for Codex Round 36 backend findings (H1–H3, H7–H8, M1–M2, M6, M9–M10)."""
    import pysam
    from models.requests import (
        AnnotationClusterRequest,
        CorrespondenceScanRequest,
        FrameBlock,
        PeakRegion,
        RegionClusterRequest,
        RegionViewport,
    )
    from services import (
        annotations_endpoint,
        clustering_endpoint,
        correspondence_clustering,
        correspondence_scanning,
        read_selection,
        variants_endpoint,
    )
    from services.figure.tracks import reads as fig_reads
    from tests.test_cluster_refill import state_client

    def _write_bam(path, records_spec):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrS", "LN": 200_000}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for qname, rstart, rlen, ns, nl in records_spec:
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = "A" * rlen
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                a.set_tag("ns", ns)
                a.set_tag("nl", nl)
                out.write(a)
        pysam.index(str(path))
        return str(path)

    bam_r36 = _write_bam(tmp_path / "r36_ord.bam", [
        ("r",   49_800, 6_500, [100, 1_000, 2_000, 3_000, 4_000, 6_350], [100, 100, 100, 100, 100, 100]),
        ("r_1", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100]),
        ("r_2", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100]),
        ("z",   49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100]),
    ])
    bam_r36_lib2 = _write_bam(tmp_path / "r36_lib2.bam", [
        ("r_1", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100]),
    ])

    with state_client(standalone_app, {"d": bam_r36}) as (client, state):
        # --- H1: Notebook activation BETWEEN scoring and _stage_cluster_fit MUST reject commit ---
        r_base = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "k": 2, "method": "combinatorial", "label_space": "f_h1", "publish": True,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["z"], "exact_read_ids": True}],
            },
        )
        assert r_base.status_code == 200
        assert state.get_dataset("d").cluster_assignments == {"z": 0}
        orig_stage = clustering_endpoint._stage_cluster_fit
        activated_nb = [False]
        def _hook_stage(st, tokens, apply_fn, *, run_id=None):
            if not activated_nb[0]:
                activated_nb[0] = True
                assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
            return orig_stage(st, tokens, apply_fn, run_id=run_id)
        monkeypatch.setattr(clustering_endpoint, "_stage_cluster_fit", _hook_stage)
        try:
            r_st = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "k": 2, "method": "combinatorial", "label_space": "f_h1_new", "publish": False, "staged_run_id": "r36-h1",
                    "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["r_1"], "exact_read_ids": True}],
                },
            )
            assert r_st.status_code == 200
            sid = r_st.json()["staged_fit_id"]
            r_commit = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"commit_staged_fits": [sid]},
            )
            assert r_commit.status_code == 200
            assert r_commit.json()["committed"] is False
            assert state.get_dataset("d").cluster_assignments == {"z": 0}
        finally:
            monkeypatch.setattr(clustering_endpoint, "_stage_cluster_fit", orig_stage)
            client.delete("/api/jupyter/filter?dataset_id=d")

        # --- H2: commit_label_map atomically permutes server assignments and centroids ---
        r_st_h2 = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "k": 2, "method": "kmeans", "label_space": "f_h2", "publish": False, "staged_run_id": "r36-h2",
            },
        )
        assert r_st_h2.status_code == 200
        h2_body = r_st_h2.json()
        orig_assign = h2_body["results"]["d"]["assignments"]
        assert set(orig_assign.values()) == {0, 1}
        r_com_h2 = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"commit_staged_fits": [h2_body["staged_fit_id"]], "commit_label_map": {"0": 1, "1": 0}},
        )
        assert r_com_h2.status_code == 200 and r_com_h2.json()["committed"] is True
        expected_swapped = {rid: (1 if c == 0 else 0) for rid, c in orig_assign.items()}
        assert state.get_dataset("d").cluster_assignments == expected_swapped

        # --- H3: cluster_all & assign_to_clusters enforce union_scopes (and top-level intersection) ---
        u_scopes = [
            {"read_ids": ["r_1"], "exact_read_ids": True},
            {"read_ids": ["z"], "exact_read_ids": True},
        ]
        r_u_fit = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "k": 2, "method": "combinatorial", "publish": False,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "union_scopes": u_scopes}],
            },
        )
        assert r_u_fit.status_code == 200
        assert set(r_u_fit.json()["results"]["d"]["assignments"].keys()) == {"r_1", "z"}
        r_u_assign = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": r_u_fit.json()["cluster_patterns"], "publish": False,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "union_scopes": u_scopes}],
            },
        )
        assert r_u_assign.status_code == 200
        assert set(r_u_assign.json()["results"]["d"]["assignments"].keys()) == {"r_1", "z"}
        # Top-level exact read_ids alongside union_scopes MUST intersect (never drop top-level restriction)
        r_u_inter = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "k": 2, "method": "combinatorial", "publish": False,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["r_1"], "exact_read_ids": True, "union_scopes": u_scopes}],
            },
        )
        assert r_u_inter.status_code == 200
        assert set(r_u_inter.json()["results"]["d"]["assignments"].keys()) == {"r_1"}

        # --- H7 (variants): _scoped_state enforces filter_groups, exact_read_ids, and empty read_ids ---
        v_scoped = variants_endpoint._scoped_state(state, {"dataset_id": "d", "filter_groups": [["r_1"], ["z"]]})
        assert not any(read_selection.read_matches_compiled_scope(qn, v_scoped._variant_read_scope) for qn in ("r", "r_1", "r_2", "z"))
        v_scoped_ex = variants_endpoint._scoped_state(state, {"dataset_id": "d", "read_ids": ["r"], "exact_read_ids": True})
        assert [qn for qn in ("r", "r_1", "r_2", "z") if read_selection.read_matches_compiled_scope(qn, v_scoped_ex._variant_read_scope)] == ["r"]

        # --- H8: Correspondence scanning gives cache-invariant counts across exact, ordinary, and grouped scopes ---
        for scope_kwargs, expected_total in [
            ({"read_ids": ["r"], "exact_read_ids": True}, 2),
            ({"read_ids": ["r_1"]}, 4),
            ({"filter_groups": [["z"]]}, 2),
            ({"filter_groups": [["r"], ["r_1_2"]]}, 2),
        ]:
            req_cs = CorrespondenceScanRequest(
                length=200,
                signal_source="accessibility",
                viewports=[
                    RegionViewport(
                        dataset_id="d", result_key="w1", chrom="chrS", start=50_000, end=56_000,
                        blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
                        **scope_kwargs,
                    ),
                    RegionViewport(
                        dataset_id="d", result_key="w2", chrom="chrS", start=50_000, end=56_000,
                        blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
                        **scope_kwargs,
                    ),
                ],
            )
            first = correspondence_scanning.run(state, req_cs)["n_reads"]
            second = correspondence_scanning.run(state, req_cs)["n_reads"]
            assert (first, second) == (expected_total, expected_total)

        # --- M1: Legacy /api/cluster enforces active server-side notebook filter ---
        assert client.post("/api/scan_peaks?chrom=chrS&start=50000&end=56000&spanning=false", json={"dataset_ids": ["d"], "min_reads": 1, "min_width": 20, "execution_engine": "legacy"}).status_code == 200
        clustering_endpoint.remember_peak_regions(state, [(100, 300)], "chrS", 50_000, 56_000)
        try:
            assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
            r_leg = client.post("/api/cluster?chrom=chrS&start=50000&end=56000&spanning=false&dataset_id=d", json={"peak_indices": [0], "k": 1})
            assert r_leg.status_code == 200
            assert set(r_leg.json()["assignments"].keys()) == {"z"}
            assert set(state.get_dataset("d").cluster_assignments.keys()) == {"z"}
        finally:
            client.delete("/api/jupyter/filter?dataset_id=d")

        # --- M2: Union scope filtering runs BEFORE max_working_reads cap in annotations & correspondence ---
        prev_cap = state.max_working_reads
        try:
            state.max_working_reads = 1
            m2_union = [{"read_ids": ["r_1_2"]}, {"read_ids": ["z"], "exact_read_ids": True}]
            req_m2 = AnnotationClusterRequest(
                dataset_ids=["d"], chrom="chrS", start=50_000, end=56_000,
                read_scopes={"d": {"union_scopes": m2_union}},
            )
            _qm2, names_m2 = annotations_endpoint._per_dataset_read_names(state, "chrS", 50_000, 56_000, ["d"], request=req_m2)
            assert len(names_m2["d"]) == 1 and names_m2["d"] <= {"r_1", "z"}
            req_cc_m2 = RegionClusterRequest(
                viewports=[RegionViewport(
                    dataset_id="d", result_key="obs_m2", chrom="chrS", start=50_000, end=56_000,
                    union_scopes=m2_union,
                    blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
                )],
                peak_regions=[PeakRegion(start=0, end=200, mode="accessibility")],
                method="combinatorial", k=2, dataset_ids=["d"],
            )
            out_cc_m2 = correspondence_clustering.run(state, req_cc_m2)
            cc_keys = set(out_cc_m2["results"]["obs_m2"]["assignments"].keys())
            assert len(cc_keys) == 1 and cc_keys <= {"r_1", "z"}
        finally:
            state.max_working_reads = prev_cap

        # --- M6: Annotation clustering preserves qualified alignment-record analysis_ids ---
        state.add_dataset("ml_m6", [bam_r36, bam_r36_lib2])
        assert client.post(
            "/api/lift/provenance/ml_m6",
            json={"molecule_groups": [[bam_r36, "lib1"], [bam_r36_lib2, "lib2"]], "joint_dedup": "off"},
        ).status_code == 200
        r_ml = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ml_m6&spanning=false&min_footprints=0")
        ml_r1_aids = [rd["analysis_id"] for rd in r_ml.json()["reads"] if rd.get("id") == "r_1" and rd.get("analysis_id")]
        assert len(ml_r1_aids) == 2
        req_m6 = AnnotationClusterRequest(
            dataset_ids=["ml_m6"], chrom="chrS", start=50_000, end=56_000,
            read_scopes={"ml_m6": {"read_ids": [ml_r1_aids[0]], "exact_read_ids": True}},
        )
        _qm6, ids_m6 = annotations_endpoint._per_dataset_read_identities(state, "chrS", 50_000, 56_000, ["ml_m6"], request=req_m6)
        assert ids_m6["ml_m6"] == {"r_1": [ml_r1_aids[0]]}

        # --- M9: Similarity sort keeps linear lift-cohort placements separate (chain0 vs chain1) ---
        c0 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain0"]'
        c1 = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain1"]'
        state.get_dataset("d").cluster_assignments = {c0: 0, c1: 1}
        state.get_dataset("d").cluster_element_info = {"cluster_patterns": {0: [1], 1: [0]}}
        try:
            assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": [c0]}).status_code == 200
            r_m9 = client.post(
                "/api/sort_reads?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d"], "sort_by": "similarity"},
            )
            assert r_m9.status_code == 200
            assert r_m9.json()["results"]["d"]["cluster_order"] == [0]
        finally:
            client.delete("/api/jupyter/filter?dataset_id=d")

        # --- M10: Headless read_cluster_for does NOT fall back to bare QNAME for lifted rows ---
        lifted_row = {"id": "plus", "analysis_id": c0, "live_lift": {"source": {"contig": "mat"}}}
        assert fig_reads.read_cluster_for({"plus": 9}, lifted_row) is None
        assert fig_reads.read_cluster_for({"plus": 9}, {"id": "plus"}) == 9


def test_round37_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Comprehensive regressions for Round 37 H1-H10, M1-M11, L1."""
    import json
    from types import SimpleNamespace
    import pysam
    from models.requests import (
        AnnotationClusterRequest,
        ClusterAllRequest,
        CorrespondenceScanRequest,
        FrameBlock,
        MatchedClusterRequest,
        MatchedClusterView,
        MatchedViewPanel,
        PeakRegion,
        RegionClusterRequest,
        RegionViewport,
    )
    from services import (
        annotations_endpoint,
        clustering_endpoint,
        correspondence_clustering,
        correspondence_scanning,
        fiberhmm_variant_layers as fvl,
        matched_view_clustering,
        read_selection,
        sv_evidence,
        variants_endpoint,
        working_sets,
    )
    from services.graph_panel import analysis as gp_analysis
    from services.analysis_query import AnalysisReadQuery
    from tests.test_cluster_refill import state_client

    def _write_bam(path, records_spec, *, chrom="chrS", chrom_len=120_000):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for spec in records_spec:
                qname, rstart, rlen, ns, nl = spec[:5]
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = "A" * rlen
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                a.set_tag("ns", ns)
                a.set_tag("nl", nl)
                if len(spec) >= 7:
                    a.set_tag("as", spec[5])
                    a.set_tag("al", spec[6])
                out.write(a)
        pysam.index(str(path))
        return str(path)

    bam_r37 = _write_bam(tmp_path / "r37.bam", [
        ("r",   49_800, 6_500, [100, 1_000, 2_000, 3_000, 4_000, 6_350], [100, 100, 100, 100, 100, 100], [250], [300]),
        ("r_1", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100], [1_200], [400]),
        ("r_2", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100], [1_200], [400]),
        ("z",   49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100], [1_200], [400]),
    ])
    bam_r37_lib2 = _write_bam(tmp_path / "r37_lib2.bam", [
        ("r_1", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100]),
        ("z",   49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100]),
    ])

    with state_client(standalone_app, {"d": bam_r37}) as (client, state):
        state.add_dataset("ml", [bam_r37, bam_r37_lib2])

        # --- H1: Atomic notebook snapshot in _capture_initial_publish_tokens defeats ABA race ---
        try:
            assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
            orig_from_req = AnalysisReadQuery.from_request
            saw_override = []

            def _aba_from_request(cls, *args, **kwargs):
                # Flip notebook filter to ["r_1"] before from_request, then flip back to ["z"] after!
                assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["r_1"]}).status_code == 200
                saw_override.append(kwargs.get("notebook_filters_override"))
                q = orig_from_req(*args, **kwargs)
                assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
                return q

            monkeypatch.setattr(AnalysisReadQuery, "from_request", classmethod(_aba_from_request))
            r_h1 = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "method": "combinatorial",
                    "k": 2,
                    "publish": True,
                },
            )
            monkeypatch.setattr(AnalysisReadQuery, "from_request", orig_from_req)
            assert r_h1.status_code == 200
            assert saw_override and saw_override[0] == {"d": ["z"]}
            # Must have scored ONLY "z" (from the atomic snapshot sealed in initial_tokens), NOT "r_1"!
            assert set(r_h1.json()["results"]["d"]["assignments"].keys()) == {"z"}
        finally:
            client.delete("/api/jupyter/filter?dataset_id=d")

        # --- H2: Standalone commit_label_map returns 422 and never clears existing cluster_assignments ---
        state.get_dataset("d").cluster_assignments = {"r": 0, "z": 1}
        for bad_body in (
            {"commit_label_map": {0: 1, 1: 0}},
            {"commit_label_map": {}},
            {"commit_label_map": None},
            {"commit_label_map": {0: 1}, "commit_staged_fits": []},
            {"commit_label_map": {0: 1}, "commit_staged_fit": "sf1", "rollback_staged_fits": ["sf1"]},
        ):
            r_h2 = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json=bad_body,
            )
            assert r_h2.status_code == 422, f"Expected 422 for {bad_body}, got {r_h2.status_code}"
        assert state.get_dataset("d").cluster_assignments == {"r": 0, "z": 1}

        # --- H3: SV select_cohort never does JSON substring matching on serialized scope ---
        scoped_h3 = variants_endpoint._scoped_state(state, {"dataset_id": "d", "read_ids": ["z"]})
        assert getattr(scoped_h3, "_variant_read_ids", None) is None
        assert getattr(scoped_h3, "_variant_read_scope", None) is not None
        assert getattr(scoped_h3, "_variant_read_scope_key", None) is not None
        fake_entries = [
            {"id": "r", "_key": ("p", "r"), "supplementary": False},
            {"id": "read_ids", "_key": ("p", "read_ids"), "supplementary": False},
            {"id": "z", "_key": ("p", "z"), "supplementary": False},
        ]
        kept_h3 = sv_evidence.select_cohort(
            fake_entries,
            read_ids=getattr(scoped_h3, "_variant_read_ids", None),
            read_scope=getattr(scoped_h3, "_variant_read_scope", None),
        )
        assert [e["id"] for e in kept_h3] == ["z"]

        # --- H5: Server notebook filter enforced in correspondence, matched_view, graph non-carrier, and scan_peaks ---
        try:
            assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
            req_cc_h5 = RegionClusterRequest(
                viewports=[RegionViewport(
                    dataset_id="d", result_key="obs_h5", chrom="chrS", start=50_000, end=56_000,
                    blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
                )],
                peak_regions=[PeakRegion(start=0, end=200, mode="accessibility")],
                method="combinatorial", k=2, dataset_ids=["d"],
            )
            out_cc_h5 = correspondence_clustering.run(state, req_cc_h5)
            assert set(out_cc_h5["results"]["obs_h5"]["assignments"].keys()) == {"z"}

            r_mv_h5 = client.post(
                "/api/cluster_matched_views",
                json={
                    "mode": "separate", "method": "combinatorial", "k": 2,
                    "views": [
                        {
                            "id": "v1", "chrom": "chrS", "start": 50_000, "end": 56_000,
                            "panels": [{"dataset_id": "d", "result_key": "p1"}],
                            "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        },
                        {
                            "id": "v2", "chrom": "chrS", "start": 50_000, "end": 56_000,
                            "panels": [{"dataset_id": "d", "result_key": "p2"}],
                            "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        },
                    ],
                },
            )
            assert r_mv_h5.status_code == 200, r_mv_h5.text
            assert set(r_mv_h5.json()["results"]["p1"]["assignments"].keys()) == {"z"}

            # Graph observation filter honors server notebook filter
            gp_kept = gp_analysis._filter_observation_rows(
                state, {"dataset_id": "d"}, [{"id": "r"}, {"id": "z"}],
            )
            assert [r["id"] for r in gp_kept] == ["z"]

            # scan_peaks honors server notebook filter (even with warm caches)
            r_sp_h5 = client.post(
                "/api/scan_peaks?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"dataset_ids": ["d"], "min_reads": 1, "min_width": 20},
            )
            assert r_sp_h5.status_code == 200
            assert r_sp_h5.json()["n_reads"] == 1
        finally:
            client.delete("/api/jupyter/filter?dataset_id=d")

        # --- H6: Pooled correspondence scanning parity between cold and warm under max_working_reads ---
        prev_cap_h6 = state.max_working_reads
        try:
            state.max_working_reads = 1
            state.clear_cache()
            req_cs_h6 = CorrespondenceScanRequest(
                length=200,
                signal_source="accessibility",
                viewports=[
                    RegionViewport(
                        dataset_id="d", result_key="v1", chrom="chrS", start=50_000, end=56_000,
                        read_ids=["r", "z"],
                        blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
                    ),
                    RegionViewport(
                        dataset_id="d", result_key="v2", chrom="chrS", start=50_000, end=56_000,
                        read_ids=["r", "z"],
                        blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
                    ),
                ],
            )
            cold_h6 = correspondence_scanning.run(state, req_cs_h6)
            # Warm broad cache by fetching compact reads
            assert client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=d&spanning=false&min_footprints=0").status_code == 200
            warm_h6 = correspondence_scanning.run(state, req_cs_h6)
            assert cold_h6["n_reads"] == warm_h6["n_reads"] == 8
        finally:
            state.max_working_reads = prev_cap_h6

        # --- H8: Co-acc, footprint, and region-sync honor structured read_scopes (filter_groups [['r_1'], ['r_2']] -> only 'r') ---
        r_coacc_h8 = client.get(
            "/api/coacc/metadata",
            params={
                "chrom": "chrS", "start": 50_000, "end": 56_000, "dataset_ids": "d", "bin_size": 1000,
                "read_scopes_by_dataset": json.dumps({"d": {"filter_groups": [["r_1"], ["r_2"]]}}),
            },
        )
        assert r_coacc_h8.status_code == 200
        assert r_coacc_h8.json()["n_reads"] == 1

        r_fp_h8 = client.post(
            "/api/footprint/analyze?chrom=chrS&region_start=50000&region_end=56000&spanning=false",
            json={
                "footprints": [{"absStart": 50_100, "absEnd": 50_280, "size": 180, "readId": "r", "datasetId": "d"}],
                "dataset_ids": ["d"],
                "read_scopes_by_dataset": {"d": {"filter_groups": [["r_1"], ["r_2"]]}},
                "include_sequences": False,
                "include_motifs": False,
                "include_profiles": False,
                "include_vplot": False,
                "include_coocc": False,
            },
        )
        assert r_fp_h8.status_code == 200
        assert r_fp_h8.json()["overlap_stats"]["d"]["total_reads"] == 1

        # --- H9: Explicit empty read_ids=[] alongside filter_groups stays empty (0 reads) everywhere ---
        req_ann_h9 = AnnotationClusterRequest(
            dataset_ids=["d"], chrom="chrS", start=50_000, end=56_000,
            read_scopes={"d": {"read_ids": [], "filter_groups": [["r_1"]]}},
        )
        _q9, names_h9 = annotations_endpoint._per_dataset_read_names(state, "chrS", 50_000, 56_000, ["d"], request=req_ann_h9)
        assert names_h9["d"] == set()

        req_cc_h9 = RegionClusterRequest(
            viewports=[RegionViewport(
                dataset_id="d", result_key="obs_h9", chrom="chrS", start=50_000, end=56_000,
                read_ids=[], filter_groups=[["r_1"]],
                blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
            )],
            peak_regions=[PeakRegion(start=0, end=200, mode="accessibility")],
            method="combinatorial", k=2, dataset_ids=["d"],
        )
        assert correspondence_clustering.run(state, req_cc_h9)["results"]["obs_h9"]["assignments"] == {}

        req_cs_h9 = CorrespondenceScanRequest(
            length=200, signal_source="accessibility",
            viewports=[
                RegionViewport(
                    dataset_id="d", result_key="v1", chrom="chrS", start=50_000, end=56_000,
                    read_ids=[], filter_groups=[["r_1"]],
                    blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
                ),
                RegionViewport(
                    dataset_id="d", result_key="v2", chrom="chrS", start=50_000, end=56_000,
                    read_ids=[], filter_groups=[["r_1"]],
                    blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
                ),
            ],
        )
        assert correspondence_scanning.run(state, req_cs_h9)["n_reads"] == 0

        r_mv_h9 = client.post(
            "/api/cluster_matched_views",
            json={
                "mode": "separate", "method": "combinatorial", "k": 2,
                "views": [
                    {
                        "id": "v9a", "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "panels": [{"dataset_id": "d", "result_key": "p9", "read_ids": [], "filter_groups": [["r_1"]]}],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    },
                    {
                        "id": "v9b", "chrom": "chrS", "start": 50_000, "end": 56_000,
                        "panels": [{"dataset_id": "d", "result_key": "p9b", "read_ids": ["z"]}],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    },
                ],
            },
        )
        assert r_mv_h9.status_code == 200, r_mv_h9.text
        assert r_mv_h9.json()["results"]["p9"]["assignments"] == {}

        # --- H10: compile_filter_groups expands graph-primary to record key ---
        gp_id = 'lift-cohort:v1 ["d","plus","recA:0",0,"primary"]'
        lin_id = 'lift-cohort:v1 ["d","plus","recA:0",0,"chain0"]'
        compiled_h10 = read_selection.compile_filter_groups([[gp_id]])
        assert read_selection.read_matches_compiled_groups({"id": "plus", "analysis_id": lin_id}, compiled_h10)

        # --- M1 & M2: Partial colliding commit_label_map rejected; valid relabel persists centroids; incompatible retry rejected ---
        r_m2_stage = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [
                    {"start": 50_100, "end": 50_300, "mode": "accessibility"},
                    {"start": 51_050, "end": 51_350, "mode": "accessibility"},
                ],
                "method": "kmeans",
                "k": 2,
                "publish": False,
                "staged_run_id": "run-m1-m2",
            },
        )
        assert r_m2_stage.status_code == 200
        body_m2 = r_m2_stage.json()
        sid_m2 = body_m2["staged_fit_id"]
        orig_centroids = {int(k): v for k, v in (body_m2.get("cluster_centroids") or {}).items()}
        assert set(orig_centroids.keys()) == {0, 1}
        # Partial map {0: 1} merges 0 into unmapped 1 -> must fail with 400 and keep handle intact
        r_m1_bad = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"commit_staged_fits": [sid_m2], "commit_label_map": {0: 1}},
        )
        assert r_m1_bad.status_code == 400
        # Valid swap {0: 1, 1: 0} commits and persists swapped cluster_centroids on server dataset!
        r_m2_ok = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"commit_staged_fits": [sid_m2], "commit_label_map": {0: 1, 1: 0}},
        )
        assert r_m2_ok.status_code == 200 and r_m2_ok.json()["committed"] is True
        stored_info = state.get_dataset("d").cluster_element_info
        assert isinstance(stored_info, dict) and stored_info.get("cluster_centroids")
        assert stored_info["cluster_centroids"][1] == orig_centroids[0]
        assert stored_info["cluster_centroids"][0] == orig_centroids[1]
        # Incompatible retry with different commit_label_map reports committed=False, label_map_mismatch=True
        r_m1_retry_bad = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"commit_staged_fits": [sid_m2], "commit_label_map": {0: 0, 1: 1}},
        )
        assert r_m1_retry_bad.status_code == 200
        assert r_m1_retry_bad.json()["committed"] is False
        assert r_m1_retry_bad.json().get("label_map_mismatch") is True
        # Matching retry succeeds idempotently
        r_m1_retry_ok = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={"commit_staged_fits": [sid_m2], "commit_label_map": {0: 1, 1: 0}},
        )
        assert r_m1_retry_ok.status_code == 200 and r_m1_retry_ok.json()["committed"] is True

        # --- M3: correspondence_clustering no UnboundLocalError + honors inline viewport exclude_read_ids ---
        req_cc_m3 = RegionClusterRequest(
            viewports=[RegionViewport(
                dataset_id="d", result_key="obs_m3", chrom="chrS", start=50_000, end=56_000,
                exclude_read_ids=["r_2"],
                blocks=[FrameBlock(feature=0, frame=(0, 200), genomic=(50_100, 50_300))],
            )],
            exclude_read_ids_by_view={"obs_m3": ["z"]},
            peak_regions=[PeakRegion(start=0, end=200, mode="accessibility")],
            method="combinatorial", k=2, dataset_ids=["d"],
        )
        out_cc_m3 = correspondence_clustering.run(state, req_cc_m3)
        assert set(out_cc_m3["results"]["obs_m3"]["assignments"].keys()) == {"r", "r_1"}

        # --- M6: SNP BAM _records recognizes multi-library alignment-record:v1 identities ---
        assert client.post(
            "/api/lift/provenance/ml",
            json={"molecule_groups": [[bam_r37, "lib1"], [bam_r37_lib2, "lib2"]], "joint_dedup": "off"},
        ).status_code == 200
        r_ml_m6 = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ml&spanning=false&min_footprints=0")
        ml_r1_aids = [rd["analysis_id"] for rd in r_ml_m6.json()["reads"] if rd.get("id") == "r_1" and rd.get("analysis_id")]
        assert len(ml_r1_aids) == 2
        scoped_m6 = variants_endpoint._scoped_state(state, {"dataset_id": "ml", "read_ids": [ml_r1_aids[0]], "exact_read_ids": True})
        recs_m6 = list(variants_endpoint._records(scoped_m6, state.get_dataset("ml"), "chrS", 50_000, 56_000, hide_uncalled=False, min_footprints=0))
        assert len(recs_m6) == 1
        rec_m6_0 = recs_m6[0][0] if isinstance(recs_m6[0], tuple) else recs_m6[0]
        assert rec_m6_0.query_name == "r_1"

        # --- M7: fiberhmm_variant_layers structured _read_scope & scope-aware _scan_key ---
        sc_m7_a, key_m7_a = fvl._read_scope({"read_ids": ["r_1"], "exact_read_ids": True})
        sc_m7_b, key_m7_b = fvl._read_scope({"read_ids": ["r_1"], "exact_read_ids": False})
        assert key_m7_a != key_m7_b
        fake_var_rows = [
            SimpleNamespace(read_id="r", duplicate=False, sites=[]),
            SimpleNamespace(read_id="r_1", duplicate=False, sites=[]),
            SimpleNamespace(read_id="r_2", duplicate=False, sites=[]),
        ]
        monkeypatch.setattr(fvl, "merge_var_rows", lambda rows: rows)
        assert [x.read_id for x in fvl._filter_var_rows(fake_var_rows, {}, read_scope=sc_m7_a)] == ["r_1"]
        assert [x.read_id for x in fvl._filter_var_rows(fake_var_rows, {}, read_scope=sc_m7_b)] == ["r", "r_1"]
        sk_a = fvl._scan_key(state.get_dataset("d"), "chrS", 50_000, 56_000, {}, key_m7_a)
        sk_b = fvl._scan_key(state.get_dataset("d"), "chrS", 50_000, 56_000, {}, key_m7_b)
        assert sk_a != sk_b

        # --- M11: matched_view_clustering excludes hidden reads BEFORE max_working_reads cap ---
        prev_cap_m11 = state.max_working_reads
        try:
            state.max_working_reads = 1
            r_mv_m11 = client.post(
                "/api/cluster_matched_views",
                json={
                    "mode": "separate", "method": "combinatorial", "k": 2,
                    "views": [
                        {
                            "id": "v11a", "chrom": "chrS", "start": 50_000, "end": 56_000,
                            "panels": [{"dataset_id": "d", "result_key": "p11", "exclude_read_ids": ["r", "r_1", "r_2"]}],
                            "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        },
                        {
                            "id": "v11b", "chrom": "chrS", "start": 50_000, "end": 56_000,
                            "panels": [{"dataset_id": "d", "result_key": "p11b", "read_ids": ["z"]}],
                            "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        },
                    ],
                },
            )
            assert r_mv_m11.status_code == 200, r_mv_m11.text
            assert set(r_mv_m11.json()["results"]["p11"]["assignments"].keys()) == {"z"}
        finally:
            state.max_working_reads = prev_cap_m11


def test_round38_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Comprehensive regressions for Round 38 H1-H12, M1-M7."""
    import json
    import pysam
    from services import (
        annotations_endpoint,
        clustering_endpoint,
        variants_endpoint,
    )
    from services.analysis_query import notebook_read_filters
    from services.nuc import observations as nuc_obs
    from lab.services import region_sync
    from models.requests import AnnotationClusterRequest
    from tests.test_cluster_refill import state_client

    def _write_bam(path, records_spec, *, chrom="chrS", chrom_len=120_000):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for spec in records_spec:
                qname, rstart, rlen, ns, nl = spec[:5]
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = "A" * rlen
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                a.set_tag("ns", ns)
                a.set_tag("nl", nl)
                if len(spec) >= 7:
                    a.set_tag("as", spec[5])
                    a.set_tag("al", spec[6])
                if len(spec) >= 8 and spec[7] is not None:
                    a.set_tag("HP", spec[7])
                out.write(a)
        pysam.index(str(path))
        return str(path)

    bam_d = _write_bam(tmp_path / "r38_d.bam", [
        ("r",   49_800, 6_500, [100, 1_000, 2_000, 3_000, 4_000, 6_350], [100, 100, 100, 100, 100, 100], [250], [300], 1),
        ("r_1", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100], [1_200], [400], 1),
        ("r_2", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100], [1_200], [400], 2),
        ("z",   49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100], [1_200], [400], 2),
    ])
    bam_e = _write_bam(tmp_path / "r38_e.bam", [
        ("r",   49_800, 6_500, [100, 1_000, 2_000, 3_000, 4_000, 6_350], [100, 100, 100, 100, 100, 100], [250], [300], 1),
        ("r_1", 49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100], [1_200], [400], 2),
        ("z",   49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100], [1_200], [400], 2),
    ])

    with state_client(standalone_app, {"d": bam_d, "e": bam_e}) as (client, state):
        state.add_dataset("ml", [bam_d, bam_e])

        # --- H1: Multi-dataset staged commit validates notebook filters against ONE atomic snapshot ---
        try:
            assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
            assert client.post("/api/jupyter/filter", json={"dataset_id": "e", "read_ids": ["z"]}).status_code == 200
            r_st = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d", "e"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "method": "combinatorial", "k": 2, "publish": False, "staged_run_id": "r38-h1",
                },
            )
            assert r_st.status_code == 200
            sid_h1 = r_st.json()["staged_fit_id"]
            # Change 'e' to ['r_1']; commit must read ONE snapshot and reject!
            assert client.post("/api/jupyter/filter", json={"dataset_id": "e", "read_ids": ["r_1"]}).status_code == 200
            r_cm = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={"commit_staged_fits": [sid_h1]},
            )
            assert r_cm.status_code == 200 and r_cm.json()["committed"] is False
        finally:
            client.delete("/api/jupyter/filter")

        # --- H2: Standalone staged_run_id (string or null) returns 422 and never wipes existing fit ---
        state.get_dataset("d").cluster_assignments = {"r": 0, "z": 1}
        for bad_body in ({"staged_run_id": "run-only"}, {"staged_run_id": None}, {"staged_run_id": "x", "publish": True}):
            r_h2 = client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json=bad_body)
            assert r_h2.status_code == 422
        assert state.get_dataset("d").cluster_assignments == {"r": 0, "z": 1}

        # --- H3: Dynamic publish_assignments rejects fabricated reads or labels outside computed result ---
        try:
            state.get_dataset("d").cluster_assignments = {}
            state.get_dataset("d").cluster_fit_id = None
            assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
            r_dyn = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "cluster_patterns": {"0": [1], "1": [0]},
                    "publish": False,
                },
            )
            assert r_dyn.status_code == 200
            dyn_res = r_dyn.json()["results"]["d"]
            assert list(dyn_res["assignments"].keys()) == ["z"]
            dyn_tok = dyn_res["publish_token"]
            # Attempt to inject uncomputed read r_1:999 using valid token -> MUST be rejected!
            r_bad_pub = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"], "peak_regions": [], "cluster_patterns": {},
                    "publish": True,
                    "publish_assignments": {"d": {"r_1": 999}},
                    "publish_tokens": {"d": dyn_tok},
                },
            )
            assert r_bad_pub.status_code == 200
            assert r_bad_pub.json()["published_datasets"] == []
            assert state.get_dataset("d").cluster_assignments == {}
            # Exact computed assignment succeeds!
            r_ok_pub = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"], "peak_regions": [], "cluster_patterns": {},
                    "publish": True,
                    "publish_assignments": {"d": dyn_res["assignments"]},
                    "publish_tokens": {"d": dyn_tok},
                },
            )
            assert r_ok_pub.status_code == 200
            assert r_ok_pub.json()["published_datasets"] == ["d"]
            assert state.get_dataset("d").cluster_assignments == dyn_res["assignments"]
        finally:
            client.delete("/api/jupyter/filter")

        # --- H4: Active empty notebook filter read_ids=[] restricts to 0 reads and invalidates staged fit ---
        try:
            r_st4 = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "method": "combinatorial", "k": 2, "publish": False, "staged_run_id": "r38-h4",
                },
            )
            sid_h4 = r_st4.json()["staged_fit_id"]
            assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": []}).status_code == 200
            assert notebook_read_filters().get("d") == []
            r_cm4 = client.post("/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false", json={"commit_staged_fits": [sid_h4]})
            assert r_cm4.status_code == 200 and r_cm4.json()["committed"] is False
            r_fresh4 = client.post(
                "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"],
                    "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                    "method": "combinatorial", "k": 2, "publish": True,
                },
            )
            assert r_fresh4.status_code == 200
            assert r_fresh4.json()["results"]["d"]["assignments"] == {}
        finally:
            client.delete("/api/jupyter/filter")

        # --- H6: Notebook filter independently enforced in coacc, footprint, snps, svs, nuc, region_sync ---
        try:
            assert client.post("/api/jupyter/filter", json={"dataset_id": "d", "read_ids": ["z"]}).status_code == 200
            r_co_h6 = client.get(
                "/api/coacc/metadata",
                params={"chrom": "chrS", "start": 50_000, "end": 56_000, "dataset_ids": "d", "bin_size": 1000,
                        "read_scopes_by_dataset": json.dumps({"d": {"read_ids": ["r"], "exact_read_ids": True}})},
            )
            assert r_co_h6.status_code == 200 and r_co_h6.json()["n_reads"] == 0
            r_fp_h6 = client.post(
                "/api/footprint/analyze?chrom=chrS&region_start=50000&region_end=56000&spanning=false",
                json={
                    "footprints": [{"absStart": 50_100, "absEnd": 50_280, "size": 180, "readId": "r", "datasetId": "d"}],
                    "dataset_ids": ["d"],
                    "read_scopes_by_dataset": {"d": {"read_ids": ["r"], "exact_read_ids": True}},
                    "include_sequences": False, "include_motifs": False, "include_profiles": False, "include_vplot": False, "include_coocc": False,
                },
            )
            assert r_fp_h6.status_code == 200 and r_fp_h6.json()["overlap_stats"]["d"]["total_reads"] == 0
            r_snp_h6 = client.post(
                "/api/variants/snps",
                json={"dataset_id": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["r"], "exact_read_ids": True},
            )
            assert r_snp_h6.status_code == 200 and r_snp_h6.json()["n_reads"] == 0
            r_sv_h6 = client.post(
                "/api/variants/svs",
                json={"dataset_id": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ["r"], "exact_read_ids": True},
            )
            assert r_sv_h6.status_code == 200 and r_sv_h6.json()["n_reads"] == 0
            _src_h6, recs_h6, _w6 = nuc_obs.resolve(
                state,
                {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "readScope": {"read_ids": ["r"], "exact_read_ids": True}},
                policy={"filters": {}},
            )
            assert len(recs_h6) == 0
            rs_data_h6, _hit = region_sync.load_window(
                state, {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "readIds": ["r"], "exactReadIds": True}, False,
            )
            assert rs_data_h6["reads"] == 0
        finally:
            client.delete("/api/jupyter/filter")

        # --- H7, H8, M7: Multi-library qualified SV matching, non-collapsing SNP/allele counts, provenance cache invalidation ---
        assert client.post(
            "/api/lift/provenance/ml",
            json={"molecule_groups": [[bam_d, "lib1"], [bam_e, "lib2"]], "joint_dedup": "off"},
        ).status_code == 200
        r_ml_comp = client.get("/api/reads/compact?chrom=chrS&start=50000&end=56000&dataset_id=ml&spanning=false&min_footprints=0")
        ml_r1_ids = [rd["analysis_id"] for rd in r_ml_comp.json()["reads"] if rd.get("id") == "r_1" and rd.get("analysis_id")]
        assert len(ml_r1_ids) == 2
        # H7: SV scan selects 1 for first qualified r_1, 2 for both qualified r_1
        r_sv1 = client.post("/api/variants/svs", json={"dataset_id": "ml", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": [ml_r1_ids[0]], "exact_read_ids": True})
        assert r_sv1.status_code == 200 and r_sv1.json()["n_reads"] == 1
        r_sv2 = client.post("/api/variants/svs", json={"dataset_id": "ml", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ml_r1_ids, "exact_read_ids": True})
        assert r_sv2.status_code == 200 and r_sv2.json()["n_reads"] == 2
        # H8: SNP scan and HP allele grouping keep BOTH qualified r_1 records separate (count=2, keyed by analysis_id)
        r_snp2 = client.post("/api/variants/snps", json={"dataset_id": "ml", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": ml_r1_ids, "exact_read_ids": True})
        assert r_snp2.status_code == 200 and r_snp2.json()["n_reads"] == 2
        r_all2 = client.post("/api/variants/alleles", json={"dataset_id": "ml", "chrom": "chrS", "start": 50_000, "end": 56_000, "source": "hp", "read_ids": ml_r1_ids, "exact_read_ids": True})
        assert r_all2.status_code == 200 and r_all2.json()["n_reads"] == 2
        assert set(r_all2.json()["assignments"].keys()) == set(ml_r1_ids)
        # M7: Changing provenance invalidates cached SNP scan key immediately
        sk_before = r_snp2.json()["scan_key"]
        assert client.post(
            "/api/lift/provenance/ml",
            json={"molecule_groups": [[bam_d, "replaced"], [bam_e, "lib2"]], "joint_dedup": "off"},
        ).status_code == 200
        r_snp_after = client.post("/api/variants/snps", json={"dataset_id": "ml", "chrom": "chrS", "start": 50_000, "end": 56_000, "read_ids": [ml_r1_ids[0]], "exact_read_ids": True})
        assert r_snp_after.status_code == 200 and r_snp_after.json()["n_reads"] == 0
        assert r_snp_after.json()["scan_key"] != sk_before

        # --- H10: Random-N co-acc sampling preserves structured scope and exactness ---
        r_h10_empty = client.get(
            "/api/coacc/matrix/data",
            params={"chrom": "chrS", "start": 50_000, "end": 56_000, "dataset_ids": "d", "bin_size": 1000,
                    "sample_n": 1, "read_scopes_by_dataset": json.dumps({"d": {"read_ids": []}})},
        )
        assert r_h10_empty.status_code == 200 and r_h10_empty.json()["n_reads"] == 0
        r_h10_exact = client.get(
            "/api/coacc/matrix/data",
            params={"chrom": "chrS", "start": 50_000, "end": 56_000, "dataset_ids": "d", "bin_size": 1000,
                    "sample_n": 20, "read_scopes_by_dataset": json.dumps({"d": {"read_ids": ["r"], "exact_read_ids": True}})},
        )
        assert r_h10_exact.status_code == 200 and r_h10_exact.json()["n_reads"] == 1

        # --- H11: nuc resolve_observation applies BOTH readScope AND readIds conjunctively ---
        _s11a, recs_11a, _w11a = nuc_obs.resolve(
            state,
            {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 56_000,
             "readScope": {"read_ids": ["r", "z"], "exact_read_ids": True}, "readIds": ["r"]},
            policy={"filters": {}},
        )
        _s11b, recs_11b, _w11b = nuc_obs.resolve(
            state,
            {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 56_000,
             "readScope": {"read_ids": ["r", "z"], "exact_read_ids": True}, "readIds": ["z"]},
            policy={"filters": {}},
        )
        assert [x.qname for x in recs_11a] == ["r"]
        assert [x.qname for x in recs_11b] == ["z"]

        # --- M1: cluster_all with viewports still honors dataset-level read_ids and exclude_read_ids ---
        r_m1_empty = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "read_ids": {"d": []},
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "method": "combinatorial", "k": 2, "publish": False,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000}],
            },
        )
        assert r_m1_empty.status_code == 200 and r_m1_empty.json()["results"]["d"]["assignments"] == {}
        r_m1_excl = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "exclude_read_ids": {"d": ["z"]},
                "exclude_read_ids_by_view": {"d": ["r_1"]},
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "method": "combinatorial", "k": 2, "publish": False,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "exclude_read_ids": ["r_2"]}],
            },
        )
        assert r_m1_excl.status_code == 200
        assert set(r_m1_excl.json()["results"]["d"]["assignments"].keys()) == {"r"}

        # --- M2: Annotation clustering honors outer empty read_ids alongside read_scopes ---
        req_m2 = AnnotationClusterRequest(
            dataset_ids=["d"], chrom="chrS", start=50_000, end=56_000,
            read_ids={"d": []},
            read_scopes={"d": {"filter_groups": [["z"]], "union_scopes": [{"read_ids": ["r_1", "z"]}]}},
        )
        _q_m2, names_m2 = annotations_endpoint._per_dataset_read_names(state, "chrS", 50_000, 56_000, ["d"], request=req_m2)
        assert names_m2["d"] == set()

        # --- M3: MatchedViewPanel declares and enforces union_scopes ---
        r_m3 = client.post(
            "/api/cluster_matched_views",
            json={
                "mode": "separate", "method": "combinatorial", "k": 2,
                "views": [
                    {"id": "v1", "chrom": "chrS", "start": 50_000, "end": 56_000,
                     "panels": [{"dataset_id": "d", "result_key": "p1", "union_scopes": [{"read_ids": ["z"]}]}],
                     "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}]},
                    {"id": "v2", "chrom": "chrS", "start": 50_000, "end": 56_000,
                     "panels": [{"dataset_id": "d", "result_key": "p2", "union_scopes": [{"read_ids": ["z"]}]}],
                     "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}]},
                ],
            },
        )
        assert r_m3.status_code == 200
        assert set(r_m3.json()["results"]["p1"]["assignments"].keys()) == {"z"}
        assert set(r_m3.json()["results"]["p2"]["assignments"].keys()) == {"z"}

        # --- M5: region_sync cache key distinguishes excludeReadIds and unionScopes ---
        w_base = {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 56_000}
        d0, _ = region_sync.load_window(state, w_base, False)
        d_ex, hit_ex = region_sync.load_window(state, {**w_base, "excludeReadIds": ["z"]}, False)
        d_un, hit_un = region_sync.load_window(state, {**w_base, "unionScopes": [{"read_ids": ["z"]}]}, False)
        assert d0["reads"] == 4
        assert d_ex["reads"] == 3 and not hit_ex
        assert d_un["reads"] == 1 and not hit_un


def test_round39_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Round 39 regressions: H1-H11, H13, M1-M3, M5-M6."""
    import json
    from types import SimpleNamespace
    import pysam

    from tests.test_cluster_refill import state_client
    from models.requests import AnnotationClusterRequest, FootprintAnalysisRequest
    from services import (
        annotations_endpoint,
        clustering_endpoint,
        coaccessibility,
        coaccessibility_endpoint,
        fiberhmm_variant_layers as fvl,
        footprint_endpoint,
        sv_endpoint,
        variants_endpoint,
    )
    from services.analysis_query import notebook_filter_lock
    from services.figure.tracks import reads as figure_reads
    from services.genome_loading import state_lock
    from services.nuc import observations as nuc_obs
    from lab.services import region_sync
    import server

    def _write_bam(path, specs):
        hdr = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrS", "LN": 200_000}]}
        with pysam.AlignmentFile(str(path), "wb", header=hdr) as out:
            for spec in specs:
                name, rstart, rlen, ns, nl = spec[:5]
                a = pysam.AlignedSegment(out.header)
                a.query_name = name
                a.query_sequence = "A" * rlen
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                a.set_tag("ns", ns)
                a.set_tag("nl", nl)
                if len(spec) >= 7:
                    a.set_tag("as", spec[5])
                    a.set_tag("al", spec[6])
                if len(spec) >= 8 and spec[7] is not None:
                    a.set_tag("HP", spec[7])
                out.write(a)
        pysam.index(str(path))
        return str(path)

    bam_base = _write_bam(tmp_path / "r39_base.bam", [
        ("r",   49_800, 6_500, [100, 1_000, 2_000, 3_000, 4_000, 6_350], [100, 100, 100, 100, 100, 100], [250], [300], 1),
        ("r_1", 49_800, 6_500, [100, 1_000, 2_000, 3_000, 4_000, 6_350], [100, 100, 100, 100, 100, 100], [250], [300], 1),
        ("r_2", 49_800, 6_500, [100, 1_000, 2_000, 3_000, 4_000, 6_350], [100, 100, 100, 100, 100, 100], [250], [300], 1),
        ("z",   49_800, 6_500, [250, 1_000, 2_000, 3_000, 4_000, 6_350], [300, 100, 100, 100, 100, 100], [1_200], [400], 2),
    ])

    jstate = server.jupyter_state
    saved_rf = dict(jstate.read_filter)
    try:
      with state_client(standalone_app, {"d": bam_base}) as (client, state):
        jstate.read_filter.clear()
        state.max_working_reads = 0
        state.performance = {**state.performance, "effective": "standard", "sample_target": 500}
        state.clear_cache()

        # --- H1: DELETE /api/jupyter/clear acquires state_lock + notebook_filter_lock ---
        jstate.read_filter["d"] = ["r"]
        locks_entered: list[str] = []
        orig_state_lock = state_lock
        orig_nb_lock = notebook_filter_lock
        from contextlib import contextmanager
        @contextmanager
        def _trace_state_lock(obj):
            locks_entered.append("state")
            with orig_state_lock(obj):
                yield
        @contextmanager
        def _trace_nb_lock():
            locks_entered.append("nb")
            with orig_nb_lock():
                yield
        with monkeypatch.context() as mp:
            mp.setattr("services.genome_loading.state_lock", _trace_state_lock)
            mp.setattr("services.analysis_query.notebook_filter_lock", _trace_nb_lock)
            r_h1 = client.delete("/api/jupyter/clear")
        assert r_h1.status_code == 200
        assert "state" in locks_entered and "nb" in locks_entered
        assert jstate.read_filter == {}

        # --- H2 & H3: dynamic grant binds label_space, advances revision, rejects replay over newer strict refill ---
        ds = state.get_dataset("d")
        ds.cluster_assignments = {"r": 0}
        ds.cluster_fit_id = "fit1"
        ds.cluster_fit_revision = 1
        ds.cluster_refill_added = None
        r_dyn_fit2 = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": {0: [1]},
                "label_space": "fit2",
                "publish": False,
            },
        )
        assert r_dyn_fit2.status_code == 200
        tok_fit2 = r_dyn_fit2.json()["results"]["d"]["publish_token"]
        asgn_fit2 = r_dyn_fit2.json()["results"]["d"]["assignments"]
        # H2: substituting label_space="fit1" or omitting label_space MUST be rejected!
        for bad_ls in ("fit1", None):
            r_bad_ls = client.post(
                "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
                json={
                    "dataset_ids": ["d"],
                    "label_space": bad_ls,
                    "publish": True,
                    "publish_assignments": {"d": asgn_fit2},
                    "publish_tokens": {"d": tok_fit2},
                },
            )
            assert r_bad_ls.status_code == 200
            assert r_bad_ls.json()["published_datasets"] == []
            assert ds.cluster_assignments == {"r": 0}

        # H3: compute grant under matching fit1, publish it, run strict refill, then replay old grant -> rejected!
        r_dyn_fit1 = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": {0: [1]},
                "label_space": "fit1",
                "publish": False,
            },
        )
        tok_fit1 = r_dyn_fit1.json()["results"]["d"]["publish_token"]
        asgn_fit1 = r_dyn_fit1.json()["results"]["d"]["assignments"]
        rev_before = ds.cluster_fit_revision
        r_pub1 = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "label_space": "fit1",
                "publish": True,
                "publish_assignments": {"d": asgn_fit1},
                "publish_tokens": {"d": tok_fit1},
            },
        )
        assert r_pub1.json()["published_datasets"] == ["d"]
        assert ds.cluster_fit_revision > rev_before
        assert "r_1" in ds.cluster_assignments
        # Idempotent retry before any newer mutation succeeds as no-op
        r_retry = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "label_space": "fit1",
                "publish": True,
                "publish_assignments": {"d": asgn_fit1},
                "publish_tokens": {"d": tok_fit1},
            },
        )
        assert r_retry.json()["published_datasets"] == ["d"]
        # Strict refill clears distant dynamic read z (or all dynamic reads with empty viewport / strict cutoff)
        r_refill = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "read_ids": {"d": ["r"]},
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": {0: [1]},
                "label_space": "fit1",
                "max_distance": 0.0,
                "publish": True,
            },
        )
        assert r_refill.status_code == 200
        assert "z" not in ds.cluster_assignments
        after_refill = dict(ds.cluster_assignments)
        # Replaying old accepted dynamic grant MUST NOT overwrite the newer strict refill!
        r_replay = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "label_space": "fit1",
                "publish": True,
                "publish_assignments": {"d": asgn_fit1},
                "publish_tokens": {"d": tok_fit1},
            },
        )
        assert r_replay.json()["published_datasets"] == []
        assert ds.cluster_assignments == after_refill

        # --- H4 & M1: assign_to_clusters + cluster_all + coacc + footprint resolve aliases & honor top-level restrictions ---
        r_h4_empty = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "read_ids": {"primary": []},
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": {0: [1]},
                "publish": False,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000}],
            },
        )
        assert r_h4_empty.status_code == 200 and r_h4_empty.json()["results"].get("d", {}).get("assignments", {}) == {}

        r_h4_excl = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "exclude_read_ids": {"primary": ["z"]},
                "exclude_read_ids_by_view": {"d": ["r_1"]},
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": {0: [1]},
                "publish": False,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000, "exclude_read_ids": ["r_2"]}],
            },
        )
        assert r_h4_excl.status_code == 200
        assert set(r_h4_excl.json()["results"]["d"]["assignments"].keys()) == {"r"}

        # M1: cluster_all alias "primary" with viewport
        r_m1_ca = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "read_ids": {"primary": []},
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "method": "combinatorial", "k": 2, "publish": False,
                "viewports": [{"dataset_id": "d", "result_key": "d", "chrom": "chrS", "start": 50_000, "end": 56_000}],
            },
        )
        assert r_m1_ca.status_code == 200 and r_m1_ca.json()["results"]["d"]["assignments"] == {}

        # M1 & M2: coaccessibility + footprint alias resolution and explicit empty read_ids_by_dataset alongside read_scopes
        co_scope_alias = coaccessibility_endpoint._coacc_scope(
            state, chrom="chrS", start=50_000, end=56_000, dataset_ids="d",
            read_scopes_by_dataset=json.dumps({"primary": {"read_ids": ["r"], "exact_read_ids": True}}),
        )
        assert "d" in (co_scope_alias.read_scopes_by_dataset or {})
        _m_alias, n_alias = coaccessibility.build_accessibility_matrix(
            state, co_scope_alias.query, 200, read_scopes_by_dataset=co_scope_alias.read_scopes_by_dataset,
        )
        assert n_alias == 1

        co_scope_empty = coaccessibility_endpoint._coacc_scope(
            state, chrom="chrS", start=50_000, end=56_000, dataset_ids="d",
            read_ids_by_dataset=json.dumps({"d": []}),
            read_scopes_by_dataset=json.dumps({"d": {"read_ids": ["r", "z"]}}),
        )
        _m_emp, n_emp = coaccessibility.build_accessibility_matrix(
            state, co_scope_empty.query, 200, read_scopes_by_dataset=co_scope_empty.read_scopes_by_dataset,
        )
        assert n_emp == 0

        r_fp = client.post(
            "/api/footprint/analyze?chrom=chrS&region_start=50000&region_end=56000&spanning=false",
            json={
                "footprints": [{"start": 50_050, "end": 50_350}],
                "dataset_ids": ["d"],
                "read_ids_by_dataset": {"d": []},
                "read_scopes_by_dataset": {"primary": {"read_ids": ["r", "z"]}},
                "include_overlap": True, "include_profiles": False, "include_vplot": False, "include_motifs": False,
            },
        )
        assert r_fp.status_code == 200
        assert r_fp.json()["overlap_stats"]["d"]["total_reads"] == 0

        # --- H5: Figure _panel_state treats empty jupyterReadFilter {"d": []} as active empty restriction ---
        fe_empty_nb = {"jupyterReadFilter": {"d": []}, "panels": [{"id": "d", "datasetId": "d", "stateKey": "d"}]}
        st_empty_nb = figure_reads._panel_state(fe_empty_nb, "d")
        assert st_empty_nb["has_notebook_filter"] is True
        assert st_empty_nb["filter_sets"] == [set()]
        assert st_empty_nb["filter"] == set()

        # --- H6: scan_peaks uses notebook_filters_override snapshot captured at key time ---
        jstate.read_filter["d"] = ["z"]
        from models.requests import ScanPeaksRequest
        r_h6 = clustering_endpoint.run_scan_peaks_endpoint(
            state=state,
            req=ScanPeaksRequest(dataset_ids=["d"], min_width=50, min_reads=1),
            chrom="chrS", start=50_000, end=56_000, dataset_id="d", spanning=False,
            notebook_filters_override={"d": []},
        )
        assert r_h6["n_reads"] == 0
        jstate.read_filter.clear()

        # --- H7: region_sync snapshots notebook_read_filters once for key & query ---
        state.__dict__.pop("_region_sync_windows", None)
        nb_calls = {"n": 0}
        def _flipping_nb():
            nb_calls["n"] += 1
            return {"d": []} if nb_calls["n"] == 1 else {}
        with monkeypatch.context() as mp:
            mp.setattr("services.analysis_query.notebook_read_filters", _flipping_nb)
            d_h7, _ = region_sync.load_window(state, {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 56_000}, False)
        assert d_h7["reads"] == 0

        # --- H8: nuc cohort + regularity caches distinguish active notebook filter ---
        state.__dict__.pop("_nuc_cohorts", None)
        obs_h8 = {"obsId": "o1", "label": "o1", "datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 56_000}
        with monkeypatch.context() as mp:
            mp.setattr("services.nuc.jobs.active_config", lambda _st, _did: None)
            _s0, recs0, *_ = nuc_obs.observation_cohort(state, obs_h8, {"filters": {}}, quick=False)
            jstate.read_filter["d"] = ["z"]
            _s1, recs1, *_ = nuc_obs.observation_cohort(state, obs_h8, {"filters": {}}, quick=False)
            jstate.read_filter["d"] = []
            _s2, recs2, *_ = nuc_obs.observation_cohort(state, obs_h8, {"filters": {}}, quick=False)
        assert len(recs0) == 4 and len(recs1) == 1 and len(recs2) == 0
        jstate.read_filter.clear()

        # --- H11: /api/cluster_projection & sort_by=projection enforce notebook restrictions (including empty []) ---
        ds.cluster_assignments = {"r": 0, "z": 1}
        jstate.read_filter["d"] = []
        r_proj_empty = client.post(
            "/api/cluster_projection?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_assignments": {"d": {"r": 0, "z": 1}},
            },
        )
        assert r_proj_empty.status_code == 200 and r_proj_empty.json().get("n_reads", 0) == 0
        r_sort_empty = client.post(
            "/api/sort_reads?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"], "sort_by": "projection",
                "cluster_assignments": {"d": {"r": 0, "z": 1}},
                "projection": {"peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}]},
            },
        )
        assert r_sort_empty.status_code == 200
        assert r_sort_empty.json()["results"]["d"]["read_sort_order"] == []
        jstate.read_filter["d"] = ["r"]
        r_sort_r = client.post(
            "/api/sort_reads?chrom=chrS&start=50000&end=56000&spanning=false",
            json={
                "dataset_ids": ["d"], "sort_by": "projection",
                "cluster_assignments": {"d": {"r": 0, "z": 1, "unplaced_outside": 0}},
                "projection": {"peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}]},
            },
        )
        assert r_sort_r.status_code == 200
        assert "z" not in r_sort_r.json()["results"]["d"]["read_sort_order"]
        assert "unplaced_outside" not in r_sort_r.json()["results"]["d"]["read_sort_order"]
        jstate.read_filter.clear()

        # --- M3: annotations merges inner + outer exclude_read_ids before working-set capping ---
        state.max_working_reads = 1
        state.clear_cache()
        req_m3 = AnnotationClusterRequest(
            dataset_ids=["d"], chrom="chrS", start=50_000, end=56_000,
            exclude_read_ids={"d": ["r_1", "r_2"]},
            read_scopes={"d": {"exclude_read_ids": ["r"]}},
        )
        _q_m3, names_m3 = annotations_endpoint._per_dataset_read_names(state, "chrS", 50_000, 56_000, ["d"], request=req_m3)
        assert set(names_m3["d"]) == {"z"}
        state.max_working_reads = 0
        state.clear_cache()

        # --- H9 (layer SV split), H10 (multi-library SV split & linkage), H13 (nuc _ReadIds qualified), M6 (SNP provenance race) ---
        bam_lib1 = tmp_path / "r39_lib1.bam"
        bam_lib2 = tmp_path / "r39_lib2.bam"
        hdr = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrS", "LN": 200_000}]}
        for path_b, base_snp in [(bam_lib1, "A"), (bam_lib2, "G")]:
            with pysam.AlignmentFile(str(path_b), "wb", header=hdr) as out:
                rd = pysam.AlignedSegment(out.header)
                rd.query_name = "r_1"
                rd.flag = 0
                rd.reference_id = 0
                rd.reference_start = 50_000
                seq = list("C" * 1000)
                seq[100] = base_snp
                rd.query_sequence = "".join(seq)
                rd.cigar = [(0, 1000)]
                rd.mapping_quality = 60
                rd.query_qualities = pysam.qualitystring_to_array("I" * 1000)
                rd.set_tag("ns", [50, 200, 350, 500, 650, 800])
                rd.set_tag("nl", [100, 100, 100, 100, 100, 100])
                out.write(rd)
            pysam.index(str(path_b))
        state.add_dataset("ml", [str(bam_lib1), str(bam_lib2)])
        ds_ml = state.get_dataset("ml")
        ds_ml.molecule_groups = {str(bam_lib1): "lib1", str(bam_lib2): "lib2"}
        # Extract qualified alignment-record IDs from compact reads
        r_ml_reads = client.get("/api/reads/compact?chrom=chrS&start=50000&end=51000&dataset_id=ml&max_reads=20")
        ml_aids = sorted(rd["analysis_id"] for rd in r_ml_reads.json()["reads"])
        assert len(ml_aids) == 2

        # H10: native SV split preserves BOTH libraries' colliding QNAMEs
        split_ml = sv_endpoint.sv_split_payload(
            state, dataset_id="ml", chrom="chrS", start=50_000, end=51_000, t="D", ref=50_400, length=50,
        )
        assert sorted(split_ml["assignments"].keys()) == ml_aids
        assert split_ml["counts"] == [0, 2, 0]

        # H9: native SV split enforces active notebook filter even when called directly
        jstate.read_filter["ml"] = []
        split_ml_nb = sv_endpoint.sv_split_payload(
            state, dataset_id="ml", chrom="chrS", start=50_000, end=51_000, t="D", ref=50_400, length=50,
        )
        assert split_ml_nb["assignments"] == {}
        jstate.read_filter.clear()

        # H9: layer-backed fvl.sv_split_payload enforces both _variant_read_scope and notebook filter
        dummy_row = SimpleNamespace(read_id="r_sv", start=50_400, end=50_450, extra={"t": "D", "len": 50})
        with monkeypatch.context() as mp:
            mp.setattr(fvl, "_visible", lambda *_a, **_k: (lambda _rid: True))
            mp.setattr(fvl, "dataset_rows", lambda *_a, **_k: [dummy_row])
            mp.setattr(fvl, "_filter_sv_rows", lambda rows, **_k: list(rows))
            mp.setattr(fvl, "_reference_extents", lambda *_a, **_k: {"r_ref": (50_000, 51_000)})
            mp.setattr(fvl, "compact_sv_entries", lambda rows, min_len, extents, chrom: [
                {"id": r.read_id, "reference_start": 50_000, "reference_end": 51_000, "sv": [{"t": "D", "ref": 50_400, "len": 50}], "sv_evidence": [{"t": "D", "ref": 50_400, "len": 50}]}
                for r in rows
            ] + [
                {"id": k, "reference_start": v[0], "reference_end": v[1], "sv": [], "sv_evidence": []}
                for k, v in extents.items()
            ])
            jstate.read_filter["ml"] = ["r_sv"]
            lay_nb = fvl.sv_split_payload(state, ds_ml, chrom="chrS", start=50_000, end=51_000, t="D", ref=50_400, length=50)
            assert set(lay_nb["assignments"].keys()) == {"r_sv"}
            jstate.read_filter.clear()

        # H13: nuc_obs.resolve with readIds=[ml_aids[0]] (no readScope) matches ONLY that one library's record
        _sm, recs_h13, _wm = nuc_obs.resolve(
            state, {"datasetId": "ml", "chrom": "chrS", "start": 50_000, "end": 51_000, "readIds": [ml_aids[0]]},
            policy={"filters": {}},
        )
        assert len(recs_h13) == 1

        # M5: lifted nuc_obs.resolve matches exact chain placement and rejects nonexistent absent-chain
        from services.nuc.live import Rec
        mol_k = 'mol:v1 ["d","r_lift"]'
        c_real = f'lift-cohort:v1 {json.dumps([mol_k, "r_lift", "sha1:0", 0, "chain0"], separators=(",", ":"))}'
        c_absent = f'lift-cohort:v1 {json.dumps([mol_k, "r_lift", "sha1:0", 0, "absent-chain"], separators=(",", ":"))}'
        c_gp = f'lift-cohort:v1 {json.dumps([mol_k, "r_lift", "sha1:0", 0, "primary"], separators=(",", ":"))}'
        c_rk = f'lift-record:v1 {json.dumps([mol_k, "r_lift", "sha1:0"], separators=(",", ":"))}'
        fake_src = SimpleNamespace(browser_id="d", kind="lifted", paths=(str(bam_base),))
        fake_rec = Rec(str(bam_base), "sha1", 0, "r_lift", None, False, ((0, 1000),), mol_k, ((50_000, 51_000),), False, (c_real,))
        with monkeypatch.context() as mp:
            mp.setattr(nuc_obs, "nuc_source", lambda _st, _id: fake_src)
            mp.setattr(nuc_obs, "source_windows", lambda *_a, **_k: [("chrS", 50_000, 51_000)])
            mp.setattr(nuc_obs, "_lifted_records", lambda *_a, **_k: [fake_rec])
            _, r_real, _ = nuc_obs.resolve(state, {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 51_000,
                                                   "readScope": {"read_ids": [c_real], "exact_read_ids": True}}, {"filters": {}})
            _, r_gp, _ = nuc_obs.resolve(state, {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 51_000,
                                                 "readScope": {"read_ids": [c_gp], "exact_read_ids": True}}, {"filters": {}})
            _, r_rk, _ = nuc_obs.resolve(state, {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 51_000,
                                                 "readScope": {"read_ids": [c_rk], "exact_read_ids": True}}, {"filters": {}})
            _, r_abs, _ = nuc_obs.resolve(state, {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 51_000,
                                                  "readScope": {"read_ids": [c_absent], "exact_read_ids": True}}, {"filters": {}})
            _, r_ex_abs, _ = nuc_obs.resolve(state, {"datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 51_000,
                                                     "readScope": {"exclude_read_ids": [c_absent]}}, {"filters": {}})
            assert (len(r_real), len(r_gp), len(r_rk), len(r_abs), len(r_ex_abs)) == (1, 1, 1, 0, 1)

        # M6: variants_endpoint._entry does not poison cache if molecule_groups mutates mid-scan
        variants_endpoint._CACHE.clear()
        orig_records = variants_endpoint._records
        def _mutating_records(*args, **kwargs):
            ds_ml.molecule_groups = None
            return orig_records(*args, **kwargs)
        params_m6 = {
            "min_bq": 20, "min_mapq": 0, "max_indel": 10,
            "include_duplicates": False, "include_qcfail": False, "hide_uncalled": True,
        }
        with monkeypatch.context() as mp:
            mp.setattr(variants_endpoint, "_records", _mutating_records)
            variants_endpoint._entry(state, "ml", "chrS", 50_000, 51_000, params_m6, None)
        assert len(variants_endpoint._CACHE) == 0
    finally:
        jstate.read_filter.clear()
        jstate.read_filter.update(saved_rf)
        jstate.read_filter.update(saved_rf)

def test_round40_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Round 40 regressions: H1-H7, M1-M3."""
    import json
    from types import SimpleNamespace
    import pysam

    from tests.test_cluster_refill import state_client
    from models.requests import AnnotationClusterRequest
    from services import (
        annotations_endpoint,
        compact_read_loader,
        dataset_registration,
        sv_endpoint,
        sv_events,
        variants_endpoint,
    )
    from services.differences.calls import MembershipIndex
    from services.nuc import observations as nuc_obs, regularity as nuc_reg
    from services.nuc.live import Rec
    from services.nuc.store import RecordOutputs
    import server

    def _write_bam(path, specs):
        hdr = {"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrS", "LN": 200_000}]}
        with pysam.AlignmentFile(str(path), "wb", header=hdr) as out:
            for spec in specs:
                name, rstart, rlen, ns, nl = spec[:5]
                base_snp = spec[5] if len(spec) > 5 else None
                a = pysam.AlignedSegment(out.header)
                a.query_name = name
                seq = list("C" * rlen)
                if base_snp is not None:
                    seq[100] = base_snp
                a.query_sequence = "".join(seq)
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = ((0, rlen),)
                a.query_qualities = pysam.qualitystring_to_array("I" * rlen)
                a.set_tag("ns", ns)
                a.set_tag("nl", nl)
                out.write(a)
        pysam.index(str(path))
        return str(path)

    ns6 = [50, 200, 350, 500, 650, 800]
    nl6 = [100] * 6
    bam_base = _write_bam(tmp_path / "r40_base.bam", [
        ("r",   50_000, 1000, ns6, nl6),
        ("r_1", 50_000, 1000, ns6, nl6),
        ("r_2", 50_000, 1000, ns6, nl6),
        ("z",   50_000, 1000, [50, 200, 350, 500, 650, 800], [50, 50, 50, 50, 50, 50]),
    ])
    bam_l1 = _write_bam(tmp_path / "r40_l1.bam", [("r", 50_000, 1000, ns6, nl6, "A")])
    bam_l2 = _write_bam(tmp_path / "r40_l2.bam", [("r", 50_000, 1000, ns6, nl6, "G")])

    jstate = server.jupyter_state
    saved_rf = dict(jstate.read_filter)
    try:
      with state_client(standalone_app, {"d": bam_base}) as (client, state):
        jstate.read_filter.clear()
        state.max_working_reads = 0
        state.performance = {**state.performance, "effective": "standard", "sample_target": 500}
        state.clear_cache()

        state.add_dataset("ml", [bam_l1, bam_l2])
        ds_ml = state.get_dataset("ml")
        ds_ml.molecule_groups = {bam_l1: "L1", bam_l2: "L2"}
        r_ml_reads = client.get("/api/reads/compact?chrom=chrS&start=50000&end=51000&dataset_id=ml&max_reads=20")
        ml_rows = r_ml_reads.json()["reads"]
        ml_aids = sorted(rd["analysis_id"] for rd in ml_rows)
        assert len(ml_aids) == 2

        # --- H1: regularity_analysis uses ONE immutable notebook snapshot across ABA flips ---
        nuc_reg.invalidate_regularity_cache()
        jstate.read_filter["d"] = ["r"]
        obs_seen = []
        def _fake_obs_reg(st, obs, policy, params, **kwargs):
            _src, recs, _wins = nuc_obs.resolve(st, obs, policy)
            obs_seen.append((obs["obsId"], sorted(r.qname for r in recs)))
            if obs["obsId"] == "o1":
                # Simulate ABA flip: B during o2, then back to A before final check
                jstate.read_filter["d"] = ["z"]
            elif obs["obsId"] == "o2":
                jstate.read_filter["d"] = ["r"]
            return {"obsId": obs["obsId"], "label": obs["label"], "datasetId": obs["datasetId"], "qnames": sorted(r.qname for r in recs)}
        with monkeypatch.context() as mp:
            mp.setattr(nuc_reg, "observation_regularity", _fake_obs_reg)
            mp.setattr(nuc_reg, "prefetch_references", lambda *_a, **_k: {})
            mp.setattr(nuc_reg, "dataset_reference", lambda *_a, **_k: None)
            obs_list = [
                {"obsId": "o1", "label": "o1", "datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 51_000},
                {"obsId": "o2", "label": "o2", "datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 51_000},
            ]
            res_aba = nuc_reg.regularity_analysis(state, obs_list)
            assert res_aba["observations"][0]["qnames"] == ["r", "r_1", "r_2"]
            assert res_aba["observations"][1]["qnames"] == ["r", "r_1", "r_2"]
            # Repeat call hits consistent cache
            res_aba2 = nuc_reg.regularity_analysis(state, obs_list)
            assert res_aba2["observations"][1]["qnames"] == ["r", "r_1", "r_2"]
        jstate.read_filter.clear()

        # --- H2: compact SV summaries with library_id preserve distinct multi-library molecules ---
        compact_pair = [
            {"id": "r", "library_id": "L1", "analysis_id": ml_aids[0], "reference_start": 50_000, "reference_end": 51_000,
             "sv": [{"t": "D", "ref": 50_400, "len": 50}], "sv_evidence": [{"t": "D", "ref": 50_400, "len": 50}]},
            {"id": "r", "library_id": "L2", "analysis_id": ml_aids[1], "reference_start": 50_000, "reference_end": 51_000,
             "sv": [{"t": "D", "ref": 50_400, "len": 50}], "sv_evidence": [{"t": "D", "ref": 50_400, "len": 50}]},
        ]
        by_compact = sv_events.classify_molecules(((r, r) for r in compact_pair), t="D", ref=50_400, length=50)
        assert sorted(by_compact.keys()) == ml_aids
        summ_compact = sv_events.sv_summary_for_reads(compact_pair, 50_000, 51_000, min_len=30)
        assert summ_compact is not None and summ_compact["clusters"][0]["support"] == 2
        assert summ_compact["clusters"][0]["informative"] == 2

        # --- H3: native SV payload_version=2 membership resolves every classified qualified row ---
        split_v2 = sv_endpoint.sv_split_payload(
            state, dataset_id="ml", chrom="chrS", start=50_000, end=51_000,
            t="D", ref=50_400, length=50, payload_version=2,
        )
        diff_env = split_v2["differences"]
        calls_v2 = diff_env["calls_by_molecule"]
        rows_v2 = diff_env["membership"]["rows"]["ml"]
        assert len(calls_v2) == 2
        for aid in ml_aids:
            assert aid in rows_v2
            assert rows_v2[aid] in calls_v2

        # --- H4 & H7: nucleosome aggregation keeps distinct native libraries separate & provenance invalidates cache ---
        state.__dict__.pop("_nuc_cohorts", None)
        obs_ml = {"obsId": "oml", "label": "oml", "datasetId": "ml", "chrom": "chrS", "start": 50_000, "end": 51_000,
                  "readScope": {"read_ids": ml_aids, "exact_read_ids": True}}
        dummy_out = SimpleNamespace()
        with monkeypatch.context() as mp:
            fake_cfg = SimpleNamespace(config_for=lambda _p: "cfg1")
            mp.setattr("services.nuc.jobs.active_config", lambda _st, _did: fake_cfg)
            mp.setattr("services.nuc.jobs.config_identity", lambda _c: "cfg1")
            mp.setattr(nuc_obs, "config_matches", lambda _c, _p: True)
            mp.setattr(nuc_obs, "outputs_match_transforms", lambda _c, _p: True)
            mp.setattr(nuc_obs.STORE, "config_of", lambda _p: "cfg1")
            mp.setattr(nuc_obs.STORE, "get", lambda _p, _s, _o: dummy_out)
            mp.setattr(nuc_obs.STORE, "failed", lambda _p, _s, _o: None)
            _s4, recs4, _w4, _c4, mols4, counts4 = nuc_obs.observation_cohort(state, obs_ml, {"filters": {}}, quick=False)
            assert len(recs4) == 2
            assert len(mols4) == 2
            assert counts4["aliases"] == {}
            # H7: renaming library L1 -> L3 invalidates cached cohort (old qualified IDs no longer match)
            ds_ml.molecule_groups = {bam_l1: "L3", bam_l2: "L2"}
            dataset_registration.invalidate_dataset_caches(state, "ml")
            _s7, recs7, _w7, _c7, mols7, _cnt7 = nuc_obs.observation_cohort(state, obs_ml, {"filters": {}}, quick=False)
            assert len(recs7) == 1 and len(mols7) == 1
        ds_ml.molecule_groups = {bam_l1: "L1", bam_l2: "L2"}

        # --- H5: SNP allele-matrix second pass (no FASTA) uses entry's immutable mg_snapshot ---
        variants_endpoint._CACHE.clear()
        params_h5 = {
            "min_bq": 20, "min_mapq": 0, "max_indel": 10,
            "include_duplicates": False, "include_qcfail": False, "hide_uncalled": True,
            "min_maf": 0.1, "min_depth": 1, "both_strands": False, "mode": "basecall",
        }
        entry_h5 = variants_endpoint._entry(state, "ml", "chrS", 50_000, 51_000, params_h5, None)
        assert entry_h5["pile"].n_reads == 2 and entry_h5["pile"].reads is None
        # Mutate provenance before matrix construction, then restore
        ds_ml.molecule_groups = None
        cands_h5 = [{"id": "50100:snv:A/G", "pos": 50_100, "kind": "snv", "alleles": ["A", "G"]}]
        mat_h5 = variants_endpoint._matrix(state, entry_h5, cands_h5, params_h5, None)
        assert len(mat_h5.names) == 2
        assert entry_h5["matrix"] is None  # did not publish while provenance was mutated
        ds_ml.molecule_groups = {bam_l1: "L1", bam_l2: "L2"}

        # --- H6: local BAM read OSError propagates instead of returning empty reads and wiping fits ---
        ds_d = state.get_dataset("d")
        ds_d.cluster_assignments = {"r": 0, "z": 1}
        ds_d.cluster_fit_id = "keep-fit"
        state.clear_cache()
        def _boom_fetch(*_a, **_k):
            raise OSError("disk or tempdir unavailable")
        with monkeypatch.context() as mp:
            mp.setattr("services.bam_handles.get_bam_handle", lambda _p: SimpleNamespace(
                references=("chrS",), header={}, fetch=_boom_fetch,
            ))
            try:
                client.post(
                    "/api/cluster_all?chrom=chrS&start=50000&end=51000&spanning=false",
                    json={
                        "dataset_ids": ["d"],
                        "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                        "method": "combinatorial", "k": 2, "publish": True,
                    },
                )
                assert False, "expected OSError to propagate"
            except OSError:
                pass
        assert ds_d.cluster_assignments == {"r": 0, "z": 1}
        assert ds_d.cluster_fit_id == "keep-fit"
        assert not any(k[0] == "d" for k in state._broad_cache)

        # --- M1: cluster_all and annotations honor exclude_read_ids keyed by 'primary' ---
        r_m1_noview = client.post(
            "/api/cluster_all?chrom=chrS&start=50000&end=51000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "exclude_read_ids": {"primary": ["r", "r_1", "r_2", "z"]},
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "method": "combinatorial", "k": 2, "publish": False,
            },
        )
        assert r_m1_noview.status_code == 200
        assert r_m1_noview.json()["results"].get("d", {}).get("assignments", {}) == {}
        req_m1_ann = AnnotationClusterRequest(
            dataset_ids=["d"], chrom="chrS", start=50_000, end=51_000,
            exclude_read_ids={"primary": ["r", "r_1", "r_2", "z"]},
        )
        _q_m1a, names_m1a = annotations_endpoint._per_dataset_read_names(state, "chrS", 50_000, 51_000, ["d"], request=req_m1_ann)
        assert names_m1a["d"] == set()

        # --- M2: sort_by=projection matches projection map under ordinary alias & qualified notebook filters ---
        jstate.read_filter["d"] = ["r"]
        r_m2_r = client.post(
            "/api/sort_reads?chrom=chrS&start=50000&end=51000&spanning=false",
            json={
                "dataset_ids": ["d"], "sort_by": "projection",
                "cluster_assignments": {"d": {"r": 0, "r_1": 0, "r_2": 0, "z": 1}},
                "projection": {"peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}]},
            },
        )
        assert r_m2_r.status_code == 200
        assert set(r_m2_r.json()["results"]["d"]["read_sort_order"]) == {"r", "r_1", "r_2"}
        jstate.read_filter["d"] = ["r_1"]
        r_m2_r1 = client.post(
            "/api/sort_reads?chrom=chrS&start=50000&end=51000&spanning=false",
            json={
                "dataset_ids": ["d"], "sort_by": "projection",
                "cluster_assignments": {"d": {"r": 0, "r_1": 0, "r_2": 0, "z": 1}},
                "projection": {"peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}]},
            },
        )
        assert r_m2_r1.status_code == 200
        assert set(r_m2_r1.json()["results"]["d"]["read_sort_order"]) == {"r", "r_1"}
        jstate.read_filter["ml"] = ["r"]
        r_m2_ml = client.post(
            "/api/sort_reads?chrom=chrS&start=50000&end=51000&spanning=false",
            json={
                "dataset_ids": ["ml"], "sort_by": "projection",
                "cluster_assignments": {"ml": {ml_aids[0]: 0, ml_aids[1]: 1}},
                "projection": {"peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}]},
            },
        )
        assert r_m2_ml.status_code == 200
        assert set(r_m2_ml.json()["results"]["ml"]["read_sort_order"]) == set(ml_aids)
        jstate.read_filter.clear()

        # --- M3: consumed dynamic publish grant only accepts exact retry of the applied subset ---
        ds_d.cluster_assignments = {"r": 0}
        ds_d.cluster_fit_id = "fit-m3"
        ds_d.cluster_fit_revision = 1
        ds_d.cluster_refill_added = None
        r_m3_dyn = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=51000&spanning=false",
            json={
                "dataset_ids": ["d"],
                "peak_regions": [{"start": 50_100, "end": 50_300, "mode": "accessibility"}],
                "cluster_patterns": {0: [1]},
                "label_space": "fit-m3",
                "publish": False,
            },
        )
        tok_m3 = r_m3_dyn.json()["results"]["d"]["publish_token"]
        asgn_m3 = r_m3_dyn.json()["results"]["d"]["assignments"]
        r_pub_a = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=51000&spanning=false",
            json={
                "dataset_ids": ["d"], "label_space": "fit-m3", "publish": True,
                "publish_assignments": {"d": {"r_1": asgn_m3["r_1"]}},
                "publish_tokens": {"d": tok_m3},
            },
        )
        assert r_pub_a.json()["published_datasets"] == ["d"]
        # Exact retry of r_1 succeeds; submitting unapplied r_2 with same consumed grant MUST be rejected!
        r_retry_a = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=51000&spanning=false",
            json={
                "dataset_ids": ["d"], "label_space": "fit-m3", "publish": True,
                "publish_assignments": {"d": {"r_1": asgn_m3["r_1"]}},
                "publish_tokens": {"d": tok_m3},
            },
        )
        assert r_retry_a.json()["published_datasets"] == ["d"]
        r_diff_b = client.post(
            "/api/assign_to_clusters?chrom=chrS&start=50000&end=51000&spanning=false",
            json={
                "dataset_ids": ["d"], "label_space": "fit-m3", "publish": True,
                "publish_assignments": {"d": {"r_2": asgn_m3["r_2"]}},
                "publish_tokens": {"d": tok_m3},
            },
        )
        assert r_diff_b.json()["published_datasets"] == []
        assert "r_2" not in ds_d.cluster_assignments
    finally:
        jstate.read_filter.clear()
        jstate.read_filter.update(saved_rf)
        jstate.read_filter.update(saved_rf)

def test_round41_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for Codex Round 41 backend findings (H1–H10, M1–M4)."""
    import hashlib
    from pathlib import Path
    from types import SimpleNamespace
    import pytest
    import pysam
    from services import (
        bam_handles,
        clustering_endpoint as ce,
        correspondence_clustering,
        correspondence_scanning,
        dataset_registration,
        matched_view_clustering,
        sv_endpoint,
        sv_events,
        sv_evidence,
        variants_endpoint,
    )
    from services.differences.calls import MoleculeId
    from services.differences.identity import content_id
    from services.differences.native import native_geometry_envelope
    from services.nuc import nucgeo, observations as nuc_obs, regularity as nuc_reg
    from services.nuc.live import Rec
    import server
    from tests.test_cluster_refill import state_client

    jstate = server.jupyter_state

    def _write_bam(path, records_spec, *, chrom="chrS", chrom_len=120_000):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for item in records_spec:
                qname, rstart, seq, cigar, ns, nl = item
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = seq
                a.flag = 0
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = cigar
                a.query_qualities = pysam.qualitystring_to_array("I" * len(seq))
                if ns is not None:
                    a.set_tag("ns", ns)
                    a.set_tag("nl", nl)
                out.write(a)
        pysam.index(str(path))
        return str(path)

    seq_a = "A" * 200 + "C" + "A" * 299
    seq_b = "A" * 200 + "G" + "A" * 299
    bam_d = _write_bam(tmp_path / "r41_d.bam", [
        ("r",   50_000, seq_a, ((0, 500),), [10, 120, 220, 320, 420], [50, 50, 50, 50, 50]),
        ("r_1", 50_000, seq_b, ((0, 500),), [10, 120, 220, 320, 420], [50, 50, 50, 50, 50]),
        ("z",   50_000, seq_b, ((0, 500),), [10, 120, 220, 320, 420], [50, 50, 50, 50, 50]),
    ])
    bam_b = _write_bam(tmp_path / "r41_b.bam", [
        ("b1", 50_000, seq_a, ((0, 500),), [10, 120, 220, 320, 420], [50, 50, 50, 50, 50]),
    ])
    # Two independent libraries with shared QNAME "r", identical insertion (ref=50150, q=150, len=60)
    # but DIFFERENT inserted bases + distinguishing SNP at pos 50050 (A vs G)
    ins_seq1 = "C" * 60
    ins_seq2 = "T" * 60
    read_lib1 = "A" * 50 + "A" + "A" * 99 + ins_seq1 + "A" * 350
    read_lib2 = "A" * 50 + "G" + "A" * 99 + ins_seq2 + "A" * 350
    bam_l1 = _write_bam(tmp_path / "r41_l1.bam", [
        ("r", 50_000, read_lib1, ((0, 150), (1, 60), (0, 350)), [10, 100, 250, 350, 450], [40, 40, 40, 40, 40]),
    ])
    bam_l2 = _write_bam(tmp_path / "r41_l2.bam", [
        ("r", 50_000, read_lib2, ((0, 150), (1, 60), (0, 350)), [10, 100, 250, 350, 450], [40, 40, 40, 40, 40]),
    ])
    # Linkage BAMs: lib1 has DEL(70) at 50150 + SNP A at 50050; lib2 has REF + SNP G at 50050 (shared QNAME "r")
    bam_link1 = _write_bam(tmp_path / "r41_link1.bam", [
        ("r", 50_000, "A" * 50 + "A" + "A" * 379, ((0, 150), (2, 70), (0, 280)), [10, 80, 250, 320, 380], [30, 30, 30, 30, 30]),
    ])
    bam_link2 = _write_bam(tmp_path / "r41_link2.bam", [
        ("r", 50_000, "A" * 50 + "G" + "A" * 449, ((0, 500),), [10, 80, 250, 320, 380], [30, 30, 30, 30, 30]),
    ])

    saved_rf = dict(jstate.read_filter)
    try:
        jstate.read_filter.clear()
        with state_client(standalone_app, {"d": bam_d, "b": bam_b}) as (client, state):
            state.add_dataset("ml", [bam_l1, bam_l2])
            state.get_dataset("ml").molecule_groups = [[bam_l1, "L1"], [bam_l2, "L2"]]
            state.add_dataset("link", [bam_link1, bam_link2])
            state.get_dataset("link").molecule_groups = [[bam_link1, "L1"], [bam_link2, "L2"]]

            # --- H1: Failed BAM handle raises in partitioned loader, SNP scan, and SV scan; preserves published fit & cache ---
            from services.compact_read_loader import build_compact_reads_from_bam
            from services.packed_reads import decode_partition
            ds_d = state.get_dataset("d")
            ds_d.cluster_assignments = {"r": 0}
            ds_d.cluster_fit_id = "keep-fit"
            state._broad_cache.clear()
            variants_endpoint.clear_cache()
            with monkeypatch.context() as mp:
                mp.setattr(bam_handles, "get_bam_handle", lambda *_a, **_kw: None)
                part_tok = decode_partition.set((0, 2))
                try:
                    with pytest.raises(OSError):
                        build_compact_reads_from_bam(bam_d, "chrS", 50_000, 50_600)
                finally:
                    decode_partition.reset(part_tok)
                assert ds_d.cluster_assignments == {"r": 0}
                assert ds_d.cluster_fit_id == "keep-fit"
                assert not any(k[0] == "d" for k in state._broad_cache)
                with pytest.raises(OSError):
                    variants_endpoint.snps_payload(state, {
                        "dataset_id": "d", "chrom": "chrS", "start": 50_000, "end": 50_600,
                        "min_depth": 1, "both_strands": False,
                    })
                assert len(variants_endpoint._CACHE) == 0
                with pytest.raises(OSError):
                    sv_endpoint.scan_view(state, "d", "chrS", 50_000, 50_600, 50)

            # --- H2: Geometry cache respects notebook filter & provenance invalidation ---
            nucgeo._RESPONSES.clear()
            nucgeo._STATES.clear()
            nucgeo._LABELS.clear()
            geo_calls = []
            def _fake_geo_cohort(_st, obs, _pol, **_kw):
                nb_cur = nuc_obs._NB_FILTERS_OVERRIDE.get()
                mg_cur = nuc_obs._MG_OVERRIDE.get()
                geo_calls.append((nb_cur, mg_cur))
                return SimpleNamespace(browser_id=obs["datasetId"], kind="native", paths=[bam_d]), [], [("chrS", 50_000, 50_600)], None, [], {}
            with monkeypatch.context() as mp:
                mp.setattr(nuc_obs, "observation_cohort", _fake_geo_cohort)
                mp.setattr(nuc_reg, "dataset_reference", lambda *_a, **_kw: {"median": 0.0, "n": 10})
                jstate.read_filter["d"] = ["r"]
                g1 = nucgeo.geometry_analysis(state, [{"obsId": "o1", "datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 50_600}])
                assert g1["cached"] is False
                g1_hit = nucgeo.geometry_analysis(state, [{"obsId": "o1", "datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 50_600}])
                assert g1_hit["cached"] is True
                jstate.read_filter["d"] = []
                g2 = nucgeo.geometry_analysis(state, [{"obsId": "o1", "datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 50_600}])
                assert g2["cached"] is False
                assert len(geo_calls) == 2
                assert geo_calls[0][0]["d"] == ["r"]
                assert geo_calls[1][0]["d"] == []
                # Changing native provenance + invalidate_dataset_caches invalidates geometry cache
                ds_d.molecule_groups = [[bam_d, "L1"]]
                dataset_registration.invalidate_dataset_caches(state, "d")
                g3 = nucgeo.geometry_analysis(state, [{"obsId": "o1", "datasetId": "d", "chrom": "chrS", "start": 50_000, "end": 50_600}])
                assert g3["cached"] is False
                ds_d.molecule_groups = None
            jstate.read_filter.clear()

            # --- H3: Per-molecule regularity & geometry alias_keys keep independent libraries distinct ---
            rec1 = Rec(bam_l1, "sha1", 0, "r", None, False, ((50_000, 50_500),))
            rec2 = Rec(bam_l2, "sha2", 0, "r", None, False, ((50_000, 50_500),))
            # alias_keys emits distinct qualified alignment-record:v1 keys for ml
            metas_h3 = [
                {"aliases": [{"ds": "ml", "path": bam_l1, "key": ("sha1", 0), "qname": "r"}]},
                {"aliases": [{"ds": "ml", "path": bam_l2, "key": ("sha2", 0), "qname": "r"}]},
            ]
            ak_h3 = nucgeo.alias_keys(state, metas_h3)
            assert ak_h3[0][0][1].startswith("alignment-record:v1:")
            assert ak_h3[1][0][1].startswith("alignment-record:v1:")
            assert ak_h3[0][0][1] != ak_h3[1][0][1]
            # perMolecule in regularity preserves both molecules instead of overwriting bare "r"
            src_ml = SimpleNamespace(browser_id="ml", kind="native", paths=[bam_l1, bam_l2])
            fake_row = SimpleNamespace(chrom="chrS", ref_start=50_000, ref_end=50_500)
            fake_tiles = {
                (bam_l1, "sha1", 0): [(50_200, 1.0, 180)],
                (bam_l2, "sha2", 0): [(50_200, 2.0, 180)],
            }
            with monkeypatch.context() as mp:
                mp.setattr(nuc_obs, "observation_cohort", lambda *_a, **_kw: (
                    src_ml, [rec1, rec2], [("chrS", 50_000, 50_500)], None,
                    [(rec1, fake_row), (rec2, fake_row)],
                    {"records": 2, "missing": 0, "withoutCalls": 0},
                ))
                mp.setattr(nuc_reg, "ensure", lambda *_a, **_kw: None)
                mp.setattr(nuc_reg, "tiles_of", lambda path, key, *_a, **_kw: fake_tiles[(path, key[0], key[1])])
                mp.setattr(nuc_reg, "_mark_tiles", lambda marks: ([m[1] for m in marks], [m[2] for m in marks], [m[0] for m in marks]))
                mp.setattr(nuc_reg, "_stats_for", lambda *_a, **_kw: {})
                mp.setattr(nuc_reg, "config_key", lambda *_a, **_kw: "cfg")
                reg_entry = nuc_reg.observation_regularity(
                    state, {"obsId": "o_ml", "label": "ml", "datasetId": "ml", "chrom": "chrS", "start": 50_000, "end": 50_500},
                    {"filters": {}}, nuc_reg.parse_params({}), per_molecule=True,
                )
            assert len(reg_entry["perMolecule"]) == 2
            assert set(v[0] for v in reg_entry["perMolecule"].values()) == {1.0, 2.0}
            assert all(k.startswith("alignment-record:v1:") for k in reg_entry["perMolecule"])

            # --- H4: SV discovery separates same-QNAME qualified molecules (matches distinct-QNAME control) ---
            m1_id = content_id("alignment-record:v1", [MoleculeId("declared_source_library", "L1", "r").key, "s1", 0])
            m2_id = content_id("alignment-record:v1", [MoleculeId("declared_source_library", "L2", "r").key, "s2", 0])
            shared_reads = [
                {"id": "r", "analysis_id": m1_id, "reference_start": 0, "reference_end": 500,
                 "sv": [{"t": "D", "ref": 100, "len": 70}, {"t": "S", "ref": 100, "side": "R", "len": 80}]},
                {"id": "r", "analysis_id": m2_id, "reference_start": 0, "reference_end": 500,
                 "sv": [{"t": "D", "ref": 110, "len": 70}, {"t": "S", "ref": 100, "side": "R", "len": 80}]},
            ]
            ctrl_reads = [
                {**shared_reads[0], "id": "r_ctrl_1"},
                {**shared_reads[1], "id": "r_ctrl_2"},
            ]
            clusters_shared, clips_shared = sv_events.cluster_sv_events(shared_reads, 0, 500, 50)
            clusters_ctrl, clips_ctrl = sv_events.cluster_sv_events(ctrl_reads, 0, 500, 50)
            assert clusters_shared[0]["ref"] == clusters_ctrl[0]["ref"] == 105
            assert clips_shared[0]["n"] == clips_ctrl[0]["n"] == 2

            # --- H5: Native SV geometry uses declared library labels and reconciles multi-record molecules ---
            aid_1a = content_id("alignment-record:v1", [MoleculeId("declared_source_library", "L1", "r").key, "h1a", 0])
            aid_1b = content_id("alignment-record:v1", [MoleculeId("declared_source_library", "L1", "r").key, "h1b", 0])
            aid_2a = content_id("alignment-record:v1", [MoleculeId("declared_source_library", "L2", "r").key, "h2a", 0])
            entries_h5 = [
                {"id": "r", "analysis_id": aid_1a, "library_id": "L1", "_path": "/one", "_key": ("/one", "r", 0, 0, 100, 500)},
                {"id": "r", "analysis_id": aid_1b, "library_id": "L1", "_path": "/one", "_key": ("/one", "r", 0, 0, 100, 500)},
                {"id": "r", "analysis_id": aid_2a, "library_id": "L2", "_path": "/two", "_key": ("/two", "r", 0, 0, 100, 500)},
            ]
            by_h5 = {
                aid_1a: {"allele": 0, "evidence": {"kind": "cigar", "level": "confirmed", "reason": "ok"}},
                aid_1b: {"allele": 0, "evidence": {"kind": "cigar", "level": "confirmed", "reason": "ok"}},
                aid_2a: {"allele": 0, "evidence": {"kind": "cigar", "level": "confirmed", "reason": "ok"}},
            }
            env_h5 = native_geometry_envelope(
                by_h5, entries_h5, dataset_id="ml", chrom="chrS", start=0, end=500, t="D", ref=100, length=70,
            )
            assert env_h5["identity_assumption"] == "declared_source_library"
            mols_h5 = env_h5["membership"]["molecules"]
            assert {m["provenance_group"] for m in mols_h5.values()} == {"declared_source_library"}
            assert {m["library_id"] for m in mols_h5.values()} == {"L1", "L2"}
            assert all("/one" not in str(m) and "/two" not in str(m) for m in mols_h5.values())
            assert len(env_h5["membership"]["rows"]["ml"]) == 3
            assert env_h5["geometry_counts"] == [2, 0, 0]

            # --- H6: Extending an SV tile cache keeps distinct occurrences (occ=0 and occ=1) ---
            st_h6 = SimpleNamespace()
            ds_h6 = SimpleNamespace(id="h6", paths=["/fake.bam"])
            calls_h6 = []
            def _scan_h6(_st, _ds, _ch, s, e, _fl):
                calls_h6.append((s, e))
                if s == 0 and e == 100:
                    return [{"id": "r", "reference_start": 10, "reference_end": 90,
                             "_key": ("/fake.bam", "r", "chrS", 0, 10, 90, None),
                             "_tile_key": ("/fake.bam", "sha0", 0)}]
                return [
                    {"id": "r", "reference_start": 110, "reference_end": 190,
                     "_key": ("/fake.bam", "r", "chrS", 0, 110, 190, None),
                     "_tile_key": ("/fake.bam", "sha1", 0)},
                    {"id": "r", "reference_start": 110, "reference_end": 190,
                     "_key": ("/fake.bam", "r", "chrS", 0, 110, 190, None),
                     "_tile_key": ("/fake.bam", "sha1", 1)},
                ]
            warm_h6 = sv_evidence.scan_region(st_h6, ds_h6, "h6", "chrS", 0, 100, 50, stamps=(("a", 1, 1),), scanner=_scan_h6)
            assert len(warm_h6) == 1
            ext_h6 = sv_evidence.scan_region(st_h6, ds_h6, "h6", "chrS", 0, 200, 50, stamps=(("a", 1, 1),), scanner=_scan_h6)
            assert len(ext_h6) == 3

            # --- H7: Inserted-sequence lookup distinguishes multi-library records by analysis_id & rejects ambiguous legacy ---
            ml_rows = client.get("/api/reads/compact?dataset_id=ml&chrom=chrS&start=50000&end=50600&spanning=false").json()["reads"]
            assert len(ml_rows) == 2
            aid_l1 = next(r["analysis_id"] for r in ml_rows if "L1" in r["analysis_id"] or r.get("library_id") == "L1") if any("L1" in r["analysis_id"] for r in ml_rows) else ml_rows[0]["analysis_id"]
            aid_l2 = next(r["analysis_id"] for r in ml_rows if r["analysis_id"] != aid_l1)
            seq_r1 = sv_endpoint.sv_insert_seq_payload(state, dataset_id="ml", chrom="chrS", ref=50_150, read_id="r", q=150, length=60, analysis_id=aid_l1)["seq"]
            seq_r2 = sv_endpoint.sv_insert_seq_payload(state, dataset_id="ml", chrom="chrS", ref=50_150, read_id="r", q=150, length=60, analysis_id=aid_l2)["seq"]
            assert {seq_r1, seq_r2} == {ins_seq1, ins_seq2}
            with pytest.raises(sv_endpoint.SvRequestError) as exc_h7:
                sv_endpoint.sv_insert_seq_payload(state, dataset_id="ml", chrom="chrS", ref=50_150, read_id="r", q=150, length=60)
            assert exc_h7.value.status == 409

            # --- H8: SNP-SV linkage freezes immutable provenance snapshot across SNP matrix and SV scan ---
            variants_endpoint.clear_cache()
            ds_link = state.get_dataset("link")
            orig_sv_compact = variants_endpoint._sv_compact
            def _mutating_sv_compact(*args, **kwargs):
                # Mutate inner list AND swap provenance right before SV pass!
                ds_link.molecule_groups[0][1] = "L1_MUTATED"
                return orig_sv_compact(*args, **kwargs)
            with monkeypatch.context() as mp:
                mp.setattr(variants_endpoint, "_sv_compact", _mutating_sv_compact)
                res_link = variants_endpoint.sv_linkage_payload(state, {
                    "dataset_id": "link", "chrom": "chrS", "start": 50_000, "end": 50_600,
                    "t": "D", "ref": 50_150, "len": 70, "min_depth": 1, "min_reads": 1, "both_strands": False,
                })
            assert res_link["counts"]["carriers"] == 1
            assert res_link["counts"]["reference"] == 1
            assert res_link["tested"] >= 1 and res_link["linked"] >= 1
            ds_link.molecule_groups = [[bam_link1, "L1"], [bam_link2, "L2"]]

            # --- H9: Multi-window correspondence clustering uses ONE notebook snapshot across all windows ---
            from services import analysis_query as _aq_mod
            from services.correspondence_clustering import RegionClusterRequest
            nb_seq = iter([{"d": ["r"]}, {"d": ["z"]}])
            with monkeypatch.context() as mp:
                mp.setattr(_aq_mod, "notebook_read_filters", lambda: next(nb_seq))
                req_h9 = RegionClusterRequest(
                    viewports=[
                        {"dataset_id": "d", "result_key": "v1", "chrom": "chrS", "start": 50_000, "end": 50_600,
                         "blocks": [{"feature": 0, "frame": [0, 100], "genomic": [50_050, 50_150]}]},
                        {"dataset_id": "d", "result_key": "v2", "chrom": "chrS", "start": 50_000, "end": 50_600,
                         "blocks": [{"feature": 0, "frame": [0, 100], "genomic": [50_050, 50_150]}]},
                    ],
                    peak_regions=[{"start": 0, "end": 100, "mode": "accessibility"}],
                    method="combinatorial", k=2, sample_seed="s",
                )
                # Both windows MUST see the same single initial snapshot (["r"]), never combining ["r"] + ["z"]
                out_h9 = correspondence_clustering.run(state, req_h9)
                v1_ids = set(out_h9["results"]["v1"]["assignments"].keys())
                v2_ids = set(out_h9["results"]["v2"]["assignments"].keys())
                assert v1_ids == v2_ids
                assert "z" not in v1_ids and "z" not in v2_ids

            # --- H10: Queued 'primary' read_ids / exclude_read_ids preserve arrival-time binding across reorder ---
            assert list(state.datasets.keys())[0] == "d"
            toks_h10, tgts_h10 = ce.capture_pre_queue_context(state, dataset_ids=["primary"], resolve_targets=True)
            assert tgts_h10 == ("d",)
            # Reorder so "b" is first before execution!
            reordered = {"b": state.datasets["b"], **{k: v for k, v in state.datasets.items() if k != "b"}}
            state.datasets.clear()
            state.datasets.update(reordered)
            try:
                with ce.with_pre_queue_publish_tokens(toks_h10, tgts_h10):
                    from models.requests import ClusterAllRequest
                    req_h10 = ClusterAllRequest(
                        dataset_ids=["primary"],
                        read_ids={"primary": []},
                        peak_regions=[{"start": 50_050, "end": 50_200, "mode": "accessibility"}],
                        k=2, method="combinatorial", sample_seed="s", publish=False,
                    )
                    res_h10 = ce.run_cluster_all_endpoint(
                        state=state, req=req_h10, chrom="chrS", start=50_000, end=50_600,
                        spanning=False,
                    )
                    assert res_h10["results"].get("d", {}).get("assignments", {}) == {}
            finally:
                restored_order = {"d": state.datasets["d"], **{k: v for k, v in state.datasets.items() if k != "d"}}
                state.datasets.clear()
                state.datasets.update(restored_order)

            # --- M1: Qualified multi-library SV geometry supports sequence enrichment ---
            r_m1_sv = sv_endpoint.sv_split_payload(
                state, dataset_id="ml", chrom="chrS", start=50_000, end=50_600,
                t="I", ref=50_150, length=60, payload_version=2,
                allele_target={
                    "target_id": "ins_c", "revision": 1, "reference": "",
                    "candidates": {"ins_c": ins_seq1, "ins_t": ins_seq2},
                    "competition_complete": True,
                    "diagnostic_start": 50_150, "diagnostic_end": 50_150,
                },
            )
            enr_calls = r_m1_sv["differences"]["enrichment"]["calls_by_molecule"]
            assert len(enr_calls) == 2
            assert all(c["complete"] for c in enr_calls.values())
            assert all("diagnostic_sequence_not_loaded" not in c["call"]["reasons"] for c in enr_calls.values())

            # --- M2: sort_by=projection honors canonicalized 'primary' and qualified exclusions ---
            r_m2_prim = client.post(
                "/api/sort_reads?chrom=chrS&start=50000&end=50600&spanning=false",
                json={
                    "dataset_ids": ["d"], "sort_by": "projection",
                    "exclude_read_ids": {"primary": ["r"]},
                    "cluster_assignments": {"d": {"r": 0, "r_1": 0, "z": 1}},
                    "projection": {"peak_regions": [{"start": 50_050, "end": 50_200, "mode": "accessibility"}]},
                },
            )
            assert r_m2_prim.status_code == 200
            assert "r" not in r_m2_prim.json()["results"]["d"]["read_sort_order"]
            r_m2_ml_ex = client.post(
                "/api/sort_reads?chrom=chrS&start=50000&end=50600&spanning=false",
                json={
                    "dataset_ids": ["ml"], "sort_by": "projection",
                    "exclude_read_ids": {"ml": ["r"]},
                    "cluster_assignments": {"ml": {aid_l1: 0, aid_l2: 1}},
                    "projection": {"peak_regions": [{"start": 50_050, "end": 50_200, "mode": "accessibility"}]},
                },
            )
            assert r_m2_ml_ex.status_code == 200
            assert r_m2_ml_ex.json()["results"]["ml"]["read_sort_order"] == []

            # --- M3: sort_by=similarity retains qualified assignments under ordinary notebook filter ---
            jstate.read_filter["ml"] = ["r"]
            r_m3_sim = client.post(
                "/api/sort_reads?chrom=chrS&start=50000&end=50600&spanning=false",
                json={
                    "dataset_ids": ["ml"], "sort_by": "similarity",
                    "cluster_assignments": {"ml": {aid_l1: 0, aid_l2: 1}},
                },
            )
            assert r_m3_sim.status_code == 200
            assert set(r_m3_sim.json()["results"]["ml"]["cluster_order"]) == {0, 1}
            jstate.read_filter.clear()

            # --- M4: Mapping molecule_groups value change & [] vs ['__empty__'] notebook digest ---
            ds_map = SimpleNamespace(molecule_groups={"/a.bam": "L1", "/b.bam": "L2"}, joint_dedup="off", live_lift=None)
            fp1 = ce._dataset_identity_fingerprint(ds_map)
            ds_map.molecule_groups = {"/a.bam": "L3", "/b.bam": "L2"}
            fp2 = ce._dataset_identity_fingerprint(ds_map)
            assert fp1 and fp2 and fp1 != fp2
            assert ce._notebook_filter_digest_from_raw([]) != ce._notebook_filter_digest_from_raw(["__empty__"])
    finally:
        jstate.read_filter.clear()
        jstate.read_filter.update(saved_rf)


def test_round42_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Regression coverage for Codex Round 42 backend findings (H1–H8, M1, M3–M5, M8, L2 + adjacent gaps)."""
    import json
    from types import SimpleNamespace
    import pytest
    import pysam
    from services import (
        clustering_endpoint as ce,
        fiberhmm_variant_layers as fvl,
        insertion_lens,
        sv_endpoint,
        sv_events,
        variants_endpoint,
    )
    from services.differences.calls import MoleculeId
    from services.differences.identity import content_id
    from services.differences.native import native_geometry_envelope
    from services.nuc import nucgeo, observations as nuc_obs, regularity as nuc_reg
    from services.nuc.live import Rec
    import server
    from tests.test_cluster_refill import state_client

    jstate = server.jupyter_state

    def _write_bam(path, records_spec, *, chrom="chrS", chrom_len=120_000):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for item in records_spec:
                qname, rstart, seq, cigar, flag, ns, nl = item
                a = pysam.AlignedSegment()
                a.query_name = qname
                a.query_sequence = seq
                a.flag = flag
                a.reference_id = 0
                a.reference_start = rstart
                a.mapping_quality = 60
                a.cigar = cigar
                a.query_qualities = pysam.qualitystring_to_array("I" * len(seq))
                if ns is not None:
                    a.set_tag("ns", ns)
                    a.set_tag("nl", nl)
                out.write(a)
        pysam.index(str(path))
        return str(path)

    ns5 = [10, 80, 160, 240, 320]
    nl5 = [30, 30, 30, 30, 30]
    # H1 & H2: primary 500M600S at 100 + supplementary 500H100M70I430M at 300 (70 C bases)
    bam_h1_l1 = _write_bam(tmp_path / "r42_h1_l1.bam", [
        ("r", 100, "A" * 1100, ((0, 500), (4, 600)), 0, ns5, nl5),
        ("r", 300, "G" * 100 + "C" * 70 + "G" * 430, ((5, 500), (0, 100), (1, 70), (0, 430)), 2048, ns5, nl5),
    ])
    bam_h1_l2 = _write_bam(tmp_path / "r42_h1_l2.bam", [
        ("other", 100, "T" * 600, ((0, 600),), 0, ns5, nl5),
    ])
    # H3: two identical primary DEL(70) records "r" in L1 + one REF "r" in L2; and conflicting L1 pair
    bam_h3_l1_dup = _write_bam(tmp_path / "r42_h3_l1_dup.bam", [
        ("r", 100, "A" * 530, ((0, 150), (2, 70), (0, 380)), 0, ns5, nl5),
        ("r", 100, "A" * 530, ((0, 150), (2, 70), (0, 380)), 0, ns5, nl5),
    ])
    bam_h3_l1_conf = _write_bam(tmp_path / "r42_h3_l1_conf.bam", [
        ("r", 100, "A" * 530, ((0, 150), (2, 70), (0, 380)), 0, ns5, nl5),
        ("r", 100, "A" * 600, ((0, 600),), 0, ns5, nl5),
    ])
    bam_h3_l2 = _write_bam(tmp_path / "r42_h3_l2.bam", [
        ("r", 100, "A" * 600, ((0, 600),), 0, ns5, nl5),
    ])
    # H4: two same-library primary records with competing 70bp C vs T insertions + identical occ=0/1
    bam_h4_l1 = _write_bam(tmp_path / "r42_h4_l1.bam", [
        ("r", 100, "A" * 150 + "C" * 70 + "A" * 350, ((0, 150), (1, 70), (0, 350)), 0, ns5, nl5),
        ("r", 100, "A" * 150 + "T" * 70 + "A" * 350, ((0, 150), (1, 70), (0, 350)), 0, ns5, nl5),
        ("dup", 100, "A" * 150 + "T" * 70 + "A" * 350, ((0, 150), (1, 70), (0, 350)), 0, ns5, nl5),
        ("dup", 100, "A" * 150 + "T" * 70 + "A" * 350, ((0, 150), (1, 70), (0, 350)), 0, ns5, nl5),
    ])
    bam_h4_l2 = _write_bam(tmp_path / "r42_h4_l2.bam", [
        ("x", 100, "A" * 500, ((0, 500),), 0, ns5, nl5),
    ])
    # H5: L1 carries DEL at 400 and DEL at 770; L2 is REF across both (shared QNAME "r")
    bam_h5_l1 = _write_bam(tmp_path / "r42_h5_l1.bam", [
        ("r", 100, "A" * 960, ((0, 300), (2, 70), (0, 300), (2, 70), (0, 360)), 0, ns5, nl5),
    ])
    bam_h5_l2 = _write_bam(tmp_path / "r42_h5_l2.bam", [
        ("r", 100, "A" * 1100, ((0, 1100),), 0, ns5, nl5),
    ])
    # M3/M4/M5: 15 qualified records across L1/L2 so cap=7 drops read014 from unrestricted sample
    bam_m15_l1 = _write_bam(tmp_path / "r42_m15_l1.bam", [
        (f"read{i:03d}", 50_000, "A" * 500, ((0, 500),), 0,
         [10, 120, 220, 320, 420] if i % 2 == 0 else [10, 60, 220, 320, 420],
         [50, 50, 50, 50, 50])
        for i in range(15)
    ])
    bam_m15_l2 = _write_bam(tmp_path / "r42_m15_l2.bam", [
        ("other_l2", 50_000, "A" * 500, ((0, 500),), 0, [10, 120, 220, 320, 420], [50, 50, 50, 50, 50]),
    ])
    # M8: insertion lens two declared libraries sharing QNAME "r" (one 70I, one REF)
    bam_m8_l1 = _write_bam(tmp_path / "r42_m8_l1.bam", [
        ("r", 100, "A" * 300 + "C" * 70 + "A" * 600, ((0, 300), (1, 70), (0, 600)), 0, ns5, nl5),
    ])
    bam_m8_l2 = _write_bam(tmp_path / "r42_m8_l2.bam", [
        ("r", 100, "A" * 900, ((0, 900),), 0, ns5, nl5),
    ])

    saved_rf = dict(jstate.read_filter)
    try:
        jstate.read_filter.clear()
        with state_client(standalone_app, {"a": bam_h1_l2, "b": bam_h3_l2}) as (client, state):
            state.add_dataset("h1", [bam_h1_l1, bam_h1_l2])
            state.get_dataset("h1").molecule_groups = [[bam_h1_l1, "L1"], [bam_h1_l2, "L2"]]
            state.add_dataset("h3dup", [bam_h3_l1_dup, bam_h3_l2])
            state.get_dataset("h3dup").molecule_groups = [[bam_h3_l1_dup, "L1"], [bam_h3_l2, "L2"]]
            state.add_dataset("h3conf", [bam_h3_l1_conf, bam_h3_l2])
            state.get_dataset("h3conf").molecule_groups = [[bam_h3_l1_conf, "L1"], [bam_h3_l2, "L2"]]
            state.add_dataset("h4", [bam_h4_l1, bam_h4_l2])
            state.get_dataset("h4").molecule_groups = [[bam_h4_l1, "L1"], [bam_h4_l2, "L2"]]
            state.add_dataset("h5", [bam_h5_l1, bam_h5_l2])
            state.get_dataset("h5").molecule_groups = [[bam_h5_l1, "L1"], [bam_h5_l2, "L2"]]
            state.add_dataset("m15", [bam_m15_l1, bam_m15_l2])
            state.get_dataset("m15").molecule_groups = [[bam_m15_l1, "L1"], [bam_m15_l2, "L2"]]
            state.add_dataset("m8", [bam_m8_l1, bam_m8_l2])
            state.get_dataset("m8").molecule_groups = [[bam_m8_l1, "L1"], [bam_m8_l2, "L2"]]

            # --- H1: Qualified primary lookup of supplementary insertion returns 70 C (never 70 A) & rejects unmatched ---
            h1_rows = client.get("/api/reads/compact?dataset_id=h1&chrom=chrS&start=0&end=1000&spanning=false&include_sv=true").json()["reads"]
            r_row = next(rd for rd in h1_rows if rd["id"] == "r")
            prim_aid = r_row["analysis_id"]
            ins_ev = next(ev for ev in (r_row.get("sv") or []) if ev.get("t") == "I")
            assert ins_ev.get("source_analysis_id")
            out_prim = sv_endpoint.sv_insert_seq_payload(
                state, dataset_id="h1", chrom="chrS", ref=400, read_id="r", q=100, length=70, analysis_id=prim_aid,
            )
            assert out_prim["seq"] == "C" * 70
            out_ev = sv_endpoint.sv_insert_seq_payload(
                state, dataset_id="h1", chrom="chrS", ref=400, read_id="r", q=100, length=70, analysis_id=ins_ev["source_analysis_id"],
            )
            assert out_ev["seq"] == "C" * 70
            with pytest.raises(sv_endpoint.SvRequestError) as exc_bad_ins:
                sv_endpoint.sv_insert_seq_payload(
                    state, dataset_id="h1", chrom="chrS", ref=400, read_id="r", q=50, length=70, analysis_id=prim_aid,
                )
            assert exc_bad_ins.value.status == 404

            # --- H2: Exact qualified include/exclude keeps/drops supplementary evidence & n_reads counts molecules ---
            svs_unrest = variants_endpoint.svs_payload(state, {"dataset_id": "h1", "chrom": "chrS", "start": 0, "end": 1000, "min_len": 50})
            assert svs_unrest["n_reads"] == 2  # "r" (1 molecule) + "other" (1 molecule), NOT 3!
            svs_inc = variants_endpoint.svs_payload(state, {
                "dataset_id": "h1", "chrom": "chrS", "start": 0, "end": 1000, "min_len": 50,
                "read_ids": [prim_aid], "exact_read_ids": True,
            })
            assert svs_inc["n_reads"] == 1 and len(svs_inc["clusters"]) == 1
            st_inc = variants_endpoint._scoped_state(state, {"dataset_id": "h1", "read_ids": [prim_aid], "exact_read_ids": True})
            sp_inc = sv_endpoint.sv_split_payload(st_inc, dataset_id="h1", chrom="chrS", start=0, end=1000, t="I", ref=400, length=70)
            assert sp_inc["counts"] == [1, 0, 0]
            st_exc = variants_endpoint._scoped_state(state, {"dataset_id": "h1", "exclude_read_ids": [prim_aid]})
            sp_exc = sv_endpoint.sv_split_payload(st_exc, dataset_id="h1", chrom="chrS", start=0, end=1000, t="I", ref=400, length=70)
            assert sp_exc["counts"] == [0, 1, 0]  # only "other" (REF); "r"'s supplementary dropped too!
            svs_exc = variants_endpoint.svs_payload(state, {
                "dataset_id": "h1", "chrom": "chrS", "start": 0, "end": 1000, "min_len": 50,
                "exclude_read_ids": [prim_aid],
            })
            assert svs_exc["clusters"] == []

            # --- H3: Multiple primaries of one declared molecule reconcile across summary, split, and geometry ---
            sp_dup = sv_endpoint.sv_split_payload(state, dataset_id="h3dup", chrom="chrS", start=0, end=800, t="D", ref=250, length=70, payload_version=2)
            assert sp_dup["counts"] == [1, 1, 0]
            assert sp_dup["differences"]["geometry_counts"] == [1, 1, 0]
            svs_dup = variants_endpoint.svs_payload(state, {"dataset_id": "h3dup", "chrom": "chrS", "start": 0, "end": 800, "min_len": 50})
            assert svs_dup["clusters"][0]["support"] == 1 and svs_dup["clusters"][0]["informative"] == 2
            sp_conf = sv_endpoint.sv_split_payload(state, dataset_id="h3conf", chrom="chrS", start=0, end=800, t="D", ref=250, length=70, payload_version=2)
            assert sp_conf["counts"] == [0, 1, 1]
            assert sp_conf["differences"]["geometry_counts"] == [0, 1, 1]

            # --- L2: cluster_sv_events accepts single-use iterators without exhaustion ---
            entries_l2 = sv_endpoint.scan_view(state, "h3dup", "chrS", 0, 800, 50)
            c_list, _ = sv_events.cluster_sv_events(entries_l2, 0, 800, 50)
            c_iter, _ = sv_events.cluster_sv_events(iter(entries_l2), 0, 800, 50)
            assert len(c_list) == len(c_iter) == 1

            # --- H4: Sequence enrichment excludes unrequested competing primaries & preserves occurrence lineage ---
            h4_entries = sv_endpoint.scan_view(state, "h4", "chrS", 0, 800, 50)
            aid_t = next(e["analysis_id"] for e in h4_entries if e["id"] == "r" and e.get("_occ") == 0 and any(ev["t"] == "I" for ev in e.get("sv") or []) and e["analysis_id"] != next(x["analysis_id"] for x in h4_entries if x["id"] == "r"))
            # Specifically select the T-insertion record via notebook filter
            h4_rows = client.get("/api/reads/compact?dataset_id=h4&chrom=chrS&start=0&end=800&spanning=false&include_sv=true").json()["reads"]
            r_aids_h4 = [rd["analysis_id"] for rd in h4_rows if rd["id"] == "r"]
            aid_t_exact = next(
                aid for aid in r_aids_h4
                if sv_endpoint.sv_insert_seq_payload(state, dataset_id="h4", chrom="chrS", ref=250, read_id="r", q=150, length=70, analysis_id=aid)["seq"] == "T" * 70
            )
            dup_aids_h4 = [rd["analysis_id"] for rd in h4_rows if rd["id"] == "dup"]
            assert len(dup_aids_h4) == 2
            aid_occ1 = next(e["analysis_id"] for e in h4_entries if e["id"] == "dup" and e.get("_occ") == 1)
            jstate.read_filter["h4"] = [aid_t_exact]
            sp_h4 = sv_endpoint.sv_split_payload(
                state, dataset_id="h4", chrom="chrS", start=0, end=800, t="I", ref=250, length=70,
                payload_version=2,
                allele_target={
                    "target_id": "ins_c", "revision": 1, "reference": "",
                    "candidates": {"ins_c": "C" * 70, "ins_t": "T" * 70},
                    "competition_complete": True,
                    "chemistry_by_name": {"r": {"chemistry": "none", "provenance": "test"}},
                    "diagnostic_start": 250, "diagnostic_end": 250,
                },
            )
            enr_r = next(iter(sp_h4["differences"]["enrichment"]["calls_by_molecule"].values()))
            assert enr_r["call"]["assignment"] == "other_allele"
            assert [a["alignment_id"] for a in enr_r["alignments"]] == [aid_t_exact]
            jstate.read_filter["h4"] = [aid_occ1]
            sp_h4_occ = sv_endpoint.sv_split_payload(
                state, dataset_id="h4", chrom="chrS", start=0, end=800, t="I", ref=250, length=70,
                payload_version=2,
                allele_target={
                    "target_id": "ins_t", "revision": 1, "reference": "",
                    "candidates": {"ins_t": "T" * 70},
                    "competition_complete": True,
                    "chemistry_by_name": {"dup": {"chemistry": "none", "provenance": "test"}},
                    "diagnostic_start": 250, "diagnostic_end": 250,
                },
            )
            enr_dup = next(iter(sp_h4_occ["differences"]["enrichment"]["calls_by_molecule"].values()))
            assert [a["alignment_id"] for a in enr_dup["alignments"]] == [aid_occ1]
            jstate.read_filter.clear()

            # --- H5: SV-only genotype freezes provenance across splits & SV layer honors _variant_notebook_snapshot ---
            ds_h5 = state.get_dataset("h5")
            split_calls = [0]
            orig_sv_split = sv_endpoint.sv_split_payload
            def _mutating_split(*args, **kwargs):
                split_calls[0] += 1
                if split_calls[0] == 2:
                    ds_h5.molecule_groups = [[bam_h5_l1, "L1_CHANGED"], [bam_h5_l2, "L2"]]
                return orig_sv_split(*args, **kwargs)
            with monkeypatch.context() as mp:
                mp.setattr(sv_endpoint, "sv_split_payload", _mutating_split)
                gt_h5 = variants_endpoint.alleles_payload(state, {
                    "dataset_id": "h5", "chrom": "chrS", "start": 0, "end": 1300,
                    "svs": [{"t": "D", "ref": 400, "len": 70}, {"t": "D", "ref": 770, "len": 70}],
                    "min_reads": 1,
                })
            assert gt_h5["n_reads"] == 2 and gt_h5["covering"] == 2
            ds_h5.molecule_groups = [[bam_h5_l1, "L1"], [bam_h5_l2, "L2"]]
            # FiberHMM SV layer respects _variant_notebook_snapshot
            st_snap = SimpleNamespace(_variant_read_scope=None, _variant_notebook_snapshot=True)
            ds_layer = SimpleNamespace(id="lay_ds")
            jstate.read_filter["lay_ds"] = []
            with monkeypatch.context() as mp:
                mp.setattr(fvl, "_visible", lambda *_a, **_kw: (lambda _r: True))
                mp.setattr(fvl, "dataset_rows", lambda *_a, **_kw: [])
                mp.setattr(fvl, "_filter_sv_rows", lambda *_a, **_kw: [])
                mp.setattr(fvl, "_reference_extents", lambda *_a, **_kw: {"r1": (0, 1000)})
                out_lay = fvl.sv_split_payload(st_snap, ds_layer, chrom="chrS", start=0, end=1000, t="D", ref=400, length=70)
            assert out_lay["assignments"] == {"r1": 1}
            jstate.read_filter.clear()

            # --- H6: Geometry alias_keys uses frozen provenance snapshot even if live molecule_groups flaps ---
            nucgeo._RESPONSES.clear()
            nucgeo._STATES.clear()
            nucgeo._LABELS.clear()
            ds_h5.molecule_groups = [[bam_h5_l1, "L1"], [bam_h5_l2, "L2"]]
            orig_alias_keys = nucgeo.alias_keys
            def _flapping_alias_keys(st, metas):
                # Clear live provenance right before alias_keys and restore right after!
                ds_h5.molecule_groups = None
                try:
                    return orig_alias_keys(st, metas)
                finally:
                    ds_h5.molecule_groups = [[bam_h5_l1, "L1"], [bam_h5_l2, "L2"]]
            metas_h6 = [
                {"aliases": [{"ds": "h5", "path": bam_h5_l1, "key": ("s1", 0), "qname": "r"}]},
                {"aliases": [{"ds": "h5", "path": bam_h5_l2, "key": ("s2", 0), "qname": "r"}]},
            ]
            prov_h6 = {"h5": nuc_obs._snapshot_molecule_groups(ds_h5)}
            mg_t = nuc_obs._MG_OVERRIDE.set(prov_h6)
            try:
                ak_h6 = _flapping_alias_keys(state, metas_h6)
            finally:
                nuc_obs._MG_OVERRIDE.reset(mg_t)
            assert ak_h6[0][0][1].startswith("alignment-record:v1:")
            assert ak_h6[1][0][1].startswith("alignment-record:v1:")
            assert ak_h6[0][0][1] != ak_h6[1][0][1]

            # --- H7: Queued 'primary' resolves alias_map via dataset_order (matching resolved targets) ---
            saved_order = list(state.dataset_order)
            try:
                state.dataset_order = ["b", "a"] + [k for k in saved_order if k not in ("a", "b")]
                toks_h7, tgts_h7 = ce.capture_pre_queue_context(state, dataset_ids=["primary"], resolve_targets=True)
                assert tgts_h7 == ("b",)
                assert toks_h7.alias_map["primary"] == "b"
                with ce.with_pre_queue_publish_tokens(toks_h7, tgts_h7):
                    from models.requests import ClusterAllRequest
                    req_h7 = ClusterAllRequest(
                        dataset_ids=["primary"], read_ids={"primary": []},
                        peak_regions=[{"start": 150, "end": 300, "mode": "accessibility"}],
                        k=2, method="combinatorial", sample_seed="s", publish=False,
                    )
                    res_h7 = ce.run_cluster_all_endpoint(state=state, req=req_h7, chrom="chrS", start=0, end=800, spanning=False)
                assert res_h7["results"].get("b", {}).get("assignments", {}) == {}
            finally:
                state.dataset_order = saved_order

            # --- H8: Live-lift map replacement invalidates _dataset_identity_fingerprint (and unavailable fails closed) ---
            cur_k = ["map-A"]
            fake_ll = SimpleNamespace(key=lambda: cur_k[0])
            ds_ll = SimpleNamespace(molecule_groups=(), joint_dedup="off", live_lift=fake_ll)
            fp_a = ce._dataset_identity_fingerprint(ds_ll)
            cur_k[0] = "map-B"
            fp_b = ce._dataset_identity_fingerprint(ds_ll)
            assert fp_a != fp_b
            def _boom():
                raise OSError("missing map")
            ds_ll_bad = SimpleNamespace(molecule_groups=(), joint_dedup="off", live_lift=SimpleNamespace(key=_boom))
            assert ce._dataset_identity_fingerprint(ds_ll_bad) != ce._dataset_identity_fingerprint(ds_ll_bad)

            # --- M1: Folded graph molecules use null record component in nuc observations & regularity ---
            from services.lift.joint import molecule_key as _lift_mol_key
            mol_fold = _lift_mol_key("dfold", "r_f")
            rec_fold = Rec(bam_h1_l2, "shaF", 0, "r_f", None, False, ((0, 500),), mol_fold)
            rk_fold_null = f'lift-record:v1 {json.dumps([mol_fold, "r_f", None], separators=(",", ":"))}'
            ds_fold = SimpleNamespace(
                id="dfold", data_type="bam_livelift", paths=[bam_h1_l2],
                live_lift=SimpleNamespace(settings=SimpleNamespace(
                    fold_molecule=True,
                    molecule_group_map=lambda paths, did: {p: did for p in paths},
                )),
            )
            state.datasets["dfold"] = ds_fold
            try:
                from services.nuc import live as nuc_live
                src_fold = SimpleNamespace(browser_id="dfold", kind="lifted", paths=(bam_h1_l2,))
                with monkeypatch.context() as mp:
                    mp.setattr(nuc_obs, "nuc_source", lambda _st, _id: src_fold)
                    mp.setattr(nuc_live, "view_records", lambda *_a, **_k: [rec_fold])
                    _, kept_fold, _ = nuc_obs.resolve(
                        state, {"datasetId": "dfold", "kind": "graph", "graph": {"contig": "chrS", "start": 0, "end": 500},
                                "readScope": {"read_ids": [rk_fold_null], "exact_read_ids": True}},
                        {"filters": {}},
                    )
                assert len(kept_fold) == 1
                fake_row_f = SimpleNamespace(chrom="chrS", ref_start=0, ref_end=500)
                with monkeypatch.context() as mp:
                    mp.setattr(nuc_obs, "observation_cohort", lambda *_a, **_kw: (
                        src_fold, [rec_fold], [("chrS", 0, 500)], None, [(rec_fold, fake_row_f)],
                        {"records": 1, "missing": 0, "withoutCalls": 0},
                    ))
                    mp.setattr(nuc_reg, "ensure", lambda *_a, **_kw: None)
                    mp.setattr(nuc_reg, "tiles_of", lambda *_a, **_kw: [(200, 1.5, 180)])
                    mp.setattr(nuc_reg, "_mark_tiles", lambda marks: ([m[1] for m in marks], [m[2] for m in marks], [m[0] for m in marks]))
                    mp.setattr(nuc_reg, "_stats_for", lambda *_a, **_kw: {})
                    mp.setattr(nuc_reg, "config_key", lambda *_a, **_kw: "cfg")
                    reg_f = nuc_reg.observation_regularity(
                        state, {"obsId": "of", "label": "dfold", "datasetId": "dfold", "kind": "graph",
                                "graph": {"contig": "chrS", "start": 0, "end": 500}},
                        {"filters": {}}, nuc_reg.parse_params({}), per_molecule=True,
                    )
                assert rk_fold_null in reg_f["perMolecule"]
            finally:
                state.datasets.pop("dfold", None)

            # --- M3, M4, M5 & adjacent gap 2: Projection & similarity sorting under cap=7 + single notebook snapshot ---
            m15_rows = client.get("/api/reads/compact?dataset_id=m15&chrom=chrS&start=50000&end=50600&spanning=false&max_reads=50").json()["reads"]
            aid_by_q = {rd["id"]: rd["analysis_id"] for rd in m15_rows if rd["id"].startswith("read")}
            assert len(aid_by_q) == 15
            m15_assigns = {aid: (2 if q == "read014" else (0 if int(q[4:]) % 2 == 0 else 1)) for q, aid in aid_by_q.items()}
            prev_cap = state.max_working_reads
            try:
                state.max_working_reads = 7
                # M3: excluding read014 under cap=7 must NOT resurrect read014 in fallback ordering
                r_m3_p = client.post(
                    "/api/sort_reads?chrom=chrS&start=50000&end=50600&spanning=false",
                    json={
                        "dataset_ids": ["m15"], "sort_by": "projection",
                        "exclude_read_ids": {"m15": ["read014"]},
                        "cluster_assignments": {"m15": m15_assigns},
                        "projection": {"peak_regions": [{"start": 50_050, "end": 50_200, "mode": "accessibility"}]},
                    },
                )
                assert r_m3_p.status_code == 200
                ord_m3 = r_m3_p.json()["results"]["m15"]["read_sort_order"]
                assert aid_by_q["read014"] not in ord_m3
                assert len(ord_m3) == 14

                # M4: similarity sorting with notebook filter ["read014"] under cap=7 retains cluster 2
                jstate.read_filter["m15"] = ["read014"]
                r_m4_s = client.post(
                    "/api/sort_reads?chrom=chrS&start=50000&end=50600&spanning=false",
                    json={
                        "dataset_ids": ["m15"], "sort_by": "similarity",
                        "cluster_assignments": {"m15": m15_assigns},
                    },
                )
                assert r_m4_s.status_code == 200
                assert r_m4_s.json()["results"]["m15"]["cluster_order"] == [2]
                jstate.read_filter.clear()

                # Adjacent gap 2: explicit ordinary QNAME read_ids=["read014"] in projection sorting retains aid_by_q["read014"]
                r_adj2 = client.post(
                    "/api/sort_reads?chrom=chrS&start=50000&end=50600&spanning=false",
                    json={
                        "dataset_ids": ["m15"], "sort_by": "projection",
                        "read_ids": {"m15": ["read014"]},
                        "cluster_assignments": {"m15": m15_assigns},
                        "projection": {"peak_regions": [{"start": 50_050, "end": 50_200, "mode": "accessibility"}]},
                    },
                )
                assert r_adj2.status_code == 200
                assert r_adj2.json()["results"]["m15"]["read_sort_order"] == [aid_by_q["read014"]]

                # M5: projection sorting uses ONE notebook snapshot (clearing live filter after AnalysisReadQuery stays empty)
                from services import analysis_query as _aq_m5
                calls_nb_m5 = [0]
                def _nb_once():
                    calls_nb_m5[0] += 1
                    return {"m15": []} if calls_nb_m5[0] == 1 else {}
                with monkeypatch.context() as mp:
                    mp.setattr(_aq_m5, "notebook_read_filters", _nb_once)
                    r_m5_p = client.post(
                        "/api/sort_reads?chrom=chrS&start=50000&end=50600&spanning=false",
                        json={
                            "dataset_ids": ["m15"], "sort_by": "projection",
                            "cluster_assignments": {"m15": m15_assigns},
                            "projection": {"peak_regions": [{"start": 50_050, "end": 50_200, "mode": "accessibility"}]},
                        },
                    )
                assert r_m5_p.status_code == 200
                assert r_m5_p.json()["results"]["m15"]["read_sort_order"] == []
            finally:
                state.max_working_reads = prev_cap
                jstate.read_filter.clear()

            # --- M8: Insertion lens separates declared libraries sharing QNAME "r" ---
            site_m8 = insertion_lens.classify_site(
                [bam_m8_l1, bam_m8_l2], "chrS", pos=400, ref=400, length=70,
                molecule_groups=[(bam_m8_l1, "L1"), (bam_m8_l2, "L2")], dataset_id="m8",
            )
            assert site_m8["success"] is True
            assert len(site_m8["carriers"]) == 1 and len(site_m8["reference"]) == 1

            # --- Adjacent gap 1: Dataset.to_dict()["source_identity"] changes when mapping molecule_groups value changes ---
            ds_m8 = state.get_dataset("m8")
            ds_m8.molecule_groups = {bam_m8_l1: "L1", bam_m8_l2: "L2"}
            id1 = ds_m8.to_dict()["source_identity"]
            ds_m8.molecule_groups = {bam_m8_l1: "L3", bam_m8_l2: "L2"}
            id2 = ds_m8.to_dict()["source_identity"]
            assert id1 != id2
    finally:
        jstate.read_filter.clear()
        jstate.read_filter.update(saved_rf)


def test_round43_all_backend_regressions(tmp_path, standalone_app, monkeypatch):
    """Comprehensive backend regressions for Round 43 H1, H2, H4-H10, H12-H14, M1, M2, M4, L1."""
    import json
    import os
    from types import SimpleNamespace
    import pysam
    from services import (
        clustering_endpoint,
        fiberhmm_variant_layers as fvl,
        insertion_lens,
        sv_endpoint,
        sv_events,
        variants_endpoint,
    )
    from services.differences.enrichment import enrich_native
    from services.differences.native import qualified_display_rows
    from services.nuc import nucgeo, observations as nuc_obs, regularity as nuc_reg
    from services.read_sorting import sort_similarity_for_dataset
    import server
    jstate = server.jupyter_state
    from models.requests import AssignToClustersRequest
    from tests.test_cluster_refill import state_client

    def _write_bam(path, specs, *, chrom="chrS", chrom_len=120_000):
        header = {"HD": {"VN": "1.6"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}
        with pysam.AlignmentFile(str(path), "wb", header=header) as out:
            for sp in specs:
                a = pysam.AlignedSegment()
                a.query_name = sp["qname"]
                a.flag = sp.get("flag", 0)
                a.reference_id = 0
                a.reference_start = sp["start"]
                a.mapping_quality = sp.get("mapq", 60)
                a.cigar = sp["cigar"]
                qlen = sum(n for op, n in sp["cigar"] if op in (0, 1, 4, 7, 8))
                seq = sp.get("seq") or ("A" * qlen)
                a.query_sequence = seq
                a.query_qualities = pysam.qualitystring_to_array("I" * len(seq))
                if sp.get("called", True):
                    a.set_tag("ns", [10, 60, 120, 180, 240, 300])
                    a.set_tag("nl", [40, 40, 40, 40, 40, 40])
                if sp.get("sa"):
                    a.set_tag("SA", sp["sa"])
                out.write(a)
        pysam.index(str(path))
        return str(path)

    # H1 / H2: Two libraries with insertion on library A vs library B
    seq_a = "A" * 150 + "C" * 70 + "A" * 380
    seq_b = "A" * 150 + "T" * 70 + "A" * 380
    bam_h1_a = _write_bam(tmp_path / "r43_h1_a.bam", [
        {"qname": "r", "start": 100, "cigar": [(0, 150), (1, 70), (0, 380)], "seq": seq_a},
    ])
    bam_h1_b = _write_bam(tmp_path / "r43_h1_b.bam", [
        {"qname": "r", "start": 100, "cigar": [(0, 150), (1, 70), (0, 380)], "seq": seq_b, "flag": 2048},
    ])
    # H4a: Two supplementaries in L1 (primary outside window), plus L2 reference
    bam_h4_l1 = _write_bam(tmp_path / "r43_h4_l1.bam", [
        {"qname": "r", "start": 100, "cigar": [(0, 150), (2, 70), (0, 380)], "flag": 2048},
        {"qname": "r", "start": 105, "cigar": [(0, 145), (2, 70), (0, 380)], "flag": 2048},
    ])
    bam_h4_l2 = _write_bam(tmp_path / "r43_h4_l2.bam", [
        {"qname": "r", "start": 100, "cigar": [(0, 600)]},
    ])
    # H4b: Two files A and C declared as L1, each carrying r deletion, plus L2 reference
    bam_h4_a = _write_bam(tmp_path / "r43_h4_a.bam", [
        {"qname": "r", "start": 100, "cigar": [(0, 150), (2, 70), (0, 380)]},
    ])
    bam_h4_c = _write_bam(tmp_path / "r43_h4_c.bam", [
        {"qname": "r", "start": 100, "cigar": [(0, 150), (2, 70), (0, 380)]},
    ])
    # H5: Two competing primaries + 1 supplementary in same library
    bam_h5_l1 = _write_bam(tmp_path / "r43_h5_l1.bam", [
        {"qname": "r", "start": 100, "cigar": [(0, 150), (2, 70), (0, 380)]},
        {"qname": "r", "start": 100, "cigar": [(0, 600)]},
        {"qname": "r", "start": 500, "cigar": [(5, 300), (0, 100), (5, 200)], "flag": 2048},
    ])
    # H6: Two identical non-duplicate L1 deletion primaries (T at pos 150) + L2 reference (A at pos 150)
    seq_t = "A" * 50 + "T" + "A" * 479
    seq_r = "A" * 600
    bam_h6_l1 = _write_bam(tmp_path / "r43_h6_l1.bam", [
        {"qname": "r", "start": 100, "cigar": [(0, 150), (2, 70), (0, 380)], "seq": seq_t},
        {"qname": "r", "start": 100, "cigar": [(0, 150), (2, 70), (0, 380)], "seq": seq_t},
    ])
    bam_h6_l2 = _write_bam(tmp_path / "r43_h6_l2.bam", [
        {"qname": "r", "start": 100, "cigar": [(0, 600)], "seq": seq_r},
    ])
    # H7: Two L1 primaries (called T + uncalled C) + L2 ref
    bam_h7_l1 = _write_bam(tmp_path / "r43_h7_l1.bam", [
        {"qname": "y", "start": 100, "cigar": [(0, 150), (1, 70), (0, 350)], "seq": "A" * 150 + "T" * 70 + "A" * 350, "called": True},
        {"qname": "y", "start": 100, "cigar": [(0, 150), (1, 70), (0, 350)], "seq": "A" * 150 + "C" * 70 + "A" * 350, "called": False},
    ])
    bam_h7_l2 = _write_bam(tmp_path / "r43_h7_l2.bam", [
        {"qname": "other", "start": 100, "cigar": [(0, 500)]},
    ])
    # H10: Two libraries carrying 70bp INS at 400 (same QNAME) vs 1 molecule carrying 120bp INS at 380
    bam_h10_l1 = _write_bam(tmp_path / "r43_h10_l1.bam", [
        {"qname": "m", "start": 100, "cigar": [(0, 300), (1, 70), (0, 300)], "seq": "A" * 300 + "C" * 70 + "A" * 300},
        {"qname": "other120", "start": 100, "cigar": [(0, 280), (1, 120), (0, 300)], "seq": "A" * 280 + "G" * 120 + "A" * 300},
    ])
    bam_h10_l2 = _write_bam(tmp_path / "r43_h10_l2.bam", [
        {"qname": "m", "start": 100, "cigar": [(0, 300), (1, 70), (0, 300)], "seq": "A" * 300 + "C" * 70 + "A" * 300},
    ])
    # M1: 15 reads in Low memory mode
    bam_m1_l1 = _write_bam(tmp_path / "r43_m1_l1.bam", [
        {"qname": f"read{i:03d}", "start": 50_000, "cigar": [(0, 600)]}
        for i in range(15)
    ])
    bam_m1_l2 = _write_bam(tmp_path / "r43_m1_l2.bam", [
        {"qname": "other_lib", "start": 50_000, "cigar": [(0, 600)]},
    ])
    # Reference FASTA for H7 enrichment (non-homopolymer flanking sequence)
    ref_seq_str = ("ACGTGCAT" * 150)[:1200]
    fa_path = tmp_path / "r43_ref.fa"
    fa_path.write_text(">chrS\n" + ref_seq_str + "\n")
    pysam.faidx(str(fa_path))
    # Rewrite H7 BAM with matching non-homopolymer flanks so repeat shift does not widen uncertainty
    flank_l = ref_seq_str[100:250]
    flank_r = ref_seq_str[250:600]
    bam_h7_l1 = _write_bam(tmp_path / "r43_h7_l1.bam", [
        {"qname": "y", "start": 100, "cigar": [(0, 150), (1, 70), (0, 350)], "seq": flank_l + "T" * 70 + flank_r, "called": True},
        {"qname": "y", "start": 100, "cigar": [(0, 150), (1, 70), (0, 350)], "seq": flank_l + "C" * 70 + flank_r, "called": False},
    ])
    bam_h7_l2 = _write_bam(tmp_path / "r43_h7_l2.bam", [
        {"qname": "other", "start": 100, "cigar": [(0, 500)], "seq": ref_seq_str[100:600]},
    ])

    saved_rf = dict(jstate.read_filter)
    try:
        jstate.read_filter.clear()
        with state_client(standalone_app, {"h1": bam_h1_a}) as (client, state):
            state.add_dataset("h1ml", [bam_h1_a, bam_h1_b])
            state.get_dataset("h1ml").molecule_groups = [(bam_h1_a, "LA"), (bam_h1_b, "LB")]
            state.add_dataset("h4supp", [bam_h4_l1, bam_h4_l2])
            state.get_dataset("h4supp").molecule_groups = [(bam_h4_l1, "L1"), (bam_h4_l2, "L2")]
            state.add_dataset("h4ac", [bam_h4_a, bam_h4_c, bam_h4_l2])
            state.get_dataset("h4ac").molecule_groups = [(bam_h4_a, "L1"), (bam_h4_c, "L1"), (bam_h4_l2, "L2")]
            state.add_dataset("h4undec", [bam_h4_a, bam_h4_l2])
            state.add_dataset("h5ml", [bam_h5_l1, bam_h4_l2])
            state.get_dataset("h5ml").molecule_groups = [(bam_h5_l1, "L1"), (bam_h4_l2, "L2")]
            state.add_dataset("h6ml", [bam_h6_l1, bam_h6_l2])
            state.get_dataset("h6ml").molecule_groups = [(bam_h6_l1, "L1"), (bam_h6_l2, "L2")]
            state.add_dataset("h7ml", [bam_h7_l1, bam_h7_l2])
            state.get_dataset("h7ml").molecule_groups = [(bam_h7_l1, "L1"), (bam_h7_l2, "L2")]
            state.add_dataset("h10ml", [bam_h10_l1, bam_h10_l2])
            state.get_dataset("h10ml").molecule_groups = [(bam_h10_l1, "L1"), (bam_h10_l2, "L2")]
            state.add_dataset("m1ml", [bam_m1_l1, bam_m1_l2])
            state.get_dataset("m1ml").molecule_groups = [(bam_m1_l1, "L1"), (bam_m1_l2, "L2")]

            # --- H1: HTTP /api/sv/insert_seq + OpenAPI schema succeed with Optional[str] ---
            schema = standalone_app.openapi()
            assert "/api/sv/insert_seq" in schema["paths"]
            r_h1_comp = client.get("/api/reads/compact?dataset_id=h1ml&chrom=chrS&start=0&end=800&spanning=false").json()["reads"]
            aid_h1_a = next(rd["analysis_id"] for rd in r_h1_comp if rd["id"] == "r")
            r_h1_http = client.get("/api/sv/insert_seq", params={
                "dataset_id": "h1ml", "chrom": "chrS", "ref": 250, "read_id": "r", "q": 150, "len": 70, "analysis_id": aid_h1_a,
            })
            assert r_h1_http.status_code == 200
            assert r_h1_http.json()["seq"] == "C" * 70

            # --- H2: Unmatched qualified ID, wrong len, or wrong ref return 404 ---
            for bad_params in (
                {"dataset_id": "h1ml", "chrom": "chrS", "ref": 250, "read_id": "r", "q": 150, "len": 70, "analysis_id": "alignment-record:v1:doesnotexist"},
                {"dataset_id": "h1ml", "chrom": "chrS", "ref": 250, "read_id": "r", "q": 150, "len": 90, "analysis_id": aid_h1_a},
                {"dataset_id": "h1ml", "chrom": "chrS", "ref": 400, "read_id": "r", "q": 150, "len": 70, "analysis_id": aid_h1_a},
            ):
                r_bad = client.get("/api/sv/insert_seq", params=bad_params)
                assert r_bad.status_code == 404

            # --- H4: Consistent physical-molecule voting across supplementary-only, multi-file L1, and undeclared merged ---
            sp_h4s = sv_endpoint.sv_split_payload(state, dataset_id="h4supp", chrom="chrS", start=0, end=800, t="D", ref=250, length=70, payload_version=2)
            assert sp_h4s["counts"] == [1, 1, 0]
            assert sp_h4s["differences"]["geometry_counts"] == [1, 1, 0]
            sum_h4s = variants_endpoint.svs_payload(state, {"dataset_id": "h4supp", "chrom": "chrS", "start": 0, "end": 800, "min_len": 50})
            assert (sum_h4s["clusters"][0]["support"], sum_h4s["clusters"][0]["informative"]) == (1, 2)

            r_h4ac = client.get("/api/reads/compact?dataset_id=h4ac&chrom=chrS&start=0&end=800&spanning=false").json()["reads"]
            disp_sum_ac = sv_events.sv_summary_for_reads(r_h4ac, 0, 800, 50, chrom="chrS")
            assert (disp_sum_ac["clusters"][0]["support"], disp_sum_ac["clusters"][0]["informative"]) == (1, 2)
            sp_h4ac = sv_endpoint.sv_split_payload(state, dataset_id="h4ac", chrom="chrS", start=0, end=800, t="D", ref=250, length=70)
            assert sp_h4ac["counts"] == [1, 1, 0]

            r_h4un = client.get("/api/reads/compact?dataset_id=h4undec&chrom=chrS&start=0&end=800&spanning=false").json()["reads"]
            disp_sum_un = sv_events.sv_summary_for_reads(r_h4un, 0, 800, 50, chrom="chrS")
            assert (disp_sum_un["clusters"][0]["support"], disp_sum_un["clusters"][0]["conflicting"]) == (1, 0)
            sp_h4un = sv_endpoint.sv_split_payload(state, dataset_id="h4undec", chrom="chrS", start=0, end=800, t="D", ref=250, length=70)
            assert sp_h4un["counts"] == [1, 0, 0]

            # --- H5: Competing primaries + supplementary never attach DEL onto REF row ---
            r_h5 = client.get("/api/reads/compact?dataset_id=h5ml&chrom=chrS&start=0&end=800&spanning=false").json()["reads"]
            r_rows_h5 = [rd for rd in r_h5 if rd["id"] == "r"]
            assert len(r_rows_h5) == 3  # 2 L1 primaries (1 DEL + 1 REF) + 1 L2 primary (REF)
            del_rows_h5 = [rd for rd in r_rows_h5 if any(ev.get("t") == "D" for ev in (rd.get("sv") or ()))]
            ref_rows_h5 = [rd for rd in r_rows_h5 if not any(ev.get("t") == "D" for ev in (rd.get("sv") or ()))]
            assert len(del_rows_h5) == 1 and len(ref_rows_h5) == 2

            # --- H8: Scoped HTTP /api/sv/split preserves exact deletion primary without conflicting with excluded primary ---
            del_aid_h5 = del_rows_h5[0]["analysis_id"]
            r_h8_sp = client.post("/api/sv/split", json={
                "dataset_id": "h5ml", "chrom": "chrS", "start": 0, "end": 800, "t": "D", "ref": 250, "len": 70,
                "read_ids": [del_aid_h5], "exact_read_ids": True,
            })
            assert r_h8_sp.status_code == 200
            assert r_h8_sp.json()["counts"] == [1, 0, 0]

            # --- H6: Duplicate identical L1 primaries vote ONCE in SV genotype and SNP pileup ---
            gt_h6 = variants_endpoint.alleles_payload(state, {
                "dataset_id": "h6ml", "chrom": "chrS", "start": 0, "end": 800,
                "svs": [{"t": "D", "ref": 250, "len": 70}], "min_reads": 2,
            })
            assert gt_h6["n_reads"] == 2 and gt_h6["covering"] == 2
            assert not any(g["kind"] == "combo" and g["count"] >= 2 for g in gt_h6["groups"])
            snp_h6 = variants_endpoint.snps_payload(state, {
                "dataset_id": "h6ml", "chrom": "chrS", "start": 0, "end": 800,
                "min_depth": 1, "min_maf": 0.1, "both_strands": False,
            })
            s150 = next(s for s in snp_h6["snps"] if s["pos"] == 150)
            assert s150["counts"].get("T") == 1 and s150["counts"].get("A") == 1

            # --- H7 + L1: Hidden uncalled competing primary excluded from geometry membership & enrichment; provenance propagated ---
            state.fasta_path = str(fa_path)
            state.fasta = pysam.FastaFile(str(fa_path))
            try:
                sp_h7 = sv_endpoint.sv_split_payload(
                    state, dataset_id="h7ml", chrom="chrS", start=0, end=800, t="I", ref=250, length=70,
                    hide_uncalled=True, payload_version=2,
                    allele_target={
                        "target_id": "altC", "revision": 1, "competition_complete": True,
                        "reference": ref_seq_str[230:270],
                        "diagnostic_start": 230, "diagnostic_end": 270,
                        "candidates": {
                            "altC": ref_seq_str[230:250] + "C" * 70 + ref_seq_str[250:270],
                            "altT": ref_seq_str[230:250] + "T" * 70 + ref_seq_str[250:270],
                        },
                        "chemistry_by_name": {"*": {"chemistry": "none", "provenance": "explicit"}},
                    },
                )
            finally:
                state.fasta = None
                state.fasta_path = None
            diff_h7 = sp_h7["differences"]
            assert len(diff_h7["membership"]["rows"]["h7ml"]) == 2  # called T + L2 other (NOT uncalled C)
            enr_h7 = diff_h7["enrichment"]
            assert enr_h7["identity_assumption"] == "declared_source_library"
            from services.differences.calls import MoleculeId
            y_mol_key = MoleculeId("declared_source_library", "L1", "y").key
            assert enr_h7["calls_by_molecule"][y_mol_key]["call"]["assignment"] == "other_allele"

            # --- H9: FiberHMM SV-layer split honors include_putative=False ---
            sv_row_clip = SimpleNamespace(
                read_id="clip_r", start=100, end=250, sv_type="S", sv_len=200,
                query_pos=150, side="R", flag=0, flags=0, secondary=False, supplementary=False,
                duplicate=False, mapq=60, is_supplementary=False, is_duplicate=False,
                is_qcfail=False, sv_id="s1",
            )
            fake_ds = SimpleNamespace(id="fvl_ds", paths=[], available_layers={fvl.SV_LAYER: True})
            with monkeypatch.context() as mp:
                mp.setattr(fvl, "dataset_rows", lambda *_a, **_kw: [sv_row_clip])
                mp.setattr(fvl, "_visible", lambda *_a, **_kw: (lambda _rid: True))
                mp.setattr(fvl, "_reference_extents", lambda *_a, **_kw: {})
                mp.setattr(fvl, "compact_sv_entries", lambda rows, **_kw: [
                    {"id": "clip_r", "reference_start": 100, "reference_end": 250, "file_chrom": "chrS",
                     "sv": [{"t": "S", "ref": 250, "len": 200, "q": 150, "side": "R"}]}
                ])
                res_put_on = fvl.sv_split_payload(state, fake_ds, chrom="chrS", start=0, end=500, t="I", ref=250, length=70, include_putative=True)
                res_put_off = fvl.sv_split_payload(state, fake_ds, chrom="chrS", start=0, end=500, t="I", ref=250, length=70, include_putative=False)
            assert res_put_on["counts"] == [1, 0, 0]
            assert res_put_off["counts"] == [0, 0, 1]

            # --- H10: Insertion lens discovery respects declared molecule_groups ---
            cl_h10 = insertion_lens.insertion_clusters_payload(state, chrom="chrS", start=0, end=800, dataset_id="h10ml")
            c400 = next(c for c in cl_h10["clusters"] if abs(c["ref"] - 400) <= 5)
            assert c400["support"] == 2
            site_h10 = insertion_lens.classify_site(
                [bam_h10_l1, bam_h10_l2], "chrS", pos=380, tolerance=50, len_min=50,
                molecule_groups=[(bam_h10_l1, "L1"), (bam_h10_l2, "L2")], dataset_id="h10ml",
            )
            assert site_h10["success"] is True and abs(site_h10["ref"] - 400) <= 5 and site_h10["length"] == 70

            # --- H12: Live-lift replacement mid-regularity never poisons cache under B's key ---
            lift_ver = ["A"]
            fake_ll_ds = SimpleNamespace(
                id="ll12", paths=[bam_h4_l2], data_type="bam_livelift", molecule_groups=None, joint_dedup="off",
                live_lift=SimpleNamespace(key=lambda: f"lift:{lift_ver[0]}", settings=SimpleNamespace(fold_molecule=False)),
            )
            state.datasets["ll12"] = fake_ll_ds
            try:
                from services.nuc import inputs as nuc_inputs, jobs as nuc_jobs
                from services.lift import reads as lift_reads
                nuc_reg.invalidate_regularity_cache()
                with monkeypatch.context() as mp:
                    mp.setattr(nuc_inputs, "nuc_source", lambda *_a, **_kw: SimpleNamespace(browser_id="ll12", paths=(bam_h4_l2,), kind="lifted"))
                    mp.setattr(nuc_reg, "prefetch_references", lambda *_a, **_kw: {})
                    mp.setattr(nuc_reg, "dataset_reference", lambda *_a, **_kw: {"median": 180.0})
                    mp.setattr(nuc_reg, "lane_scale", lambda *_a, **_kw: 1.0)
                    mp.setattr(nuc_reg, "reference_source", lambda *_a, **_kw: "test")
                    mp.setattr(nuc_reg, "bound_scans_identity", lambda *_a, **_kw: ())
                    mp.setattr(nuc_jobs, "active_config", lambda *_a, **_kw: None)
                    mp.setattr(nuc_jobs, "config_identity", lambda *_a, **_kw: "c")
                    mp.setattr(nuc_reg, "content_revision", lambda *_a, **_kw: 1)
                    mp.setattr(nuc_reg, "revision", lambda *_a, **_kw: 1)
                    mp.setattr(nuc_reg, "_adopt_regularity", lambda *_a, **_kw: False)
                    mp.setattr(lift_reads, "lift_identity", lambda ds: (lift_ver[0],) if ds is not None else ())
                    def _fake_obs_reg(_st, obs, *_a, **_kw):
                        seen_ver = lift_ver[0]
                        if seen_ver == "A":
                            lift_ver[0] = "B"
                            nuc_reg.invalidate_regularity_cache()
                        return {"obsId": obs["obsId"], "datasetId": "ll12", "tag": seen_ver}
                    mp.setattr(nuc_reg, "observation_regularity", _fake_obs_reg)
                    r_first = nuc_reg.regularity_analysis(state, [{"obsId": "o1", "datasetId": "ll12", "chrom": "chrS", "start": 0, "end": 500}])
                    r_second = nuc_reg.regularity_analysis(state, [{"obsId": "o1", "datasetId": "ll12", "chrom": "chrS", "start": 0, "end": 500}])
                assert r_first["observations"][0]["tag"] == "A"
                assert r_second["observations"][0]["tag"] == "B"
            finally:
                state.datasets.pop("ll12", None)
                nuc_reg.invalidate_regularity_cache()

            # --- H13: Staged fit invalidated when native BAM mtime_ns changes at the same path ---
            ds_h1 = state.get_dataset("h1")
            ds_h1.cluster_assignments = {"old": 1}
            r_st13 = client.post(
                "/api/cluster_all?chrom=chrS&start=100&end=600&spanning=false",
                json={
                    "dataset_ids": ["h1"], "peak_regions": [{"start": 120, "end": 220, "mode": "accessibility"}],
                    "method": "combinatorial", "k": 2, "publish": False, "staged_run_id": "r43-h13",
                },
            )
            assert r_st13.status_code == 200
            sid_13 = r_st13.json()["staged_fit_id"]
            st_now = os.stat(bam_h1_a)
            os.utime(bam_h1_a, ns=(st_now.st_atime_ns, st_now.st_mtime_ns + 5_000_000_000))
            r_cm13 = client.post("/api/cluster_all?chrom=chrS&start=100&end=600&spanning=false", json={"commit_staged_fits": [sid_13]})
            assert r_cm13.status_code == 200 and r_cm13.json()["committed"] is False
            assert ds_h1.cluster_assignments == {"old": 1}

            # --- H14: Queued dynamic reassignment resolves lift_hap_by_dataset["primary"] ---
            seen_hap = {}
            orig_from_req = clustering_endpoint.AnalysisReadQuery.from_request
            def _capture_hap(cls, *args, **kwargs):
                seen_hap["lift_hap"] = kwargs.get("lift_hap_by_dataset")
                return orig_from_req(*args, **kwargs)
            pre_toks, _ = clustering_endpoint.capture_pre_queue_context(state, dataset_ids=["h1"])
            tok_p = clustering_endpoint._PRE_QUEUE_PUBLISH_TOKENS.set(pre_toks)
            tok_a = clustering_endpoint._PRE_QUEUE_ALIAS_MAP.set(pre_toks.alias_map)
            try:
                with monkeypatch.context() as mp:
                    mp.setattr(clustering_endpoint.AnalysisReadQuery, "from_request", classmethod(_capture_hap))
                    clustering_endpoint.run_assign_to_clusters_endpoint(
                        state=state,
                        req=AssignToClustersRequest(
                            dataset_ids=["h1"],
                            peak_regions=[{"start": 120, "end": 220, "mode": "accessibility"}],
                            cluster_patterns={"0": [1], "1": [0]},
                            lift_hap_by_dataset={"primary": "MAT"},
                            publish=False,
                        ),
                        chrom="chrS", start=100, end=600, spanning=False,
                    )
            finally:
                clustering_endpoint._PRE_QUEUE_ALIAS_MAP.reset(tok_a)
                clustering_endpoint._PRE_QUEUE_PUBLISH_TOKENS.reset(tok_p)
            assert seen_hap.get("lift_hap") == {"h1": "MAT"}

            # --- M1: Low memory mode + cap=7 preserves uncapped qualified resolution in projection & similarity ---
            m1_rows = client.get("/api/reads/compact?dataset_id=m1ml&chrom=chrS&start=50000&end=50600&spanning=false&max_reads=50").json()["reads"]
            aid_m1 = {rd["id"]: rd["analysis_id"] for rd in m1_rows if rd["id"].startswith("read")}
            assert len(aid_m1) == 15
            m1_assigns = {aid: (2 if q == "read014" else (0 if int(q[4:]) % 2 == 0 else 1)) for q, aid in aid_m1.items()}
            prev_cap = state.max_working_reads
            prev_perf = getattr(state, "performance", None)
            try:
                state.max_working_reads = 7
                state.performance = {**(prev_perf or {"sample_target": 2000}), "effective": "low"}
                r_m1_excl = client.post(
                    "/api/sort_reads?chrom=chrS&start=50000&end=50600&spanning=false",
                    json={
                        "dataset_ids": ["m1ml"], "sort_by": "projection",
                        "exclude_read_ids": {"m1ml": ["read014"]},
                        "cluster_assignments": {"m1ml": m1_assigns},
                        "projection": {"peak_regions": [{"start": 50_050, "end": 50_200, "mode": "accessibility"}]},
                    },
                )
                assert r_m1_excl.status_code == 200
                ord_m1_excl = r_m1_excl.json()["results"]["m1ml"]["read_sort_order"]
                assert aid_m1["read014"] not in ord_m1_excl and len(ord_m1_excl) == 14

                r_m1_sel = client.post(
                    "/api/sort_reads?chrom=chrS&start=50000&end=50600&spanning=false",
                    json={
                        "dataset_ids": ["m1ml"], "sort_by": "projection",
                        "read_ids": {"m1ml": ["read014"]},
                        "cluster_assignments": {"m1ml": m1_assigns},
                        "projection": {"peak_regions": [{"start": 50_050, "end": 50_200, "mode": "accessibility"}]},
                    },
                )
                assert r_m1_sel.status_code == 200
                assert r_m1_sel.json()["results"]["m1ml"]["read_sort_order"] == [aid_m1["read014"]]

                r_m1_sim = client.post(
                    "/api/sort_reads?chrom=chrS&start=50000&end=50600&spanning=false",
                    json={
                        "dataset_ids": ["m1ml"], "sort_by": "similarity",
                        "read_ids": {"m1ml": list(aid_m1.keys())},
                        "cluster_assignments": {"m1ml": m1_assigns},
                    },
                )
                assert r_m1_sim.status_code == 200
                assert set(r_m1_sim.json()["results"]["m1ml"]["cluster_order"]) == {0, 1, 2}
            finally:
                state.max_working_reads = prev_cap
                if prev_perf is None:
                    state.__dict__.pop("performance", None)
                else:
                    state.performance = prev_perf

            # --- M2: Disjoint linear restrictions (chain0 vs chain1) on graph lift-record key return empty ---
            rk_m2 = 'lift-record:v1 ["mol:v1:L|r","r","sha0:0"]'
            ch0_m2 = 'lift-cohort:v1 ["mol:v1:L|r","r","sha0:0",0,"chain0"]'
            ch1_m2 = 'lift-cohort:v1 ["mol:v1:L|r","r","sha0:0",1,"chain1"]'
            sim_m2 = sort_similarity_for_dataset(
                state, "h1", "chrS", 100, 600, False,
                read_ids=[ch0_m2], notebook_read_ids=[ch1_m2],
                cluster_assignments_override={rk_m2: 4},
            )
            assert sim_m2["cluster_order"] == []

            # --- M4: Regularity resolves & emits ONLY placements matching the complete restriction ---
            rec_m4 = nuc_obs.Rec(
                path=bam_h4_l2, sha="sha0", occ=0, qname="r", strand=None, supplementary=False,
                molwins=((0, 500),), molecule="mol:v1:L|r", blocks=((0, 500),), without_calls=False,
                placements=(ch0_m2, ch1_m2),
            )
            ds_m4 = SimpleNamespace(id="m4ds", paths=[bam_h4_l2], data_type="bam_livelift",
                                    live_lift=SimpleNamespace(settings=SimpleNamespace(fold_molecule=False)))
            state.datasets["m4ds"] = ds_m4
            try:
                with monkeypatch.context() as mp:
                    mp.setattr(nuc_obs, "nuc_source", lambda *_a, **_kw: SimpleNamespace(browser_id="m4ds", paths=(bam_h4_l2,), kind="lifted"))
                    mp.setattr(nuc_obs, "source_windows", lambda *_a, **_kw: [("chrS", 0, 500)])
                    mp.setattr(nuc_obs, "_lifted_records", lambda *_a, **_kw: [rec_m4])
                    _s4, recs_ch0, _w4 = nuc_obs.resolve(
                        state,
                        {"datasetId": "m4ds", "chrom": "chrS", "start": 0, "end": 500,
                         "readScope": {"read_ids": [ch0_m2], "exact_read_ids": True}},
                        {"filters": {}},
                    )
                    assert len(recs_ch0) == 1 and recs_ch0[0].placements == (ch0_m2,)
                    _s4b, recs_disjoint, _w4b = nuc_obs.resolve(
                        state,
                        {"datasetId": "m4ds", "chrom": "chrS", "start": 0, "end": 500,
                         "readScope": {"read_ids": [ch0_m2], "exact_read_ids": True},
                         "readIds": [ch1_m2]},
                        {"filters": {}},
                    )
                    assert recs_disjoint == []
            finally:
                state.datasets.pop("m4ds", None)
    finally:
        jstate.read_filter.clear()
        jstate.read_filter.update(saved_rf)
