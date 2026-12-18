"""Cold cluster-refill loads (post-3.1.4): a large named load decodes on the decode workers, and its SV summary can
follow the reads. Each path returns exactly what the in-thread named load returns."""
from __future__ import annotations

import random

import pytest

from realpath_helpers import DEMO_BAM, state_client

Q = "chrom=chr19&start=47514500&end=47518500"

pytestmark = pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")


def _clear(state):
    state._methylation_cache = {}
    for name in ("_named_rows_cache", "_named_sv_memo"):
        state.__dict__.pop(name, None)
    for name in ("_broad_cache", "_working_set_cache"):
        getattr(state, name).clear()


def _picked(client, n=400):
    every = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&min_footprints=0&hide_terminal_gaps=false"
                       f"&spanning=false").json()["reads"]
    names = sorted({r["id"] for r in every})
    return random.Random(11).sample(names, n) + ["not-a-read"]


def test_named_load_on_decode_workers_returns_exactly_the_in_thread_load(standalone_app, monkeypatch):
    from services import read_route_helpers, parallel_reads
    calls = []
    real = parallel_reads.parallel_bam_reads
    monkeypatch.setattr(parallel_reads, "parallel_bam_reads", lambda *a, **k: calls.append(a[4].get("_named_decode")) or real(*a, **k))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        picked = _picked(client)
        sid = client.post("/api/read_sets", json={"ids": picked}).json()["set_id"]
        for params in ("min_footprints=0&hide_terminal_gaps=false&spanning=false",
                       "min_footprints=5&hide_terminal_gaps=true&terminal_gap_threshold=500&spanning=true",
                       "min_footprints=20&hide_terminal_gaps=true&terminal_gap_threshold=500&max_terminal_gap=500&spanning=false",
                       "min_footprints=5&hide_terminal_gaps=true&terminal_gap_threshold=100&max_terminal_gap=100&spanning=true",
                       "min_footprints=0&min_fp_quality=100&include_duplicates=true&hide_terminal_gaps=false&spanning=false"):
            url = f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=120&include_layers=true&{params}&filter_set={sid}"
            out = {}
            for mode, workers, threshold in (("thread", 1, 10**9), ("workers", 3, 1)):
                _clear(state)
                calls.clear()
                monkeypatch.setattr(read_route_helpers, "NAMED_PARALLEL_MIN_IDS", threshold)
                monkeypatch.setitem(state.performance, "decode_workers", workers)
                out[mode] = client.get(url).json()
                assert calls == ([True] if mode == "workers" else []), (mode, calls)
            a, b = out["thread"], out["workers"]
            assert a["reads"] == b["reads"], params
            for field in ("working_count", "total_in_scope", "total_overlapping", "total_spanning", "sv_summary"):
                assert a.get(field) == b.get(field), (params, field)


def test_deferred_sv_summary_is_the_inline_one(standalone_app, monkeypatch, tmp_path):
    from services import read_endpoint
    from sv_fixtures import CHROM, VIEW, write_sv_bam
    bam = write_sv_bam(tmp_path / "sv.bam")
    q = f"chrom={CHROM}&start={VIEW[0]}&end={VIEW[1]}"
    with state_client(standalone_app, {"sv": str(bam)}) as (client, state):
        every = client.get(f"/api/reads/compact?{q}&dataset_id=sv&max_reads=0&min_footprints=0&spanning=false").json()["reads"]
        names = sorted({r["id"] for r in every})
        picked = names[: max(3, len(names) - 2)] + ["not-a-read"]
        ids = ",".join(picked)
        paths = set()
        for params in ("min_footprints=0&spanning=false", "min_footprints=0&spanning=false&min_sv_len=30",
                       "min_footprints=0&spanning=false&hide_terminal_gaps=true&terminal_gap_threshold=500"):
            url = f"/api/reads/compact?{q}&dataset_id=sv&max_reads=5&include_layers=true&{params}&filter_ids={ids}"
            _clear(state)
            inline = client.get(url).json()
            assert inline.get("sv_summary") and "sv_summary_deferred" not in inline
            # Below the threshold: inline as ever.
            _clear(state)
            assert "sv_summary_deferred" not in client.get(url + "&defer_sv_summary=true").json()
            monkeypatch.setattr(read_endpoint, "NAMED_SV_DEFER_MIN_READS", 1)
            _clear(state)
            first = client.get(url + "&defer_sv_summary=true").json()
            paths |= {k for k in first["server_timings"] if k in ("named_ids", "direct_named_ids")}
            assert first.get("sv_summary_deferred") is True and "sv_summary" not in first, first["server_timings"]
            assert first["reads"] == inline["reads"]
            for field in ("working_count", "total_in_scope", "total_overlapping", "total_spanning"):
                assert first[field] == inline[field], field
            assert first.get("sv_summary_key")
            follow = client.get(url + f"&sv_summary_only=true&sv_summary_key={first['sv_summary_key']}").json()
            assert set(follow) <= {"dataset_id", "sv_summary", "server_timings"}
            assert follow["sv_summary"] == inline["sv_summary"]
            # A key of other reads or another policy: no summary, said stale.
            stale = client.get(url + "&sv_summary_only=true&sv_summary_key=0123").json()
            assert stale.get("sv_summary_stale") is True and "sv_summary" not in stale
            # The rows the first load decoded (named rows, or the direct path's named cache entry).
            t = follow["server_timings"]
            assert t.get("named_decoded_ids") == 0 or t.get("direct_cache_hit") == 1.0, t
            # Kept now: the next load of these reads has it inline.
            again = client.get(url + "&defer_sv_summary=true").json()
            assert again["sv_summary"] == inline["sv_summary"] and "sv_summary_deferred" not in again
            monkeypatch.setattr(read_endpoint, "NAMED_SV_DEFER_MIN_READS", 3000)
        assert paths == {"named_ids", "direct_named_ids"}, paths   # both load paths


@pytest.mark.parametrize("min_sv_len", [30, 50, 300])
def test_sv_summary_fast_count_is_the_classified_one(standalone_app, monkeypatch, tmp_path, min_sv_len):
    """Reads with no SV event, segment or other alignment are counted from their alignment (reference or not
    informative) instead of classified one by one: the summary is the same, field for field."""
    import functools
    from services import read_endpoint, sv_events
    from sv_fixtures import CHROM, VIEW, write_sv_bam
    bam = write_sv_bam(tmp_path / "sv.bam")
    with state_client(standalone_app, {"sv": str(bam)}) as (client, state):
        for view in (VIEW, (VIEW[0] + 1500, VIEW[1] - 2500), (9_000, 11_000)):
            url = (f"/api/reads/compact?chrom={CHROM}&start={view[0]}&end={view[1]}&dataset_id=sv&max_reads=0"
                   f"&min_footprints=0&spanning=false&min_sv_len={min_sv_len}")
            out = {}
            for fast in (True, False):
                _clear(state)
                monkeypatch.setattr(read_endpoint, "sv_summary_for_reads",
                                    functools.partial(sv_events.sv_summary_for_reads, fast=fast))
                out[fast] = client.get(url).json().get("sv_summary")
            assert out[True] == out[False], view
            if view == VIEW:
                assert out[True] and out[True]["clusters"] and any(c["informative"] > c["support"] for c in out[True]["clusters"])


def _reference_layer_projection(layer, offset, width):
    """The projection's per-interval loop as it was before the whole-track and stacked-row paths (reference)."""
    out, kept = [], []
    intervals = list(layer["intervals"])
    for idx, iv in enumerate(intervals):
        a, b = max(iv[0] - offset, 0), min(iv[1] - offset, width)
        if b <= a:
            continue
        out.append([a, b, iv[2]])
        kept.append(idx)
    if not out:
        return None
    res = {"intervals": out}
    if layer.get("qualities") is not None:
        res["qualities"] = [[track[i] if i < len(track) else 0 for i in kept] for track in layer["qualities"]]
    return res


@pytest.mark.parametrize("seed", range(40))
def test_layer_projection_fast_paths_match_the_per_interval_loop(seed):
    """Whole quality tracks (every interval in view) and stacked column rows give exactly the loop's values,
    for list and IntColumn layers, short tracks and partly visible layers."""
    import numpy as np
    from services.read_columns import IntColumn
    from services.working_sets import _project_layer_intervals
    rng = random.Random(seed)
    n = rng.randint(1, 30)
    starts = sorted(rng.sample(range(0, 5000), n))
    ivs = [[s, s + rng.randint(1, 150), rng.randint(1, 150)] for s in starts]
    tracks = [[rng.randint(0, 255) for _ in range(n - (rng.random() < 0.3) * rng.randint(0, n))] for _ in range(rng.randint(1, 3))]
    offset, width = rng.choice(((0, 6000), (-50, 7000), (rng.randint(0, 2500), rng.randint(500, 3000))))
    for as_column in (False, True):
        layer = {"intervals": IntColumn(np.array(ivs, dtype=np.int64)) if as_column else [list(iv) for iv in ivs],
                 "qualities": [IntColumn(np.array(t, dtype=np.int64)) for t in tracks] if as_column else tracks}
        got = _project_layer_intervals(layer, offset, width, index_intervals=False)
        want = _reference_layer_projection({"intervals": ivs, "qualities": tracks}, offset, width)
        if want is None:
            assert got is None
            continue
        assert got["intervals"] == want["intervals"], (seed, as_column)
        assert got["qualities"] == want["qualities"], (seed, as_column)
        assert all(type(v) is int for row in got["intervals"] for v in row)
        assert all(type(v) is int for t in got["qualities"] for v in t)



def test_sv_follow_up_never_holds_up_the_next_load(standalone_app, monkeypatch, tmp_path):
    """While a deferred SV summary is still computing (its follow-up request), the next hide/show load of other
    reads answers; the follow-up then finishes with the whole summary."""
    import threading
    from services import read_endpoint, sv_events
    from sv_fixtures import CHROM, VIEW, write_sv_bam
    bam = write_sv_bam(tmp_path / "sv.bam")
    q = f"chrom={CHROM}&start={VIEW[0]}&end={VIEW[1]}"
    with state_client(standalone_app, {"sv": str(bam)}) as (client, state):
        every = client.get(f"/api/reads/compact?{q}&dataset_id=sv&max_reads=0&min_footprints=0&spanning=false").json()["reads"]
        names = sorted({r["id"] for r in every})
        base = f"/api/reads/compact?{q}&dataset_id=sv&max_reads=5&include_layers=true&min_footprints=0&spanning=false"
        big, other = base + "&filter_ids=" + ",".join(names), base + "&filter_ids=" + ",".join(names[:3])
        _clear(state)
        inline = client.get(big).json()["sv_summary"]
        assert inline and inline["clusters"]
        monkeypatch.setattr(read_endpoint, "NAMED_SV_DEFER_MIN_READS", len(names))
        _clear(state)
        assert client.get(big + "&defer_sv_summary=true").json().get("sv_summary_deferred") is True
        real = sv_events.sv_summary_for_reads
        entered, release = threading.Event(), threading.Event()
        gated = []

        def held(reads, *a, **k):
            if not gated:
                gated.append(len(reads))
                entered.set()
                assert release.wait(30)
            return real(reads, *a, **k)
        monkeypatch.setattr(read_endpoint, "sv_summary_for_reads", held)
        follow = {}
        worker = threading.Thread(target=lambda: follow.update(client.get(big + "&sv_summary_only=true").json()))
        worker.start()
        try:
            assert entered.wait(30)
            nxt = client.get(other + "&defer_sv_summary=true").json()   # below the threshold: its summary inline
            assert not release.is_set() and len(nxt["reads"]) == 3 and "sv_summary" in nxt
        finally:
            release.set()
            worker.join(60)
        assert len(gated) == 1
        assert follow["sv_summary"] == inline



def test_named_load_on_decode_workers_keeps_sv_molecules_whole(standalone_app, monkeypatch, tmp_path):
    """Split, supplementary and deletion molecules (the SV fixture): the workers' named decode gives the in-thread
    rows, totals and SV summary (each worker passes over the other names, never over a molecule's other records)."""
    from services import read_route_helpers, parallel_reads
    from sv_fixtures import CHROM, VIEW, write_sv_bam
    calls = []
    real = parallel_reads.parallel_bam_reads
    monkeypatch.setattr(parallel_reads, "parallel_bam_reads", lambda *a, **k: calls.append(1) or real(*a, **k))
    bam = write_sv_bam(tmp_path / "sv.bam")
    q = f"chrom={CHROM}&start={VIEW[0]}&end={VIEW[1]}"
    with state_client(standalone_app, {"sv": str(bam)}) as (client, state):
        every = client.get(f"/api/reads/compact?{q}&dataset_id=sv&max_reads=0&min_footprints=0&spanning=false").json()["reads"]
        names = sorted({r["id"] for r in every})
        for picked in (names, names[1::2] + ["not-a-read"]):
            url = (f"/api/reads/compact?{q}&dataset_id=sv&max_reads=7&include_layers=true&min_footprints=0"
                   f"&spanning=false&filter_ids={','.join(picked)}")
            out = {}
            for mode, workers, threshold in (("thread", 1, 10**9), ("workers", 3, 1)):
                _clear(state)
                monkeypatch.setattr(read_route_helpers, "NAMED_PARALLEL_MIN_IDS", threshold)
                monkeypatch.setitem(state.performance, "decode_workers", workers)
                calls.clear()
                out[mode] = client.get(url).json()
                assert calls == ([1] if mode == "workers" else []), mode
            a, b = out["thread"], out["workers"]
            assert a["reads"] == b["reads"]
            for field in ("working_count", "total_in_scope", "total_overlapping", "total_spanning", "sv_summary"):
                assert a.get(field) == b.get(field), field
            assert a["sv_summary"] and a["sv_summary"]["clusters"]


def test_cancelled_sv_follow_up_stops_and_keeps_nothing(standalone_app, monkeypatch, tmp_path):
    """The SV band's follow-up (sv_summary_only) stops at its next cluster when its client goes (a hide/show
    change aborts it); nothing partial is kept, and the next follow-up gives the whole summary."""
    import threading
    from services import read_endpoint, sv_events
    from services.background_work import cancel_scope
    from sv_fixtures import CHROM, VIEW, write_sv_bam
    bam = write_sv_bam(tmp_path / "sv.bam")
    q = f"chrom={CHROM}&start={VIEW[0]}&end={VIEW[1]}"
    with state_client(standalone_app, {"sv": str(bam)}) as (client, state):
        every = client.get(f"/api/reads/compact?{q}&dataset_id=sv&max_reads=0&min_footprints=0&spanning=false").json()["reads"]
        ids = ",".join(sorted({r["id"] for r in every}))
        url = f"/api/reads/compact?{q}&dataset_id=sv&max_reads=5&include_layers=true&min_footprints=0&spanning=false&filter_ids={ids}"
        _clear(state)
        inline = client.get(url).json()["sv_summary"]
        assert inline and inline["clusters"]
        monkeypatch.setattr(read_endpoint, "NAMED_SV_DEFER_MIN_READS", 1)
        _clear(state)
        assert client.get(url + "&defer_sv_summary=true").json().get("sv_summary_deferred") is True
        real = sv_events.sv_summary_for_reads
        gone = threading.Event()
        gone.set()
        stopped = []

        def cancelled_client(*a, **k):
            with cancel_scope(gone):
                try:
                    return real(*a, **k)
                except BaseException as error:
                    stopped.append(type(error).__name__)
                    raise
        monkeypatch.setattr(read_endpoint, "sv_summary_for_reads", cancelled_client)
        cut = client.get(url + "&sv_summary_only=true")
        assert stopped == ["Cancelled"]
        assert "sv_summary" not in (cut.json() if cut.headers.get("content-type", "").startswith("application/json") else {})
        monkeypatch.setattr(read_endpoint, "sv_summary_for_reads", real)
        follow = client.get(url + "&sv_summary_only=true").json()
        assert follow["sv_summary"] == inline


def test_follow_up_after_a_filter_change_is_stale(standalone_app, monkeypatch, tmp_path):
    """A quality filter set between a deferred load and its follow-up (another window of the session) changes the
    reads the summary would count: the follow-up says stale instead of counting them."""
    from services import read_endpoint
    from sv_fixtures import CHROM, VIEW, write_sv_bam
    bam = write_sv_bam(tmp_path / "sv.bam")
    q = f"chrom={CHROM}&start={VIEW[0]}&end={VIEW[1]}"
    with state_client(standalone_app, {"sv": str(bam)}) as (client, state):
        every = client.get(f"/api/reads/compact?{q}&dataset_id=sv&max_reads=0&min_footprints=0&spanning=false").json()["reads"]
        names = sorted({r["id"] for r in every})
        url = (f"/api/reads/compact?{q}&dataset_id=sv&max_reads=5&include_layers=true&min_footprints=0&spanning=false"
               f"&filter_ids={','.join(names)}")
        monkeypatch.setattr(read_endpoint, "NAMED_SV_DEFER_MIN_READS", 1)
        _clear(state)
        first = client.get(url + "&defer_sv_summary=true").json()
        key = first["sv_summary_key"]
        assert client.get(url + f"&sv_summary_only=true&sv_summary_key={key}").json().get("sv_summary") is not None
        # Another read set now (the view's reads changed under the same request): stale.
        fewer = url.replace(",".join(names), ",".join(names[:-2]))
        assert client.get(fewer + f"&sv_summary_only=true&sv_summary_key={key}").json().get("sv_summary_stale") is True


def test_sv_memo_tells_libraries_apart():
    """The SV memo's reads digest names each record by library, analysis id and alignment: two libraries' reads with
    one QNAME are different reads."""
    from services.read_endpoint import sv_reads_digest
    a = [{"id": "r1", "library_id": "A", "analysis_id": "A:r1", "reference_start": 10, "reference_end": 90}]
    b = [{"id": "r1", "library_id": "B", "analysis_id": "B:r1", "reference_start": 10, "reference_end": 90}]
    assert sv_reads_digest(a) != sv_reads_digest(b)
    assert sv_reads_digest(a + b) == sv_reads_digest(b + a)


def test_named_load_with_live_nuc_outputs_decodes_in_process(standalone_app, monkeypatch):
    """Nucleosome outputs computed in this process (services/nuc store) join rows where they are decoded: a large
    named load of a file that has them never goes to the spawned decode workers, which do not hold them."""
    from services import read_route_helpers, parallel_reads
    from services.nuc.store import STORE
    calls = []
    real = parallel_reads.parallel_bam_reads
    monkeypatch.setattr(parallel_reads, "parallel_bam_reads", lambda *a, **k: calls.append(1) or real(*a, **k))
    monkeypatch.setattr(read_route_helpers, "NAMED_PARALLEL_MIN_IDS", 1)
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        monkeypatch.setitem(state.performance, "decode_workers", 3)
        picked = _picked(client, 50)
        url = (f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=20&include_layers=true&min_footprints=0"
               f"&hide_terminal_gaps=false&spanning=false&filter_ids={','.join(picked)}")
        _clear(state)
        client.get(url)
        assert calls == [1]
        monkeypatch.setattr(STORE, "has_rows", lambda path: True)
        _clear(state)
        calls.clear()
        client.get(url)
        assert calls == []


def _seek_spy(monkeypatch):
    """Counts of seek reads that succeeded / were abandoned (services/record_offsets.seek_named)."""
    from services import record_offsets
    seen = {"seek": 0, "abandoned": 0}
    real = record_offsets.seek_named

    def spy(*a, **k):
        out = real(*a, **k)
        seen["seek" if out is not None else "abandoned"] += 1
        return out
    monkeypatch.setattr(record_offsets, "seek_named", spy)
    return seen


@pytest.mark.parametrize("fixture", ["demo", "sv"])
def test_named_loads_seeking_to_their_records_return_exactly_the_scanned_load(standalone_app, monkeypatch, tmp_path,
                                                                               fixture):
    """A named load reads its named records by seeking once an earlier named load noted the region's record offsets
    (services/record_offsets), in-thread and on the decode workers: rows, totals and SV summary equal a load that
    scans; a record differing from its noted entry abandons the seek (the load scans) with the same result."""
    from services import parallel_reads, read_route_helpers, record_offsets
    if fixture == "demo":
        path, q = str(DEMO_BAM), Q
    else:
        from sv_fixtures import CHROM, VIEW, write_sv_bam
        path, q = str(write_sv_bam(tmp_path / "sv.bam")), f"chrom={CHROM}&start={VIEW[0]}&end={VIEW[1]}"
    seen = _seek_spy(monkeypatch)
    sent = []
    real = parallel_reads.parallel_bam_reads
    monkeypatch.setattr(parallel_reads, "parallel_bam_reads",
                        lambda *a, **k: sent.append(len(a[4].get("_named_offsets") or ())) or real(*a, **k))
    with state_client(standalone_app, {"ds": path}) as (client, state):
        every = client.get(f"/api/reads/compact?{q}&dataset_id=ds&max_reads=0&min_footprints=0&hide_terminal_gaps=false"
                           f"&spanning=false").json()["reads"]
        names = sorted({r["id"] for r in every})
        picked = random.Random(5).sample(names, min(len(names) - 1, 300)) + ["not-a-read"]
        sid = client.post("/api/read_sets", json={"ids": picked}).json()["set_id"]

        def load(url, workers):
            monkeypatch.setattr(read_route_helpers, "NAMED_PARALLEL_MIN_IDS", 1 if workers > 1 else 10**9)
            monkeypatch.setitem(state.performance, "decode_workers", workers)
            _clear(state)
            return client.get(url).json()

        def same(out, scanned, *why):
            assert out["reads"] == scanned["reads"], why
            for field in ("working_count", "total_in_scope", "total_overlapping", "total_spanning", "sv_summary"):
                assert out.get(field) == scanned.get(field), (*why, field)

        for params in ("min_footprints=0&hide_terminal_gaps=false&spanning=false",
                       "min_footprints=5&hide_terminal_gaps=true&terminal_gap_threshold=500&max_terminal_gap=500&spanning=true",
                       "min_footprints=0&include_duplicates=true&include_qcfail=true&spanning=false&min_sv_len=30"):
            url = f"/api/reads/compact?{q}&dataset_id=ds&max_reads=50&include_layers=true&{params}&filter_set={sid}"
            for workers in (1, 3):
                why = (fixture, params, workers)
                record_offsets.clear()
                record_offsets.set_capture(False)
                scanned = load(url, workers)
                record_offsets.set_capture(True)
                # The first named load in this process scans and notes the region's offsets.
                before = dict(seen)
                same(load(url, 1), scanned, *why, "notes")
                assert record_offsets._regions and seen == before, why
                # The next one seeks (in this process, or on the workers with the named records' seek points).
                before, sent[:] = dict(seen), []
                same(load(url, workers), scanned, *why, "seeks")
                if workers == 1:
                    assert seen["seek"] > before["seek"] and seen["abandoned"] == before["abandoned"], why
                else:
                    assert sent and all(n > 0 for n in sent), (why, sent)
                # A record that is not the one noted: the seek is abandoned and the load scans.
                for region in record_offsets._regions.values():
                    for i in range(len(region)):
                        region.flags[i] ^= 0x400
                before = dict(seen)
                same(load(url, workers), scanned, *why, "abandons")
                if workers == 1:
                    assert seen["abandoned"] > before["abandoned"], why
        record_offsets.set_capture(True)
        record_offsets.clear()


def test_a_region_whose_signal_window_is_published_is_not_rebuilt(standalone_app, monkeypatch):
    """A second complete load of the same region (a cluster fit after the display load) does not rebuild its
    published signal window (services/signal_windows.window_published): its rows, totals and signal counts are the
    ones the load that builds the window gives, and no record is counted again."""
    from services import signal_windows
    appended = []
    real = signal_windows.SignalWindow.append
    monkeypatch.setattr(signal_windows.SignalWindow, "append", lambda self, *a, **k: appended.append(1) or real(self, *a, **k))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        for params in ("min_footprints=0&hide_terminal_gaps=false&spanning=false",
                       "min_footprints=5&hide_uncalled=true&spanning=true",
                       "min_footprints=20&hide_terminal_gaps=true&terminal_gap_threshold=500&max_terminal_gap=500&spanning=false",
                       "min_footprints=-1&hide_uncalled=false&include_duplicates=true&include_qcfail=true&spanning=false"):
            url = f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&include_layers=true&{params}"
            signal_windows._windows.clear()
            _clear(state)
            appended.clear()
            first = client.get(url).json()
            assert appended, params
            _clear(state)
            appended.clear()
            second = client.get(url).json()
            assert not appended, params
            assert second["reads"] == first["reads"], params
            for field in ("working_count", "total_in_scope", "total_overlapping", "total_spanning", "signal_counts"):
                assert second.get(field) == first.get(field), (params, field)


def test_an_unpublished_refill_pass_runs_beside_cluster_changes_and_warms_the_published_one(standalone_app, monkeypatch):
    """The browser's refill warm-up (publish: false over HTTP): it changes no stored labels, does not wait for the
    workspace's cluster-state lock, answers exactly what the published pass answers, and the published pass after it
    finds its working set kept (no second load)."""
    import threading
    from routers import clustering as cr
    from services.dynamic_clustering import DEFAULT_REFILL_MAX_DISTANCE
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        peaks = client.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:3]
        fit = client.post(f"/api/cluster_all?{Q}&min_footprints=0", json={
            "dataset_ids": ["demo"], "peak_regions": regions, "k": 3, "method": "kmeans", "max_reads": 150,
            "sample_seed": "t"}).json()
        body = {"dataset_ids": ["demo"], "peak_regions": fit["peak_regions"], "cluster_patterns": {},
                "cluster_centroids": fit["cluster_centroids"], "cluster_peak_widths": fit["cluster_peak_widths"],
                "sample_seed": "t", "max_distance": DEFAULT_REFILL_MAX_DISTANCE}
        url = f"/api/assign_to_clusters?{Q}&spanning=false&min_footprints=0"
        _clear(state)
        before = dict(state.datasets["demo"].cluster_assignments)
        lock = cr._cluster_state_lock(state)
        assert lock.acquire(timeout=5)
        try:
            out = {}
            t = threading.Thread(target=lambda: out.update(r=client.post(url, json={**body, "publish": False}).json()))
            t.start()
            t.join(120)
            assert not t.is_alive(), "an unpublished pass waited for the cluster-state lock"
        finally:
            lock.release()
        warm = out["r"]["results"]["demo"]
        assert warm["assignments"] and state.datasets["demo"].cluster_assignments == before
        from services import working_sets
        loads = []
        real = working_sets._load_broad_reads
        monkeypatch.setattr(working_sets, "_load_broad_reads", lambda *a, **k: loads.append(1) or real(*a, **k))
        published = client.post(url, json=body).json()["results"]["demo"]
        assert loads == [], "the published pass loaded its working set again"
        assert published["assignments"] == warm["assignments"]
        assert published["working_count"] == warm["working_count"]
        _clear(state)
        cold = client.post(url, json=body).json()["results"]["demo"]
        assert cold["assignments"] == warm["assignments"]


def test_a_published_signal_window_serves_loads_under_other_filters_and_settings(standalone_app):
    """The window a load under one set of filters published answers a load under another exactly as a fresh
    build would (its arrays hold file evidence only; filters and Min footprints apply when it is read)."""
    from services import signal_windows
    sets = ("min_footprints=0&hide_terminal_gaps=false&spanning=false",
            "min_footprints=5&hide_uncalled=true&spanning=true",
            "min_footprints=20&hide_terminal_gaps=true&terminal_gap_threshold=500&max_terminal_gap=500&spanning=false",
            "min_footprints=-1&hide_uncalled=false&include_duplicates=true&include_qcfail=true&spanning=false")
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        def load(params):
            _clear(state)
            return client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&include_layers=true&{params}").json()
        fresh = {}
        for params in sets:
            signal_windows._windows.clear()
            fresh[params] = load(params)
        for first in sets:
            signal_windows._windows.clear()
            load(first)
            for params in sets:
                got = load(params)
                assert got["reads"] == fresh[params]["reads"], (first, params)
                for field in ("working_count", "total_in_scope", "total_overlapping", "total_spanning", "signal_counts"):
                    assert got.get(field) == fresh[params].get(field), (first, params, field)
