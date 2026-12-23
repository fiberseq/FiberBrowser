"""Audit 63 (FB 3.2) genome loading and updater: C-22 a genome Cancel names its own request's run (never a later
run), C-23 the FiberHMM updater's status never waits for the network or an activation, and a Cancel names its install,
C-24 cancelling the annotation of a genome switch puts the previous genome back."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace as N

import pytest

from services import download_progress as dp


@pytest.fixture(autouse=True)
def _fresh():
    dp._reset_for_tests()
    yield
    dp._reset_for_tests()


# ------------------------------------------------------------------------------------------------ C-22

def test_c22_a_token_names_its_requests_run_not_a_later_one():
    with dp.request_token("tok-a"), dp.tracking("dm6"):
        first = dp.status("dm6", "tok-a")["run"]
    with dp.request_token("tok-b"), dp.tracking("dm6") as later:
        assert dp.status("dm6", "tok-a")["run"] == first and dp.status("dm6", "tok-a")["state"] == "finished"
        dp.cancel("dm6", token="tok-a")                  # the first request's Cancel, arriving late
        assert not later.cancel_event.is_set()
        dp.cancel("dm6", token="tok-b")
        assert later.cancel_event.is_set()


def test_c22_a_cancel_before_the_request_starts_stops_it_when_it_does():
    assert dp.cancel("dm6", token="early")["cancel_pending"] is True
    with dp.request_token("early"), dp.tracking("dm6"):
        assert dp.cancelled()
    with dp.request_token("other"), dp.tracking("dm6"):
        assert not dp.cancelled()


def test_c22_the_token_rides_on_the_url_through_the_middleware():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    seen = {}

    @app.post("/load")
    def load():
        with dp.tracking("dm6"):
            seen["status"] = dp.status("dm6", "fb-1")
        return {}
    app.add_middleware(dp.DownloadTokenMiddleware)
    TestClient(app).post("/load?download_token=fb-1")
    assert seen["status"]["state"] == "running"


def test_c22_the_python_client_cancels_by_its_token_whatever_run_a_poll_saw():
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    sent, cancels = {}, []
    c.genome_download_progress = lambda g, token=None: dict(run=2, state="running", token=token)
    c.cancel_genome_download = lambda g, run=None, token=None: cancels.append((run, token)) or {}

    def call(token):
        sent["token"] = token
        threading.Event().wait(0.05)
        return {"cancelled": True}
    c._with_download_progress("g", lambda s: False, call, 0.001)
    assert cancels == [(None, sent["token"])] and sent["token"].startswith("py-")


# ------------------------------------------------------------------------------------------------ C-23

def test_c23_status_answers_while_a_check_waits_for_the_network(monkeypatch):
    from services import fiberhmm_update as up
    release, entered = threading.Event(), threading.Event()

    def slow(url, limit, **kw):
        entered.set()
        release.wait(5)
        raise OSError("offline")
    monkeypatch.setattr(up, "_read_url", slow)
    monkeypatch.setattr(up.app_update, "disabled_reason", lambda: None)
    t = threading.Thread(target=lambda: up.check(force=True), daemon=True)
    t.start()
    assert entered.wait(5)
    answered = []
    s = threading.Thread(target=lambda: answered.append(up.status()), daemon=True)
    s.start()
    s.join(1)
    answered_while_blocked = bool(answered)     # read before the check is released (else a late answer passes)
    release.set()
    t.join(5)
    assert answered_while_blocked, "status() waited for the update check's network read"


def test_c23_the_status_route_runs_off_the_event_loop(monkeypatch):
    from routers import app_info
    from services import fiberhmm_update as up
    release = threading.Event()
    monkeypatch.setattr(up, "status", lambda: release.wait(5) and {"state": "idle"})

    async def main():
        task = asyncio.create_task(app_info.fiberhmm_update_status())
        ticks = 0
        for _ in range(5):
            await asyncio.sleep(0.01)
            ticks += 1
        release.set()
        return ticks, await task
    ticks, answer = asyncio.run(main())
    assert ticks == 5 and answer == {"state": "idle"}


def test_c23_a_cancel_for_an_earlier_install_never_stops_a_retry(monkeypatch):
    from services import fiberhmm_update as up
    monkeypatch.setattr(up, "_job", {"state": "installing", "install": 2})
    ev = threading.Event()
    monkeypatch.setattr(up, "_install_cancel", ev)
    assert "cancelling" not in up.cancel_install(1) and not ev.is_set()
    assert up.cancel_install(2)["cancelling"] is True and ev.is_set()


# ------------------------------------------------------------------------------------------------ C-24

def test_c24_cancelling_the_annotation_of_a_switch_keeps_the_previous_genome(tmp_path, monkeypatch):
    from services import genome_loading as g
    monkeypatch.setenv("HOME", str(tmp_path))
    old, new = N(close=lambda: None), N(closed=False)
    new.close = lambda: setattr(new, "closed", True)

    class S:
        current_genome, gtf_data, gtf_path, fasta, fasta_path, chroms = "hg38", {"t": 1}, "/hg38.gtf", old, "/hg38.fa", ["chr1"]

        def _load_fasta(self, *a, **k):
            self.fasta, self.fasta_path, self.chroms, self.gtf_data = new, "/dm6.fa", ["chr2L"], None
            return None
    s = S()
    monkeypatch.setattr(g, "_load_registry_annotation", lambda st, gid, info, r: r.update(cancelled=True, gtf_loaded=False))
    r = g._load_genome_unlocked(s, "dm6", {"name": "Fly", "fasta_urls": ["http://127.0.0.1:1/dm6.fa"]})
    assert r["cancelled"] and not r["success"]
    # The provisional handle is dropped, not closed: a workspace forked meanwhile may borrow it (g1).
    assert (s.current_genome, s.gtf_data, s.fasta, s.chroms) == ("hg38", {"t": 1}, old, ["chr1"]) and not new.closed


def test_c23_an_install_cannot_start_while_revert_changes_the_settings(monkeypatch):
    from services import fiberhmm_update as up
    monkeypatch.setattr(up, "_allow_changes", lambda: None)
    monkeypatch.setattr(up, "_offer", {"version": "9.9.9", "url": "x", "sha256": "y"})
    monkeypatch.setattr(up, "_job", {"state": "idle"})
    started = []

    def prune_during_revert():
        # In a thread: a lock held across the settings change would hang it (the regression), not this test.
        errors = []

        def attempt():
            try:
                up.start_install()
            except up.UpdateError as error:
                errors.append(str(error))
        t = threading.Thread(target=attempt, daemon=True)
        t.start()
        t.join(5)
        assert not t.is_alive() and errors and "bundled" in errors[0]
        started.append(True)
    monkeypatch.setattr(up, "prune", prune_during_revert)
    monkeypatch.setattr(up.app_settings, "update", lambda *a, **k: None)
    assert up.revert()["state"] == "ready" and started == [True]


# ------------------------------------------------------------------------------------------------ real paths

def _slow_gtf():
    import gzip
    from test_genome_download_progress import _Slow, _gtf_text
    return _Slow(gzip.compress(_gtf_text(repeat=400), compresslevel=0), chunk=2048, delay=0.02)


@pytest.mark.parametrize("route", ["/api/load_genome", "/api/genome/reset_annotation"])
def test_c22_the_genome_routes_report_and_cancel_under_their_download_token(route, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import genome as genome_router
    from state.browser_state import BrowserState
    from state.dependencies import get_state
    from test_genome_download_progress import _wait
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / ".fiberhmm" / "genomes").mkdir(parents=True)
    monkeypatch.setattr("services.runtime.get_public_mode", lambda: False)
    server = _slow_gtf()
    monkeypatch.setitem(genome_router.GENOME_REGISTRY, "dm6", {"name": "Fly", "gtf_url": server.url + "/dm6.gtf.gz"})
    state = BrowserState(None)
    app = FastAPI()
    app.include_router(genome_router.router)
    app.dependency_overrides[get_state] = lambda: state
    app.add_middleware(dp.DownloadTokenMiddleware)
    client = TestClient(app)
    answers = []
    worker = threading.Thread(target=lambda: answers.append(client.post(f"{route}?genome_id=dm6&download_token=fb-t1").json()))
    try:
        worker.start()
        assert _wait(lambda: client.get("/api/genome/download_progress",
                                        params={"genome_id": "dm6", "token": "fb-t1"}).json().get("state") == "running")
        assert client.get("/api/genome/download_progress", params={"genome_id": "dm6", "token": "fb-other"}).json()["state"] == "idle"
        assert client.post("/api/genome/download_cancel", params={"genome_id": "dm6", "token": "fb-t1"}).json()["state"] == "cancelling"
        worker.join(30)
    finally:
        server.close()
    assert answers and answers[0].get("cancelled")


def test_c24_a_real_switch_cancelled_during_its_annotation_keeps_the_previous_genome(tmp_path, monkeypatch):
    import pysam
    from services.gene_annotations import load_gtf
    from services.genome_loading import load_genome_blocking
    from state.browser_state import BrowserState
    from test_genome_download_progress import _Slow, _gtf_text, _wait
    import gzip
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home" / ".fiberhmm" / "genomes").mkdir(parents=True)
    old = tmp_path / "hg38.fa"
    old.write_text(">chr1\n" + "ACGT" * 50 + "\n")
    pysam.faidx(str(old))
    state = BrowserState(None)
    assert state._load_fasta(str(old)) is None
    state.current_genome = "hg38"
    own = tmp_path / "own.gtf"
    own.write_bytes(_gtf_text(chroms=("chr1",), prefix="hs"))
    state.gtf_data, state.gtf_path = load_gtf(str(own)), str(own)
    before = (state.fasta, state.fasta_path, state.gtf_data, [c.name for c in state.chroms])
    fasta = _Slow((">chr2L\n" + "ACGT" * 100 + "\n").encode(), chunk=4096, delay=0)
    gtf = _Slow(gzip.compress(_gtf_text(chroms=("chr2L",), repeat=400), compresslevel=0), chunk=2048, delay=0.02)
    results = []
    info = {"name": "Fly", "fasta_urls": [fasta.url + "/dm6.fa"], "gtf_url": gtf.url + "/dm6.gtf.gz"}
    worker = threading.Thread(target=lambda: results.append(load_genome_blocking(state, "dm6", info)))
    try:
        worker.start()
        assert _wait(lambda: dp.status("dm6").get("item") == "genes" and (dp.status("dm6").get("bytes") or 0) > 4096)
        dp.cancel("dm6")
        worker.join(30)
    finally:
        fasta.close()
        gtf.close()
    r = results[0]
    assert r["cancelled"] and not r["success"]
    assert state.current_genome == "hg38"
    assert (state.fasta, state.fasta_path, state.gtf_data, [c.name for c in state.chroms]) == before
    assert state.fasta.fetch("chr1", 0, 4) == "ACGT"


# ------------------------------------------------------------------------------------------------ Codex g1 follow-ups

def test_g1_a_pre_cancel_never_stops_a_download_another_request_started_after_it():
    dp.cancel("dm6", token="a")                                     # A cancelled before it started
    with dp.request_token("b"), dp.tracking("dm6") as b:            # B starts the genome's download
        seen = {}

        def request_a():                                            # A enters late (its own request context)
            with dp.request_token("a"), dp.tracking("dm6") as a:
                seen.update(a=a.cancel_event.is_set(), b=b.cancel_event.is_set(),
                            sb=dp.status("dm6", "b")["state"], sa=dp.status("dm6", "a")["state"])
        t = threading.Thread(target=request_a)
        t.start()
        t.join(5)
        assert seen == {"a": True, "b": False, "sb": "running", "sa": "cancelling"}
        assert not b.cancel_event.is_set()


def test_g1_a_live_token_and_a_recent_pending_cancel_outlive_a_busy_table():
    with dp.request_token("live"), dp.tracking("dm6") as live:
        dp.cancel("dm6", token="pending")
        for i in range(dp.MAX_TOKENS + 50):
            with dp.request_token(f"t{i}"), dp.tracking(f"g{i}"):
                pass
            dp.cancel("hg38", token=f"c{i}")
        assert dp.cancel("dm6", token="live")["state"] == "cancelling" and live.cancel_event.is_set()
    with dp.request_token("pending"), dp.tracking("dm6"):
        assert dp.cancelled()
    assert len(dp._BY_TOKEN) <= dp.MAX_TOKENS_HARD and len(dp._PRECANCELLED) <= dp.MAX_TOKENS_HARD


def test_g1_an_invalid_token_is_refused_never_read_as_every_run():
    with dp.tracking("dm6") as run:
        with pytest.raises(dp.InvalidDownloadToken):
            dp.cancel("dm6", token="x" * 65)
        with pytest.raises(dp.InvalidDownloadToken):
            dp.status("dm6", "bad token")
        assert not run.cancel_event.is_set()


def test_g1_invalid_tokens_are_400_on_the_routes_and_the_middleware(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import genome as genome_router
    monkeypatch.setattr("services.runtime.get_public_mode", lambda: False)
    monkeypatch.setitem(genome_router.GENOME_REGISTRY, "dm6", {"name": "Fly"})
    app = FastAPI()
    app.include_router(genome_router.router)

    @app.post("/load")
    def load():
        return {"ok": True}
    app.add_middleware(dp.DownloadTokenMiddleware)
    client = TestClient(app)
    with dp.tracking("dm6") as run:
        assert client.post("/api/genome/download_cancel", params={"genome_id": "dm6", "token": "x" * 65}).status_code == 400
        assert client.get("/api/genome/download_progress", params={"genome_id": "dm6", "token": "a b"}).status_code == 400
        assert not run.cancel_event.is_set()
    assert client.post("/load?download_token=" + "x" * 65).status_code == 400
    assert client.post("/load?download_token=ok-1").json() == {"ok": True}


def test_g1_restart_refuses_during_revert_and_never_holds_the_job_lock(monkeypatch):
    from services import fiberhmm_update as up
    from services import app_install
    monkeypatch.setattr(up, "_allow_changes", lambda: None)
    monkeypatch.setattr(up, "_job", {"state": "reverting"})
    launches = []
    monkeypatch.setattr(app_install, "launch_restart", lambda: launches.append(1))
    with pytest.raises(up.UpdateError):
        up.restart()
    assert launches == []
    monkeypatch.setattr(up, "_job", {"state": "ready"})
    release, entered = threading.Event(), threading.Event()
    monkeypatch.setattr(app_install, "launch_restart", lambda: (entered.set(), release.wait(5)))
    t = threading.Thread(target=up.restart, daemon=True)
    t.start()
    assert entered.wait(5)
    answered = []
    s = threading.Thread(target=lambda: answered.append(up.status()), daemon=True)
    s.start()
    s.join(1)
    answered_while_blocked = bool(answered)
    second = up.restart()                       # a second Restart while the helper launches: no second helper
    release.set()
    t.join(5)
    assert answered_while_blocked and second["state"] == "restarting"


def test_g1_a_failed_restart_puts_the_job_back(monkeypatch):
    from services import fiberhmm_update as up
    from services import app_install
    monkeypatch.setattr(up, "_allow_changes", lambda: None)
    monkeypatch.setattr(up, "_job", {"state": "ready", "message": "m"})

    def boom():
        raise OSError("no helper")
    monkeypatch.setattr(app_install, "launch_restart", boom)
    with pytest.raises(up.UpdateError):
        up.restart()
    assert up.status()["state"] == "ready"


def _switch_state():
    old, new = N(close=lambda: None), N(closed=False)
    new.close = lambda: setattr(new, "closed", True)

    class S:
        current_genome, gtf_data, gtf_path, fasta, fasta_path, chroms = "hg38", {"t": 1}, "/hg38.gtf", old, "/hg38.fa", ["chr1"]

        def _load_fasta(self, *a, **k):
            self.fasta, self.fasta_path, self.chroms, self.gtf_data = new, "/dm6.fa", ["chr2L"], None
            return None
    return S(), old, new


def test_g1_a_cancel_followed_by_a_network_error_still_undoes_the_switch(tmp_path, monkeypatch):
    from services import genome_loading as g
    monkeypatch.setenv("HOME", str(tmp_path))
    s, old, _new = _switch_state()

    def timed_out(*a, **k):
        tracker = dp.active()
        tracker.cancel_event.set()                    # the user's Cancel while the read was blocked
        raise TimeoutError("read timed out")          # ... then the blocked read fails
    monkeypatch.setattr(g, "_download_gtf", timed_out)
    with dp.tracking("dm6"):
        r = g._load_genome_unlocked(s, "dm6", {"name": "Fly", "fasta_urls": ["http://127.0.0.1:1/dm6.fa"],
                                               "gtf_url": "http://127.0.0.1:1/dm6.gtf.gz"})
    assert r["cancelled"] and not r["success"]
    assert (s.current_genome, s.gtf_data, s.fasta) == ("hg38", {"t": 1}, old)


def test_g1_a_cancelled_reload_of_the_current_genome_id_keeps_what_it_had(tmp_path, monkeypatch):
    from services import genome_loading as g
    monkeypatch.setenv("HOME", str(tmp_path))
    s, old, _new = _switch_state()
    s.current_genome = "dm6"
    monkeypatch.setattr(g, "_load_registry_annotation", lambda st, gid, info, r: r.update(cancelled=True, gtf_loaded=False))
    r = g._load_genome_unlocked(s, "dm6", {"name": "Fly", "fasta_urls": ["http://127.0.0.1:1/dm6.fa"]})
    assert r["cancelled"] and not r["success"]
    assert (s.gtf_data, s.fasta, s.chroms) == ({"t": 1}, old, ["chr1"])


# ------------------------------------------------------------------------------------------------ Codex o1 follow-ups

def test_o1_a_pre_cancelled_run_number_is_never_reused_by_a_later_run():
    seen = {}
    dp.cancel("dm6", token="a")
    with dp.request_token("b"), dp.tracking("dm6"):
        def request_a():
            with dp.request_token("a"), dp.tracking("dm6"):
                seen["a"] = dp.status("dm6", "a")["run"]
        t = threading.Thread(target=request_a)
        t.start()
        t.join(5)
        seen["b"] = dp.status("dm6", "b")["run"]
    with dp.request_token("c"), dp.tracking("dm6") as c:
        seen["c"] = dp.status("dm6", "c")["run"]
        dp.cancel("dm6", run=seen["a"])                  # a delayed Cancel for A's run
        assert not c.cancel_event.is_set()
    assert len({seen["a"], seen["b"], seen["c"]}) == 3


def test_o1_install_and_revert_refuse_while_restart_launches(monkeypatch):
    from services import fiberhmm_update as up
    from services import app_install
    monkeypatch.setattr(up, "_allow_changes", lambda: None)
    monkeypatch.setattr(up, "_offer", {"version": "9.9.9", "url": "x", "sha256": "y"})
    monkeypatch.setattr(up, "_job", {"state": "ready"})
    release, entered = threading.Event(), threading.Event()

    def failing_launch():
        entered.set()
        release.wait(5)
        raise OSError("no helper")
    monkeypatch.setattr(app_install, "launch_restart", failing_launch)
    errors = []
    t = threading.Thread(target=lambda: errors.append(pytest.raises(up.UpdateError, up.restart)), daemon=True)
    t.start()
    assert entered.wait(5)
    with pytest.raises(up.UpdateError):
        up.start_install()
    with pytest.raises(up.UpdateError):
        up.revert()
    release.set()
    t.join(5)
    assert up.status()["state"] == "ready"


def test_o1_the_python_client_refuses_an_empty_token():
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    sent = []
    c._post = lambda path, params=None, **k: sent.append(params) or {}
    c._get = lambda path, params=None, **k: sent.append(params) or {}
    with pytest.raises(ValueError):
        c.cancel_genome_download("dm6", token="")
    with pytest.raises(ValueError):
        c.genome_download_progress("dm6", token=" ")
    assert sent == []


def test_o1_a_blank_or_padded_token_on_the_url_is_refused():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()

    @app.post("/load")
    def load():
        return {"ok": True}
    app.add_middleware(dp.DownloadTokenMiddleware)
    client = TestClient(app)
    assert client.post("/load?download_token=").status_code == 400
    assert client.post("/load?download_token=%20ok").status_code == 400
    with pytest.raises(dp.InvalidDownloadToken):
        dp.cancel("dm6", token=" ok")


def test_o1_a_cache_dir_failure_is_an_annotation_error_not_a_crash(tmp_path, monkeypatch):
    from services import genome_loading as g
    monkeypatch.setattr(g.os, "makedirs", lambda *a, **k: (_ for _ in ()).throw(PermissionError("read-only")))
    result = {}
    g._load_registry_annotation(N(), "dm6", {"gtf_url": "http://127.0.0.1:1/x.gtf.gz"}, result)
    assert result["gtf_loaded"] is False and "read-only" in result["gtf_error"]


# ------------------------------------------------------------------------------------------------ Codex e1 follow-ups

def test_e1_a_second_install_request_is_marked_joined(monkeypatch):
    from services import fiberhmm_update as up
    monkeypatch.setattr(up, "_allow_changes", lambda: None)
    monkeypatch.setattr(up, "_job", {"state": "installing", "install": 3})
    assert up.start_install() == {"state": "installing", "install": 3, "joined": True}


def test_e1_a_token_with_a_trailing_newline_or_a_bare_key_is_refused():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    with pytest.raises(dp.InvalidDownloadToken):
        dp.cancel("dm6", token="ok\n")
    app = FastAPI()

    @app.post("/load")
    def load():
        return {"ok": True}
    app.add_middleware(dp.DownloadTokenMiddleware)
    client = TestClient(app)
    assert client.post("/load?download_token=ok%0A").status_code == 400
    assert client.post("/load?download_token").status_code == 400


def test_e2_an_encoded_or_repeated_token_key_is_validated():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    seen = {}

    @app.post("/load")
    def load():
        with dp.tracking("dm6"):
            seen["s"] = dp.status("dm6", "abc")
        return {"ok": True}
    app.add_middleware(dp.DownloadTokenMiddleware)
    client = TestClient(app)
    assert client.post("/load?download%5Ftoken=").status_code == 400
    assert client.post("/load?download_token=a&download_token=b").status_code == 400
    assert client.post("/load?download%5Ftoken=abc").status_code == 200 and seen["s"]["state"] == "running"
