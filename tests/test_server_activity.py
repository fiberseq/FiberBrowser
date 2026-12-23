"""Server activity registry, non-blocking /api/activity, heartbeat, and BrowserClient parity tests."""
from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

from browser_client import BrowserClient
from services.server_activity import (
    CORE_OPERATION_KINDS,
    current_activity,
    get_registry,
    track_activity,
    track_phase_or_activity,
    waiting_on_lock,
)
from tests.conftest import auth_headers

REPO_ROOT = Path(__file__).resolve().parent.parent
DEMO_BAM = str(REPO_ROOT / "browser" / "data" / "demo" / "napa_ddda.bam")
DEMO_CHROM, DEMO_START, DEMO_END = "chr19", 47_514_000, 47_518_000


@pytest.fixture(autouse=True)
def _clean_registry():
    reg = get_registry()
    reg.clear()
    yield
    reg.clear()


def test_registry_lifecycle_phases_progress_and_waiting_on_lock():
    reg = get_registry()
    with track_activity(
        "reads_compact",
        "Loading reads…",
        dataset="ds1",
        phase="reading BAM",
        done=0,
        total=36_915,
        unit="reads",
    ) as act:
        snap = reg.snapshot(all_states=True)
        assert len(snap) == 1
        item = snap[0]
        assert item["id"] == act.id
        assert item["kind"] == "reads_compact"
        assert item["label"] == "Loading reads…"
        assert item["dataset"] == "ds1"
        assert item["datasets"] == ["ds1"]
        assert item["phase"] == "reading BAM"
        assert item["done"] == 0
        assert item["total"] == 36_915
        assert item["unit"] == "reads"
        assert item["waiting_on_lock"] is None
        assert item["background"] is False
        assert isinstance(item["started"], float)
        assert isinstance(item["started_ms"], int)
        assert isinstance(item["elapsed_ms"], int) and item["elapsed_ms"] >= 0

        act.set_progress(12_400, 36_915, unit="reads", phase="decoding reads", force=True)
        with waiting_on_lock("Waiting for another job…"):
            snap2 = reg.snapshot(all_states=True)
            assert snap2[0]["done"] == 12_400
            assert snap2[0]["phase"] == "decoding reads"
            assert snap2[0]["waiting_on_lock"] == "Waiting for another job…"

        snap3 = reg.snapshot(all_states=True)
        assert snap3[0]["waiting_on_lock"] is None

        # Nested phase attaches to current activity for the same dataset without duplicating rows.
        with track_phase_or_activity("sv_summary", "Analysing structural variants…", dataset="ds1", phase="computing SV summary"):
            snap4 = reg.snapshot(all_states=True)
            assert len(snap4) == 1
            assert snap4[0]["phase"] == "computing SV summary"

        # Phase restored on nested exit.
        snap5 = reg.snapshot(all_states=True)
        assert snap5[0]["phase"] == "decoding reads"

    assert reg.snapshot(all_states=True) == []
    assert current_activity() is None


def test_background_activities_hidden_by_default_and_returned_when_requested():
    reg = get_registry()
    with track_activity("sort_reads", "Sorting reads…", background=True):
        assert reg.snapshot(all_states=True) == []
        bg = reg.snapshot(all_states=True, include_background=True)
        assert len(bg) == 1
        assert bg[0]["background"] is True


def test_api_activity_responds_under_200ms_while_state_and_bam_locks_held_and_workers_busy(standalone_app):
    """GET /api/activity MUST answer < 200 ms even while state_lock, reference_lock,
    a real BAM SharedHandle lease, and worker threads are simultaneously held."""
    from services.bam_handles import get_bam_handle
    from services.genome_loading import reference_lock, state_lock
    from state import get_state
    from state.browser_state import BrowserState

    state = BrowserState(None, None, None, None)
    state.add_dataset("demo", DEMO_BAM, "Demo BAM")
    standalone_app.dependency_overrides[get_state] = lambda: state

    locks_held = threading.Event()
    waiter_blocked = threading.Event()
    release = threading.Event()

    def holder_worker():
        # Hold state_lock, reference_lock, AND a real BAM SharedHandle lease simultaneously.
        bam = get_bam_handle(DEMO_BAM)
        assert bam is not None
        with track_activity(
            "reads_compact",
            "Loading reads…",
            state=state,
            dataset="demo",
            phase="decoding reads",
            done=12_400,
            total=36_915,
            unit="reads",
        ):
            with state_lock(state), reference_lock(state), bam.lease():
                locks_held.set()
                release.wait(timeout=10.0)

    def waiter_worker():
        locks_held.wait(timeout=5.0)
        with track_activity("cluster_fit", "Clustering…", state=state, dataset="demo", phase="loading reads"):
            waiter_blocked.set()
            bam = get_bam_handle(DEMO_BAM)
            if bam is not None:
                with bam.lease():
                    pass

    # Also occupy several worker threads simulating saturated threadpool workers.
    busy_threads: list[threading.Thread] = []
    busy_started = threading.Barrier(9)

    def busy_worker():
        busy_started.wait(timeout=5.0)
        release.wait(timeout=10.0)

    t_holder = threading.Thread(target=holder_worker, daemon=True)
    t_waiter = threading.Thread(target=waiter_worker, daemon=True)
    for _ in range(8):
        t = threading.Thread(target=busy_worker, daemon=True)
        t.start()
        busy_threads.append(t)

    try:
        t_holder.start()
        assert locks_held.wait(timeout=5.0), "holder did not acquire locks in time"
        t_waiter.start()
        assert waiter_blocked.wait(timeout=5.0)
        busy_started.wait(timeout=5.0)
        # Give the waiter a moment to enter _reader_lock's waiting_on_lock state.
        time.sleep(0.12)

        async def probe():
            # Also flood AnyIO's default threadpool with blocking sync tasks on the same loop!
            loop_wait = asyncio.Event()
            pool_blockers = [asyncio.create_task(asyncio.to_thread(release.wait, 10.0)) for _ in range(44)]
            await asyncio.sleep(0.05)
            try:
                transport = httpx.ASGITransport(standalone_app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://testserver",
                    headers=auth_headers(),
                    timeout=5.0,
                ) as client:
                    # Measure multiple calls to verify sustained < 200 ms latency.
                    latencies = []
                    last_body = None
                    for _ in range(3):
                        t0 = time.perf_counter()
                        resp = await client.get("/api/activity")
                        elapsed_ms = (time.perf_counter() - t0) * 1000.0
                        assert resp.status_code == 200, resp.text
                        latencies.append(elapsed_ms)
                        last_body = resp.json()
                    return latencies, last_body
            finally:
                release.set()
                await asyncio.gather(*pool_blockers, return_exceptions=True)
                loop_wait.set()

        latencies, body = asyncio.run(probe())
        for ms in latencies:
            assert ms < 200.0, f"/api/activity took {ms:.1f} ms (>= 200 ms) while locks & workers were busy"

        acts = body["activities"]
        by_kind = {a["kind"]: a for a in acts}
        assert "reads_compact" in by_kind
        assert by_kind["reads_compact"]["done"] == 12_400
        assert by_kind["reads_compact"]["total"] == 36_915
        assert by_kind["reads_compact"]["dataset"] == "demo"
        assert "cluster_fit" in by_kind
        assert by_kind["cluster_fit"]["waiting_on_lock"] is not None
    finally:
        release.set()
        t_holder.join(timeout=5.0)
        t_waiter.join(timeout=5.0)
        for t in busy_threads:
            t.join(timeout=5.0)
        standalone_app.dependency_overrides.pop(get_state, None)


def test_heartbeat_includes_activity_and_does_not_block(standalone_app):
    from state import get_state
    from state.browser_state import BrowserState

    state = BrowserState(None, None, None, None)
    standalone_app.dependency_overrides[get_state] = lambda: state
    try:
        client = TestClient(standalone_app, headers=auth_headers())
        with track_activity("scan_peaks", "Scanning peaks…", state=state, phase="computing signal"):
            resp = client.post("/api/tabs/heartbeat?tab=hbtest")
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["ok"] is True
            assert isinstance(body["activity"], list)
            assert any(a["kind"] == "scan_peaks" and a["phase"] == "computing signal" for a in body["activity"])
    finally:
        standalone_app.dependency_overrides.pop(get_state, None)


def test_real_operations_register_in_activity_while_running_and_clear(standalone_app, monkeypatch):
    """Real /api/status and /api/reads/compact register live activities and clear on completion."""
    from state import get_state
    from state.browser_state import BrowserState

    state = BrowserState(None, None, None, None)
    state.add_dataset("demo", DEMO_BAM, "Demo BAM")
    standalone_app.dependency_overrides[get_state] = lambda: state
    monkeypatch.setenv("FIBERBROWSER_TEST_SLOW_OPS", "initial_position:350,reads_compact:350")

    async def run():
        transport = httpx.ASGITransport(standalone_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1",
            headers=auth_headers(),
            timeout=30.0,
        ) as client:
            # 1) Startup /api/status registers initial_position
            status_task = asyncio.create_task(client.get("/api/status?initial_position=true"))
            seen_status_act = []
            for _ in range(25):
                await asyncio.sleep(0.03)
                a = (await client.get("/api/activity")).json()["activities"]
                if a:
                    seen_status_act = a
                    break
            status_resp = await status_task
            assert status_resp.status_code == 200
            assert any(item["kind"] == "initial_position" and "Demo BAM" in item["label"] for item in seen_status_act), seen_status_act
            assert (await client.get("/api/activity")).json()["activities"] == []

            # 2) /api/reads/compact registers reads_compact with progress
            reads_task = asyncio.create_task(client.get(
                f"/api/reads/compact?chrom={DEMO_CHROM}&start={DEMO_START}&end={DEMO_END}&dataset_id=demo"
            ))
            seen_reads_act = []
            for _ in range(25):
                await asyncio.sleep(0.03)
                a = (await client.get("/api/activity")).json()["activities"]
                if a:
                    seen_reads_act = a
                    break
            reads_resp = await reads_task
            assert reads_resp.status_code == 200
            assert any(item["kind"] == "reads_compact" and item["dataset"] == "demo" for item in seen_reads_act), seen_reads_act
            assert (await client.get("/api/activity")).json()["activities"] == []

    try:
        asyncio.run(run())
    finally:
        standalone_app.dependency_overrides.pop(get_state, None)


def test_python_client_activity_matches_endpoint_and_schema_drift(standalone_app):
    """BrowserClient.activity() returns the exact same list as GET /api/activity, and
    the backend record schema matches the TypeScript ServerActivityItem interface."""
    from state import get_state
    from state.browser_state import BrowserState

    state = BrowserState(None, None, None, None)
    standalone_app.dependency_overrides[get_state] = lambda: state
    tc = TestClient(standalone_app, headers=auth_headers())

    class _Adapter(BrowserClient):
        def __init__(self, test_client):
            self.url = "http://testserver"
            self._tc = test_client

        def _get(self, endpoint: str, params: dict = None) -> dict:
            r = self._tc.get(endpoint, params=params or {})
            assert r.status_code < 400, r.text
            return r.json()

    client = _Adapter(tc)
    try:
        assert client.activity() == []
        with track_activity(
            "cluster_fit",
            "Clustering 2 panels…",
            state=state,
            datasets=["ds1", "ds2"],
            phase="fit 3/8",
            done=3,
            total=8,
            unit="fits",
        ), track_activity("sort_reads", "Sorting reads…", state=state, background=True):
            direct = tc.get("/api/activity").json()["activities"]
            via_client = client.activity()
            assert len(via_client) == 1
            assert len(direct) == 1
            # Ignore elapsed_ms drift between the two consecutive calls
            for d in (direct[0], via_client[0]):
                d.pop("elapsed_ms", None)
            assert via_client == direct

            with_bg = client.activity(include_background=True)
            assert {a["kind"] for a in with_bg} == {"cluster_fit", "sort_reads"}

            # Schema drift check: backend dict keys === TypeScript ServerActivityItem fields
            ts_src = (REPO_ROOT / "browser" / "frontend" / "src" / "api" / "activity.ts").read_text(encoding="utf-8")
            m = re.search(r"export interface ServerActivityItem\s*\{([^}]+)\}", ts_src, re.S)
            assert m, "ServerActivityItem interface not found in api/activity.ts"
            ts_fields = set(re.findall(r"^\s*(\w+)\??\s*:", m.group(1), re.M))
            py_fields = set(via_client[0].keys()) | {"elapsed_ms"}
            assert py_fields == ts_fields, f"Schema drift between backend and TS: py-ts={py_fields - ts_fields}, ts-py={ts_fields - py_fields}"

            # Docstring drift check: BrowserClient.activity documents every field
            doc = BrowserClient.activity.__doc__ or ""
            for field in py_fields:
                assert f"``{field}``" in doc, f"BrowserClient.activity docstring missing field {field}"
    finally:
        standalone_app.dependency_overrides.pop(get_state, None)


def test_public_mode_isolates_visitor_activities():
    """In session-isolated mode, visitor A's activities are not leaked to visitor B."""
    from state.browser_state import BrowserState
    from state.runtime_state import get_session_manager, set_session_manager
    from state.session_manager import SessionManager

    template = BrowserState(None, None, None, None)
    sm = SessionManager(template=template, enabled=True)
    state_a, sid_a, _ = sm.get_or_create(None)
    state_b, sid_b, _ = sm.get_or_create(None)
    prev_sm = get_session_manager()
    set_session_manager(sm)

    class _FakeReq:
        def __init__(self, sid):
            self.cookies = {"fiberhmm_sid": sid} if sid else {}
            self.app = None

    try:
        from services.server_activity import activity_response_payload
        with track_activity("cluster_fit", "Clustering…", state=state_a):
            acts_a = activity_response_payload(_FakeReq(sid_a))["activities"]
            acts_b = activity_response_payload(_FakeReq(sid_b))["activities"]
            acts_anon = activity_response_payload(_FakeReq(None))["activities"]
            assert len(acts_a) == 1
            assert acts_b == []
            assert acts_anon == []
    finally:
        set_session_manager(prev_sm)


def test_lab_mode_unauthenticated_does_not_leak_activities(monkeypatch):
    """In lab mode, an unauthenticated request sees zero activities (no fallback to global state),
    while an anonymous lab catalog visitor with a valid cookie session sees only their own work."""
    import services.runtime as rt
    from services.server_activity import activity_response_payload
    from state.browser_state import BrowserState
    from state.runtime_state import get_browser_state, get_session_manager, set_browser_state, set_session_manager
    from state.session_manager import SessionManager

    prev_state = get_browser_state()
    prev_sm = get_session_manager()
    state = BrowserState(None, None, None, None)
    set_browser_state(state)
    sm = SessionManager(template=state, enabled=True)
    visitor_state, visitor_sid, _ = sm.get_or_create(None)
    set_session_manager(sm)
    monkeypatch.setattr(rt, "get_lab_mode", lambda: True)
    monkeypatch.setattr(rt, "current_lab_user", lambda: None)

    class _FakeReq:
        def __init__(self, sid=None):
            self.cookies = {"fiberhmm_sid": sid} if sid else {}
            self.app = None

    try:
        with track_activity("cluster_fit", "Clustering…", state=state), \
             track_activity("genome_load", "Loading global…"), \
             track_activity("reads_compact", "Loading visitor reads…", state=visitor_state):
            # Cookie-less anonymous request sees nothing
            assert activity_response_payload(_FakeReq(None))["activities"] == []
            # Cookie-holding catalog visitor sees ONLY their own session activity, not global or main state
            vis = activity_response_payload(_FakeReq(visitor_sid))["activities"]
            assert [a["label"] for a in vis] == ["Loading visitor reads…"]
    finally:
        set_session_manager(prev_sm)
        set_browser_state(prev_state)


def test_panel_genome_owner_scope_and_progress_clearing(monkeypatch):
    """Panel-genome contexts inherit the requesting workspace's owner scope, and set_progress/nested
    phases never retain incompatible denominators (e.g. 512/300 or 256/2 reads)."""
    from services.panel_genomes import _empty_context
    from services.server_activity import state_key_for, track_phase_or_activity
    from state.browser_state import BrowserState

    owner = BrowserState(None, None, None, None)
    ctx = _empty_context(owner_state=owner)
    assert state_key_for(ctx) == state_key_for(owner)

    with track_activity("cluster_fit", "Clustering 2 panels…", state=owner, datasets=["ds1", "ds2"], done=1, total=2, unit="panels") as act:
        with track_phase_or_activity("working_set", "Loading reads…", state=owner, dataset="ds1", phase="decoding reads") as sub:
            assert sub is act
            rec = act.snapshot_record()
            assert rec is not None and rec.total is None and rec.done is None
            act.set_progress(256, 300, unit="reads", force=True)
            assert act.snapshot_record().total == 300
            # Exceeding estimate -> passing total=None explicitly clears denominator
            act.set_progress(512, None, unit="reads", force=True)
            rec2 = act.snapshot_record()
            assert rec2.done == 512 and rec2.total is None
        # Exiting nested phase cleanly restores outer panel progress
        restored = act.snapshot_record()
        assert restored.done == 1 and restored.total == 2 and restored.unit == "panels"


def test_activity_and_heartbeat_do_not_create_visitor_sessions_or_block_on_session_lock(standalone_app):
    """Cookie-less /api/activity and /api/tabs/heartbeat never mint a visitor session or block on SessionManager._lock."""
    from state.browser_state import BrowserState
    from state.runtime_state import get_session_manager, set_session_manager
    from state.session_manager import SessionManager

    template = BrowserState(None, None, None, None)
    sm = SessionManager(template=template, enabled=True)
    prev_sm = get_session_manager()
    set_session_manager(sm)
    try:
        with sm._lock:
            tc = TestClient(standalone_app, headers=auth_headers())
            t0 = time.perf_counter()
            r_act = tc.get("/api/activity")
            r_hb = tc.post("/api/tabs/heartbeat?tab=t1")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert r_act.status_code == 200
        assert r_hb.status_code == 200
        assert "set-cookie" not in {k.lower() for k in r_act.headers}
        assert "set-cookie" not in {k.lower() for k in r_hb.headers}
        assert len(sm.sessions) == 0, "activity/heartbeat must not mint sessions"
        assert isinstance(r_act.json().get("rev"), int)
        assert isinstance(r_hb.json().get("activity_rev"), int)
        assert elapsed_ms < 250.0, f"activity + heartbeat blocked: {elapsed_ms:.1f} ms"
    finally:
        set_session_manager(prev_sm)


def test_session_export_reference_conflict_returns_409_and_track_export_survives_reorder(standalone_app):
    """Session export validates active reference inside reference_lock (preserving HTTP 409), and
    track multi-export snapshots tracks so concurrent reorder cannot mislabel exported columns."""
    import routers.sessions as sessions_router
    from services.server_activity import get_registry, state_key_for
    from state import get_state
    from state.browser_state import BrowserState

    state = BrowserState(None, None, None, None)
    state.current_genome = "mm10"
    standalone_app.dependency_overrides[get_state] = lambda: state
    tc = TestClient(standalone_app, headers=auth_headers())
    try:
        # Reference mismatch must return 409 (not swallowed into HTTP 200 {success: False})
        r = tc.post(
            "/api/session/export",
            json={"name": "test"},
            headers={"X-FiberBrowser-Reference": '{"genome": "hg38"}'},
        )
        assert r.status_code == 409, f"Expected 409 on reference mismatch, got {r.status_code}: {r.text}"

        seen_acts: list[list[dict]] = []
        orig_build = sessions_router.build_session_export_for_request

        def _spy_export(*args, **kwargs):
            seen_acts.append(get_registry().snapshot(state_key=state_key_for(state)))
            return orig_build(*args, **kwargs)

        sessions_router.build_session_export_for_request = _spy_export
        try:
            r = tc.post("/api/session/export", json={"name": "test"})
            assert r.status_code == 200, r.text
            assert seen_acts and any(a["kind"] == "export" for a in seen_acts[0]), seen_acts
        finally:
            sessions_router.build_session_export_for_request = orig_build

        # Track multi-export snapshots track objects before reading values
        state.orthogonal_tracks = [
            {"label": "TrackA", "path": "/a.bw", "format": "bigWig"},
            {"label": "TrackB", "path": "/b.bw", "format": "bigWig"},
        ]
        orig_for_track = state.get_track_data_for_track

        def _reorder_during_read(track, chrom, start, end, bins=500):
            # Reorder state.orthogonal_tracks right as the worker reads the first track
            if len(state.orthogonal_tracks) == 2 and state.orthogonal_tracks[0]["label"] == "TrackA":
                state.orthogonal_tracks.reverse()
            return [1.0] * bins if track["label"] == "TrackA" else [2.0] * bins

        state.get_track_data_for_track = _reorder_during_read
        try:
            r_exp = tc.post(
                "/api/tracks/export",
                json={"track_indices": [0, 1], "chrom": "chr1", "start": 0, "end": 100, "bins": 2},
            )
            assert r_exp.status_code == 200, r_exp.text
            lines = r_exp.text.strip().splitlines()
            assert lines[0] == "chrom\tstart\tend\tTrackA\tTrackB"
            assert lines[1].endswith("\t1.000000\t2.000000") or lines[1].endswith("\t1\t2") or ("1" in lines[1].split("\t")[3] and "2" in lines[1].split("\t")[4])
        finally:
            state.get_track_data_for_track = orig_for_track
    finally:
        standalone_app.dependency_overrides.pop(get_state, None)


def test_background_read_priority_wait_is_visible_and_pipeline_job_tracks_activity(tmp_path):
    """Queued background flights register activity before yield_to_reads() (visible during read waits),
    and JobManager registers/clears pipeline_job activities across subprocess lifecycle."""
    from services.background_work import interactive_read, run_background
    from services.pipeline_jobs import JobManager
    from services.server_activity import get_registry, state_key_for
    from state.browser_state import BrowserState

    state = BrowserState(None, None, None, None)
    skey = state_key_for(state)

    async def _check_bg_wait():
        seen_waiting = []
        done_evt = threading.Event()
        entered_read = threading.Event()

        def _hold_read():
            with interactive_read():
                entered_read.set()
                done_evt.wait(timeout=2.0)

        t = threading.Thread(target=_hold_read, daemon=True)
        t.start()
        assert entered_read.wait(timeout=1.0)
        try:
            task = asyncio.create_task(run_background(
                None,
                ("test_wait_vis", id(state)),
                lambda: "ok",
                activity={"kind": "scan_peaks", "label": "Scanning peaks…", "state": state, "phase": "queued"},
                wait_for_reads=True,
            ))
            for _ in range(30):
                await asyncio.sleep(0.02)
                snap = get_registry().snapshot(state_key=skey)
                if any(a["kind"] == "scan_peaks" and a["waiting_on_lock"] for a in snap):
                    seen_waiting = snap
                    break
            done_evt.set()
            assert await task == "ok"
        finally:
            done_evt.set()
            t.join(timeout=2.0)
        assert seen_waiting, "Queued background job was not visible while waiting on yield_to_reads()"
        assert get_registry().snapshot(state_key=skey) == []

    asyncio.run(_check_bg_wait())

    # Pipeline job lifecycle: running -> activity visible; exit -> activity cleared
    class _FakeProc:
        pid = 999999
        def __init__(self):
            self.rc = None
        def poll(self):
            return self.rc

    proc = _FakeProc()
    mgr = JobManager(root=str(tmp_path / "jobs"), total_cores=2, poll_s=60.0, launcher=lambda spec, d: proc)
    try:
        mgr.create({"sample": "S1", "argv": ["true"], "cores": 1}, state=state)
        snap = get_registry().snapshot(state_key=skey)
        assert any(a["kind"] == "pipeline_job" and "S1" in a["label"] for a in snap), snap
        proc.rc = 0
        mgr.tick()
        assert get_registry().snapshot(state_key=skey) == []
    finally:
        mgr.stop()


def test_remote_activity_hides_owner_only_pipeline_and_file_ops():
    """Remote viewers must never observe owner-only pipeline jobs, file opens, or background tasks."""
    import services.remote_access as RA
    from services.server_activity import activity_response_payload, get_registry, state_key_for
    from state.browser_state import BrowserState
    from state.runtime_state import get_browser_state, set_browser_state

    reg = get_registry()
    prev = get_browser_state()
    st = BrowserState(None, None, None, None)
    set_browser_state(st)
    h_pipe = reg.begin("pipeline_job", "Running pipeline (PrivateSample)…", state=st, phase="aligning")
    h_open = reg.begin("bam_open", "Opening PrivateSample…", state=st, phase="reading index")
    h_glob = reg.begin("genome_load", "Loading reference…", state=None)
    h_bg = reg.begin("reads_compact", "Loading reads…", state=st, background=True)
    h_view = reg.begin("reads_compact", "Loading reads…", state=st, phase="decoding reads")
    try:
        tok = RA._current_scope.set(RA.REMOTE)
        try:
            payload = activity_response_payload(None, include_background=True)
        finally:
            RA._current_scope.reset(tok)
        kinds = [a["kind"] for a in payload["activities"]]
        assert kinds == ["reads_compact"], payload
        assert not any("PrivateSample" in a["label"] for a in payload["activities"])
        assert isinstance(payload.get("server_id"), str) and payload["server_id"]
        assert state_key_for(st) is not None
    finally:
        h_pipe.end()
        h_open.end()
        h_glob.end()
        h_bg.end()
        h_view.end()
        set_browser_state(prev)


def test_nonreusable_state_tokens_and_per_scope_revisions(tmp_path):
    """State tokens are monotonic (never alias reused object addresses), expired pipeline
    owners fail closed, and isolated scope revisions do not leak cross-scope activity."""
    import gc
    from services.pipeline_jobs import JobManager
    from services.server_activity import get_registry, state_key_for
    from state.browser_state import BrowserState

    reg = get_registry()
    s1 = BrowserState(None, None, None, None)
    s2 = BrowserState(None, None, None, None)
    k1 = state_key_for(s1)
    k2 = state_key_for(s2)
    assert k1 != k2

    # Per-scope revisions: mutating s2 must NOT bump s1's isolated revision.
    rev1_before, _ = reg.snapshot_with_rev(state_key=k1, include_global=False)
    h2 = reg.begin("reads_compact", "Loading reads…", state=s2)
    try:
        assert not h2.id[4:].isdigit(), f"activity ID should be opaque, got {h2.id}"
        rev1_after, items1 = reg.snapshot_with_rev(state_key=k1, include_global=False)
        assert rev1_after == rev1_before
        assert items1 == []
    finally:
        h2.end()

    # Destroyed state's pipeline job retires its activity and cannot alias a newly allocated state.
    class _FakeProc:
        pid = 999998
        rc = None
        def poll(self):
            return self.rc

    proc = _FakeProc()
    mgr = JobManager(root=str(tmp_path / "jobs_gc"), total_cores=2, poll_s=60.0, launcher=lambda spec, d: proc)
    try:
        ephemeral = BrowserState(None, None, None, None)
        old_tok = state_key_for(ephemeral)
        mgr.create({"sample": "Ephemeral", "argv": ["true"], "cores": 1}, state=ephemeral)
        assert any(a["kind"] == "pipeline_job" for a in reg.snapshot(state_key=old_tok))
        del ephemeral
        gc.collect()
        fresh = BrowserState(None, None, None, None)
        fresh_tok = state_key_for(fresh)
        assert fresh_tok != old_tok
        mgr.tick()
        assert reg.snapshot(state_key=old_tok) == []
        assert reg.snapshot(state_key=fresh_tok) == []
    finally:
        proc.rc = 0
        mgr.stop()


def test_workspace_heartbeat_refreshes_lifetime_while_activity_poll_does_not(standalone_app):
    """Heartbeats extend workspace/sandbox idle lifetime without blocking; /api/activity does not."""
    from state.workspace import WorkspaceManager, get_workspace_manager, set_workspace_manager
    from state.browser_state import BrowserState

    prev_wm = get_workspace_manager()
    wm = WorkspaceManager(BrowserState(None, None, None, None), idle_ttl=600)
    set_workspace_manager(wm)
    try:
        ws_id = wm.create()
        stale_t = time.time() - 120.0
        wm.last_access[ws_id] = stale_t
        tc = TestClient(standalone_app, headers=auth_headers())

        r_act = tc.get(f"/api/activity?sandbox={ws_id}")
        assert r_act.status_code == 200
        assert wm.last_access[ws_id] == stale_t

        r_hb = tc.post(f"/api/tabs/heartbeat?tab=t-life&sandbox={ws_id}")
        assert r_hb.status_code == 200
        assert wm.last_access[ws_id] > stale_t
        assert isinstance(r_hb.json().get("activity_server_id"), str)
    finally:
        set_workspace_manager(prev_wm)


def test_core_operation_kinds_nonempty():
    assert {"initial_position", "genome_load", "gtf_load", "bam_open", "working_set",
            "reads_compact", "sv_summary", "scan_peaks", "cluster_fit", "refill",
            "popout_materialize", "sort_reads", "export", "hub_scan"} <= CORE_OPERATION_KINDS
