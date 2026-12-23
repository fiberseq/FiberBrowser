"""Regression tests for startup /api/status non-blocking & bounded probing,
SV summary multi-segment performance parity, background full-set read priority,
and scoped terminal-gap checking during cluster pop-out materialization.
"""
from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pysam
import pytest
from fastapi.testclient import TestClient

from models.domain import JupyterState
from server import app
from state.browser_state import BrowserState
from state.dependencies import get_jupyter_state, get_state


def _write_called_bam(
    path: Path,
    *,
    n_reads: int,
    chrom: str = "chr1",
    chrom_len: int = 100_000,
    start: int = 50_000,
    rlen: int = 2_000,
    prefix: str = "read",
    flag: int = 0,
) -> list[str]:
    header = {"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [{"SN": chrom, "LN": chrom_len}]}
    names: list[str] = []
    # 8 well-spaced nucleosomes inside [start, start + rlen) so every read passes min_footprints=5 & max_terminal_gap=500.
    nuc_offsets = [40 + i * 220 for i in range(8)]
    ma_body = ",".join(f"{off + 1}-150" for off in nuc_offsets)
    ma_val = f"{rlen};nuc.:{ma_body}"
    ns_vals = list(nuc_offsets)
    nl_vals = [150] * len(nuc_offsets)
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for i in range(n_reads):
            name = f"{prefix}_{i:05d}"
            names.append(name)
            rec = pysam.AlignedSegment()
            rec.query_name = name
            rec.query_sequence = "A" * rlen
            rec.flag = flag
            rec.reference_id = 0
            rec.reference_start = start + (i * 50) // max(1, n_reads)
            rec.mapping_quality = 60
            rec.cigar = ((0, rlen),)
            rec.query_qualities = pysam.qualitystring_to_array("I" * rlen)
            rec.set_tag("ns", ns_vals)
            rec.set_tag("nl", nl_vals)
            rec.set_tag("MA", ma_val, "Z")
            out.write(rec)
    pysam.index(str(path))
    return names


def _client_for(state: BrowserState, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    from services.local_auth import auth_headers

    jstate = JupyterState()
    monkeypatch.setitem(app.dependency_overrides, get_state, lambda: state)
    monkeypatch.setitem(app.dependency_overrides, get_jupyter_state, lambda: jstate)
    return TestClient(app, headers=auth_headers())


def test_status_not_blocked_by_shared_bam_handle_lease(tmp_path, monkeypatch):
    """GET /api/status must not stall when a startup read load holds the shared BAM reader lock."""
    from services.bam_handles import discard_bam_handle, get_bam_handle

    bam_path = tmp_path / "dense_locus.bam"
    _write_called_bam(bam_path, n_reads=120, chrom="chr1", chrom_len=100_000, start=50_000)

    state = BrowserState(None)
    state.add_dataset("ds1", str(bam_path), label="Synthetic")
    client = _client_for(state, monkeypatch)

    lease_acquired = threading.Event()
    release_lease = threading.Event()

    def hold_shared_lease():
        bam = get_bam_handle(str(bam_path))
        if bam is None:
            return
        it = bam.fetch("chr1", 50_000, 52_000)
        try:
            next(it)
            lease_acquired.set()
            release_lease.wait(timeout=10.0)
        finally:
            it.close()

    holder = threading.Thread(target=hold_shared_lease, daemon=True)
    holder.start()
    try:
        assert lease_acquired.wait(timeout=5.0)
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(lambda: client.get("/api/status"))
            resp = fut.result(timeout=3.0)
        assert resp.status_code == 200
        body = resp.json()
        pos = body.get("initial_position")
        assert pos is not None
        assert pos["chrom"] == "chr1"
        assert 48_000 <= pos["start"] <= 53_000
    finally:
        release_lease.set()
        holder.join(timeout=5.0)
        discard_bam_handle(str(bam_path))


def test_initial_data_position_bounds_dense_scan_and_singleflights(tmp_path, monkeypatch):
    """Startup _initial_data_position bounds per-window BAM record scanning, coalesces concurrent callers,
    and always releases inflight waiters even if cache-key revalidation raises."""
    import services.random_window as rw
    from services.bam_handles import discard_bam_handle

    bam_path = tmp_path / "very_dense.bam"
    _write_called_bam(bam_path, n_reads=3_000, chrom="chr1", chrom_len=100_000, start=20_000)

    state = BrowserState(None)
    state.add_dataset("ds1", str(bam_path), label="Dense")

    observed_read_counts: list[int] = []
    real_cov = rw.compute_binned_read_coverage

    def spy_cov(*args, **kwargs):
        res = real_cov(*args, **kwargs)
        observed_read_counts.append(int(res.get("reads", 0)))
        return res

    monkeypatch.setattr(rw, "compute_binned_read_coverage", spy_cov)
    try:
        pos = state._initial_data_position()
        assert pos is not None
        assert pos["chrom"] == "chr1"
        assert 18_000 <= pos["start"] <= 23_000
        assert observed_read_counts, "expected startup probe to sample coverage"
        assert max(observed_read_counts) < 1_000, f"unbounded probe scanned {max(observed_read_counts)} reads"
    finally:
        discard_bam_handle(str(bam_path))

    # Singleflight: 4 concurrent cold callers coalesce deterministically onto 1 probe.
    state.__dict__.pop("_initial_data_position_cache", None)
    state.INITIAL_DATA_SAMPLES = 2
    call_count = 0
    call_lock = threading.Lock()
    entered_first = threading.Event()
    allow_finish = threading.Event()
    waiters_ready = threading.Event()
    waiters_seen = 0
    orig_wait = threading.Event.wait

    def tracked_wait(self_ev, timeout=None):
        nonlocal waiters_seen
        inflight = state.__dict__.get("_initial_data_position_inflight") or {}
        if any(f.get("event") is self_ev for f in inflight.values()):
            with call_lock:
                waiters_seen += 1
                if waiters_seen >= 3:
                    waiters_ready.set()
        return orig_wait(self_ev, timeout=timeout)

    monkeypatch.setattr(threading.Event, "wait", tracked_wait)

    def slow_window(st, *, span, seed, max_attempts, dataset_ids):
        nonlocal call_count
        with call_lock:
            call_count += 1
            if call_count == 1:
                entered_first.set()
        orig_wait(allow_finish, timeout=5.0)
        return {"success": True, "chrom": "chr1", "start": 20_000, "end": 22_000, "max_coverage": 42}

    monkeypatch.setattr(rw, "random_covered_window", slow_window)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(state._initial_data_position) for _ in range(4)]
        try:
            assert entered_first.wait(timeout=3.0)
            assert waiters_ready.wait(timeout=3.0)
        finally:
            allow_finish.set()
        results = [f.result(timeout=5.0) for f in futs]

    assert all(r == results[0] and r is not None for r in results)
    assert call_count == state.INITIAL_DATA_SAMPLES

    # Inflight flight must be removed & signalled even if _initial_data_position_key raises during cache write.
    state.__dict__.pop("_initial_data_position_cache", None)
    real_key_fn = state._initial_data_position_key
    key_calls = 0

    def flaky_key(ids):
        nonlocal key_calls
        key_calls += 1
        if key_calls == 2:
            raise RuntimeError("transient state mutation during key check")
        return real_key_fn(ids)

    monkeypatch.setattr(state, "_initial_data_position_key", flaky_key)
    res = state._initial_data_position()
    assert res is not None
    assert not (state.__dict__.get("_initial_data_position_inflight") or {})


def test_scan_cap_does_not_starve_later_eligible_dataset(tmp_path):
    """A dense filtered first BAM must not exhaust the scan cap before a later eligible BAM is inspected."""
    from services.bam_handles import discard_bam_handle

    dup_bam = tmp_path / "dups_first.bam"
    good_bam = tmp_path / "eligible_second.bam"
    _write_called_bam(dup_bam, n_reads=2_500, chrom="chr1", chrom_len=100_000, start=30_000, prefix="dup", flag=0x400)
    _write_called_bam(good_bam, n_reads=2_500, chrom="chr1", chrom_len=100_000, start=30_000, prefix="ok", flag=0)

    state = BrowserState(None)
    state.add_dataset("dups", str(dup_bam), label="Dups")
    state.add_dataset("good", str(good_bam), label="Good")
    try:
        pos = state._initial_data_position()
        assert pos is not None
        assert pos["chrom"] == "chr1"
        assert 28_000 <= pos["start"] <= 33_000
    finally:
        discard_bam_handle(str(dup_bam))
        discard_bam_handle(str(good_bam))


def test_initial_data_position_cache_respects_policy_and_never_caches_timeout(tmp_path, monkeypatch):
    """Startup position cache keys on active read policy and never negative-caches transient timeouts."""
    import services.random_window as rw
    from services.bam_handles import discard_bam_handle
    from services.signal_evidence import read_policy_for_request

    dup_only = tmp_path / "dup_only.bam"
    _write_called_bam(dup_only, n_reads=40, chrom="chr1", chrom_len=100_000, start=40_000, prefix="dup", flag=0x400)

    state = BrowserState(None)
    state.add_dataset("dup_ds", str(dup_only), label="DupOnly")
    try:
        with read_policy_for_request(include_duplicates=True):
            pos_shown = state._initial_data_position()
        with read_policy_for_request(include_duplicates=False):
            pos_hidden = state._initial_data_position()
        assert pos_shown is not None
        assert pos_hidden is None
    finally:
        discard_bam_handle(str(dup_only))

    # Transient timeout must NOT be cached as a permanent None miss.
    state.__dict__.pop("_initial_data_position_cache", None)
    state.INITIAL_DATA_SAMPLES = 1
    attempts = 0

    def timeout_then_succeed(st, *, span, seed, max_attempts, dataset_ids):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return {"success": False, "reason": "timeout", "error": "timed out"}
        return {"success": True, "chrom": "chr1", "start": 40_000, "end": 42_000, "max_coverage": 20}

    monkeypatch.setattr(rw, "random_covered_window", timeout_then_succeed)
    assert state._initial_data_position() is None
    recovered = state._initial_data_position()
    assert recovered == {"chrom": "chr1", "start": 40_000, "end": 42_000, "gene_name": ""}
    assert attempts == 2


def test_bigbed_coverage_respects_probe_caps():
    """compute_binned_read_coverage enforces max_counted_reads and max_scanned_records on BigBed inputs."""
    from services.read_coverage import compute_binned_read_coverage

    class FakeBigBed:
        def chroms(self):
            return {"chr1": 100_000}

        def entries(self, chrom, start, end):
            return [(10_000, 12_000, f"mol_{i}\t0\t+") for i in range(5_500)]

    ds = SimpleNamespace(id="bb1", data_type="bigbed", paths=["fake.bb"], companion_layers={})
    res = compute_binned_read_coverage(
        [ds],
        "chr1",
        10_000,
        12_000,
        200,
        bam_handle_getter=lambda _p: None,
        bigbed_handle_getter=lambda _p: FakeBigBed(),
        max_counted_reads=256,
        max_scanned_records=2_000,
    )
    assert res["reads"] == 256
    assert res["max"] == 256


def test_sv_summary_fast_parity_and_bounded_multi_segment_runtime():
    """SV summary fast path matches fast=False bit-for-bit and junction_evidence avoids O(S^2) blowups
    for both distant and overlapping breakpoints."""
    from services.sv_events import junction_evidence, sv_summary_for_reads

    # Part A: Parity with multi-alignment molecules, clips, SA segments, and overlapping clusters.
    reads: list[dict] = []
    for i in range(25):
        ref_start = 10_000
        ref_end = 15_000
        sv_ev = []
        if i < 10:
            sv_ev.append({"t": "D", "ref": 11_000, "len": 200, "ref_len": 200})
        if 5 <= i < 13:
            sv_ev.append({"t": "I", "ref": 13_000, "len": 180})
        if i % 4 == 0:
            sv_ev.append({"t": "S", "ref": 11_000, "len": 120, "side": "R"})
        base_read = {
            "id": f"mol_{i:03d}",
            "reference_start": ref_start,
            "reference_end": ref_end,
            "file_chrom": "chr1",
            "sv": sv_ev,
            "sv_evidence": sv_ev,
            "sv_segments": [
                {"chrom": "chr1", "pos": 10_000, "cigar_ref_len": 1_000, "strand": "+", "mapq": 60, "q_start": 0, "q_end": 1_000, "query_length": 2_000},
                {"chrom": "chr1", "pos": 11_200, "cigar_ref_len": 1_000, "strand": "+", "mapq": 60, "q_start": 1_000, "q_end": 2_000, "query_length": 2_000},
            ] if i % 3 == 0 else [],
        }
        if i % 5 == 0:
            supp = {
                "id": f"mol_{i:03d}",
                "reference_start": 11_200,
                "reference_end": 15_000,
                "file_chrom": "chr1",
                "supplementary": True,
                "sv": [],
                "sv_evidence": [],
                "sv_segments": base_read["sv_segments"],
            }
            base_read["sv_alignments"] = [dict(base_read), supp]
        reads.append(base_read)

    fast_res = sv_summary_for_reads(reads, 10_000, 15_000, 50, chrom="chr1", fast=True)
    ref_res = sv_summary_for_reads(reads, 10_000, 15_000, 50, chrom="chr1", fast=False)
    assert fast_res == ref_res
    assert fast_res is not None and len(fast_res["clusters"]) >= 2

    # Part B: Operation-count complexity guard for BOTH distant and overlapping-breakpoint segments.
    class CountingDict(dict):
        lookups = 0

        def get(self, key, default=None):
            CountingDict.lookups += 1
            return super().get(key, default)

        def __getitem__(self, key):
            CountingDict.lookups += 1
            return super().__getitem__(key)

    # 200 segments ALL ending inside the target breakpoint tolerance (pos+len == 50_000),
    # with non-matching right starts: quadratic scanning would perform >40,000 dict lookups.
    overlapping_segments = [
        CountingDict(
            chrom="chr1",
            pos=49_800,
            cigar_ref_len=200,
            strand="+",
            mapq=60,
            q_start=k * 200,
            q_end=k * 200 + 200,
            query_length=50_000,
        )
        for k in range(200)
    ]
    CountingDict.lookups = 0
    assert junction_evidence({"sv_segments": overlapping_segments}, "D", 50_000, 5_000, chrom="chr1") is None
    assert CountingDict.lookups < 5_000, f"quadratic segment scan performed {CountingDict.lookups} lookups for 200 overlapping segments"


def test_background_full_set_does_not_block_analysis_yield_to_reads(tmp_path, monkeypatch):
    """compact_all?background=true keeps prefetch_multiplier=1 without blocking yield_to_reads()
    AND two low-priority full-set jobs leave analysis capacity free for queued run_background() work."""
    import routers.reads as reads_router
    import services.background_work as BW
    from services.background_work import is_interactive_read, reads_in_flight, yield_to_reads
    from services.working_sets import configured_prefetch_multiplier

    bam_path = tmp_path / "bg_reads.bam"
    _write_called_bam(bam_path, n_reads=20, chrom="chr1", chrom_len=100_000, start=50_000)

    state = BrowserState(None)
    state.add_dataset("ds1", str(bam_path), label="Synthetic")
    client = _client_for(state, monkeypatch)

    entered = threading.Event()
    release = threading.Event()
    observed: dict = {}

    def slow_dataset_result(*args, **kwargs):
        observed["interactive"] = is_interactive_read()
        observed["prefetch_multiplier"] = configured_prefetch_multiplier(state)
        observed["reads_in_flight"] = reads_in_flight()
        entered.set()
        release.wait(timeout=5.0)
        return ("ds1", {"reads": [], "total_reads": 0})

    monkeypatch.setattr(reads_router, "compact_all_dataset_result", slow_dataset_result)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                lambda: client.get(
                    "/api/reads/compact_all",
                    params={
                        "chrom": "chr1",
                        "start": 50_000,
                        "end": 52_000,
                        "dataset_ids": "ds1",
                        "background": "true",
                    },
                )
            )
            assert entered.wait(timeout=5.0)
            yield_done = threading.Event()

            def check_yield():
                yield_to_reads(max_wait_s=5.0)
                yield_done.set()

            t = threading.Thread(target=check_yield, daemon=True)
            t.start()
            assert yield_done.wait(timeout=1.0), "yield_to_reads stalled behind background full-set read load"
            release.set()
            resp = fut.result(timeout=5.0)
        assert resp.status_code == 200
        assert observed["interactive"] is True
        assert observed["prefetch_multiplier"] == 1
        assert observed["reads_in_flight"] == 0
    finally:
        release.set()

    # Verify two simultaneous low_priority full-set jobs on a 2-worker pool do NOT starve a queued analysis.
    monkeypatch.setenv("FIBERBROWSER_BACKGROUND_WORKERS", "2")
    monkeypatch.setattr(BW, "_runtime_workers", 2)
    monkeypatch.setattr(BW, "_executor", None)
    monkeypatch.setattr(BW, "_low_priority_executor", None)
    monkeypatch.setattr(BW, "_low_priority_executor_workers", 0)
    fs_entered = threading.Event()
    fs_release = threading.Event()
    analysis_ran = threading.Event()

    def slow_full_set(label):
        fs_entered.set()
        fs_release.wait(timeout=5.0)
        return label

    def fast_analysis():
        analysis_ran.set()
        return "analysis_ok"

    async def run_scenario():
        h1 = BW.start_held(("fs_test", 1), slow_full_set, "a", wait_for_reads=False, low_priority=True)
        h2 = BW.start_held(("fs_test", 2), slow_full_set, "b", wait_for_reads=False, low_priority=True)
        try:
            assert fs_entered.wait(timeout=3.0)
            res = await asyncio.wait_for(
                BW.run_background(None, ("analysis_test", 1), fast_analysis, wait_for_reads=True),
                timeout=2.0,
            )
            assert res == "analysis_ok"
            assert analysis_ran.is_set()
        finally:
            fs_release.set()
            h1.release()
            h2.release()

    asyncio.run(run_scenario())


def test_materialize_read_pool_scopes_terminal_gap_check_to_fetched_members(tmp_path, monkeypatch):
    """Pop-out materialization checks terminal gaps only on fetched member records and never blocks on shared BAM leases."""
    import services.signal_bam_input as signal_bam_input
    from services.bam_handles import discard_bam_handle, get_bam_handle
    from services.read_policy import ReadPolicy
    from services.read_pools import materialize_read_pool_bams

    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools"))
    bam_path = tmp_path / "source.bam"
    names = _write_called_bam(bam_path, n_reads=80, chrom="chr1", chrom_len=100_000, start=10_000)
    chosen = names[:3]

    state = BrowserState(None)
    state.add_dataset("src", str(bam_path), label="Source")

    seen_calls: list[dict] = []
    real_gap = signal_bam_input.terminal_gap_rejected

    def spy_gap(path, chrom, start, end, threshold, records=None, min_fp_quality=0, **kwargs):
        seen_calls.append({"records_is_none": records is None, "n_records": len(records) if records is not None else None})
        return real_gap(path, chrom, start, end, threshold, records=records, min_fp_quality=min_fp_quality, **kwargs)

    monkeypatch.setattr(signal_bam_input, "terminal_gap_rejected", spy_gap)

    lease_held = threading.Event()
    release_lease = threading.Event()

    def hold_shared():
        bam = get_bam_handle(str(bam_path))
        if bam is None:
            return
        it = bam.fetch("chr1", 10_000, 12_500)
        try:
            next(it)
            lease_held.set()
            release_lease.wait(timeout=10.0)
        finally:
            it.close()

    holder = threading.Thread(target=hold_shared, daemon=True)
    holder.start()
    try:
        assert lease_held.wait(timeout=5.0)
        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(
                materialize_read_pool_bams,
                state,
                source_paths=[str(bam_path)],
                windows=[{"chrom": "chr1", "start": 10_000, "end": 12_500}],
                member_ids=chosen,
                policy=ReadPolicy.capture(state),
            )
            result = fut.result(timeout=3.0)
    finally:
        release_lease.set()
        holder.join(timeout=5.0)
        discard_bam_handle(str(bam_path))

    assert result["reads"] == 3
    assert result["matched_members"] == sorted(chosen)
    assert seen_calls, "expected terminal_gap_rejected to be invoked"
    assert all(not c["records_is_none"] and c["n_records"] == 3 for c in seen_calls), (
        f"terminal_gap_rejected scanned whole window instead of 3 member records: {seen_calls}"
    )


def test_ma_tag_spec_fast_path_matches_full_rules():
    """Fast spec MA validator and call-group detector match exact FiberHMM MA syntax rules."""
    from services.bam_tags import _ma_has_call_group, ma_tag_is_spec

    valid_called = [
        "2000;nuc.:1-150,200-150",
        "2000;nuc+q:1-150,200-150;msp.:151-49",
        "2000;tf-:10-30;nuc.:100-150",
        "2000;nuc.: 1 - 150 , +200 - 1_000 ",
        "2000;nuc.:1-150,;msp.:",
        "2000;other.:1-10;msp.:50-100",
    ]
    for val in valid_called:
        assert ma_tag_is_spec(val) is True, val
        assert _ma_has_call_group(val) is True, val

    valid_uncalled = [
        "2000;other.:1-10",
        "2000;nuc.:",
        "2000;nuc.:,,,",
        "2000;",
    ]
    for val in valid_uncalled:
        assert ma_tag_is_spec(val) is True, val
        assert _ma_has_call_group(val) is False, val

    invalid = [
        "notlen;nuc.:1-150",
        "2000;nuc:1-150",  # missing strand
        "2000;nuc.1-150",  # missing colon
        "2000;nuc.:1-150;bad:1-10",  # trailing invalid section invalidates whole tag
        "2000;nuc.:1-150,abc-20",
        "2000;nuc.:1-2-3",
        "2000;nuc.:150",
        "2000;nuc.:-10-20",
    ]
    for val in invalid:
        assert ma_tag_is_spec(val) is False, val
        assert _ma_has_call_group(val) is False, val


def test_speedup_long_ops_register_in_server_activity_registry(tmp_path, monkeypatch):
    """Combined merge invariant: bounded initial-position probes (owner + singleflight follower wait),
    vectorized SV summary, low-priority background full-set queue waits, and pop-out materialization
    all register phase/progress in ServerActivityRegistry and clear cleanly."""
    import services.background_work as BW
    import services.random_window as rw
    from services.bam_handles import discard_bam_handle
    from services.read_policy import ReadPolicy
    from services.read_pools import materialize_read_pool_bams
    from services.server_activity import get_registry, track_activity
    from services.sv_events import sv_summary_for_reads

    reg = get_registry()
    reg.clear()

    # 1. Bounded initial-position probe + singleflight follower waiting_on_lock.
    bam_path = tmp_path / "act_probe.bam"
    names = _write_called_bam(bam_path, n_reads=40, chrom="chr1", chrom_len=100_000, start=20_000)
    state = BrowserState(None)
    state.add_dataset("ds1", str(bam_path), label="ActProbe")
    state.INITIAL_DATA_SAMPLES = 2

    owner_entered = threading.Event()
    allow_owner = threading.Event()
    observed_owner_acts: list[list[dict]] = []
    observed_follower_wait = False

    def spy_random_window(st, *, span, seed, max_attempts, dataset_ids):
        observed_owner_acts.append(reg.snapshot(all_states=True))
        if seed == 0:
            owner_entered.set()
            allow_owner.wait(timeout=5.0)
        return {"success": True, "chrom": "chr1", "start": 20_000, "end": 22_000, "max_coverage": 20}

    monkeypatch.setattr(rw, "random_covered_window", spy_random_window)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_owner = pool.submit(state._initial_data_position)
            assert owner_entered.wait(timeout=3.0)

            def run_follower():
                with track_activity("initial_position", "Opening ActProbe…", state=state, datasets=["ds1"], phase="reading index"):
                    return state._initial_data_position()

            f_follower = pool.submit(run_follower)
            for _ in range(50):
                snap = reg.snapshot(all_states=True)
                if any(a.get("waiting_on_lock") == "Waiting for initial view…" for a in snap):
                    observed_follower_wait = True
                    break
                time.sleep(0.02)
            allow_owner.set()
            assert f_owner.result(timeout=5.0) is not None
            assert f_follower.result(timeout=5.0) is not None
    finally:
        allow_owner.set()
        discard_bam_handle(str(bam_path))

    assert any(
        a["kind"] == "initial_position" and a["total"] == 2 and a["unit"] == "regions"
        for snap in observed_owner_acts
        for a in snap
    ), observed_owner_acts
    assert observed_follower_wait, "expected singleflight follower to report waiting_on_lock"
    assert reg.snapshot(all_states=True) == []

    # 2. Vectorized SV summary registers sv_summary with cluster progress and clears cleanly.
    sv_snaps: list[list[dict]] = []
    import services.sv_events as sv_mod
    real_classify = sv_mod.classify_allele_evidence

    def spy_classify(*args, **kwargs):
        if not sv_snaps:
            sv_snaps.append(reg.snapshot(all_states=True))
        return real_classify(*args, **kwargs)

    monkeypatch.setattr(sv_mod, "classify_allele_evidence", spy_classify)
    sv_reads = [
        {
            "id": f"r{i}",
            "reference_start": 10_000,
            "reference_end": 15_000,
            "file_chrom": "chr1",
            "sv": ([{"t": "D", "ref": 11_000, "len": 150}] if i < 6 else [{"t": "I", "ref": 13_000, "len": 120}] if i < 12 else []),
            "sv_evidence": ([{"t": "D", "ref": 11_000, "len": 150}] if i < 6 else [{"t": "I", "ref": 13_000, "len": 120}] if i < 12 else []),
            "sv_segments": [],
        }
        for i in range(20)
    ]
    assert sv_summary_for_reads(sv_reads, 10_000, 15_000, 50, chrom="chr1", fast=True) is not None
    assert sv_snaps and any(a["kind"] == "sv_summary" and a["phase"] == "computing SV summary" for a in sv_snaps[0]), sv_snaps
    assert reg.snapshot(all_states=True) == []

    # 3. Low-priority worker_slot queue reports waiting_on_lock when another low-priority full-set holds the slot.
    monkeypatch.setenv("FIBERBROWSER_BACKGROUND_WORKERS", "2")
    monkeypatch.setattr(BW, "_runtime_workers", 2)
    monkeypatch.setattr(BW, "_executor", None)
    monkeypatch.setattr(BW, "_low_priority_executor", None)
    monkeypatch.setattr(BW, "_low_priority_executor_workers", 0)
    slot_held = threading.Event()
    release_slot = threading.Event()
    observed_slot_wait = False

    def hold_low_slot():
        with BW.worker_slot(low_priority=True):
            slot_held.set()
            release_slot.wait(timeout=5.0)

    def wait_low_slot():
        with track_activity("reads_compact", "Loading reads…", state=state, dataset="ds1", phase="decoding reads"):
            with BW.worker_slot(low_priority=True):
                return True

    t1 = threading.Thread(target=hold_low_slot, daemon=True)
    t2 = threading.Thread(target=wait_low_slot, daemon=True)
    t1.start()
    try:
        assert slot_held.wait(timeout=3.0)
        t2.start()
        for _ in range(50):
            snap = reg.snapshot(all_states=True)
            if any(a.get("waiting_on_lock") == "Waiting for another job…" for a in snap):
                observed_slot_wait = True
                break
            time.sleep(0.02)
    finally:
        release_slot.set()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
    assert observed_slot_wait, "expected queued low_priority worker_slot to report waiting_on_lock"
    assert reg.snapshot(all_states=True) == []

    # 4. Pop-out materialization registers popout_materialize with total read count and clears cleanly.
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools_act"))
    pool_snaps: list[list[dict]] = []
    import services.signal_bam_input as sbi
    real_gap = sbi.terminal_gap_rejected

    def spy_gap(*args, **kwargs):
        pool_snaps.append(reg.snapshot(all_states=True))
        return real_gap(*args, **kwargs)

    monkeypatch.setattr(sbi, "terminal_gap_rejected", spy_gap)
    res = materialize_read_pool_bams(
        state,
        source_paths=[str(bam_path)],
        windows=[{"chrom": "chr1", "start": 20_000, "end": 22_500}],
        member_ids=names[:5],
        policy=ReadPolicy.capture(state),
    )
    assert res["reads"] == 5
    assert pool_snaps and any(a["kind"] == "popout_materialize" and a["total"] == 5 and a["unit"] == "reads" for a in pool_snaps[0]), pool_snaps
    assert reg.snapshot(all_states=True) == []


def test_compact_full_working_set_uses_parallel_workers_only_on_deep_bams(tmp_path, monkeypatch):
    """GET /api/reads/compact?full_working_set=true enables worker-process decoding on deep BAMs
    (>= 20k estimated reads) in both buffered and streaming paths, while leaving small BAMs and
    non-full_working_set interactive loads in-process."""
    import asyncio
    from types import SimpleNamespace
    import routers.reads as reads_router
    import services.parallel_reads as parallel_reads
    import services.read_route_helpers as routes
    import services.read_stream as read_stream

    bam_path = tmp_path / "deep.bam"
    _write_called_bam(bam_path, n_reads=10, chrom="chr1", chrom_len=50_000, start=10_000)

    state = SimpleNamespace(config={}, performance={"decode_workers": 4, "bam_threads": 2}, datasets={})
    monkeypatch.setattr("services.plasmid_reconcile.contig_links", lambda *a, **kw: {})
    monkeypatch.setattr("services.circular_genome.is_circular_chrom", lambda *a: False)
    monkeypatch.setattr(routes, "_bam_requires_wrap", lambda *a, **kw: False)

    calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        parallel_reads,
        "parallel_bam_reads",
        lambda path, chrom, start, end, options, workers, **kw: calls.append(("parallel", workers)) or [],
    )
    monkeypatch.setattr(
        routes,
        "build_compact_reads_from_bam",
        lambda *a, **kw: calls.append(("direct", 1)) or [],
    )

    est_value = {"n": 250_000}
    monkeypatch.setattr("services.read_sampling.estimate_reads", lambda *a, **kw: est_value["n"])

    # Buffered path (_compact_reads_with_priority):
    def fake_payload(**kwargs):
        routes.build_direct_bam_reads(state, str(bam_path), "chr1", 10_000, 12_000)
        return {"reads": [], "width": 2000}

    monkeypatch.setattr(reads_router, "compact_reads_payload_for_request", fake_payload)

    # 1. full_working_set=True on a deep BAM -> uses parallel_bam_reads across decode_workers.
    reads_router._compact_reads_with_priority(full_working_set=True)
    assert calls == [("parallel", 4)]
    assert routes.full_working_set_parallel.get() is False

    # 2. full_working_set=True on a small BAM -> stays in-process (no pool spawn overhead).
    calls.clear()
    est_value["n"] = 500
    reads_router._compact_reads_with_priority(full_working_set=True)
    assert calls == [("direct", 1)]

    # 3. full_working_set=False on a deep BAM -> stays in-process (ordinary interactive load).
    calls.clear()
    est_value["n"] = 250_000
    reads_router._compact_reads_with_priority(full_working_set=False)
    assert calls == [("direct", 1)]

    # 4. Streaming path (stream_reads_response): full_working_set=True on deep BAM -> parallel;
    #    prefetch=True -> never parallel even if full_working_set=True.
    async def drain_stream(prefetch: bool) -> None:
        resp = read_stream.stream_reads_response(
            fake_payload,
            {"start": 10_000, "end": 12_000, "dataset_id": "ds", "full_working_set": True},
            prefetch=prefetch,
        )
        async for _chunk in resp.body_iterator:
            pass

    calls.clear()
    asyncio.run(drain_stream(prefetch=False))
    assert calls == [("parallel", 4)]

    calls.clear()
    asyncio.run(drain_stream(prefetch=True))
    assert calls == [("direct", 1)]


def test_worker_decode_failure_propagates_no_partial_stream_or_cache(tmp_path, monkeypatch):
    """Open/decode errors in partitioned workers must propagate (never return an
    empty/partial cohort), producing _stream_error with no _stream_complete frame."""
    import asyncio
    import struct
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.packed_reads import decode_partition
    from test_read_binary import decode as decode_reads_frame
    import services.read_stream as read_stream

    bam_path = tmp_path / "fail.bam"
    _write_called_bam(bam_path, n_reads=5, chrom="chr1", chrom_len=50_000, start=10_000)

    class FailingBam:
        header = {"SQ": [{"SN": "chr1", "LN": 50_000}]}
        references = ("chr1",)
        def fetch(self, *args, **kwargs):
            raise OSError("injected disk read failure")

    # 1. Partitioned decode with open returning None raises OSError.
    tok = decode_partition.set((0, 2))
    try:
        with pytest.raises(OSError, match="Failed to open BAM"):
            build_compact_reads_from_bam(str(bam_path), "chr1", 10_000, 12_000, bam_handle_getter=lambda _p: None)
        with pytest.raises(OSError, match="injected disk read failure"):
            build_compact_reads_from_bam(str(bam_path), "chr1", 10_000, 12_000, bam_handle_getter=lambda _p: FailingBam())
    finally:
        decode_partition.reset(tok)

    # 2. Streaming response wraps worker failure into _stream_error and emits NO _stream_complete frame.
    async def collect_frames():
        def failing_build(**kwargs):
            raise OSError("worker decode failed")
        resp = read_stream.stream_reads_response(
            failing_build,
            {"start": 10_000, "end": 12_000, "dataset_id": "ds", "full_working_set": True},
        )
        raw = b""
        async for chunk in resp.body_iterator:
            raw += chunk
        frames = []
        pos = 0
        while pos + 4 <= len(raw):
            (size,) = struct.unpack_from("<I", raw, pos)
            pos += 4
            frames.append(decode_reads_frame(raw[pos:pos + size]))
            pos += size
        return frames

    frames = asyncio.run(collect_frames())
    assert len(frames) == 1
    assert frames[0].get("_stream_error")
    assert not frames[0].get("_stream_complete")


def test_named_speculative_prefetch_never_acquires_decode_pool(tmp_path, monkeypatch):
    """Named speculative prefetch (>= 3,000 IDs) must stay in-process and never
    acquire the worker decode pool, eliminating pool/priority deadlock with foreground full-set loads."""
    from types import SimpleNamespace
    import services.parallel_reads as parallel_reads
    import services.read_route_helpers as routes
    import services.read_sampling as read_sampling
    from services.read_stream import prefetch_scope

    bam_path = tmp_path / "named_prefetch.bam"
    _write_called_bam(bam_path, n_reads=10, chrom="chr1", chrom_len=50_000, start=10_000)

    state = SimpleNamespace(config={}, performance={"decode_workers": 4, "bam_threads": 2}, datasets={})
    monkeypatch.setattr("services.plasmid_reconcile.contig_links", lambda *a, **kw: {})
    monkeypatch.setattr("services.circular_genome.is_circular_chrom", lambda *a: False)
    monkeypatch.setattr(routes, "_bam_requires_wrap", lambda *a, **kw: False)
    monkeypatch.setattr(routes, "_live_nuc_outputs", lambda *a, **kw: False)
    monkeypatch.setattr(parallel_reads, "parallel_bam_reads", lambda *a, **kw: pytest.fail("speculative read entered parallel pool"))
    direct_calls = []
    monkeypatch.setattr(routes, "build_compact_reads_from_bam", lambda *a, **kw: direct_calls.append(1) or [])

    ids = frozenset(f"read_{i}" for i in range(routes.NAMED_PARALLEL_MIN_IDS + 50))
    sampler = read_sampling.Sampler(level=0, only_ids=ids, exact_ids=True)
    monkeypatch.setattr(read_sampling, "active_sampler", lambda: sampler)
    nd_tok = read_sampling.named_decode.set(True)
    try:
        with prefetch_scope(threading.Event()):
            routes.build_direct_bam_reads(state, str(bam_path), "chr1", 10_000, 12_000)
    finally:
        read_sampling.named_decode.reset(nd_tok)
    assert direct_calls == [1]


def test_background_executor_submit_failure_cleans_flight_and_activity(monkeypatch):
    """If pool submission raises (e.g. executor shutdown race), _join must clean up
    the singleflight entry and end its activity handle so later requests start fresh."""
    import services.background_work as BW
    from services.server_activity import get_registry

    reg = get_registry()
    before_ids = {a["id"] for a in reg.snapshot(all_states=True)}
    key = ("submit_fail_test", time.monotonic_ns())

    def boom(*_args, **_kwargs):
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(BW, "_submit_to_pool", boom)
    with pytest.raises(RuntimeError, match="after shutdown"):
        BW._join(
            key, lambda: 1, (), {}, None, False,
            activity={"kind": "analysis", "label": "Test submit fail", "phase": "queued"},
        )
    assert not BW.in_flight(key)
    after_ids = {a["id"] for a in reg.snapshot(all_states=True)}
    assert after_ids - before_ids == set()


def test_reused_popout_artifact_retained_under_build_lock(tmp_path, monkeypatch):
    """Reusing an artifact with retain_ref=True protects it when another pop-out
    holding the prior ref closes before the new pool registers."""
    import os
    from services.read_policy import ReadPolicy
    from services.read_pools import (
        ReadPoolRecord,
        materialize_read_pool_bams,
        register_pool_record,
        release_pool,
    )

    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools_ref"))
    bam_path = tmp_path / "src_ref.bam"
    names = _write_called_bam(bam_path, n_reads=12, chrom="chr1", chrom_len=50_000, start=10_000)
    state = BrowserState(None)
    state.add_dataset("src", str(bam_path), label="Src")
    policy = ReadPolicy.capture(state)
    win = [{"chrom": "chr1", "start": 10_000, "end": 12_500}]

    mat1 = materialize_read_pool_bams(state, [str(bam_path)], win, names[:4], policy=policy, retain_ref=True)
    rec1 = ReadPoolRecord(
        dataset_id="p1", metadata={}, members=frozenset(names[:4]), starting_members=frozenset(names[:4]),
        fit_members=frozenset(names[:4]), windows=win, source_paths=[str(bam_path)], source_fingerprints={},
        materialized_dir=mat1["dir"], materialized_paths=mat1["paths"], artifact_key=mat1["artifact_key"],
        source_policy=policy.as_dict(),
    )
    register_pool_record(state, rec1, transfer_artifact_ref=True)

    # Reuse artifact for p2 with retain_ref=True, then close p1 BEFORE registering p2.
    mat2 = materialize_read_pool_bams(state, [str(bam_path)], win, names[:4], policy=policy, retain_ref=True)
    assert mat2["reused"] is True
    release_pool(state, "p1")
    assert os.path.isdir(mat2["dir"]) and all(os.path.isfile(p) for p in mat2["paths"])

    rec2 = ReadPoolRecord(
        dataset_id="p2", metadata={}, members=frozenset(names[:4]), starting_members=frozenset(names[:4]),
        fit_members=frozenset(names[:4]), windows=win, source_paths=[str(bam_path)], source_fingerprints={},
        materialized_dir=mat2["dir"], materialized_paths=mat2["paths"], artifact_key=mat2["artifact_key"],
        source_policy=policy.as_dict(),
    )
    register_pool_record(state, rec2, transfer_artifact_ref=True)
    assert os.path.isdir(mat2["dir"])
    # Closing p2 now drops the last ref and removes the cache dir cleanly.
    release_pool(state, "p2")
    assert not os.path.exists(mat2["dir"])


def test_buffered_prefetch_runs_as_speculative_not_foreground(tmp_path, monkeypatch):
    """Buffered GET /api/reads/compact?prefetch=true&full_working_set=true must
    run under prefetch_scope outside interactive_read(), without parallel worker opt-in, and without
    replacing the current viewport."""
    from fastapi import FastAPI
    from starlette.testclient import TestClient
    import routers.reads as reads_router
    from services.background_work import is_interactive_read, is_speculative_read
    from services.read_route_helpers import full_working_set_parallel
    from services.read_stream import is_prefetch
    from state.dependencies import get_state

    bam_path = tmp_path / "pref.bam"
    _write_called_bam(bam_path, n_reads=10, chrom="chr1", chrom_len=50_000, start=10_000)
    state = BrowserState(None)
    state.add_dataset("ds", str(bam_path), label="Pref")
    state.current_chrom = "chr1"
    state.current_start = 1_000
    state.current_end = 2_000

    observed = {}
    real_payload = reads_router.compact_reads_payload_for_request

    def spy_payload(**kwargs):
        observed["is_prefetch"] = is_prefetch()
        observed["is_speculative"] = is_speculative_read()
        observed["is_interactive"] = is_interactive_read()
        observed["full_parallel"] = full_working_set_parallel.get()
        return real_payload(**kwargs)

    monkeypatch.setattr(reads_router, "compact_reads_payload_for_request", spy_payload)
    app = FastAPI()
    app.include_router(reads_router.router)
    app.dependency_overrides[get_state] = lambda: state
    with TestClient(app) as client:
        resp = client.get(
            "/api/reads/compact",
            params={
                "chrom": "chr1", "start": 10_000, "end": 12_000,
                "dataset_id": "ds", "prefetch": "true", "full_working_set": "true",
            },
        )
    assert resp.status_code == 200
    assert observed == {
        "is_prefetch": True,
        "is_speculative": True,
        "is_interactive": False,
        "full_parallel": False,
    }
    assert (state.current_chrom, state.current_start, state.current_end) == ("chr1", 1_000, 2_000)


def test_transient_bam_open_failure_not_negative_cached_for_initial_position(tmp_path, monkeypatch):
    """A transient BAM open failure during startup initial-position probing returns
    reason='open_failed' and must NOT negative-cache None, so the next call succeeds once openable."""
    import services.random_window as rw

    bam_path = tmp_path / "transient.bam"
    _write_called_bam(bam_path, n_reads=30, chrom="chr1", chrom_len=50_000, start=15_000)
    state = BrowserState(None)
    state.add_dataset("ds", str(bam_path), label="Transient")

    fail_open = {"on": True}
    real_getter = rw._probe_bam_getter

    def flaky_getter():
        inner = real_getter()
        def _get(path):
            if fail_open["on"]:
                return None
            return inner(path)
        return _get

    monkeypatch.setattr(rw, "_probe_bam_getter", flaky_getter)
    first = state._initial_data_position()
    assert first is None
    assert getattr(state, "_initial_data_position_cache", None) is None

    fail_open["on"] = False
    second = state._initial_data_position()
    assert second is not None and second["chrom"] == "chr1"


def test_compact_all_two_datasets_first_paint_and_background(tmp_path):
    """H1 regression: real GET /api/reads/compact_all across two datasets succeeds for normal,
    first_paint=true, and background=true requests without NameError."""
    from fastapi import FastAPI
    import routers.reads as reads_router

    bam_a = tmp_path / "a.bam"
    bam_b = tmp_path / "b.bam"
    _write_called_bam(bam_a, n_reads=15, chrom="chr1", chrom_len=50_000, start=10_000, prefix="a")
    _write_called_bam(bam_b, n_reads=15, chrom="chr1", chrom_len=50_000, start=10_000, prefix="b")

    state = BrowserState(None)
    state.add_dataset("ds_a", str(bam_a), label="A")
    state.add_dataset("ds_b", str(bam_b), label="B")

    local_app = FastAPI()
    local_app.include_router(reads_router.router)
    local_app.dependency_overrides[get_state] = lambda: state
    with TestClient(local_app) as client:
        for extra in ({}, {"first_paint": "true"}, {"background": "true"}):
            resp = client.get(
                "/api/reads/compact_all",
                params={"chrom": "chr1", "start": 10_000, "end": 12_500, "dataset_ids": "ds_a,ds_b", **extra},
            )
            assert resp.status_code == 200, (extra, resp.text)
            body = resp.json()
            assert set(body.get("datasets", {}).keys()) == {"ds_a", "ds_b"}, body


def test_partitioned_decode_raises_on_missing_bam_or_index_but_allows_missing_chrom(tmp_path):
    """H2 regression: partitioned worker decodes fail loudly on missing BAM or missing index,
    while preserving empty results when a valid indexed BAM simply lacks the requested chromosome."""
    import os
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.packed_reads import decode_partition

    valid_bam = tmp_path / "valid.bam"
    _write_called_bam(valid_bam, n_reads=5, chrom="chr1", chrom_len=50_000, start=10_000)

    unindexed_bam = tmp_path / "no_idx.bam"
    _write_called_bam(unindexed_bam, n_reads=5, chrom="chr1", chrom_len=50_000, start=10_000)
    os.unlink(str(unindexed_bam) + ".bai")

    tok = decode_partition.set((0, 2))
    try:
        with pytest.raises(FileNotFoundError, match="BAM file not found"):
            build_compact_reads_from_bam(str(tmp_path / "missing.bam"), "chr1", 10_000, 12_000)
        with pytest.raises(FileNotFoundError, match="BAM index not found"):
            build_compact_reads_from_bam(str(unindexed_bam), "chr1", 10_000, 12_000)
        # Valid indexed BAM lacking chr99 returns empty without raising.
        assert build_compact_reads_from_bam(str(valid_bam), "chr99", 10_000, 12_000) == []
    finally:
        decode_partition.reset(tok)


def test_sv_junction_preserves_input_order_and_prunes_incompatible_query_buckets():
    """M1 + M2 regression: junction_evidence selects the exact earliest input-order right segment
    matching 3.1.7 semantics AND prunes dense overlapping-position buckets by query coordinate."""
    from services.sv_events import junction_evidence

    # M1 deletion tie: input order puts pos=11204 BEFORE pos=11200; both match within tol.
    del_read = {
        "sv_segments": [
            {"chrom": "chr1", "strand": "+", "query_length": 4000, "mapq": 60, "pos": 10000, "cigar_ref_len": 1000, "q_start": 0, "q_end": 1000},
            {"chrom": "chr1", "strand": "+", "query_length": 4000, "mapq": 60, "pos": 11204, "cigar_ref_len": 1000, "q_start": 1000, "q_end": 2000},
            {"chrom": "chr1", "strand": "+", "query_length": 4000, "mapq": 60, "pos": 11200, "cigar_ref_len": 1000, "q_start": 1000, "q_end": 2000},
        ]
    }
    ev_del = junction_evidence(del_read, "D", 11000, 200, chrom="chr1")
    assert ev_del is not None and ev_del["junction"][1]["pos"] == 11204

    # M1 insertion tie: input order puts pos=11004, q_start=1204 BEFORE pos=11000, q_start=1200.
    ins_read = {
        "sequence_span": [0, 3000],
        "sv_evidence": [{"t": "S", "ref": 11000, "len": 200}],
        "sv_segments": [
            {"chrom": "chr1", "strand": "+", "query_length": 4000, "mapq": 60, "pos": 10000, "cigar_ref_len": 1000, "q_start": 0, "q_end": 1000},
            {"chrom": "chr1", "strand": "+", "query_length": 4000, "mapq": 60, "pos": 11004, "cigar_ref_len": 1000, "q_start": 1204, "q_end": 2204},
            {"chrom": "chr1", "strand": "+", "query_length": 4000, "mapq": 60, "pos": 11000, "cigar_ref_len": 1000, "q_start": 1200, "q_end": 2200},
        ],
    }
    ev_ins = junction_evidence(ins_read, "I", 11000, 200, chrom="chr1")
    assert ev_ins is not None
    assert ev_ins["junction"][1]["pos"] == 11004
    assert ev_ins["junction"][1]["q_start"] == 1204

    # M2 dense overlapping-position adversarial test: 150 lefts and 150 rights at SAME target pos
    # with incompatible query gaps must stay O(S log S), not O(S^2).
    class _CountingSeg(dict):
        lookups = 0
        def __getitem__(self, k):
            if k == "q_start":
                _CountingSeg.lookups += 1
            return super().__getitem__(k)

    _CountingSeg.lookups = 0
    lefts = [
        _CountingSeg(chrom="chr1", strand="+", query_length=50000, mapq=60, pos=10000, cigar_ref_len=1000, q_start=0, q_end=1000 + i * 200)
        for i in range(150)
    ]
    rights = [
        _CountingSeg(chrom="chr1", strand="+", query_length=50000, mapq=60, pos=11200, cigar_ref_len=1000, q_start=40000 + i * 200, q_end=41000 + i * 200)
        for i in range(150)
    ]
    assert junction_evidence({"sv_segments": lefts + rights}, "D", 11000, 200, chrom="chr1") is None
    assert _CountingSeg.lookups < 2000, f"quadratic dense-bucket scan detected: {_CountingSeg.lookups} lookups"


def test_mixed_wrong_chrom_and_transient_open_failure_not_negative_cached(tmp_path, monkeypatch):
    """M3 regression: if one dataset maps to another assembly and the only compatible dataset
    transiently fails to open, _no_reachable_reads returns open_failed (never cached contig_mismatch)."""
    import services.random_window as rw

    bam_wrong = tmp_path / "wrong_asm.bam"
    bam_ok = tmp_path / "good_asm.bam"
    _write_called_bam(bam_wrong, n_reads=10, chrom="chrOther", chrom_len=50_000, start=10_000)
    _write_called_bam(bam_ok, n_reads=20, chrom="chr1", chrom_len=50_000, start=15_000)

    state = BrowserState(None)
    state.current_genome = "test_asm"
    state.chroms = [SimpleNamespace(name="chr1", size=50_000)]
    state.add_dataset("wrong", str(bam_wrong), label="Wrong")
    state.add_dataset("good", str(bam_ok), label="Good")

    fail_good = {"on": True}
    real_getter = rw._probe_bam_getter

    def flaky_getter():
        inner = real_getter()
        def _get(path):
            if fail_good["on"] and path == str(bam_ok):
                return None
            return inner(path)
        return _get

    monkeypatch.setattr(rw, "_probe_bam_getter", flaky_getter)
    assert state._initial_data_position() is None
    assert getattr(state, "_initial_data_position_cache", None) is None

    fail_good["on"] = False
    pos = state._initial_data_position()
    assert pos is not None and pos["chrom"] == "chr1"


def test_probe_private_bam_handles_are_bounded_by_lru_cap(tmp_path, monkeypatch):
    """M5 regression: opening more BAM paths than _MAX_PROBE_HANDLES during a startup probe
    evicts and closes old handles instead of accumulating unbounded open descriptors."""
    import services.random_window as rw

    monkeypatch.setattr(rw, "_MAX_PROBE_HANDLES", 3)
    bams = []
    for i in range(6):
        p = tmp_path / f"p{i}.bam"
        _write_called_bam(p, n_reads=2, chrom="chr1", chrom_len=50_000, start=10_000)
        bams.append(str(p))

    with rw.initial_position_probe_scope(budget_s=5.0) as scope:
        getter = rw._probe_bam_getter()
        for p in bams:
            assert getter(p) is not None
            assert len(scope["handles"]) <= 3
    assert len(scope["handles"]) == 0


def test_parallel_decode_pool_prioritizes_foreground_over_low_priority():
    """M10 regression: a waiting foreground decode is admitted ahead of a waiting low-priority
    background full-set decode when the decode pool frees up."""
    import services.background_work as BW
    import services.parallel_reads as PR

    order: list[str] = []
    low_waiting = threading.Event()
    fg_waiting = threading.Event()

    # Hold exclusive decode slot so both threads block in _enter_pool.
    PR._enter_pool(1, None)
    try:
        def run_low():
            tok = BW._low_priority_work.set(True)
            try:
                low_waiting.set()
                PR._enter_pool(2, 2)
                order.append("low")
                PR._leave_pool(2, 2)
            finally:
                BW._low_priority_work.reset(tok)

        def run_fg():
            fg_waiting.set()
            PR._enter_pool(2, 2)
            order.append("fg")
            time.sleep(0.05)
            PR._leave_pool(2, 2)

        t_low = threading.Thread(target=run_low, daemon=True)
        t_fg = threading.Thread(target=run_fg, daemon=True)
        t_low.start()
        assert low_waiting.wait(timeout=2.0)
        time.sleep(0.05)
        t_fg.start()
        assert fg_waiting.wait(timeout=2.0)
        time.sleep(0.05)
    finally:
        PR._leave_pool(1, None)

    t_low.join(timeout=3.0)
    t_fg.join(timeout=3.0)
    assert order == ["fg", "low"], order
