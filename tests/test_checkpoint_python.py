"""Tests for Python BrowserClient checkpoint API and acknowledged browser capture/restore bridge."""
from __future__ import annotations

import threading
import time

import pytest

from browser_client import BrowserClient, CheckpointError
from realpath_helpers import DEMO_BAM, state_client
from services.clustering_endpoint import fit_assignments

Q = "chrom=chr19&start=47514500&end=47518500"


class _TestClientSessionAdapter:
    """Wraps Starlette TestClient so BrowserClient._http_session() hits the live FastAPI app in-process."""

    def __init__(self, test_client):
        self._tc = test_client
        self.headers = {}

    def request(self, method, url, **kwargs):
        path = url.split("://", 1)[-1]
        path = path[path.index("/"):] if "/" in path else "/"
        headers = {**self.headers, **(kwargs.pop("headers", None) or {})}
        kwargs.pop("timeout", None)
        return self._tc.request(method, path, headers=headers, **kwargs)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def delete(self, url, **kwargs):
        return self.request("DELETE", url, **kwargs)


def _client_on(test_client, *, workspace=None) -> BrowserClient:
    bc = BrowserClient.__new__(BrowserClient)
    bc.url = "http://testserver"
    bc.token = None
    bc.workspace = workspace
    bc._session = _TestClientSessionAdapter(test_client)
    if workspace:
        bc._session.headers["X-FiberBrowser-Sandbox"] = workspace
    return bc


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_python_client_checkpoint_list_restore_delete_roundtrip(standalone_app, tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "pools"))

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, state):
        bc = _client_on(tc)

        # Fit clusters + refill
        peaks = tc.post(f"/api/scan_peaks?{Q}&dataset_id=demo&min_footprints=0", json={}).json()["peaks"]
        regions = [{"start": p["start"], "end": p["end"], "mode": "accessibility"} for p in peaks if p["layer"] <= 1][:3]
        fit = tc.post(
            f"/api/cluster_all?{Q}&min_footprints=0&spanning=false",
            json={"dataset_ids": ["demo"], "peak_regions": regions, "k": 3, "method": "combinatorial", "max_reads": 90, "sample_seed": "py"},
        ).json()
        fitted = dict(fit["results"]["demo"]["assignments"])
        tc.post(
            f"/api/assign_to_clusters?{Q}&min_footprints=0&spanning=false",
            json={
                "dataset_ids": ["demo"],
                "peak_regions": fit["peak_regions"],
                "cluster_patterns": fit["cluster_patterns"],
                "sample_seed": "py",
                "max_distance": 0.5,
            },
        )
        live = dict(state.datasets["demo"].cluster_assignments)
        assert len(live) > len(fitted)

        # client.checkpoint(name)
        cp_a = bc.checkpoint(
            "Original combinatorial",
            chrom="chr19",
            start=47514500,
            end=47518500,
            panel_read_scopes={
                "demo": {
                    "panel_id": "demo",
                    "dataset_id": "demo",
                    "chrom": "chr19",
                    "start": 47514500,
                    "end": 47518500,
                    "displayed_ids": sorted(live.keys())[:25],
                }
            },
        )
        assert cp_a["id"].startswith("cp-")
        assert cp_a["name"] == "Original combinatorial"
        assert cp_a["workspace_generation"] == 1

        # client.checkpoints()
        listed = bc.checkpoints()
        assert [c["id"] for c in listed] == [cp_a["id"]]

        # client.get_checkpoint & get_checkpoint_read_scope & check_checkpoint_files
        detail = bc.get_checkpoint(cp_a["id"])
        assert detail["checkpoint"]["name"] == "Original combinatorial"
        scope = bc.get_checkpoint_read_scope(cp_a["id"], panel_id="demo")
        assert len(scope["scope"]["displayed_ids"]) == 25
        files = bc.check_checkpoint_files(cp_a["id"])
        assert files["missing"] == 0 and files["changed"] == 0

        # Mutate workspace
        state.datasets["demo"].cluster_assignments = {}
        state.datasets["demo"].cluster_element_info = None
        state.datasets["demo"].cluster_refill_added = None

        # client.restore_checkpoint(id) (explicit safety_checkpoint=False to verify bare delete below)
        restored = bc.restore_checkpoint(cp_a["id"], wait=True, safety_checkpoint=False)
        assert restored["success"] is True
        assert restored["workspace_generation"] == 2
        assert fit_assignments(state.datasets["demo"]) == fitted
        assert state.datasets["demo"].cluster_assignments == live
        assert state.datasets["demo"].cluster_element_info is not None
        assert bc.workspace_revision()["workspace_generation"] == 2

        # Refusal raises CheckpointError with code & remediation
        state.datasets["demo"].derived_layers = {"sr": {"kind": "state-rules"}}
        with pytest.raises(CheckpointError) as exc_info:
            bc.checkpoint("Refused")
        assert exc_info.value.code == "unsupported_state_rule_layers"
        assert exc_info.value.status_code == 409
        state.datasets["demo"].derived_layers = {}

        # Delete checkpoint
        deleted = bc.delete_checkpoint(cp_a["id"])
        assert deleted["deleted"] is True
        assert bc.checkpoints() == []


@pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")
def test_acknowledged_browser_capture_and_restore_bridge(standalone_app, tmp_path, monkeypatch):
    """Simulates a connected browser tab responding to pending_checkpoint_op via heartbeat/ack endpoints
    while Python calls client.checkpoint() and client.restore_checkpoint(wait=True)."""
    monkeypatch.setenv("FIBERBROWSER_CHECKPOINT_DIR", str(tmp_path / "projects"))

    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (tc, state):
        bc = _client_on(tc)

        # Register a live browser tab via heartbeat
        hb = tc.post("/api/tabs/heartbeat?tab=tab_e2e_sim&window_id=win_sim&visible=true").json()
        assert hb["ok"] is True
        assert hb["workspace_generation"] == 1

        stop_browser = threading.Event()
        browser_events = []

        def browser_simulator():
            seen_ops = set()
            while not stop_browser.is_set():
                poll = tc.get("/api/jupyter/state").json()
                op = poll.get("pending_checkpoint_op")
                if op and op["op_id"] not in seen_ops:
                    seen_ops.add(op["op_id"])
                    if op["type"] == "capture":
                        browser_events.append(("capture", op["op_id"]))
                        tc.post(
                            "/api/checkpoints/browser/capture_ack",
                            json={
                                "op_id": op["op_id"],
                                "workspace_generation": poll["workspace_generation"],
                                "viewport": {"chrom": "chr19", "start": 47514500, "end": 47518500},
                                "frontend_state": {"analysisSampleSeed": "from-live-browser", "darkMode": True},
                                "panel_read_scopes": {
                                    "demo": {
                                        "panel_id": "demo",
                                        "dataset_id": "demo",
                                        "chrom": "chr19",
                                        "start": 47514500,
                                        "end": 47518500,
                                        "displayed_ids": ["read_alpha", "read_beta"],
                                    }
                                },
                                "window_id": "win_sim",
                            },
                        )
                    elif op["type"] == "hydrate":
                        browser_events.append(("hydrate", op["op_id"]))
                        hyd = tc.get("/api/workspace/hydration").json()
                        assert hyd["frontend"]["analysisSampleSeed"] == "from-live-browser"
                        tc.post(
                            "/api/checkpoints/browser/restore_ack",
                            json={
                                "op_id": op["op_id"],
                                "workspace_generation": hyd["workspace_generation"],
                                "verification": {"verified": True, "timedOut": False, "panels": {}},
                            },
                        )
                time.sleep(0.05)

        sim_thread = threading.Thread(target=browser_simulator, daemon=True)
        sim_thread.start()
        try:
            cp = bc.checkpoint("Live browser capture", wait_for_browser=True, timeout=10.0)
            assert cp["summary"]["capture_mode"] == "browser"
            scope = bc.get_checkpoint_read_scope(cp["id"], panel_id="demo")
            assert scope["scope"]["displayed_ids"] == ["read_alpha", "read_beta"]

            rest = bc.restore_checkpoint(cp["id"], wait=True, timeout=10.0, safety_checkpoint=False)
            assert rest["success"] is True
            assert rest["hydrated"] is True
            assert rest["browser_hydration"]["verification"]["verified"] is True
            assert [e[0] for e in browser_events] == ["capture", "hydrate"]
        finally:
            stop_browser.set()
            sim_thread.join(timeout=5)
