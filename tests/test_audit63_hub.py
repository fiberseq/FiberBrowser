"""Audit 63 (FB 3.2) Python and hub fixes: C-14 run_overlay sends the read policy as every hub request does, and an
explicit Min footprints decides the uncalled rule on native and lifted (graph) carriers alike; C-26 the client has the
live-scan lifecycle (plan, run, status, cancel) with a parity row; C-28 the hub parity table has one row per key."""
from __future__ import annotations

import json
from pathlib import Path

from browser_client import BrowserClient

PARITY = Path(__file__).resolve().parents[1] / "browser" / "frontend" / "src" / "features" / "hub" / "hubParity.json"


class Hub(BrowserClient):
    def __init__(self, answers=None):
        self.url, self.calls, self.answers = "http://x", [], dict(answers or {})

    def _hub_request(self, method, path, body=None, params=None, timeout=120):
        # As _hub_request merges them: the client's policy, then this call's params.
        merged = {**self._add_read_policy_params({}, min_footprints=(params or {}).get("min_footprints")), **(params or {})}
        self.calls.append((method, path, body, merged))
        answer = self.answers.get((method, path))
        if isinstance(answer, list):
            return answer.pop(0) if len(answer) > 1 else answer[0]
        return answer if answer is not None else {}

    def _post(self, path, data=None, params=None):
        self.calls.append(("post-raw", path, data, params))
        return {}

    def _post_json_or_raise(self, path, body, timeout=1800):
        self.calls.append(("graph", path, body, None))
        return {"carriers": []}

    def get_region(self):
        return {"chrom": "chr1", "start": 100, "end": 900}


# ------------------------------------------------------------------------------------------------ C-14

def test_c14_run_overlay_sends_the_read_policy_and_an_explicit_min_footprints():
    c = Hub()
    c.set_read_policy(hide_uncalled=False, include_duplicates=True)
    c.run_overlay([{"chrom": "chr1", "start": 100, "end": 200}], [{"datasetId": "d", "kind": "dataset"}], min_footprints=10)
    method, path, body, params = c.calls[-1]
    assert (method, path) == ("post", "/api/hub/overlay")
    assert params["min_footprints"] == 10 and params["hide_uncalled"] == "true"
    assert body["includeDuplicates"] is True and params["include_duplicates"] == "true"
    c.run_overlay([{"chrom": "chr1", "start": 100, "end": 200}], [{"datasetId": "d", "kind": "dataset"}])
    assert c.calls[-1][3]["hide_uncalled"] == "false"     # the client's policy when the call names nothing
    import pytest
    with pytest.raises(ValueError, match="hide_uncalled follows it"):
        c.run_overlay([{"chrom": "chr1", "start": 1, "end": 2}], [{"datasetId": "d"}], min_footprints=10, hide_uncalled=False)
    with pytest.raises(ValueError, match="hide_uncalled follows it"):
        c.run_overlay([{"chrom": "chr1", "start": 1, "end": 2}], [{"datasetId": "d"}], min_footprints=-1, hide_uncalled=True)


def test_c14_graph_requests_let_an_explicit_min_footprints_decide_the_uncalled_rule():
    c = Hub()
    c.set_read_policy(hide_uncalled=False)
    c._graph_post("/api/graph/carriers", {}, 10)
    path = c.calls[-1][1]
    assert "min_footprints=10" in path and "hide_uncalled=true" in path


def test_c14_lifted_loader_reads_the_explicit_threshold_like_native():
    from services.graph_panel.reads import loader_options
    from services.signal_evidence import _hide_uncalled, min_footprints_for_request, request_min_footprints
    token = _hide_uncalled.set(False)
    try:
        with min_footprints_for_request("10"):
            assert loader_options()["min_footprints"] == request_min_footprints() == 10
        assert loader_options()["min_footprints"] == 0    # All reads, no threshold named
    finally:
        _hide_uncalled.reset(token)


# ------------------------------------------------------------------------------------------------ C-26

def test_c26_live_scan_lifecycle_from_python():
    import pytest
    job = {"job_id": "j1", "status": "queued"}
    c = Hub({("post", "/api/scan/jobs"): job, ("get", "/api/scan/jobs/j1"): [{"job_id": "j1", "status": "running"},
                                                                              {"job_id": "j1", "status": "complete", "scans": ["s"]}],
             ("delete", "/api/scan/jobs/j1"): {"job_id": "j1", "status": "cancelling"},
             ("post", "/api/scan/plan"): {"units": 3},
             ("get", "/api/scan/available"): {"available": True, "modules": [{"name": "fp"}, {"name": "peaks"}]}})
    c.get_datasets = lambda: [{"id": "b", "data_type": "bam"}, {"id": "w", "data_type": "bigwig"}]
    c.set_read_policy(include_qcfail=True, hide_uncalled=False, min_fp_quality=70)
    assert c.plan_scan()["units"] == 3
    _, path, body, params = c.calls[-1]
    # The dialog's defaults: its scannable datasets and its default modules this FiberHMM has (fp; nfr is missing).
    assert body == {"datasets": ["b"], "modules": ["fp"], "scope": "view", "chrom": "chr1", "start": 100, "end": 900,
                    "include_duplicates": False, "include_qcfail": True}
    # The read filters ride on the URL (the server reads them there); an explicit one wins over the client's.
    c.plan_scan(["b"], ["fp"], min_footprints=10, min_fp_quality=0, signal_filters=["hide_background"])
    params = c.calls[-1][3]
    assert (params["min_footprints"], params["hide_uncalled"], params["min_fp_quality"]) == (10, "true", 0)
    assert '"hideBackground": true' in params["signal_filters"]
    with pytest.raises(ValueError, match="Spanning"):
        c.plan_scan(["b"], ["fp"], spanning=True)
    done = c.run_scan(["b"], "fp", scope="regions", regions=[("chr2", 1, 50)], poll_interval=0)
    assert done["status"] == "complete"
    submits = [b for m, p, b, _ in c.calls if (m, p) == ("post", "/api/scan/jobs")]
    assert submits[-1]["regions"] == [["chr2", 1, 50]] and submits[-1]["modules"] == ["fp"]
    assert c.run_scan(["b"], "fp", wait=False)["status"] == "queued"
    assert c.cancel_scan("j1")["status"] == "cancelling"
    with pytest.raises(ValueError):
        c.plan_scan(["b"], [])
    with pytest.raises(ValueError):
        c.plan_scan(["b"], ["fp"], scope="bed")


def test_c26_the_wait_never_outlasts_its_timeout():
    import time
    import pytest
    c = Hub({("post", "/api/scan/jobs"): {"job_id": "j1", "status": "queued"},
             ("get", "/api/scan/jobs/j1"): {"job_id": "j1", "status": "running"}})
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        c.run_scan(["b"], "fp", timeout=0.2, poll_interval=30)
    assert time.monotonic() - t0 < 5


def test_c26_plan_scan_through_the_real_router_reports_the_url_read_policy(monkeypatch):
    """The real /api/scan/plan reads the read filters from the URL the client sends."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import scan as scan_router
    from services.signal_evidence import SignalFilterMiddleware, request_min_footprints, request_hide_uncalled
    seen = {}

    def fake_plan(state, request):
        seen["min"], seen["hide"] = request_min_footprints(), request_hide_uncalled()
        from services.scan.planning import ScanPlanError
        raise ScanPlanError("stop here")
    monkeypatch.setattr("services.scan.planning.build_plan", fake_plan)
    monkeypatch.setattr("services.lab.paths.enforcing", lambda: False)
    app = FastAPI()
    app.include_router(scan_router.router)
    app.dependency_overrides[scan_router.get_state] = lambda: object()
    app.add_middleware(SignalFilterMiddleware)
    tc = TestClient(app)

    class Live(BrowserClient):
        def __init__(self):
            self.url = ""

        def _http_session(self):
            return tc

        def get_region(self):
            return {"chrom": "chr1", "start": 1, "end": 100}
    import pytest
    from browser_client import HubRequestError
    with pytest.raises(HubRequestError, match="stop here"):
        Live().plan_scan(["b"], ["fp"], min_footprints=12)
    assert seen == {"min": 12, "hide": True}


def test_c26_scans_have_a_parity_row_with_the_lifecycle():
    table = json.loads(PARITY.read_text(encoding="utf-8"))
    assert {"plan_scan", "run_scan", "get_scan_job", "cancel_scan"} <= set(table["scans"]["methods"])


# ------------------------------------------------------------------------------------------------ C-28

def test_c28_the_hub_parity_table_names_each_tab_once():
    keys = []
    json.loads(PARITY.read_text(encoding="utf-8"), object_pairs_hook=lambda pairs: keys.append([k for k, _ in pairs]) or dict(pairs))
    top = keys[-1]
    assert len(top) == len(set(top)), sorted(k for k in top if top.count(k) > 1)
    row = json.loads(PARITY.read_text(encoding="utf-8"))["quantify"]
    assert {"quantify", "quantify_window", "set_hub_tab"} <= set(row["methods"])
    # The selection twin exists; only selection with hits is refused (and says so).
    assert "selection" in row["twin"] and "QUANT_SELECTION_HITS_MESSAGE" in row["refusal"]
    assert "until its twin lands" not in row["refusal"]


def test_o1_the_final_hub_poll_never_outlasts_the_wait():
    import time as _t
    import pytest
    from browser_client import BrowserClient
    c = BrowserClient.__new__(BrowserClient)
    timeouts = []

    def slow(method, path, body=None, params=None, timeout=120):
        timeouts.append(timeout)
        if timeout < 0.2:
            raise TimeoutError("read timed out")       # the transport honours the timeout it is given
        _t.sleep(0.3)
        return {"status": "done"}
    c._hub_request = slow
    with pytest.raises(TimeoutError):
        c._hub_wait("/x", {"status": "running", "job_id": "j"}, timeout=0.05, poll_interval=0.01, what="Scan")
    assert timeouts and max(timeouts) <= 0.05
