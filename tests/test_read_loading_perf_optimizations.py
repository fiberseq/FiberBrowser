"""Unit and parity regression tests for read-loading performance optimizations."""
from __future__ import annotations

import array
import multiprocessing
import os
import threading
import time
from types import SimpleNamespace

import numpy as np
import pysam
import pytest


def _make_bam(path, records_spec, *, header_extra=None):
    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": "chrT", "LN": 50_000}],
    }
    if header_extra:
        header.update(header_extra)
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for spec in sorted(records_spec, key=lambda r: r["start"]):
            seg = pysam.AlignedSegment(out.header)
            seg.query_name = spec["name"]
            seg.flag = spec.get("flag", 0)
            seg.reference_id = 0
            seg.reference_start = spec["start"]
            seg.mapping_quality = 60
            cigar = spec.get("cigar") or [(0, spec.get("qlen", 1000))]
            seg.cigartuples = cigar
            qlen = sum(n for op, n in cigar if op in (0, 1, 4, 7, 8))
            seg.query_sequence = "A" * qlen
            seg.query_qualities = pysam.qualitystring_to_array("I" * qlen)
            for tag, val in (spec.get("tags") or {}).items():
                seg.set_tag(tag, val)
            out.write(seg)
    pysam.index(str(path))
    return str(path)


# ---------------------------------------------------------------------------
# Unit 1 & 2: MA fast eval, ParsedMA parity, CigarCoordMapper batch parity


def test_fast_ma_nuc_eval_matches_general_summary_and_count(tmp_path):
    from services import bam_tags

    records = [
        {
            "name": "fwd_many",
            "start": 100,
            "cigar": [(4, 30), (0, 900), (4, 70)],
            "tags": {
                "MA": "1000;nuc+QQQ:5-20,50-150,250-150,450-150,650-150,820-100,950-30;msp+Q:200-50,400-50",
                "AQ": array.array("B", [200] * (7 * 3 + 2)),
            },
        },
        {
            "name": "rev_mol",
            "flag": 16,
            "start": 200,
            "cigar": [(4, 50), (0, 400), (1, 10), (0, 490), (4, 50)],
            "tags": {
                "MA": "1000;nuc+QQQ:60-140,220-140,400-140,600-140,780-140;tf+QQQ:370-20",
                "AQ": array.array("B", [180, 10, 20] * 5 + [190, 30, 40]),
            },
        },
        {
            "name": "uncalled_empty",
            "start": 300,
            "cigar": [(0, 1000)],
            "tags": {"MA": "1000;nuc+QQQ:"},
        },
        {
            "name": "unusual_body",
            "start": 400,
            "cigar": [(0, 1000)],
            "tags": {"MA": "1000;nuc+QQQ: 10 - 100 , 200-1_00 , 400-100"},
        },
    ]
    bam_path = _make_bam(
        tmp_path / "ma_eval.bam",
        records,
        header_extra={"CO": ["coord=molecular"]},
    )
    with pysam.AlignmentFile(bam_path, "rb") as bam:
        frame = bam_tags.bam_ma_group_frame(bam.header)
        contracts = bam_tags.bam_consensus_contracts(bam.header)
        for read in bam.fetch("chrT", 0, 5000):
            called, total = bam_tags.footprint_call_summary(
                read, ma_frame=frame, family_contracts=contracts
            )
            assert total == bam_tags.footprint_call_count(
                read, ma_frame=frame, family_contracts=contracts
            )
            for thresh in (0, 1, 3, 5, 6, 10):
                c_ok, few = bam_tags.footprint_call_check(
                    read, thresh, ma_frame=frame, family_contracts=contracts
                )
                assert c_ok == called
                assert few == (called and total < thresh)
                passes = bam_tags.record_passes_call_rule(
                    read, True, thresh, 0, ma_frame=frame, family_contracts=contracts
                )
                assert passes == (called and total >= thresh)


def test_parsed_ma_and_fast_section_skip_rollback_on_truncated_aq():
    from models.domain import CigarCoordMapper
    from services import bam_tags

    mapper = CigarCoordMapper([(0, 1000)], 5000)
    ma = "1000;nuc+QQQ:10-50,100-150,300-150,500-150,700-150;tf+QQQ:260-30"
    # Truncated AQ (fewer bytes than 5*3 = 15): _ma_fast_section must fall back without double-appending skipped lists.
    short_aq = array.array("B", [100, 10, 20, 150, 30, 40])
    parsed = bam_tags.parse_ma_context(ma, short_aq, None, False)
    skipped_fast: list[str] = []
    spans_fast: list[list[int]] = []
    res_fast = bam_tags.parse_ma_aq_tags_into_layers(
        ma, short_aq, mapper, 5000, 6000,
        skip_query_spans={(9, 59)}, skip_span_layers=("nuc", "tf"),
        skipped_in_region=skipped_fast, skipped_spans=spans_fast,
        parsed_ma=parsed,
    )
    # Compare against forced scalar path.
    orig_plan = bam_tags._ma_region_plan
    bam_tags._ma_region_plan = lambda *a, **k: None
    try:
        skipped_scalar: list[str] = []
        spans_scalar: list[list[int]] = []
        res_scalar = bam_tags.parse_ma_aq_tags_into_layers(
            ma, short_aq, mapper, 5000, 6000,
            skip_query_spans={(9, 59)}, skip_span_layers=("nuc", "tf"),
            skipped_in_region=skipped_scalar, skipped_spans=spans_scalar,
        )
    finally:
        bam_tags._ma_region_plan = orig_plan
    assert res_fast == res_scalar
    assert skipped_fast == skipped_scalar == ["nuc"]
    assert spans_fast == spans_scalar


def test_cigar_coord_mapper_footprint_to_ref_batch_matches_scalar():
    from models.domain import CigarCoordMapper

    cigars = [
        [(0, 500)],
        [(4, 40), (0, 200), (1, 15), (0, 150), (2, 20), (0, 150), (4, 35)],
        [(5, 10), (4, 20), (0, 300), (4, 20), (5, 10)],
    ]
    rng = np.random.default_rng(42)
    for cigar in cigars:
        mapper = CigarCoordMapper(cigar, 10_000)
        starts = rng.integers(-10, 620, size=120, dtype=np.int64)
        lengths = rng.integers(1, 80, size=120, dtype=np.int64)
        bs, be = mapper.footprint_to_ref_batch(starts, lengths)
        for s, l, rs, re_ in zip(starts.tolist(), lengths.tolist(), bs, be):
            exp = mapper.footprint_to_ref(s, s + l - 1)
            assert (rs, re_) == exp


# ---------------------------------------------------------------------------
# Unit 3: first_paint spanning early exit & tie cap


def test_first_paint_alignment_extents_max_spanning_early_exit(tmp_path):
    from services import first_paint as FP

    recs = [{"name": f"r{i}", "start": 100, "qlen": 2000} for i in range(15)]
    bam_path = _make_bam(tmp_path / "span.bam", recs)
    state = SimpleNamespace(performance={"bam_threads": 1}, chrom_map={})
    ds = SimpleNamespace(id="d", paths=[bam_path], data_type="bam")

    full = FP.alignment_extents(state, ds, "chrT", 500, 1500, include_duplicates=False, include_qcfail=False)
    assert len(full) == 15
    assert FP.alignment_extents(
        state, ds, "chrT", 500, 1500, include_duplicates=False, include_qcfail=False, max_spanning=10
    ) is None
    kept = FP.alignment_extents(
        state, ds, "chrT", 500, 1500, include_duplicates=False, include_qcfail=False, max_spanning=20
    )
    assert kept == full


# ---------------------------------------------------------------------------
# Unit 4: ReadDisplayIndex merge edge cases & warm decode pool


def test_read_display_index_handles_touching_disjoint_and_unsorted_groups():
    from services.packed_reads import ReadDisplayIndex, _merge_sorted, _positive_spans, read_geometry_groups

    reads = [
        # Single span extended on both sides by fire/msp (touching)
        {
            "id": "r_touch",
            "intervals": [[100, 300, 200], [300, 500, 200]],
            "fire": [[0, 100, 250], [200, 250, 200], [500, 600, 250]],
            "layers": {"nuc": {"intervals": [[100, 200, 100], [350, 450, 100]]}},
        },
        # Disjoint span followed by touching span in the same group (state-transition edge case!)
        {
            "id": "r_disjoint_then_touch",
            "intervals": [[100, 500, 400]],
            "layers": {"tf": {"intervals": [[10, 50, 40], [60, 110, 50], [550, 600, 50]]}},
        },
        # Unsorted intervals inside a group
        {
            "id": "r_unsorted",
            "intervals": [[400, 500, 100], [100, 200, 100], [150, 250, 100]],
        },
        # Empty geometry
        {"id": "r_empty", "intervals": []},
    ]
    idx = ReadDisplayIndex(reads)

    # Verify against reference implementation
    ref_segs, ref_gsegs, ref_bounds = [], [], []
    gnames: dict[str, int] = {}
    empty = (np.iinfo(np.int64).max, np.iinfo(np.int64).min)
    for i, r in enumerate(reads):
        all_iv = []
        for name, grp in read_geometry_groups(r):
            own = _positive_spans(grp)
            if not own:
                continue
            gid = gnames.setdefault(name, len(gnames))
            ref_gsegs.extend((i, s, e, gid) for s, e in _merge_sorted(own))
            all_iv.extend(own)
        merged = _merge_sorted(sorted(all_iv))
        ref_segs.extend((i, s, e) for s, e in merged)
        ref_bounds.append((merged[0][0], merged[-1][1]) if merged else empty)

    assert np.array_equal(idx.segments, np.asarray(ref_segs, dtype=np.int64).reshape(-1, 3))
    assert np.array_equal(idx.group_segments, np.asarray(ref_gsegs, dtype=np.int64).reshape(-1, 4))
    assert np.array_equal(idx.bounds, np.asarray(ref_bounds, dtype=np.int64).reshape(-1, 2))
    assert idx.group_names == gnames


def test_warm_decode_pool_reuses_workers_matches_single_and_cleans_up(tmp_path, monkeypatch):
    from insertion_fixtures import make_insertion_bam, SITE
    from services.background_work import Cancelled, cancel_scope
    from services.compact_read_loader import build_compact_reads_from_bam
    from services import parallel_reads as PR

    bam = make_insertion_bam(tmp_path)["bam"]
    opts = dict(spanning_only=False, include_layers=True, hide_terminal_gaps=False)
    expected = build_compact_reads_from_bam(bam, "chrT", SITE - 2000, SITE + 2000, **opts)

    monkeypatch.setattr(PR, "USE_WARM_POOL", True)
    try:
        r1 = PR.parallel_bam_reads(bam, "chrT", SITE - 2000, SITE + 2000, opts, 2, capacity=2)
        pids1 = {c.pid for c in multiprocessing.active_children()}
        r2 = PR.parallel_bam_reads(bam, "chrT", SITE - 2000, SITE + 2000, opts, 2, capacity=2)
        pids2 = {c.pid for c in multiprocessing.active_children()}
        assert r1 == expected and r2 == expected
        assert pids1 and pids1 == pids2

        # Cancellation tears down the idle-less warm pool cleanly.
        cancel = threading.Event()
        cancel.set()
        with cancel_scope(cancel), pytest.raises(Cancelled):
            PR.parallel_bam_reads(bam, "chrT", SITE - 2000, SITE + 2000, opts, 2, capacity=2)
        assert not multiprocessing.active_children()
    finally:
        PR.shutdown_warm_pool()
    assert not multiprocessing.active_children()


# ---------------------------------------------------------------------------
# Unit 5: Single-pass buffered cluster sample parity with terminal-gap rejections


def test_buffered_cluster_sample_matches_multi_pass_with_terminal_gap_rejections(tmp_path, monkeypatch):
    from services.cluster_sample import prepare_cluster_sample, _selections
    from services.read_metrics import DEFAULT_SAMPLE_SEED
    from services.read_sampling import name_hash
    from services import signal_bam_input
    from state.browser_state import BrowserState

    # Build 20 reads: all 20 pass min_footprints=5, and the 4 lowest-hashed names have a huge leading
    # terminal gap (650 > 500) so they are guaranteed to be checked and rejected by terminal_gap_rejected.
    ordered_names = sorted((f"mol_{i:03d}" for i in range(20)), key=lambda n: (name_hash(n), n))
    gap_fail_names = set(ordered_names[:4])
    recs = []
    for i in range(20):
        name = f"mol_{i:03d}"
        if name in gap_fail_names:
            # 5 footprints starting at query 650 -> passes min_footprints=5, fails max_terminal_gap=500
            ma = "1000;nuc+QQQ:651-50,720-50,790-50,860-50,930-50"
        else:
            ma = "1000;nuc+QQQ:20-120,200-120,400-120,600-120,820-120"
        aq = array.array("B", [200] * 15)
        recs.append({"name": name, "start": 1000, "qlen": 1000, "tags": {"MA": ma, "AQ": aq}})

    bam_path = _make_bam(tmp_path / "cs_gap.bam", recs)
    st = BrowserState(None, reference_only=True)
    st.add_dataset("ds", bam_path)
    st.hide_terminal_gaps = True
    st.terminal_gap_threshold = 500

    seen_rejected = set()
    orig_tgr = signal_bam_input.terminal_gap_rejected

    def _spy_tgr(*args, **kwargs):
        res = orig_tgr(*args, **kwargs)
        seen_rejected.update(res)
        return res

    monkeypatch.setattr(signal_bam_input, "terminal_gap_rejected", _spy_tgr)

    _selections.clear()
    sample = prepare_cluster_sample(st, "ds", "chrT", 1000, 2000, 8, DEFAULT_SAMPLE_SEED)
    assert sample is not None
    assert len(sample.names) == 8
    # Verify terminal_gap_rejected actually exercised and rejected all 4 top-ranked gap-failing reads.
    assert len(seen_rejected) == 4
    assert not (sample.names & gap_fail_names)
    assert sample.names == frozenset(ordered_names[4:12])
    assert sample.total == 16
    assert sample.start == 1000 and sample.end == 2000


def test_buffered_cluster_sample_honors_eight_round_rejection_limit(tmp_path):
    """8 consecutive rejection rounds must return None (full-cohort fallback), not reset for another 8 rounds."""
    from services.cluster_sample import prepare_cluster_sample, _selections
    from services.read_metrics import DEFAULT_SAMPLE_SEED
    from services.read_sampling import name_hash
    from state.browser_state import BrowserState

    ordered = sorted((f"r_{i:03d}" for i in range(20)), key=lambda n: (name_hash(n), n))
    fail_8 = set(ordered[:8])
    recs = []
    for name in ordered:
        if name in fail_8:
            ma = "1000;nuc+QQQ:651-50,720-50,790-50,860-50,930-50"
        else:
            ma = "1000;nuc+QQQ:20-120,200-120,400-120,600-120,820-120"
        recs.append({"name": name, "start": 1000, "qlen": 1000, "tags": {"MA": ma, "AQ": array.array("B", [200] * 15)}})

    bam_path = _make_bam(tmp_path / "cs_8rounds.bam", recs)
    st = BrowserState(None, reference_only=True)
    st.add_dataset("ds", bam_path)
    st.hide_terminal_gaps = True
    st.terminal_gap_threshold = 500
    _selections.clear()
    # Target=1 -> each round checks 1 top name; first 8 names fail -> 8 rounds exhausted -> None.
    assert prepare_cluster_sample(st, "ds", "chrT", 1000, 2000, 1, DEFAULT_SAMPLE_SEED) is None


def test_cluster_sample_extents_preserve_viewport_totals_under_broad_prefetch():
    from services.cluster_sample import ClusterSample
    from services.read_route_helpers import _record_cluster_sample_extents
    from services.read_sampling import Sampler, SampledReads, sampling_info

    sample = ClusterSample(
        names=frozenset(f"r{i}" for i in range(30)),
        target=30,
        total=3202,
        fingerprint="fp",
        sampled=True,
        path_totals=(("/fake/a.bam", 3202, 500),),
        start=5000,
        end=6000,
    )
    reads = [{"id": f"r{i}", "reference_start": 4900, "reference_end": 6100} for i in range(30)]
    scoped = Sampler(1, only_ids=sample.names, exact_ids=True)
    # Broad prefetch window [4000, 7000) contains the sample viewport [5000, 6000).
    _record_cluster_sample_extents(scoped, sample, "/fake/a.bam", 4000, 7000, reads, record_kept=True)
    sr = SampledReads(
        reads, level=1,
        skipped_starts=scoped.skipped_starts, skipped_ends=scoped.skipped_ends,
        kept_starts=scoped.kept_starts, kept_ends=scoped.kept_ends,
    )
    info = sampling_info(sr, 5000, 6000, kept_overlapping=30, kept_spanning=30)
    assert info is not None
    assert info["kept"] == 30
    assert info["total"] == 3202
    assert info["total_spanning"] == 500


# ---------------------------------------------------------------------------
# Unit 6: GTF & BAM diagnostics LRU caches and pop-out artifact reuse on reopen


def test_gtf_and_bam_diagnostics_caches_invalidate_on_file_change(tmp_path):
    from services.bam_diagnostics import diagnose_bam_tags
    from services.gene_annotations import load_gtf

    gtf = tmp_path / "genes.gtf"
    gtf.write_text('chrT\ttest\ttranscript\t100\t500\t.\t+\t.\tgene_id "G1"; transcript_id "T1"; gene_name "G1";\n')
    d1 = load_gtf(str(gtf))
    d2 = load_gtf(str(gtf))
    assert len(d1["transcripts"]) == 1 and len(d2["transcripts"]) == 1
    assert d1 is not d2
    d2["extra_key"] = True
    # Mutating returned DataFrames must not leak into subsequent cached loads.
    d2["transcripts"].loc[0, "gene_name"] = "MUTATED"
    for df in (d2.get("tx_by_chrom") or {}).values():
        df.iloc[0, df.columns.get_loc("gene_name")] = "MUTATED"
    d_fresh = load_gtf(str(gtf))
    assert "extra_key" not in d_fresh
    assert d_fresh["transcripts"].loc[0, "gene_name"] == "G1"
    for df in (d_fresh.get("tx_by_chrom") or {}).values():
        assert df.iloc[0]["gene_name"] == "G1"

    # Update GTF content and bump mtime -> cache must invalidate.
    gtf.write_text(
        'chrT\ttest\ttranscript\t100\t500\t.\t+\t.\tgene_id "G1"; transcript_id "T1"; gene_name "G1";\n'
        'chrT\ttest\ttranscript\t600\t900\t.\t-\t.\tgene_id "G2"; transcript_id "T2"; gene_name "G2";\n'
    )
    future = time.time() + 10
    os.utime(gtf, (future, future))
    d3 = load_gtf(str(gtf))
    assert len(d3["transcripts"]) == 2

    bam_path = _make_bam(tmp_path / "diag.bam", [{"name": "r1", "start": 100, "qlen": 500}])
    b1 = diagnose_bam_tags(bam_path, limit=5)
    b2 = diagnose_bam_tags(bam_path, limit=5)
    assert b1 == b2 and b1 is not b2
    b2["mutated"] = True
    assert "mutated" not in diagnose_bam_tags(bam_path, limit=5)

    # Symlink alias with independently added .bai sidecar must invalidate BAM diagnostics cache.
    alias = tmp_path / "alias_diag.bam"
    os.symlink(bam_path, alias)
    ba1 = diagnose_bam_tags(str(alias), limit=5)
    assert "error" not in ba1
    alias_bai = tmp_path / "alias_diag.bam.bai"
    os.symlink(bam_path + ".bai", alias_bai)
    ba2 = diagnose_bam_tags(str(alias), limit=5)
    assert ba2["bam_path"] == str(alias)
    assert ba2 is not ba1


def test_session_import_reuses_unchanged_read_pool_artifact(tmp_path, monkeypatch):
    from models.requests import SessionExportRequest, SessionImportRequest
    from services.cluster_popout import pop_out_clusters_for_request
    from services.read_pools import get_pool_record
    from services.sessions_endpoint import build_session_export_for_request, import_session_for_request
    from state.browser_state import BrowserState

    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools"))
    recs = [
        {
            "name": f"m{i}",
            "start": 1000,
            "qlen": 1000,
            "tags": {
                "MA": "1000;nuc+QQQ:20-120,200-120,400-120,600-120,820-120",
                "AQ": array.array("B", [200] * 15),
            },
        }
        for i in range(6)
    ]
    bam_path = _make_bam(tmp_path / "src.bam", recs)
    st = BrowserState(None, reference_only=True)
    st.add_dataset("src", bam_path, label="src")
    st.datasets["src"].cluster_fit_id = "fit_1"
    st.datasets["src"].cluster_assignments = {f"m{i}": (i % 2) for i in range(6)}
    st.datasets["src"].cluster_peak_regions = [{"start": 1100, "end": 1900}]

    pop = pop_out_clusters_for_request(
        st,
        {
            "sources": [{
                "dataset_id": "src",
                "cluster_ids": [0],
                "mode": "follow",
                "membership": "current",
                "origin": {"chrom": "chrT", "start": 1000, "end": 2000},
                "read_ids": ["m0", "m2", "m4"],
            }]
        },
    )
    pop_id = pop["datasets"][0]["id"]
    rec_before = get_pool_record(st, pop_id)
    bam_before = st.datasets[pop_id].paths[0]
    inode_before = os.stat(bam_before).st_ino

    exported = build_session_export_for_request(
        st, SessionExportRequest(viewport={"chrom": "chrT", "start": 1000, "end": 2000})
    )["session"]
    imp = import_session_for_request(st, SessionImportRequest(session=exported))
    assert imp["success"] and imp["results"]["datasets_loaded"] == 2

    rec_after = get_pool_record(st, pop_id)
    bam_after = st.datasets[pop_id].paths[0]
    assert rec_after.artifact_key == rec_before.artifact_key
    assert bam_after == bam_before
    # Exact same on-disk BAM file inode proves it was reused without deletion/rebuild!
    assert os.stat(bam_after).st_ino == inode_before


# ---------------------------------------------------------------------------
# Edge-case & SV summary parity regression tests


def test_scalar_aq_and_empty_ns_nl_and_oversized_ma_coords(tmp_path):
    from services.bam_tags import (
        footprint_call_check,
        footprint_call_count,
        footprint_call_summary,
        record_passes_call_rule,
    )
    from services.compact_read_loader import build_compact_reads_from_bam

    # 1. Scalar AQ:i:17 on middle read must not truncate compact load.
    recs = [
        {"name": "g1", "start": 1000, "qlen": 100, "tags": {"MA": "100;nuc+Q:2-30", "AQ": array.array("B", [200])}},
        {"name": "scalar_aq", "start": 1000, "qlen": 100, "tags": {"MA": "100;nuc+Q:2-30", "AQ": 17}},
        {"name": "g2", "start": 1000, "qlen": 100, "tags": {"MA": "100;nuc+Q:2-30", "AQ": array.array("B", [200])}},
    ]
    bam_path = _make_bam(tmp_path / "scalar_aq.bam", recs)
    out = build_compact_reads_from_bam(
        bam_path, "chrT", 900, 1200, spanning_only=False, include_layers=False, min_footprints=0, hide_terminal_gaps=False
    )
    assert [r["id"] for r in out] == ["g1", "scalar_aq", "g2"]

    # 2. Empty ns/nl arrays with non-empty as/al must keep count == 0 (never fall through to as/al complement).
    hdr = pysam.AlignmentHeader.from_dict({"HD": {"SO": "coordinate"}, "SQ": [{"SN": "chrT", "LN": 10000}]})
    seg = pysam.AlignedSegment(hdr)
    seg.query_name = "empty_ns"
    seg.reference_id = 0
    seg.reference_start = 1000
    seg.cigarstring = "100M"
    seg.query_sequence = "A" * 100
    seg.flag = 0
    seg.set_tag("ns", array.array("I", []))
    seg.set_tag("nl", array.array("I", []))
    seg.set_tag("as", array.array("I", [10]))
    seg.set_tag("al", array.array("I", [10]))
    assert footprint_call_count(seg) == 0
    assert footprint_call_summary(seg) == (True, 0)
    assert footprint_call_check(seg, 1) == (True, True)
    assert record_passes_call_rule(seg, hide_uncalled=True, min_footprints=1) is False
    assert record_passes_call_rule(seg, hide_uncalled=True, min_footprints=0) is True

    # 3. Oversized MA coordinates (> int64 / int64+len wrap) must not truncate loads or miscount.
    big_ma = "100;nuc+:" + ",".join(["2-1"] * 63 + ["18446744073709551616-5"])
    recs_big = [
        {"name": "b1", "start": 1000, "qlen": 100, "tags": {"MA": "100;nuc+:2-30"}},
        {"name": "b_huge", "start": 1000, "qlen": 100, "tags": {"MA": big_ma}},
        {"name": "b2", "start": 1000, "qlen": 100, "tags": {"MA": "100;nuc+:2-30"}},
    ]
    bam_big = _make_bam(tmp_path / "big_coords.bam", recs_big)
    out_big = build_compact_reads_from_bam(
        bam_big, "chrT", 900, 1200, spanning_only=False, include_layers=False, min_footprints=0, hide_terminal_gaps=False
    )
    assert [r["id"] for r in out_big] == ["b1", "b_huge", "b2"]

    seg_rev = pysam.AlignedSegment(hdr)
    seg_rev.query_name = "rev_huge"
    seg_rev.reference_id = 0
    seg_rev.reference_start = 1000
    seg_rev.cigarstring = "50M1D50M"
    seg_rev.query_sequence = "A" * 100
    seg_rev.flag = 16
    # Ma tag is always molecular: on reverse strand, 9223372036854775807-150 flips to negative
    # (before first=0 without leading clip), so exact Python arithmetic counts all 6 calls.
    seg_rev.set_tag("Ma", "100;nuc+:2-5,10-5,20-5,30-5,40-5,9223372036854775807-150")
    assert footprint_call_summary(seg_rev) == (True, 6)
    assert footprint_call_check(seg_rev, 6) == (True, False)


def test_warm_pool_atomic_shutdown_backpressure_and_cancel_file_cleanup(tmp_path):
    import threading
    from services import parallel_reads as pr

    class _FakePool:
        def __init__(self, cdir):
            self._jobs_lock = threading.Lock()
            self.active_jobs = {}
            self.cancel_files = set()
            self.closed = False
            self.broken = False
            self.shutdown_calls = 0
            self.cancel_dir = str(cdir)

        def shutdown(self):
            self.closed = True
            self.shutdown_calls += 1

        def release_cancel_file(self, path):
            with self._jobs_lock:
                self.cancel_files.discard(path)
            try:
                os.unlink(path)
            except OSError:
                pass

    p1 = _FakePool(tmp_path)
    p2 = _FakePool(tmp_path)
    orig_pool = pr._warm_pool
    try:
        # Active job on p1 must prevent _shutdown_if_idle(p1) from shutting p1 down.
        pr._warm_pool = p1
        p1.active_jobs[1] = object()
        pr._shutdown_if_idle(p1)
        assert not p1.closed and pr._warm_pool is p1

        # Broken p1 after replacement p2 became _warm_pool must shut down only p1, not p2.
        pr._warm_pool = p2
        pr._shutdown_broken_pool(p1)
        assert p1.closed and p1.broken and not p2.closed and pr._warm_pool is p2

        # Cancel sentinel file cleanup removes file and set entry cleanly.
        cpath = str(tmp_path / "c_99")
        with open(cpath, "wb"):
            pass
        p2.cancel_files.add(cpath)
        p2.release_cancel_file(cpath)
        assert not os.path.exists(cpath) and cpath not in p2.cancel_files
    finally:
        pr._warm_pool = orig_pool


def test_encode_blocks_parallel_stops_on_cancel(monkeypatch):
    import threading
    from services import packed_reads as pr
    from services.background_work import Cancelled, cancel_scope

    reads = [{"id": f"r{i}", "reference_start": i, "reference_end": i + 100} for i in range(pr.PackedReads.block_size * 24)]
    orig_compress = pr.zlib.compress
    flag = threading.Event()
    calls = 0

    def slow_compress(data, level=1):
        nonlocal calls
        calls += 1
        time.sleep(0.005)
        return orig_compress(data, level)

    real_cp = pr.checkpoint
    cp_count = [0]

    def trip_cp():
        cp_count[0] += 1
        if cp_count[0] >= 5:
            flag.set()
        real_cp()

    monkeypatch.setattr(pr.zlib, "compress", slow_compress)
    monkeypatch.setattr(pr, "checkpoint", trip_cp)
    with cancel_scope(flag):
        with pytest.raises(Cancelled):
            pr._encode_blocks_parallel(reads, pr.PackedReads.block_size)
    # Bounded in-flight window ensures far fewer than all 24 * 16 = 384 chunks were compressed.
    assert calls < 24 * 16


def test_sv_summary_pure_single_block_aligned_blocks_matches_slow_path():
    from services.sv_events import sv_summary_for_reads

    reads = []
    # 500 normal single-block reads with 1-element sv_segments (like real compact_read_loader output)
    for i in range(500):
        rs = 1000 + (i % 50)
        re_ = 3000 - (i % 50)
        reads.append({
            "id": f"pure_{i}",
            "reference_start": rs,
            "reference_end": re_,
            "aligned_blocks": [[rs, re_]],
            "sv_segments": [{"chrom": "chrT", "pos": rs, "cigar_ref_len": re_ - rs, "strand": "+", "mapq": 60}],
        })
    # 15 deletion carriers with split aligned_blocks + sv events
    for i in range(15):
        reads.append({
            "id": f"del_{i}",
            "reference_start": 1000,
            "reference_end": 3000,
            "aligned_blocks": [[1000, 1800], [1920, 3000]],
            "sv": [{"t": "D", "ref": 1800, "len": 120}],
            "sv_segments": [{"chrom": "chrT", "pos": 1000, "cigar_ref_len": 2000, "strand": "+", "mapq": 60}],
        })
    # 10 insertion carriers with single aligned_block + sv event
    for i in range(10):
        reads.append({
            "id": f"ins_{i}",
            "reference_start": 1000,
            "reference_end": 3000,
            "aligned_blocks": [[1000, 3000]],
            "sv": [{"t": "I", "ref": 2200, "len": 150}],
            "sv_segments": [{"chrom": "chrT", "pos": 1000, "cigar_ref_len": 2000, "strand": "+", "mapq": 60}],
        })
    # Multi-row molecule (2 rows sharing QNAME) + single-block read whose block is narrower than [rs, re]
    reads.append({
        "id": "multi_mol",
        "reference_start": 1000,
        "reference_end": 1800,
        "aligned_blocks": [[1000, 1800]],
        "sv_segments": [{"chrom": "chrT", "pos": 1000, "cigar_ref_len": 800, "strand": "+", "mapq": 60, "q_start": 0, "q_end": 800, "query_length": 1800}],
    })
    reads.append({
        "id": "multi_mol",
        "reference_start": 1920,
        "reference_end": 3000,
        "aligned_blocks": [[1920, 3000]],
        "sv_segments": [{"chrom": "chrT", "pos": 1920, "cigar_ref_len": 1080, "strand": "+", "mapq": 60, "q_start": 800, "q_end": 1800, "query_length": 1800}],
    })
    reads.append({
        "id": "narrow_block",
        "reference_start": 1000,
        "reference_end": 3000,
        "aligned_blocks": [[1500, 2100]],
        "sv_segments": [{"chrom": "chrT", "pos": 1000, "cigar_ref_len": 2000, "strand": "+", "mapq": 60}],
    })

    fast_res = sv_summary_for_reads(reads, 1000, 3000, 50, chrom="chrT", fast=True)
    slow_res = sv_summary_for_reads(reads, 1000, 3000, 50, chrom="chrT", fast=False)
    assert fast_res == slow_res
    assert len(fast_res["clusters"]) == 2
    assert fast_res["clusters"][0]["informative"] > 500


def test_compact_all_estimates_depth_off_event_loop(client, tmp_path, monkeypatch):
    """HIGH-3 regression: get_reads_compact_all must never call estimate_dataset_reads on the asyncio loop thread."""
    import asyncio
    import threading
    import server as srv
    from services import read_sampling

    bam_path = _make_bam(
        tmp_path / "loop_check.bam",
        [{"name": "m1", "start": 1000, "qlen": 500, "tags": {"MA": "500;nuc+:20-100,200-100"}}],
    )
    add_resp = client.post("/api/datasets/add", json={"path": bam_path, "label": "loop_check"})
    assert add_resp.status_code == 200 and add_resp.json()["success"]
    ds_id = add_resp.json()["dataset"]["id"]
    monkeypatch.setitem(srv.state.performance, "decode_workers", 4)

    loop_thread_ids = set()
    est_thread_ids = []
    orig_est = read_sampling.estimate_dataset_reads

    def spy_est(*args, **kwargs):
        # Must NOT have a running asyncio loop on this thread!
        try:
            asyncio.get_running_loop()
            loop_thread_ids.add(threading.get_ident())
        except RuntimeError:
            pass
        est_thread_ids.append(threading.get_ident())
        return orig_est(*args, **kwargs)

    monkeypatch.setattr(read_sampling, "estimate_dataset_reads", spy_est)
    try:
        resp = client.get(
            "/api/reads/compact_all",
            params={"chrom": "chrT", "start": 1000, "end": 1500, "dataset_ids": ds_id, "min_footprints": 0},
        )
        assert resp.status_code == 200
        assert est_thread_ids, "expected depth estimation to run when decode_workers > 1"
        assert not loop_thread_ids, "estimate_dataset_reads ran synchronously on the asyncio event loop!"
    finally:
        client.delete(f"/api/datasets/{ds_id}")
        srv.state.clear_cache()


# ---------------------------------------------------------------------------
# Unit 8 regression tests (partitioned signal windows, columnar/exact-view
# projection, fast MD mismatch parsing, amplicon first-paint bailout,
# SV event-hit separation, and early min_footprints parity)


def test_partitioned_signal_window_merge_matches_single_pass(tmp_path, monkeypatch):
    from services import bam_handles, signal_windows
    from services.parallel_reads import parallel_bam_reads
    from services.signal_counts import signal_counts
    from state.browser_state import BrowserState

    recs = []
    for i in range(40):
        tags = {}
        if i % 4 == 0:
            # Uncalled read (no MA/ns/as) to exercise uncalled_extents ordering too.
            tags = {}
        elif i % 4 == 1:
            tags = {"MA": "400;nuc+:10-80,150-80"}
        else:
            tags = {"MA": "400;nuc+:10-40,70-40,130-40,190-40,250-40,310-40"}
        recs.append({"name": f"sw_{i:03d}", "start": 1000 + i * 5, "qlen": 400, "tags": tags})
    bam_path = _make_bam(tmp_path / "sw_part.bam", recs)

    st = BrowserState(None, reference_only=True)
    st.add_dataset("ds_sw", bam_path, label="sw")
    signal_windows._windows.clear()
    signal_windows._sources.clear()
    expected = signal_counts(st, "ds_sw", "chrT", 950, 1700, min_footprints=5, extents_cap=100)

    # Clear caches, run parallel_bam_reads (2 workers), then forbid BAM opens to prove merged window serves.
    st._signal_counts_cache.clear()
    signal_windows._windows.clear()
    signal_windows._sources.clear()
    opts = dict(spanning_only=False, include_layers=True, min_footprints=5, hide_terminal_gaps=False)
    rows = parallel_bam_reads(bam_path, "chrT", 950, 1700, opts, 2)
    assert len(rows) == 20
    assert signal_windows.find_signal_window(bam_path, "chrT", 950, 1700) is not None

    monkeypatch.setattr(bam_handles, "get_bam_handle", lambda *a, **kw: pytest.fail("signal_counts reopened BAM"))
    monkeypatch.setattr(bam_handles, "transient_bam_handle", lambda *a, **kw: pytest.fail("signal_counts reopened BAM"))
    got = signal_counts(st, "ds_sw", "chrT", 950, 1700, min_footprints=5, extents_cap=100)
    assert got == expected

    # Incomplete partition set must never merge or publish.
    w0 = signal_windows.SignalWindow(bam_path, "chrT", 950, 1700, partition=(0, 2))
    w0.finish()
    assert signal_windows.SignalWindow.merge_partitions([w0]) is None


def test_preserve_columns_and_exact_view_passthrough_parity():
    import numpy as np
    from services.read_columns import IntColumn, has_columns, plain, read_only, wrap
    from services.working_sets import (
        _exact_view_passthrough_read,
        project_broad_read_to_viewport,
    )

    deam = [[50 + i * 20, i % 2] for i in range(25)]
    methyl = [e[0] for e in deam]
    nuc_ivs = [[100 + i * 30, 120 + i * 30, 20] for i in range(20)]
    msp_ivs = [[120 + i * 30, 130 + i * 30, 10] for i in range(18)]
    raw = {
        "id": "r_col",
        "reference_start": 1050,
        "reference_end": 1850,
        "intervals": wrap(read_only(np.asarray(nuc_ivs, dtype=np.int64))),
        "deam": wrap(read_only(np.asarray(deam, dtype=np.int64))),
        "methyl": wrap(read_only(np.asarray(methyl, dtype=np.int64))),
        "fire": wrap(read_only(np.asarray([[120 + i * 30, 130 + i * 30, 128] for i in range(18)], dtype=np.int64))),
        "layers": {
            "nuc": {"intervals": wrap(read_only(np.asarray(nuc_ivs, dtype=np.int64))), "qualities": [[200] * 20], "quality_names": ["nq"]},
            "msp": {"intervals": wrap(read_only(np.asarray(msp_ivs, dtype=np.int64))), "qualities": None, "quality_names": []},
            "tf": {"intervals": [[200, 240, 40]], "qualities": [[180]], "quality_names": ["tq"]},
        },
        "_fiberbrowser_terminal_gaps": [],
    }
    lk = ("fire", "msp", "nuc", "tf")
    # 1. Zero-copy preserve_columns vs plain lists at offset 0 and shifted offset.
    for off, width in ((0, 1000), (120, 600)):
        p_plain, sp_plain = project_broad_read_to_viewport(
            raw, viewport_offset=off, region_width=width, include_methylation=True,
            layer_key=lk, include_layer_qualities=True, index_intervals=False, preserve_columns=False,
        )
        p_col, sp_col = project_broad_read_to_viewport(
            raw, viewport_offset=off, region_width=width, include_methylation=True,
            layer_key=lk, include_layer_qualities=True, index_intervals=False, preserve_columns=True,
        )
        assert sp_col == sp_plain
        assert not has_columns(p_plain)
        assert type(p_col["intervals"]) is IntColumn
        assert type(p_col["deam"]) is IntColumn
        assert type(p_col["methyl"]) is IntColumn
        assert type(p_col["layers"]["nuc"]["intervals"]) is IntColumn
        if off == 0:
            # Zero-copy identity on contained exact-offset IntColumns.
            assert p_col["intervals"] is raw["intervals"]
            assert p_col["deam"] is raw["deam"]
            assert p_col["methyl"] is raw["methyl"]
            assert p_col["layers"]["nuc"]["intervals"] is raw["layers"]["nuc"]["intervals"]
        p_plain_norm = {**p_plain, "intervals": [list(x) for x in p_plain["intervals"]]}
        assert plain(p_col) == p_plain_norm

    # 2. Exact-view passthrough matches project_broad_read_to_viewport field-for-field.
    fast_r = _exact_view_passthrough_read(raw, 1000, 2000)
    assert fast_r is not None
    assert "_fiberbrowser_terminal_gaps" not in fast_r
    assert "qualities" not in fast_r["layers"]["msp"]
    ref_r, ref_span = project_broad_read_to_viewport(
        raw, viewport_offset=0, region_width=1000, include_methylation=True,
        layer_key=lk, include_layer_qualities=True, index_intervals=False, preserve_columns=False,
    )
    assert ref_span is False
    assert list(fast_r.keys()) == list(ref_r.keys())
    for k in ref_r:
        if k == "intervals":
            assert plain(fast_r[k]) == [list(x) for x in ref_r[k]]
        else:
            assert plain(fast_r[k]) == ref_r[k]
    # Boundary-touching read must decline passthrough (returns None).
    boundary = {**raw, "reference_start": 1000}
    assert _exact_view_passthrough_read(boundary, 1000, 2000) is None


def test_fast_daf_mismatches_from_md_matches_pysam_with_deletions_and_malformed():
    from services.bam_tags import _daf_mismatches_from_md

    hdr = pysam.AlignmentHeader.from_dict({"HD": {"SO": "coordinate"}, "SQ": [{"SN": "chrT", "LN": 5000}]})
    seg = pysam.AlignedSegment(hdr)
    seg.query_name = "md_del"
    seg.reference_id = 0
    seg.reference_start = 100
    # 5M 2D 5M 1I 5M -> query=16, md_len=17 (ref 100..104, del 105..106, ref 107..116)
    seg.cigarstring = "5M2D5M1I5M"
    # Mismatches: pos 2 (ref 102) C->T (flavor 1), pos 9 (md=9 -> ref 109, q=7) G->A (flavor 0), pos 15 (md=15 -> ref 115, q=14) c->t (flavor 1)
    seq = list("A" * 16)
    seq[2] = "T"
    seq[7] = "A"
    seq[14] = "t"
    seg.query_sequence = "".join(seq)
    seg.set_tag("MD", "2C2^AT2G5c1")
    got = _daf_mismatches_from_md(seg, 100, 120)
    assert got == [[2, 1], [9, 0], [15, 1]]
    # Sub-window clipping
    assert _daf_mismatches_from_md(seg, 105, 114) == [[4, 0]]
    # Malformed MD (extra char / bad deletion / wrong length) returns None cleanly
    seg.set_tag("MD", "2C2^AT2G5c1!")
    assert _daf_mismatches_from_md(seg, 100, 120) is None
    seg.set_tag("MD", "2C2^A2G5c1")
    assert _daf_mismatches_from_md(seg, 100, 120) is None


def test_first_paint_alignment_extents_bails_early_on_near_spanning_amplicon_ties(tmp_path):
    from types import SimpleNamespace
    from services.first_paint import alignment_extents

    # 30 amplicon reads covering 90% of [1000, 2000) -> bound == 900 (>= 85% of 1000).
    recs = [{"name": f"amp_{i:03d}", "start": 1050, "qlen": 900, "tags": {}} for i in range(30)]
    bam_path = _make_bam(tmp_path / "amplicon_ties.bam", recs)
    ds = SimpleNamespace(id="ds_amp", data_type="bam", paths=[bam_path])
    st = SimpleNamespace(performance={"bam_threads": 1}, chrom_map={})
    # With max_spanning=10 and max_reads=5, >10 exact ties at bound=900 with 0 reads >900 bails out early (None).
    assert alignment_extents(st, ds, "chrT", 1000, 2000, max_spanning=10, max_reads=5) is None
    # With diverse bounds (no single bound exceeds max_spanning), extents are returned in full.
    div_recs = [{"name": f"div_{i:03d}", "start": 1000 + i * 10, "qlen": 500 + i * 5, "tags": {}} for i in range(30)]
    div_bam = _make_bam(tmp_path / "diverse_bounds.bam", div_recs)
    ds_div = SimpleNamespace(id="ds_div", data_type="bam", paths=[div_bam])
    ext = alignment_extents(st, ds_div, "chrT", 1000, 2000, max_spanning=10, max_reads=5)
    assert ext is not None and len(ext) == 30


def test_sv_summary_nonpure_event_hit_separation_matches_slow_path():
    from services.sv_events import sv_summary_for_reads

    reads = []
    # Mix of pure reads, soft-clip-only reads, single-block insertion carriers, and multi-block deletion carriers
    # at multiple distinct loci so non-pure reads span distant clusters as reference-informative.
    for i in range(120):
        reads.append({
            "id": f"clip_{i}",
            "reference_start": 1000,
            "reference_end": 5000,
            "aligned_blocks": [[1000, 5000]],
            "sv": [{"t": "S", "ref": 1000, "len": 21, "side": "L"}, {"t": "S", "ref": 5000, "len": 21, "side": "R"}],
            "sv_segments": [{"chrom": "chrT", "pos": 1000, "cigar_ref_len": 4000, "strand": "+", "mapq": 60}],
        })
    for i in range(12):
        reads.append({
            "id": f"del_a_{i}",
            "reference_start": 1000,
            "reference_end": 5000,
            "aligned_blocks": [[1000, 1800], [1920, 5000]],
            "sv": [{"t": "D", "ref": 1800, "len": 120}, {"t": "S", "ref": 1000, "len": 21, "side": "L"}],
            "sv_segments": [{"chrom": "chrT", "pos": 1000, "cigar_ref_len": 4000, "strand": "+", "mapq": 60}],
        })
    for i in range(10):
        reads.append({
            "id": f"ins_b_{i}",
            "reference_start": 1000,
            "reference_end": 5000,
            "aligned_blocks": [[1000, 5000]],
            "sv": [{"t": "I", "ref": 3200, "len": 140}, {"t": "S", "ref": 5000, "len": 60, "side": "R"}],
            "sv_segments": [{"chrom": "chrT", "pos": 1000, "cigar_ref_len": 4000, "strand": "+", "mapq": 60}],
        })
    for i in range(8):
        reads.append({
            "id": f"del_c_{i}",
            "reference_start": 1000,
            "reference_end": 5000,
            "aligned_blocks": [[1000, 4100], [4200, 5000]],
            "sv": [{"t": "D", "ref": 4100, "len": 100}],
            "sv_segments": [{"chrom": "chrT", "pos": 1000, "cigar_ref_len": 4000, "strand": "+", "mapq": 60}],
        })
    # Putative deletion-clip read at cluster A's right breakpoint
    reads.append({
        "id": "putative_del_clip",
        "reference_start": 1000,
        "reference_end": 1802,
        "aligned_blocks": [[1000, 1802]],
        "sv": [{"t": "S", "ref": 1802, "len": 40, "side": "R"}],
        "sv_segments": [{"chrom": "chrT", "pos": 1000, "cigar_ref_len": 802, "strand": "+", "mapq": 60}],
    })
    fast_res = sv_summary_for_reads(reads, 1000, 5000, 50, chrom="chrT", fast=True)
    slow_res = sv_summary_for_reads(reads, 1000, 5000, 50, chrom="chrT", fast=False)
    assert fast_res == slow_res
    assert len(fast_res["clusters"]) == 3


def test_early_min_footprints_preserves_wholly_accessible_tf_only_ma_reads(tmp_path):
    from services.compact_read_loader import build_compact_reads_from_bam

    recs = [
        # 2 nuc calls -> must be dropped at min_footprints=5
        {"name": "few_nuc", "start": 1000, "qlen": 500, "tags": {"MA": "500;nuc+:10-80,150-80"}},
        # 6 nuc calls -> kept at min_footprints=5
        {"name": "enough_nuc", "start": 1000, "qlen": 500, "tags": {"MA": "500;nuc+:10-30,60-30,110-30,160-30,210-30,260-30"}},
        # Wholly accessible (msp covers 1-500 -> 0 complement footprints) with 6 TF calls -> kept by MA-only path!
        {"name": "tf_only_accessible", "start": 1000, "qlen": 500,
         "tags": {"MA": "500;msp.:1-500;tf.:10-20,60-20,110-20,160-20,210-20,260-20"}},
    ]
    bam_path = _make_bam(tmp_path / "early_min_fp.bam", recs)
    with_early = build_compact_reads_from_bam(
        bam_path, "chrT", 900, 1600, spanning_only=False, include_layers=True,
        requested_layers=("nuc", "msp", "tf"), min_footprints=5, hide_terminal_gaps=False,
    )
    without_early = build_compact_reads_from_bam(
        bam_path, "chrT", 900, 1600, spanning_only=False, include_layers=True,
        requested_layers=("nuc", "msp", "tf"), min_footprints=5, hide_terminal_gaps=False,
        terminal_gap_rejected_out=set(),
    )
    assert [r["id"] for r in with_early] == ["enough_nuc", "tf_only_accessible"]
    assert with_early == without_early


# ---------------------------------------------------------------------------
# Unit 9 regression tests (IntColumn scan/quant/nuc-dup vectorization,
# include_layer_qualities=False exact-view passthrough, WorkingSet SV memo
# sharing, and deferred ByteCache background compaction)


def test_nuc_layer_duplicates_primary_intcolumn_parity():
    import numpy as np
    from services.read_columns import read_only, wrap
    from services.read_metrics import nuc_layer_duplicates_primary

    prim_list = [[10, 50, 40], [50, 70, -20], [70, 180, 110], [180, 200, -20], [200, 340, 140]]
    nuc_match = [[10, 50, 40], [70, 180, 110], [200, 340, 140]]
    nuc_diff = [[10, 50, 40], [70, 180, 110], [200, 339, 139]]
    prim_col = wrap(read_only(np.asarray(prim_list, dtype=np.int64)))
    nuc_match_col = wrap(read_only(np.asarray(nuc_match, dtype=np.int64)))
    nuc_diff_col = wrap(read_only(np.asarray(nuc_diff, dtype=np.int64)))

    for p, n, expected in (
        (prim_list, nuc_match, True),
        (prim_list, nuc_diff, False),
        (prim_col, nuc_match_col, True),
        (prim_col, nuc_diff_col, False),
        (prim_col, nuc_match, True),
        (prim_col, nuc_diff, False),
        (prim_list, nuc_match_col, True),
        (prim_list, nuc_diff_col, False),
    ):
        row = {"id": "r", "intervals": p, "layers": {"nuc": {"intervals": n}}}
        assert nuc_layer_duplicates_primary(row) is expected
        if p is prim_col or n is nuc_match_col or n is nuc_diff_col:
            # Columnar reads must not be mutated in place (safe for background compaction).
            assert "_fiberbrowser_nuc_duplicates_primary" not in row


def test_exact_view_passthrough_without_layer_qualities_parity():
    import numpy as np
    from services.read_columns import plain, read_only, wrap
    from services.working_sets import _exact_view_passthrough_read, project_broad_read_to_viewport

    prim = [[100, 220, 120], [220, 260, -40], [260, 400, 140]]
    nuc = [[100, 220, 120], [260, 400, 140]]
    msp = [[220, 260, 40]]
    tf = [[420, 455, 35]]
    base = {
        "id": "r_ilq",
        "reference_start": 1050,
        "reference_end": 1850,
        "intervals": wrap(read_only(np.asarray(prim, dtype=np.int64))),
        "qualities": [220, 210],
        "layers": {
            "nuc": {"intervals": wrap(read_only(np.asarray(nuc, dtype=np.int64))), "qualities": [[220, 210]], "quality_names": ["nq"]},
            "msp": {"intervals": wrap(read_only(np.asarray(msp, dtype=np.int64))), "qualities": [[190]], "quality_names": ["aq"]},
            "tf": {"intervals": tf, "qualities": [[180]], "quality_names": ["tq"]},
        },
        "_fiberbrowser_terminal_gaps": [],
    }
    lk = ("fire", "msp", "nuc", "tf")
    fast_r = _exact_view_passthrough_read(base, 1000, 2000, include_layer_qualities=False)
    ref_r, ref_span = project_broad_read_to_viewport(
        base, viewport_offset=0, region_width=1000, include_methylation=True,
        layer_key=lk, include_layer_qualities=False, index_intervals=False, preserve_columns=False,
    )
    assert fast_r is not None and ref_span is False
    assert fast_r.get("derived_layers") == ["nuc"]
    assert "nuc" not in fast_r["layers"]
    assert "qualities" not in fast_r["layers"]["msp"]
    assert "quality_names" not in fast_r["layers"]["tf"]
    assert list(fast_r.keys()) == list(ref_r.keys())
    for k in ref_r:
        if k == "intervals":
            assert plain(fast_r[k]) == [list(x) for x in ref_r[k]]
        else:
            assert plain(fast_r[k]) == ref_r[k]

    # Nuc-only layer: "layers" omitted completely and only "derived_layers": ["nuc"] kept.
    nuc_only = {**base, "layers": {"nuc": base["layers"]["nuc"]}}
    fast_nuc = _exact_view_passthrough_read(nuc_only, 1000, 2000, include_layer_qualities=False)
    ref_nuc, _ = project_broad_read_to_viewport(
        nuc_only, viewport_offset=0, region_width=1000, include_methylation=True,
        layer_key=("nuc",), include_layer_qualities=False, index_intervals=False, preserve_columns=False,
    )
    assert fast_nuc is not None
    assert "layers" not in fast_nuc and fast_nuc["derived_layers"] == ["nuc"]
    assert list(fast_nuc.keys()) == list(ref_nuc.keys())

    # Non-duplicating nuc falls back (returns None) cleanly.
    diff_nuc = {**base, "layers": {**base["layers"], "nuc": {"intervals": [[100, 210, 110]], "qualities": [[200]]}}}
    assert _exact_view_passthrough_read(diff_nuc, 1000, 2000, include_layer_qualities=False) is None


def test_compute_scan_counts_intcolumn_parity_all_sources():
    import numpy as np
    from services.peak_scanning import compute_scan_counts
    from services.read_columns import read_only, wrap

    plain_reads = [
        {
            "id": "r1",
            "intervals": [[100, 140, 40], [140, 220, -80], [220, 360, 140], [360, 410, 50]],
            "fire": [[140, 220, 128]],
            "methyl_m6a": [110, 155, 250, 390],
            "methyl_m5c": [120, 300],
            "deam": [[105, 1], [160, 0], [375, 1]],
            "layers": {
                "msp": {"intervals": [[140, 220, 80]]},
                "tf": {"intervals": [[100, 140, 40], [360, 410, 50]]},
            },
        },
        {
            "id": "r2",
            "intervals": [[50, 90, 40], [90, 170, 80], [170, 320, 150]],
            "fire": [[160, 200, 90]],
            "methyl_m6a": [60, 120, 200],
            "methyl_m5c": [80],
            "deam": [[70, 0], [210, 1]],
            "layers": {
                "tf": {"intervals": [[50, 90, 40]]},
            },
        },
    ]

    def to_col(row):
        out = {
            "id": row["id"],
            "intervals": wrap(read_only(np.asarray(row["intervals"], dtype=np.int64))),
            "fire": wrap(read_only(np.asarray(row["fire"], dtype=np.int64))),
            "methyl_m6a": wrap(read_only(np.asarray(row["methyl_m6a"], dtype=np.int64))),
            "methyl_m5c": wrap(read_only(np.asarray(row["methyl_m5c"], dtype=np.int64))),
            "deam": wrap(read_only(np.asarray(row["deam"], dtype=np.int64))),
            "layers": {
                k: {"intervals": wrap(read_only(np.asarray(v["intervals"], dtype=np.int64)))}
                for k, v in row["layers"].items()
            },
        }
        return out

    col_reads = [to_col(r) for r in plain_reads]
    mixed_reads = [plain_reads[0], col_reads[1]]
    for src in ("accessibility", "tf_density", "fire", "msp", "layer:tf", "m6a", "m5c", "deam"):
        for off in (0, 75):
            ref_n, ref_t = compute_scan_counts(plain_reads, src, 400, coordinate_offset=off)
            col_n, col_t = compute_scan_counts(col_reads, src, 400, coordinate_offset=off)
            mix_n, mix_t = compute_scan_counts(mixed_reads, src, 400, coordinate_offset=off)
            assert np.array_equal(col_n, ref_n), f"numerator mismatch for {src} off={off}"
            assert np.array_equal(col_t, ref_t), f"total mismatch for {src} off={off}"
            assert np.array_equal(mix_n, ref_n), f"mixed numerator mismatch for {src} off={off}"
            assert np.array_equal(mix_t, ref_t), f"mixed total mismatch for {src} off={off}"


def test_window_quant_intcolumn_parity():
    import numpy as np
    from services.read_columns import read_only, wrap
    from services.window_quant import ALL_FOOTPRINTS, engine_read, layer_channel_read, read_point_channels

    plain_read = {
        "id": "q1",
        "intervals": [[10, 60, 50], [60, 100, -40], [100, 240, 140]],
        "fire": [[60, 100, 128]],
        "methyl": [15, 75, 180],
        "methyl_m6a": [15, 75, 180],
        "methyl_m5c": [40, 120],
        "deam": [[20, 1], [150, 0]],
        "layers": {
            "nuc": {"intervals": [[100, 240, 140]]},
            "tf": {"intervals": [[10, 60, 50]]},
            "msp": {"intervals": [[60, 100, 40]]},
        },
    }
    col_read = {
        "id": "q1",
        "intervals": wrap(read_only(np.asarray(plain_read["intervals"], dtype=np.int64))),
        "fire": wrap(read_only(np.asarray(plain_read["fire"], dtype=np.int64))),
        "methyl": wrap(read_only(np.asarray(plain_read["methyl"], dtype=np.int64))),
        "methyl_m6a": wrap(read_only(np.asarray(plain_read["methyl_m6a"], dtype=np.int64))),
        "methyl_m5c": wrap(read_only(np.asarray(plain_read["methyl_m5c"], dtype=np.int64))),
        "deam": wrap(read_only(np.asarray(plain_read["deam"], dtype=np.int64))),
        "layers": {
            k: {"intervals": wrap(read_only(np.asarray(v["intervals"], dtype=np.int64)))}
            for k, v in plain_read["layers"].items()
        },
    }
    assert read_point_channels(col_read) == read_point_channels(plain_read)
    assert layer_channel_read(col_read) == layer_channel_read(plain_read)
    for src in (ALL_FOOTPRINTS, "nuc", "tf", "fire", "m6a"):
        assert engine_read(col_read, 1000, src) == engine_read(plain_read, 1000, src)


def test_deferred_bytecache_compaction_and_sv_summary_memo():
    import copy
    import time as _time
    from types import SimpleNamespace
    from models.domain import WorkingSet
    from services.byte_cache import ByteCache
    from services.packed_reads import PackedReads, bounded_read_analysis
    from services.working_sets import (
        _store_broad_cache_entry,
        _store_working_set,
        compact_stale_cache_entries,
    )

    # 1. WorkingSet._sv_summary_memo is initialized as an OrderedDict in __init__ and shared across copy.copy.
    from collections import OrderedDict
    from services.working_sets import _own_reads
    ws = WorkingSet([], 0, 0, "chrT", 0, 1000)
    assert isinstance(ws._sv_summary_memo, OrderedDict)
    ws_copy = copy.copy(ws)
    ws._sv_summary_memo["k"] = {"clusters": []}
    ws._sv_summary_memo.move_to_end("k")
    assert ws_copy._sv_summary_memo["k"] == {"clusters": []}
    ws_owned = _own_reads(ws)
    assert isinstance(ws_owned._sv_summary_memo, OrderedDict)
    assert ws_owned._sv_summary_memo is not ws._sv_summary_memo

    # 2. ByteCache.replace_in_place preserves LRU order and verifies identity.
    bc = ByteCache(10 * 1024 * 1024)
    obj1 = [1, 2, 3]
    obj2 = [4, 5, 6]
    bc["k1"] = (obj1, 1.0)
    bc["k2"] = (obj2, 2.0)
    assert bc.replace_in_place("k1", (["wrong"], 1.0), expected=[]) is False
    assert bc.replace_in_place("k1", (["shrunk"], 1.0), expected=obj1) is True
    assert list(bc.keys()) == ["k1", "k2"]
    assert bc["k1"][0] == ["shrunk"]

    # 3. Deferred packing keeps the hot entry raw on high-budget caches, compacts stale
    #    entries asynchronously into PackedReads, and stays synchronous in bounded_read_analysis / low mode.
    big_a = [{"id": f"a{i}", "intervals": [[10, 50, 40]]} for i in range(4200)]
    big_b = [{"id": f"b{i}", "intervals": [[10, 50, 40]]} for i in range(4200)]
    st = SimpleNamespace(
        performance={"effective": "high"},
        _broad_cache=ByteCache(1024 * 1024 * 1024),
        _working_set_cache=ByteCache(1024 * 1024 * 1024),
        _working_set_cache_max=20,
    )
    k_a = ("ds", "chrT", 0, 1000, True, None, True, True, 90, 0, ("linear",), True)
    k_b = ("ds", "chrT", 100, 1100, True, None, True, True, 90, 0, ("linear",), True)

    _store_broad_cache_entry(st, k_a, big_a)
    assert isinstance(st._broad_cache[k_a][0], list)  # Hot entry stays raw immediately.

    _store_broad_cache_entry(st, k_b, big_b)
    assert isinstance(st._broad_cache[k_b][0], list)  # New hot entry raw.
    # Wait for background compaction of stale k_a.
    futs = compact_stale_cache_entries(st, st._broad_cache, display_index=True, keep_key=k_b)
    for f in futs:
        f.result(timeout=15)
    deadline = _time.monotonic() + 5.0
    while not isinstance(st._broad_cache[k_a][0], PackedReads) and _time.monotonic() < deadline:
        _time.sleep(0.02)
    assert isinstance(st._broad_cache[k_a][0], PackedReads)
    assert len(st._broad_cache[k_a][0]) == 4200

    # Working-set deferred store + stale compaction.
    ws_a = WorkingSet(big_a, 4200, 0, "chrT", 0, 1000)
    ws_b = WorkingSet(big_b, 4200, 0, "chrT", 100, 1100)
    _store_working_set(st, ("ws", "a"), ws_a, "ds", 0, None, ())
    assert isinstance(st._working_set_cache[("ws", "a")][0].reads, list)
    _store_working_set(st, ("ws", "b"), ws_b, "ds", 0, None, ())
    futs = compact_stale_cache_entries(st, st._working_set_cache, display_index=False, keep_key=("ws", "b"), is_working_set=True)
    for f in futs:
        f.result(timeout=15)
    deadline = _time.monotonic() + 5.0
    while not isinstance(st._working_set_cache[("ws", "a")][0].reads, PackedReads) and _time.monotonic() < deadline:
        _time.sleep(0.02)
    assert isinstance(st._working_set_cache[("ws", "a")][0].reads, PackedReads)

    # bounded_read_analysis and low mode must stay synchronous PackedReads.
    st_low = SimpleNamespace(
        performance={"effective": "low"},
        _broad_cache=ByteCache(1024 * 1024 * 1024),
        _working_set_cache=ByteCache(1024 * 1024 * 1024),
    )
    _store_broad_cache_entry(st_low, k_a, big_a)
    assert isinstance(st_low._broad_cache[k_a][0], PackedReads)

    st_bnd = SimpleNamespace(
        performance={"effective": "high"},
        _broad_cache=ByteCache(1024 * 1024 * 1024),
        _working_set_cache=ByteCache(1024 * 1024 * 1024),
    )
    with bounded_read_analysis():
        _store_broad_cache_entry(st_bnd, k_a, big_a)
    assert isinstance(st_bnd._broad_cache[k_a][0], PackedReads)


# ---------------------------------------------------------------------------
# Unit 10 regression tests (single-thread background packing with fill-ratio
# guard and region_detect GTF cache stability across session reload)


def test_pack_reads_serial_and_fill_ratio_guard():
    from types import SimpleNamespace
    from services.byte_cache import ByteCache
    from services.packed_reads import PackedReads, pack_reads
    from services.working_sets import compact_stale_cache_entries

    rows = [{"id": f"r{i}", "intervals": [[10 + i % 20, 60 + i % 20, 50]]} for i in range(4200)]
    p_par = pack_reads(rows, display_index=False, parallel=True)
    p_ser = pack_reads(rows, display_index=False, parallel=False)
    assert isinstance(p_par, PackedReads) and isinstance(p_ser, PackedReads)
    assert list(p_ser) == list(p_par) == rows

    # min_fill_ratio skips proactive compaction while cache usage is well below budget.
    st = SimpleNamespace(
        performance={"effective": "high"},
        _broad_cache=ByteCache(1024 * 1024 * 1024),
    )
    st._broad_cache["k1"] = (rows, 1.0)
    st._broad_cache["k2"] = (list(rows), 2.0)
    assert compact_stale_cache_entries(st, st._broad_cache, display_index=False, keep_key="k2", min_fill_ratio=0.50) == []
    assert isinstance(st._broad_cache["k1"][0], list)


def test_region_detect_gtf_cache_key_stable_across_reopen(tmp_path):
    from types import SimpleNamespace
    from services.region_detect import _gtf_cache_key

    gtf_file = tmp_path / "genes.gtf"
    gtf_file.write_text('chrT\ttest\ttranscript\t100\t500\t.\t+\t.\tgene_name "g1";\n')
    st1 = SimpleNamespace(gtf_path=str(gtf_file), gtf_data={"transcripts": [{"gene_name": "g1"}]})
    st2 = SimpleNamespace(gtf_path=str(gtf_file), gtf_data={"transcripts": [{"gene_name": "g1"}]})
    assert st1.gtf_data is not st2.gtf_data
    assert _gtf_cache_key(st1) == _gtf_cache_key(st2)

    # Synthetic in-memory gtf_data without file path stays distinct by object identity.
    m1 = SimpleNamespace(gtf_path=None, gtf_data={"transcripts": []})
    m2 = SimpleNamespace(gtf_path=None, gtf_data={"transcripts": []})
    assert _gtf_cache_key(m1) != _gtf_cache_key(m2)
    assert _gtf_cache_key(SimpleNamespace(gtf_path=None, gtf_data=None)) is None


# ---------------------------------------------------------------------------
# Unit 11 regression tests (lazy deam/mark extraction, vectorized unit-mode
# clustering features, IntColumn read_body_spans/overlap weights, and batched
# full-coverage centroid assignment)


def test_unit11_clustering_features_intcolumn_and_lazy_deam_parity():
    import numpy as np
    from services.clustering_features import extract_features_from_compact
    from services.read_columns import IntColumn

    class _NoIter:
        def __len__(self):
            return 3

        def __iter__(self):
            raise AssertionError("deam must not be iterated when no peak uses deam mode")

    peaks = [[100, 300], [400, 600], [700, 900], [1000, 1200]]
    # Include sorted intervals, overlapping intervals, unsorted intervals, and live_lift reads.
    plain_reads = [
        {
            "id": "r_sorted",
            "intervals": [[50, 150, 100], [150, 190, 40], [220, 480, 260], [500, 550, 50], [710, 740, 30], [950, 1250, 300]],
            "fire": [[160, 210, 200], [710, 760, 200]],
            "deam": [[120, 1], [450, 0], [1080, 1]],
            "methyl_m6a": [115, 445, 725, 1055],
            "methyl_m5c": [125, 515, 1025],
            "layers": {
                "nuc": {"intervals": [[50, 150, 100], [220, 480, 260], [950, 1250, 300]]},
                "msp": {"intervals": [[150, 190, 40], [500, 550, 50]]},
                "tf": {"intervals": [[150, 190, 40], [710, 740, 30]]},
            },
        },
        {
            "id": "r_overlapping_and_no_layers",
            "intervals": [[50, 280, 230], [120, 170, 50], [410, 460, 50], [700, 880, 180], [1020, 1060, 40]],
            "deam": [[430, 0], [110, 1]],
            "methyl_m6a": [140, 730],
        },
        {
            "id": "r_unsorted",
            "intervals": [[700, 750, 50], [100, 150, 50], [420, 580, 160], [1010, 1050, 40]],
            "deam": [[720, 1]],
            "methyl_m6a": [120, 450],
        },
        {
            "id": "r_empty",
            "intervals": [],
        },
    ]

    def _to_col(r):
        out = dict(r)
        if r.get("intervals"):
            out["intervals"] = IntColumn(np.asarray(r["intervals"], dtype=np.int64))
        if r.get("fire"):
            out["fire"] = IntColumn(np.asarray(r["fire"], dtype=np.int64))
        if r.get("deam"):
            out["deam"] = IntColumn(np.asarray(r["deam"], dtype=np.int64))
        if r.get("methyl_m6a"):
            out["methyl_m6a"] = IntColumn(np.asarray(r["methyl_m6a"], dtype=np.int64))
        if r.get("methyl_m5c"):
            out["methyl_m5c"] = IntColumn(np.asarray(r["methyl_m5c"], dtype=np.int64))
        if r.get("layers"):
            out["layers"] = {
                k: {"intervals": IntColumn(np.asarray(v["intervals"], dtype=np.int64))}
                for k, v in r["layers"].items()
            }
        return out

    col_reads = [_to_col(r) for r in plain_reads]
    for modes in (
        ["accessibility", "accessibility", "accessibility", "accessibility"],
        ["accessibility", "nuc", "m6a", "deam"],
        ["msp", "fire", "nuc_layer", "m5c"],
        ["tf", "tf_layer", "off", "accessibility"],
    ):
        fp, idsp, wp, mp = extract_features_from_compact(plain_reads, peaks, 0, subnucleosomal_threshold=70, peak_modes=modes)
        fc, idsc, wc, mc = extract_features_from_compact(col_reads, peaks, 0, subnucleosomal_threshold=70, peak_modes=modes)
        assert np.array_equal(fp, fc), f"feature mismatch for modes={modes}"
        assert idsp == idsc and wp == wc and mp == mc

    # Verify deam is never iterated when inactive.
    sentinel_read = {**col_reads[0], "deam": _NoIter()}
    f_sent, _, _, _ = extract_features_from_compact(
        [sentinel_read], peaks, 0, subnucleosomal_threshold=70,
        peak_modes=["accessibility", "nuc", "msp", "tf"],
    )
    f_ref, _, _, _ = extract_features_from_compact(
        [plain_reads[0]], peaks, 0, subnucleosomal_threshold=70,
        peak_modes=["accessibility", "nuc", "msp", "tf"],
    )
    assert np.array_equal(f_sent, f_ref)


def test_unit11_assign_reads_to_centroids_batch_and_edge_cases():
    import numpy as np
    from services.clustering_features import extract_features_from_compact
    from services.dynamic_clustering import assign_reads_to_centroids, read_peak_overlap_weights
    from services.read_columns import IntColumn
    from services.read_selection import read_body_spans

    peaks = [[200, 400], [600, 800], [1000, 1200]]
    rng = np.random.default_rng(7)
    plain_reads = []
    col_reads = []
    # Mix of full-coverage, partial-coverage, empty, and malformed-interval reads.
    for i in range(60):
        if i % 5 == 0:
            ivs = [[50, 250, 200], [250, 320, 70], [320, 1300, 980]]  # full coverage
        elif i % 5 == 1:
            ivs = [[100, 350, 250], [350, 450, 100]]  # overlaps only peak 0
        elif i % 5 == 2:
            ivs = [[150, 240, 90], [240, 280, 40], [280, 750, 470], [750, 1250, 500]]  # full coverage
        elif i % 5 == 3:
            ivs = [[550, 850, 300]]  # overlaps only peak 1
        else:
            ivs = []  # unassigned
        plain_reads.append({"id": f"r{i}", "intervals": ivs})
        col_reads.append({
            "id": f"r{i}",
            "intervals": IntColumn(np.asarray(ivs, dtype=np.int64)) if ivs else [],
        })
    # Malformed short interval must safely become unassigned, not raise.
    malformed = {"id": "r_malformed", "intervals": [[100]], "layers": {"msp": {"intervals": []}, "nuc": {"intervals": []}}}
    assert read_peak_overlap_weights(malformed, peaks) == (0, 0, 0)
    plain_reads.append(malformed)
    col_reads.append(dict(malformed))

    for pr_r, cr_r in zip(plain_reads[:-1], col_reads[:-1]):
        assert read_body_spans(pr_r) == read_body_spans(cr_r)
        assert read_peak_overlap_weights(pr_r, peaks) == read_peak_overlap_weights(cr_r, peaks)

    for modes in (
        ["accessibility", "accessibility", "accessibility"],
        ["accessibility", "off", "nuc"],
    ):
        feats, _, widths, _ = extract_features_from_compact(
            plain_reads, peaks, 0, subnucleosomal_threshold=70, peak_modes=modes,
        )
        centroids = {k: rng.random(feats.shape[1]).astype(np.float32).tolist() for k in (1, 2, 3)}
        for om in ("conservative", "aggressive"):
            for md in (None, 0.2, 0.5):
                res_p = assign_reads_to_centroids(
                    plain_reads, peaks, centroids, widths,
                    region_start=0, subnucleosomal_threshold=70, peak_modes=modes,
                    overlap_mode=om, max_distance=md,
                )
                res_c = assign_reads_to_centroids(
                    col_reads, peaks, centroids, widths,
                    region_start=0, subnucleosomal_threshold=70, peak_modes=modes,
                    overlap_mode=om, max_distance=md,
                )
                assert res_p == res_c
                assert res_p["assignments"]["r_malformed"] == -1
                assert list(res_p["assignments"].keys()) == res_p["filtered_read_ids"] == [r["id"] for r in plain_reads]

    # Duplicate read_id safely falls back without losing insertion order or final overwrite semantics.
    dup_reads = [plain_reads[0], {**plain_reads[1], "id": plain_reads[0]["id"]}]
    feats, _, widths, _ = extract_features_from_compact(dup_reads, peaks, 0, subnucleosomal_threshold=70)
    centroids = {1: np.ones(feats.shape[1], dtype=np.float32).tolist()}
    res_dup = assign_reads_to_centroids(
        dup_reads, peaks, centroids, widths,
        region_start=0, subnucleosomal_threshold=70, overlap_mode="conservative",
    )
    assert res_dup["assignments"][plain_reads[0]["id"]] == -1
    assert res_dup["filtered_read_ids"] == [plain_reads[0]["id"]]


def test_stale_compaction_is_dataset_scoped_and_preserves_scoped_working_sets():
    from types import SimpleNamespace
    from models.domain import WorkingSet
    from services.byte_cache import ByteCache
    from services.packed_reads import PackedReads
    from services.working_sets import compact_stale_cache_entries

    rows_a = [{"id": f"a{i}", "intervals": [[10, 50, 40]]} for i in range(4200)]
    rows_b = [{"id": f"b{i}", "intervals": [[10, 50, 40]]} for i in range(4200)]
    st = SimpleNamespace(
        performance={"effective": "high"},
        _broad_cache=ByteCache(1024 * 1024 * 1024),
        _working_set_cache=ByteCache(1024 * 1024 * 1024),
    )
    k_a = ("ds_a", "chrT", 0, 1000)
    k_b = ("ds_b", "chrT", 0, 1000)
    st._broad_cache[k_a] = (rows_a, 1.0)
    st._broad_cache[k_b] = (rows_b, 2.0)

    # Compacting stale entries for ds_b must not touch ds_a's hot raw cohort.
    assert compact_stale_cache_entries(
        st, st._broad_cache, display_index=True, keep_key=k_b, dataset_id="ds_b",
    ) == []
    assert isinstance(st._broad_cache[k_a][0], list)

    # Scoped read-id working sets stay raw even when their dataset's regular working sets compact.
    ws_reg = WorkingSet(rows_a, 4200, 0, "chrT", 0, 1000)
    ws_scoped = WorkingSet(list(rows_a), 4200, 0, "chrT", 0, 1000)
    k_reg = ("ds_a", "chrT", 0, 1000, False)
    k_scoped = ("ds_a", "chrT", 0, 1000, False, ("scoped-read-ids", "abc", False, False, None))
    st._working_set_cache[k_reg] = (ws_reg, 1.0)
    st._working_set_cache[k_scoped] = (ws_scoped, 2.0)
    futs = compact_stale_cache_entries(
        st, st._working_set_cache, display_index=False, dataset_id="ds_a", is_working_set=True,
    )
    for f in futs:
        f.result(timeout=15)
    assert isinstance(st._working_set_cache[k_reg][0].reads, PackedReads)
    assert isinstance(st._working_set_cache[k_scoped][0].reads, list)

    # Background compaction of _broad_cache seeds PackedReads._selected from _broad_hot_indices.
    st._broad_hot_indices = {k_a: [5, 100, 4199]}
    futs = compact_stale_cache_entries(
        st, st._broad_cache, display_index=True, dataset_id="ds_a",
    )
    for f in futs:
        f.result(timeout=15)
    packed_a = st._broad_cache[k_a][0]
    assert isinstance(packed_a, PackedReads)
    assert k_a not in st._broad_hot_indices
    assert set(packed_a._selected.keys()) == {5, 100, 4199}
    assert packed_a.take([5, 100, 4199]) == {5: rows_a[5], 100: rows_a[100], 4199: rows_a[4199]}
