"""Progress and Cancel for a registry genome's downloads (3.1.2: "Reset to hg38 genes" sat on a spinner over a slow
link with no bytes, total, rate or cancel).

services/download_progress.py: inside ``tracking(genome_id)`` every ``http_download.fetch`` reports its bytes, the
announced total and a rate; the loaders name their stages; a cancel stops the download at its next chunk, the
partial file is removed and the loaded annotation stays. A local, slow HTTP server stands in for the mirror.
"""
from __future__ import annotations

import gzip
import http.server
import os
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from port_list import free_ports, no_free_port_error
from services import download_progress, http_download
from services.http_download import DownloadCancelled


def _gtf_text(chroms=("chr1", "chr2"), prefix="g", repeat=1):
    lines = []
    for r in range(repeat):
        for i, chrom in enumerate(chroms):
            attrs = f'gene_id "{prefix}{r}_{i}"; gene_name "{prefix}{r}_{i}"; transcript_id "{prefix}T{r}_{i}";'
            for kind in ("gene", "transcript", "exon"):
                lines.append(f"{chrom}\tt\t{kind}\t10\t100\t.\t+\t.\t{attrs}")
    return ("\n".join(lines) + "\n").encode()


class _Slow:
    """A local mirror: ``body`` in ``chunk``-byte pieces every ``delay`` s; ``length`` False omits Content-Length."""

    def __init__(self, body: bytes, chunk=4096, delay=0.05, length=True):
        self.body, self.chunk, self.delay, self.length = body, chunk, delay, length
        self.requests = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.requests += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                if outer.length:
                    self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                try:
                    for start in range(0, len(outer.body), outer.chunk):
                        self.wfile.write(outer.body[start:start + outer.chunk])
                        self.wfile.flush()
                        time.sleep(outer.delay)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        for port in free_ports():
            try:
                self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
                break
            except OSError:
                continue
        else:
            raise no_free_port_error()
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(autouse=True)
def _fresh():
    download_progress._reset_for_tests()
    yield
    download_progress._reset_for_tests()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    cache = tmp_path / "home" / ".fiberhmm" / "genomes"
    cache.mkdir(parents=True)
    return cache


def _wait(predicate, timeout=20.0):
    ends = time.monotonic() + timeout
    while time.monotonic() < ends:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# ---------- the tracker ----------

def test_reports_bytes_total_rate_and_stage_while_tracked():
    seen = []
    with download_progress.tracking("dm6", label="D. melanogaster", callback=seen.append):
        download_progress.stage("downloading", "genes")
        download_progress.report("https://mirror.example/genes.gtf.gz", 0, 1000)
        time.sleep(0.6)
        download_progress.report("https://mirror.example/genes.gtf.gz", 400, 1000)
        status = download_progress.status("dm6")
        assert status["state"] == "running" and status["stage"] == "downloading" and status["item"] == "genes"
        assert status["bytes"] == 400 and status["total"] == 1000
        assert status["rate"] is not None and 0 < status["rate"] < 1000
        assert not any(k.startswith("_") for k in status)
        download_progress.stage("indexing", "genes")
        assert download_progress.status("dm6")["rate"] is None
    done = download_progress.status("dm6")
    assert done["state"] == "finished" and done["cancelled"] is False
    assert seen[0]["stage"] == "downloading" and seen[-1]["stage"] == "indexing"


def test_an_unknown_total_is_none_and_nothing_reports_outside_a_tracked_load():
    download_progress.report("https://x/y", 10, -1)   # untracked: ignored
    assert download_progress.status("dm6") == {"genome_id": "dm6", "state": "idle"}
    with download_progress.tracking("dm6"):
        download_progress.report("https://x/y", 10, -1)
        assert download_progress.status("dm6")["total"] is None


def test_cancel_stops_the_next_chunk_and_the_next_run_starts_uncancelled():
    with download_progress.tracking("dm6"):
        download_progress.report("u", 0, 10)
        assert download_progress.cancel("dm6")["state"] == "cancelling"
        with pytest.raises(DownloadCancelled):
            download_progress.report("u", 5, 10)
        with pytest.raises(DownloadCancelled):
            download_progress.stage("indexing", "genes")
        assert download_progress.cancelled()
    assert download_progress.status("dm6")["cancelled"] is True
    run = download_progress.status("dm6")["run"]
    with download_progress.tracking("dm6"):
        assert not download_progress.cancelled()
        download_progress.report("u", 5, 10)            # a new run: the old cancel does not stop it
        assert download_progress.status("dm6")["run"] == run + 1


def test_cancel_with_nothing_running_does_nothing():
    assert download_progress.cancel("hg38") == {"genome_id": "hg38", "state": "idle"}
    with download_progress.tracking("hg38"):
        pass
    assert download_progress.cancel("hg38")["state"] == "finished"
    with download_progress.tracking("hg38"):
        assert not download_progress.cancelled()


def test_a_second_request_for_the_same_genome_joins_the_running_entry():
    with download_progress.tracking("dm6"):
        with download_progress.tracking("dm6", callback=lambda s: None):
            assert download_progress.status("dm6")["state"] == "running"
        assert download_progress.status("dm6")["state"] == "running"   # the first request still runs
    assert download_progress.status("dm6")["state"] == "finished"


def test_a_callback_may_cancel_and_its_own_failure_is_only_a_warning(monkeypatch):
    monkeypatch.setattr(download_progress, "CALLBACK_INTERVAL", 0.0)

    def stop(status):
        if status.get("bytes"):
            raise DownloadCancelled("stop")
    with download_progress.tracking("dm6", callback=stop):
        download_progress.report("u", 0, 10)
        with pytest.raises(DownloadCancelled):
            download_progress.report("u", 5, 10)

    def broken(status):
        raise ValueError("bad callback")
    with download_progress.tracking("dm6", callback=broken):
        download_progress.stage("downloading", "genes")   # no exception


# ---------- http_download.fetch ----------

def test_fetch_reports_every_chunk_with_the_content_length(tmp_path):
    body = os.urandom(64 * 1024)
    server = _Slow(body, chunk=8192, delay=0.01)
    seen = []
    try:
        with download_progress.tracking("dm6", callback=seen.append):
            download_progress.CALLBACK_INTERVAL, saved = 0.0, download_progress.CALLBACK_INTERVAL
            try:
                http_download.fetch(server.url + "/genes.gtf.gz", str(tmp_path / "out"))
            finally:
                download_progress.CALLBACK_INTERVAL = saved
        status = download_progress.status("dm6")
    finally:
        server.close()
    assert (tmp_path / "out").read_bytes() == body
    assert status["bytes"] == len(body) and status["total"] == len(body)
    counts = [s["bytes"] for s in seen]
    assert counts[0] == 0 and counts[-1] == len(body) and counts == sorted(counts) and len(set(counts)) > 2
    assert all(s["total"] == len(body) for s in seen)


def test_fetch_without_content_length_reports_no_total(tmp_path):
    server = _Slow(b"x" * 20000, chunk=5000, delay=0.01, length=False)
    try:
        with download_progress.tracking("dm6"):
            http_download.fetch(server.url + "/genes.gtf", str(tmp_path / "out"))
            status = download_progress.status("dm6")
    finally:
        server.close()
    assert status["bytes"] == 20000 and status["total"] is None


def test_a_cancelled_fetch_removes_its_partial_file(tmp_path):
    server = _Slow(os.urandom(200 * 1024), chunk=2048, delay=0.02)
    dest = tmp_path / "genes.gtf.tmp.gz"
    errors = []

    def run():
        try:
            with download_progress.tracking("hg38"):
                http_download.fetch(server.url + "/genes.gtf.gz", str(dest))
        except BaseException as exc:   # noqa: BLE001
            errors.append(exc)
    worker = threading.Thread(target=run)
    try:
        worker.start()
        assert _wait(lambda: (download_progress.status("hg38").get("bytes") or 0) > 4096)
        download_progress.cancel("hg38")
        worker.join(30)
    finally:
        server.close()
    assert not worker.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], DownloadCancelled)
    assert not dest.exists()


# ---------- the annotation reset and the genome load ----------

def _state_with_annotation(tmp_path):
    """A reference-free state with someone's annotation loaded: the reset must leave it as it is on a cancel."""
    from state.browser_state import BrowserState
    from services.gene_annotations import load_gtf
    state = BrowserState(None)
    own = tmp_path / "own.gtf"
    own.write_bytes(_gtf_text(prefix="own"))
    state.gtf_data = load_gtf(str(own))
    state.gtf_path = str(own)
    return state


def test_cancelling_the_reset_keeps_the_annotation_and_leaves_no_temporary(tmp_path, home):
    from services.genome_loading import load_genome_annotation_blocking
    state = _state_with_annotation(tmp_path)
    before = state.gtf_data
    server = _Slow(gzip.compress(_gtf_text(repeat=400), compresslevel=0), chunk=2048, delay=0.02)
    results = []
    worker = threading.Thread(target=lambda: results.append(load_genome_annotation_blocking(
        state, "hg38", {"name": "Human", "gtf_url": server.url + "/gencode.basic.annotation.gtf.gz"})))
    try:
        worker.start()
        assert _wait(lambda: (download_progress.status("hg38").get("bytes") or 0) > 4096)
        status = download_progress.status("hg38")
        assert status["item"] == "genes" and status["stage"] == "downloading" and status["total"] > status["bytes"]
        download_progress.cancel("hg38")
        worker.join(30)
    finally:
        server.close()
    assert not worker.is_alive()
    result = results[0]
    assert result["cancelled"] is True and result["success"] is False and not result.get("gtf_loaded")
    assert state.gtf_data is before and state.gtf_path == str(tmp_path / "own.gtf")
    assert sorted(os.listdir(home)) == []          # no .tmp, no .tmp.gz, no half-written hg38.gtf
    assert download_progress.status("hg38")["state"] == "finished"


def test_the_reset_reports_download_decompress_and_indexing_then_loads(tmp_path, home):
    from services.genome_loading import load_genome_annotation_blocking
    state = _state_with_annotation(tmp_path)
    server = _Slow(gzip.compress(_gtf_text(chroms=("chr1", "chr2", "chr3"), prefix="hs", repeat=50)), chunk=4096, delay=0.01)
    seen = []
    try:
        result = load_genome_annotation_blocking(state, "hg38", {"name": "Human", "gtf_url": server.url + "/g.gtf.gz"},
                                                 progress=seen.append)
    finally:
        server.close()
    assert result["success"] and result["gtf_loaded"] and not result.get("cancelled")
    assert state.gtf_path == str(home / "hg38.gtf")
    stages = [(s["stage"], s["item"]) for s in seen]
    assert ("downloading", "genes") in stages and ("decompressing", "genes") in stages and ("indexing", "genes") in stages
    assert stages.index(("decompressing", "genes")) < stages.index(("indexing", "genes"))
    assert any(s["bytes"] and s["total"] for s in seen)
    assert sorted(os.listdir(home)) == ["hg38.gtf"]


def test_a_cached_annotation_still_says_indexing(tmp_path, home):
    from services.genome_loading import load_genome_annotation_blocking
    state = _state_with_annotation(tmp_path)
    (home / "dm6.gtf").write_bytes(_gtf_text(chroms=("chr2L",), prefix="fly"))
    seen = []
    result = load_genome_annotation_blocking(state, "dm6", {"name": "Fly", "gtf_url": "https://unused.example/x.gtf.gz"},
                                             progress=seen.append)
    assert result["success"]
    assert [(s["stage"], s["item"]) for s in seen] == [("indexing", "genes")]


def test_a_cancel_while_the_genes_are_indexed_publishes_nothing(tmp_path, home, monkeypatch):
    from services import gene_annotations
    from services.genome_loading import load_genome_annotation_blocking
    state = _state_with_annotation(tmp_path)
    before = state.gtf_data
    (home / "dm6.gtf").write_bytes(_gtf_text(chroms=("chr2L",), prefix="fly"))
    real = gene_annotations.load_gtf

    def slow_parse(path, *a, **k):
        download_progress.cancel("dm6")             # the user cancels while the GTF is parsed
        return real(path, *a, **k)
    monkeypatch.setattr(gene_annotations, "load_gtf", slow_parse)
    result = load_genome_annotation_blocking(state, "dm6", {"name": "Fly", "gtf_url": "https://unused.example/x.gtf.gz"})
    assert result["cancelled"] and not result["success"]
    assert state.gtf_data is before
    assert (home / "dm6.gtf").exists()             # complete, so it stays cached for the next load


def test_a_cancelled_genome_load_changes_nothing(tmp_path, home):
    """Cancelled while the sequence downloads: no annotation is fetched and the reference is the one before."""
    from services.genome_loading import load_genome_blocking
    state = _state_with_annotation(tmp_path)
    before = state.gtf_data
    fasta = (">chr1\n" + "ACGT" * 20000 + "\n").encode()
    server = _Slow(fasta, chunk=2048, delay=0.02)
    results = []
    info = {"name": "Fly", "fasta_urls": [server.url + "/dm6.fa"], "gtf_url": server.url + "/dm6.gtf.gz"}
    worker = threading.Thread(target=lambda: results.append(load_genome_blocking(state, "dm6", info)))
    try:
        worker.start()
        assert _wait(lambda: (download_progress.status("dm6").get("bytes") or 0) > 4096)
        assert download_progress.status("dm6")["item"] == "sequence"
        download_progress.cancel("dm6")
        worker.join(30)
    finally:
        server.close()
    assert not worker.is_alive()
    result = results[0]
    assert result["cancelled"] and not result["success"] and not result.get("fasta_loaded")
    assert server.requests == 1                     # the annotation was never asked for
    assert state.fasta is None and state.gtf_data is before and state.current_genome != "dm6"
    assert not [n for n in os.listdir(home) if n.endswith((".tmp", ".gz"))]


def test_a_cancelled_annotation_after_a_loaded_sequence_keeps_the_foreign_annotation_branch_intact(tmp_path, home):
    """The sequence is the genome's already: a cancelled annotation download leaves the loaded genes in place (a
    declined or failed one would clear another genome's)."""
    import pysam
    from state.browser_state import BrowserState
    from services.gene_annotations import load_gtf
    from services.genome_loading import load_genome_blocking
    fa = tmp_path / "dm6.fa"
    fa.write_text(">chr2L\n" + "ACGT" * 50 + "\n")
    pysam.faidx(str(fa))
    state = BrowserState(None)
    assert state._load_fasta(str(fa)) is None and state.current_genome == "dm6"
    other = tmp_path / "other.gtf"
    other.write_bytes(_gtf_text(chroms=("chrI",), prefix="yeast"))
    state.gtf_data = load_gtf(str(other))
    state.gtf_path = str(other)
    before = state.gtf_data
    server = _Slow(gzip.compress(_gtf_text(repeat=400), compresslevel=0), chunk=2048, delay=0.02)
    results = []
    worker = threading.Thread(target=lambda: results.append(load_genome_blocking(
        state, "dm6", {"name": "Fly", "gtf_url": server.url + "/dm6.gtf.gz"})))
    try:
        worker.start()
        assert _wait(lambda: (download_progress.status("dm6").get("bytes") or 0) > 4096)
        download_progress.cancel("dm6")
        worker.join(30)
    finally:
        server.close()
    assert results[0]["cancelled"] and state.gtf_data is before


# ---------- routes ----------

def _client(state=None, public=False, monkeypatch=None):
    from routers.genome import router
    from state.dependencies import get_state
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_state] = lambda: state
    if monkeypatch is not None:
        monkeypatch.setattr("services.runtime.get_public_mode", lambda: public)
    return TestClient(app)


def test_progress_and_cancel_routes(monkeypatch):
    client = _client(monkeypatch=monkeypatch)
    assert client.get("/api/genome/download_progress", params={"genome_id": "nope"}).status_code == 404
    assert client.get("/api/genome/download_progress", params={"genome_id": "dm6"}).json() == {"genome_id": "dm6", "state": "idle"}
    assert client.post("/api/genome/download_cancel", params={"genome_id": "dm6"}).json()["state"] == "idle"
    with download_progress.tracking("dm6"):
        download_progress.report("https://mirror.example/dm6.gtf.gz", 100, 1000)
        body = client.get("/api/genome/download_progress", params={"genome_id": "dm6"}).json()
        assert body["state"] == "running" and body["bytes"] == 100 and body["total"] == 1000
        assert client.post("/api/genome/download_cancel", params={"genome_id": "dm6"}).json()["state"] == "cancelling"
        assert download_progress.cancelled()


def test_a_public_server_refuses_cancel(monkeypatch):
    client = _client(public=True, monkeypatch=monkeypatch)
    assert client.post("/api/genome/download_cancel", params={"genome_id": "dm6"}).status_code == 403
    assert client.get("/api/genome/download_progress", params={"genome_id": "dm6"}).status_code == 200


def test_reset_route_answers_cancelled(tmp_path, home, monkeypatch):
    import services.genome_registry as registry
    state = _state_with_annotation(tmp_path)
    before = state.gtf_data
    server = _Slow(gzip.compress(_gtf_text(repeat=400), compresslevel=0), chunk=2048, delay=0.02)
    monkeypatch.setitem(registry.GENOME_REGISTRY, "hg38", dict(registry.GENOME_REGISTRY["hg38"], gtf_url=server.url + "/g.gtf.gz"))
    client = _client(state, monkeypatch=monkeypatch)
    answers = []
    worker = threading.Thread(target=lambda: answers.append(
        client.post("/api/genome/reset_annotation", params={"genome_id": "hg38"}).json()))
    try:
        worker.start()
        assert _wait(lambda: (download_progress.status("hg38").get("bytes") or 0) > 4096)
        client.post("/api/genome/download_cancel", params={"genome_id": "hg38"})
        worker.join(30)
    finally:
        server.close()
    assert answers[0]["cancelled"] is True and answers[0]["success"] is False
    assert state.gtf_data is before and os.listdir(home) == []


# ---------- local mirrors (FIBERBROWSER_GENOME_URLS) ----------

def test_genome_url_overrides_replace_only_url_fields_of_known_genomes(tmp_path):
    import json
    from services.genome_registry import apply_url_overrides
    registry = {"hg38": {"name": "Human", "gtf_url": "https://a/x.gtf.gz", "fasta_urls": ["https://a/x.fa"]}}
    path = tmp_path / "urls.json"
    path.write_text(json.dumps({"hg38": {"gtf_url": "http://127.0.0.1:1/g.gtf.gz", "name": "renamed"}, "zz9": {"gtf_url": "u"}}))
    assert apply_url_overrides(registry, str(path)) == ["hg38"]
    assert registry["hg38"] == {"name": "Human", "gtf_url": "http://127.0.0.1:1/g.gtf.gz", "fasta_urls": ["https://a/x.fa"]}
    assert apply_url_overrides(registry, str(tmp_path / "missing.json")) == []
    assert apply_url_overrides(registry, "") == []


# ---------- BrowserClient ----------

def test_browser_client_maps_progress_and_cancel_requests():
    from test_browser_client_parity311 import Recorder
    c = Recorder()
    c.genome_download_progress("hg38")
    assert c.last() == ("GET", "/api/genome/download_progress", {"genome_id": "hg38"})
    c.cancel_genome_download("hg38")
    assert c.last() == ("POST", "/api/genome/download_cancel", {}, {"genome_id": "hg38"})


def test_browser_client_progress_callback_hears_the_download_and_may_cancel():
    from browser_client import BrowserClient

    class Fake(BrowserClient):
        def __init__(self):
            self.url = "http://test"
            self.cancelled = threading.Event()
            self.polls = 0

        def genome_download_progress(self, genome_id, token=None):
            self.polls += 1
            return {"genome_id": genome_id, "state": "running", "stage": "downloading", "item": "genes",
                    "bytes": self.polls * 100, "total": 10_000}

        def cancel_genome_download(self, genome_id, run=None, token=None):
            self.cancelled.set()
            return {"state": "cancelling"}

    client = Fake()
    heard = []

    def blocking_reset(token):
        assert client.cancelled.wait(10)
        return {"success": False, "cancelled": True}

    def callback(status):
        heard.append(status)
        return False if len(heard) >= 2 else None
    result = client._with_download_progress("hg38", callback, blocking_reset, poll=0.01)
    assert result == {"success": False, "cancelled": True}
    assert len(heard) >= 2 and heard[0]["bytes"] < heard[1]["bytes"]
    assert client.cancelled.is_set()

    # Without a callback the call is the plain blocking request, as before.
    calls = []

    class Plain(BrowserClient):
        def __init__(self):
            self.url = "http://test"

        def _post_response(self, endpoint, data=None, params=None, timeout=60, files=None):
            calls.append((endpoint, params, timeout))

            class R:
                def json(self_inner):
                    return {"success": True}
            return R()
    assert Plain().reset_annotation("hg38") == {"success": True}
    assert calls == [("/api/genome/reset_annotation", {"genome_id": "hg38"}, 1800)]


# ---------- API / headless parity: every browser request with the download card has a client twin ----------

# The browser's requests wrapped in trackGenomeRequest (the download card) and the client method that sends the
# same request with ``progress=``. A new wrapped request without a twin here fails the drift check below.
GENOME_DOWNLOAD_PARITY = {
    "api/reference.ts:loadGenome": ("load_genome", "/api/load_genome"),
    "api/reference.ts:resetAnnotation": ("reset_annotation", "/api/genome/reset_annotation"),
    "api/recentGenomes.ts:openRecentGenome": ("open_recent_genome", "/api/recent_genomes/open"),
    "api/panelGenomes.ts:postAttach": ("attach_panel_genome", "/api/panel_genomes/attach"),
}


def _frontend_tracked_requests():
    import re
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / "browser" / "frontend" / "src"
    found = set()
    for path in [*src.rglob("*.ts"), *src.rglob("*.tsx")]:
        if ".test." in path.name or path.name == "genomeDownloadStore.ts":
            continue
        text = path.read_text(encoding="utf-8")
        if "trackGenomeRequest(" not in text:
            continue
        for match in re.finditer(r"trackGenomeRequest\(", text):
            head = text[:match.start()]
            fn = re.findall(r"function\s+(\w+)", head)   # the function the call is in
            found.add(f"{path.relative_to(src).as_posix()}:{fn[-1] if fn else '?'}")
    return found


def test_every_browser_request_with_the_download_card_has_a_client_twin_with_progress():
    import inspect
    from browser_client import BrowserClient
    assert _frontend_tracked_requests() == set(GENOME_DOWNLOAD_PARITY)
    for method, _endpoint in GENOME_DOWNLOAD_PARITY.values():
        params = inspect.signature(getattr(BrowserClient, method)).parameters
        assert "progress" in params and params["progress"].default is None, method


@pytest.mark.parametrize("call, endpoint, genome_id", [
    (lambda c, p: c.load_genome("dm6", progress=p), "/api/load_genome", "dm6"),
    (lambda c, p: c.reset_annotation("dm6", progress=p), "/api/genome/reset_annotation", "dm6"),
    (lambda c, p: c.open_recent_genome("registry:dm6", progress=p), "/api/recent_genomes/open", "dm6"),
    (lambda c, p: c.attach_panel_genome(["ds1"], genome_id="dm6", progress=p), "/api/panel_genomes/attach", "dm6"),
])
def test_each_client_twin_reports_progress_and_cancels_through_the_callback(call, endpoint, genome_id):
    from browser_client import BrowserClient

    class Fake(BrowserClient):
        def __init__(self):
            self.url = "http://test"
            self.cancelled = threading.Event()
            self.posted = []
            self.polled = []

        def genome_download_progress(self, gid, token=None):
            self.polled.append(gid)
            return {"genome_id": gid, "state": "running", "stage": "downloading", "bytes": len(self.polled)}

        def cancel_genome_download(self, gid, run=None, token=None):
            self.cancelled.set()
            return {"state": "cancelling"}

        def _post_response(self, ep, data=None, params=None, timeout=60, files=None):
            self.posted.append(ep)
            assert str((params or {}).get("download_token", "")).startswith("py-")   # its own run (audit 63 C-22)
            assert self.cancelled.wait(10)

            class R:
                def json(self_inner):
                    return {"success": False, "cancelled": True}
            return R()

        def _post(self, ep, data=None, params=None):
            raise AssertionError("a progress call must not use the plain blocking post")

    client = Fake()
    heard = []
    result = call(client, lambda status: heard.append(status) or False)
    assert result == {"success": False, "cancelled": True}
    assert client.posted == [endpoint] and heard and set(client.polled) == {genome_id}
    assert client.cancelled.is_set()


def test_local_files_never_poll_a_genome_download():
    from test_browser_client_parity311 import Recorder
    c = Recorder()
    heard = []
    c.open_recent_genome("fasta:/data/ref.fa", progress=heard.append)
    assert c.last()[1] == "/api/recent_genomes/open"
    c.attach_panel_genome(["ds1"], fasta_path="/data/ref.fa", progress=heard.append)
    assert c.last()[1] == "/api/panel_genomes/attach"
    assert heard == [] and not [call for call in c.calls if call[1] == "/api/genome/download_progress"]


def test_the_app_installs_are_a_documented_exclusion_from_the_client():
    import re
    from pathlib import Path
    from browser_client import BrowserClient
    # The app update and the FiberHMM updater change the installed app: no client method, a documented refusal.
    names = [n for n in vars(BrowserClient) if not n.startswith("_")]
    assert not [n for n in names if re.search(r"install|app_update|update_app|fiberhmm_update", n)], names
    doc = (Path(__file__).resolve().parents[1] / "docs" / "jupyter-api.md").read_text(encoding="utf-8")
    assert "Not in the client (the desktop app's own installs)" in doc
    assert "pip install -U fiberhmm" in doc
    # Downloads outside a registry genome's tracked load: documented as reporting no progress.
    assert "report nothing to the download card or to `progress=`" in " ".join(doc.split())


# ---------- audit round (Codex r1) ----------

def test_status_never_shows_a_mirrors_credentials_or_signed_query():
    with download_progress.tracking("hg38"):
        download_progress.report("https://user:secret@mirror.example:8443/g/genes.gtf.gz?token=abc#frag", 10, 100)
        status = download_progress.status("hg38")
    assert status["url"] == "https://mirror.example:8443/g/genes.gtf.gz"
    assert "secret" not in repr(status) and "token" not in repr(status)
    assert download_progress.display_url("not a url") is None and download_progress.display_url(None) is None


def test_a_new_file_does_not_show_the_previous_files_bytes_or_host():
    with download_progress.tracking("dm6"):
        download_progress.stage("downloading", "sequence")
        download_progress.report("https://a.example/dm6.fa", 1000, 1000)
        download_progress.stage("downloading", "genes")   # the annotation's server has not answered yet
        status = download_progress.status("dm6")
    assert status["item"] == "genes" and status["bytes"] == 0 and status["total"] is None and status["url"] is None


def test_a_late_cancel_for_an_earlier_run_never_stops_a_later_one():
    with download_progress.tracking("dm6"):
        first = download_progress.status("dm6")["run"]
    with download_progress.tracking("dm6"):
        assert download_progress.status("dm6")["run"] == first + 1
        assert download_progress.cancel("dm6", run=first)["state"] == "running"
        assert not download_progress.cancelled()
        assert download_progress.cancel("dm6", run=first + 1)["state"] == "cancelling"
        assert download_progress.cancelled()


def test_a_request_after_a_cancel_starts_a_new_run_instead_of_joining_the_cancelled_one():
    with download_progress.tracking("dm6"):
        download_progress.cancel("dm6")
        with download_progress.tracking("dm6", callback=lambda s: None):   # another request meanwhile
            assert not download_progress.cancelled()
        assert download_progress.cancelled()


def test_a_cancel_route_with_a_stale_run_is_a_no_op(monkeypatch):
    client = _client(monkeypatch=monkeypatch)
    with download_progress.tracking("dm6"):
        run = download_progress.status("dm6")["run"]
        assert client.post("/api/genome/download_cancel", params={"genome_id": "dm6", "run": run - 1}).json()["state"] == "running"
        assert not download_progress.cancelled()


def test_a_cancel_while_the_sequence_is_indexed_publishes_nothing(tmp_path, home, monkeypatch):
    from services import fasta_handles
    from services.genome_loading import load_genome_blocking
    state = _state_with_annotation(tmp_path)
    before = state.gtf_data
    real = fasta_handles.ThreadLocalFasta

    def opening(path, *a, **k):
        download_progress.cancel("dm6")            # the user cancels while the downloaded sequence is opened
        return real(path, *a, **k)
    monkeypatch.setattr(fasta_handles, "ThreadLocalFasta", opening)
    server = _Slow((">chr1\n" + "ACGT" * 2000 + "\n").encode(), chunk=1 << 16, delay=0)
    try:
        result = load_genome_blocking(state, "dm6", {"name": "Fly", "fasta_urls": [server.url + "/dm6.fa"],
                                                     "gtf_url": server.url + "/dm6.gtf.gz"})
    finally:
        server.close()
    assert result["cancelled"] and not result["success"] and not result.get("fasta_loaded")
    assert server.requests == 1                     # no annotation after it
    assert state.fasta is None and state.gtf_data is before and state.current_genome != "dm6"


def test_a_load_queued_behind_another_is_cancelled_by_the_same_cancel(tmp_path, home):
    from services.genome_loading import load_genome_blocking, reference_lock
    state = _state_with_annotation(tmp_path)
    before = state.gtf_data
    server = _Slow((">chr1\n" + "ACGT" * 2000 + "\n").encode(), chunk=1 << 16, delay=0)
    results = []
    info = {"name": "Fly", "fasta_urls": [server.url + "/dm6.fa"], "gtf_url": server.url + "/dm6.gtf.gz"}
    lock = reference_lock(state)
    lock.acquire()                                   # another load of this reference is running
    try:
        worker = threading.Thread(target=lambda: results.append(load_genome_blocking(state, "dm6", info)))
        worker.start()
        assert _wait(lambda: download_progress.status("dm6").get("state") == "running")   # tracked while queued
        download_progress.cancel("dm6")
    finally:
        lock.release()
    worker.join(30)
    server.close()
    assert results[0]["cancelled"] and not results[0]["success"]
    assert server.requests == 0 and state.fasta is None and state.gtf_data is before


def test_a_queued_annotation_reset_is_cancelled_too(tmp_path, home):
    from services.genome_loading import load_genome_annotation_blocking, reference_write_lock
    state = _state_with_annotation(tmp_path)
    before = state.gtf_data
    results = []
    lock = reference_write_lock(state)
    with lock:
        worker = threading.Thread(target=lambda: results.append(load_genome_annotation_blocking(
            state, "hg38", {"name": "Human", "gtf_url": "http://127.0.0.1:9/never.gtf.gz"})))
        worker.start()
        assert _wait(lambda: download_progress.status("hg38").get("state") == "running")
        download_progress.cancel("hg38")
    worker.join(30)
    assert results[0]["cancelled"] and not results[0]["success"] and state.gtf_data is before


@pytest.mark.parametrize("name, gzipped", [("genes.gtf.gz?token=abc", True), ("genes.gtf.gz", False), ("genes", True)])
def test_the_annotation_is_decompressed_by_its_bytes_not_its_url(tmp_path, home, name, gzipped):
    from services.genome_loading import load_genome_annotation_blocking
    state = _state_with_annotation(tmp_path)
    text = _gtf_text(chroms=("chr1",), prefix="hs", repeat=3)
    server = _Slow(gzip.compress(text) if gzipped else text, delay=0)
    try:
        result = load_genome_annotation_blocking(state, "hg38", {"name": "Human", "gtf_url": f"{server.url}/{name}"})
    finally:
        server.close()
    assert result["success"] and result["gtf_loaded"]
    assert (home / "hg38.gtf").read_bytes() == text and sorted(os.listdir(home)) == ["hg38.gtf"]


def test_a_cancelled_panel_genome_download_attaches_nothing(monkeypatch):
    import types
    from services import genome_loading, panel_genomes
    state = types.SimpleNamespace(datasets={"ds1": object()}, current_genome="hg38")
    monkeypatch.setattr(genome_loading, "load_genome_blocking",
                        lambda ctx, gid, info, progress=None: {"success": True, "fasta_loaded": True,
                                                               "gtf_loaded": False, "cancelled": True})
    out = panel_genomes.attach(state, ["ds1"], genome_id="dm6")
    assert out["success"] is False and out["cancelled"] is True and out["genome"] is None
    assert panel_genomes.contexts(state) == {} and panel_genomes.assignments(state) == {}
    assert out["error"] == "Cancelled: nothing was attached"


def test_the_client_cancels_and_waits_for_the_load_when_its_callback_fails():
    from browser_client import BrowserClient

    class Fake(BrowserClient):
        def __init__(self):
            self.url = "http://test"
            self.cancel_runs = []
            self.stopped = threading.Event()

        def genome_download_progress(self, gid, token=None):
            return {"genome_id": gid, "state": "running", "stage": "downloading", "bytes": 1, "run": 7}

        def cancel_genome_download(self, gid, run=None, token=None):
            self.cancel_runs.append((run, token))
            self.stopped.set()
            return {"state": "cancelling"}

    client = Fake()
    finished = threading.Event()

    def blocking(token):
        assert client.stopped.wait(10)
        time.sleep(0.05)
        finished.set()
        return {"success": False, "cancelled": True}

    def broken(status):
        raise ValueError("callback bug")
    with pytest.raises(ValueError, match="callback bug"):
        client._with_download_progress("dm6", broken, blocking, poll=0.01)
    # Cancelled by the request's own token (never the run a poll happened to see), and the load had ended.
    assert len(client.cancel_runs) == 1 and client.cancel_runs[0][0] is None and client.cancel_runs[0][1].startswith("py-")
    assert finished.is_set()


def test_the_updater_cancel_route_runs_off_the_event_loop(monkeypatch):
    import asyncio
    from routers import app_info
    from services import fiberhmm_update
    release = threading.Event()

    def slow_cancel(install=None):
        release.wait(5)                              # an activation holds the updater's lock
        return {"state": "cancelled"}
    monkeypatch.setattr(fiberhmm_update, "cancel_install", slow_cancel)

    async def main():
        ticks = 0
        task = asyncio.create_task(app_info.cancel_fiberhmm_install())
        for _ in range(5):
            await asyncio.sleep(0.01)
            ticks += 1                               # the loop keeps running while the cancel waits
        release.set()
        return ticks, await task
    ticks, answer = asyncio.run(main())
    assert ticks == 5 and answer == {"state": "cancelled"}
