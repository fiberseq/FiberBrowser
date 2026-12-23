"""3.2: Min footprints in the toolbar's Filter group, and its Python / Jupyter / headless twin.

The browser shows the threshold, that 5 is the default, and how many reads it hides in view. The client reports
the same: ``get_read_filters()`` (default, auto-relax, the counts the browser synced) and ``get_hidden_reads()``
(any region, with or without a tab), from the same signal counts the read track gets.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import browser_client
from browser_client import BrowserClient, DEFAULT_MIN_FOOTPRINTS, min_footprints_sentence

ROOT = Path(__file__).resolve().parents[1]
DEMO_BAM = ROOT / "browser" / "data" / "demo" / "napa_ddda.bam"
REGION = dict(chrom="chr19", start=47514000, end=47518000)


# ---------- drift: one default everywhere ----------

def test_the_default_is_5_in_the_browser_the_server_the_client_and_headless_figures():
    from services.signal_counts import DEFAULT_MIN_FOOTPRINTS as server_default
    ui = (ROOT / "browser/frontend/src/stores/uiSlice.ts").read_text()
    frontend_default = int(re.search(r"export const DEFAULT_MIN_FOOTPRINTS = (\d+);", ui).group(1))
    figure_default = json.loads((ROOT / "browser/data/figure_defaults.json").read_text())["settings"]["minFootprints"]
    assert DEFAULT_MIN_FOOTPRINTS == server_default == frontend_default == figure_default == 5
    # The docs say so too.
    api = (ROOT / "docs/jupyter-api.md").read_text()
    assert "`default_min_footprints` (5)" in api and "get_hidden_reads(" in api


def test_headless_figures_without_a_saved_value_use_the_default():
    from services.figure import data as figure_data
    src = Path(figure_data.__file__).read_text()
    assert '_int_or(fe.get("minFootprints"), DEFAULT_MIN_FOOTPRINTS)' in src
    reads_src = (ROOT / "browser/services/figure/tracks/reads.py").read_text()
    assert 'fe.get("minFootprints", DEFAULT_MIN_FOOTPRINTS)' in reads_src


# ---------- client: request mapping, no server ----------

class Recorder(BrowserClient):
    def __init__(self, snapshot=None, response=None):
        self.url = "http://test"
        self.calls = []
        self.snapshot = snapshot
        self.response = response or {}

    def _get(self, endpoint, params=None):
        self.calls.append(("GET", endpoint, params or {}))
        if endpoint == "/api/jupyter/settings":
            if self.snapshot is None:
                raise RuntimeError("no browser")
            return {"settings": self.snapshot}
        return dict(self.response)

    def _post(self, endpoint, data=None, params=None):
        self.calls.append(("POST", endpoint, data or {}, params or {}))
        return {"success": True}

    def get_region(self):
        return dict(REGION)


def test_get_read_filters_reports_the_default_the_auto_relax_and_the_counts():
    c = Recorder(snapshot={"min_footprints": 5, "min_fp_quality": 0, "show_duplicate_reads": False,
                           "show_qc_fail_reads": False, "min_footprints_auto_relax": True, "min_footprints_relaxed": None,
                           "reads_hidden_by_min_footprints": {"reads": 3202, "hidden": 29, "uncalled_hidden": 3,
                                                              "few_footprints_hidden": 26, "datasets": 1}})
    f = c.get_read_filters()
    assert f["min_footprints"] == 5 and f["default_min_footprints"] == 5 and f["min_footprints_is_default"] is True
    assert f["min_footprints_auto_relax"] is True and f["min_footprints_relaxed"] is None
    assert f["reads_hidden_by_min_footprints"]["hidden"] == 29
    assert f["summary"] == ("Min footprints 5 (default): reads with fewer than 5 footprint calls, and reads without "
                            "footprint calls, are hidden.")


def test_get_read_filters_says_when_auto_relax_lowered_the_default():
    c = Recorder(snapshot={"min_footprints": 0, "min_footprints_relaxed": {"from": 5, "label": "A", "hidden": 40}})
    f = c.get_read_filters()
    assert f["min_footprints_is_default"] is False
    assert f["min_footprints_relaxed"] == {"from": 5, "label": "A", "hidden": 40}
    assert f["summary"].endswith("(Auto-relaxed from the default.)")


def test_get_read_filters_with_no_browser_describes_the_default():
    f = Recorder(snapshot=None).get_read_filters()
    assert f["min_footprints"] is None
    assert f["default_min_footprints"] == 5 and f["min_footprints_is_default"] is True
    assert f["summary"].startswith("Min footprints 5 (default)")


def test_get_hidden_reads_maps_to_the_endpoint_and_validates():
    c = Recorder(response={"min_footprints": 5, "reads": 3202, "hidden_reads": 29})
    out = c.get_hidden_reads()
    method, endpoint, params = c.calls[-1]
    assert (method, endpoint) == ("GET", "/api/reads/min_footprints_hidden")
    assert params["chrom"] == "chr19" and params["start"] == 47514000
    # Left out, each filter is the open browser's (as its badge counts), resolved by the server.
    assert not {"min_footprints", "include_duplicates", "include_qcfail", "spanning"} & set(params)
    assert out["summary"].endswith("In view: 29 of 3,202 reads hidden.")
    c.get_hidden_reads("chr1", 1, 2, dataset_ids=["a", "b"], min_footprints=-1, include_qcfail=True)
    params = c.calls[-1][2]
    assert params["dataset_ids"] == "a,b" and params["min_footprints"] == -1 and params["include_qcfail"] == "true"
    with pytest.raises(ValueError):
        c.get_hidden_reads("chr1", 1, 2, min_footprints=-2)


def test_set_read_filters_turns_auto_relax_on_and_off():
    c = Recorder(snapshot={})
    c.set_read_filters(auto_relax=False)
    assert c.calls[-1][1:3] == ("/api/jupyter/settings", {"min_footprints_auto_relax": False})
    c.set_read_filters(all_reads=False)
    assert c.calls[-1][2] == {"min_footprints": DEFAULT_MIN_FOOTPRINTS}


def test_the_sentence_matches_the_toolbar():
    assert min_footprints_sentence(None).startswith("Min footprints 5 (default)")
    assert min_footprints_sentence(-1).startswith("All reads, including uncalled")
    assert min_footprints_sentence(0).startswith("Min footprints 0:")
    assert min_footprints_sentence(8).startswith("Min footprints 8:")


def test_the_browser_snapshot_accepts_the_new_fields():
    from models.requests import JupyterBrowserSettingsRequest, JupyterBrowserSettingsSnapshotRequest
    snap = JupyterBrowserSettingsSnapshotRequest(min_footprints=5, min_footprints_default=5, min_footprints_auto_relax=True,
                                                 min_footprints_relaxed=None,
                                                 reads_hidden_by_min_footprints={"reads": 1, "hidden": 0})
    assert snap.min_footprints_default == 5
    assert JupyterBrowserSettingsRequest(min_footprints_auto_relax=False).min_footprints_auto_relax is False


# ---------- the endpoint on the demo BAM ----------

pytestmark_demo = pytest.mark.skipif(not DEMO_BAM.exists(), reason="demo BAM not present")


@pytest.fixture
def demo(client, standalone_app):
    import server as srv
    from state import runtime_state
    from state.browser_state import BrowserState
    from state.runtime_state import set_browser_state
    previous, previous_runtime = srv.state, runtime_state._state
    fresh = BrowserState(None, None, None, None)
    srv.state = fresh
    set_browser_state(fresh)
    try:
        loaded = client.post("/api/demo/load").json()
        assert loaded["success"], loaded
        yield loaded["dataset_id"]
    finally:
        srv.state = previous
        set_browser_state(previous_runtime)


def _rows(client, dataset_id, min_footprints):
    extra = "&hide_uncalled=false" if min_footprints == -1 else ""
    body = client.get(f"/api/reads/compact?chrom={REGION['chrom']}&start={REGION['start']}&end={REGION['end']}"
                      f"&dataset_id={dataset_id}&min_footprints={min_footprints}&max_reads=100000{extra}").json()
    return body.get("total_in_scope", body.get("working_count", len(body["reads"])))


def _hidden(client, **params):
    q = "&".join(f"{k}={v}" for k, v in {**REGION, **params}.items())
    return client.get(f"/api/reads/min_footprints_hidden?{q}").json()


@pytestmark_demo
def test_the_count_is_the_reads_the_filter_removes(client, demo):
    """Not the field it reads: rows at -1 minus rows at the threshold, on an unsampled load."""
    everything = _rows(client, demo, -1)
    for threshold in (0, 5, 10):
        out = _hidden(client, min_footprints=threshold)
        assert out["success"] and out["min_footprints_source"] == "request"
        assert out["hidden_reads"] == everything - _rows(client, demo, threshold), threshold
        assert out["reads"] == everything
        assert out["hidden_reads"] == out["uncalled_hidden"] + out["few_footprints_hidden"]
        assert out["datasets"][demo]["hidden"] == out["hidden_reads"]
    assert _hidden(client, min_footprints=5)["uncalled_hidden"] == 3  # the demo's 3 uncalled reads here
    escape = _hidden(client, min_footprints=-1)
    assert escape["hidden_reads"] == 0 and escape["hides_uncalled"] is False


@pytestmark_demo
def test_with_no_browser_the_default_applies_and_a_synced_browser_wins(client, demo):
    from state.dependencies import get_jupyter_state
    jupyter_state = get_jupyter_state()
    before = dict(getattr(jupyter_state, "browser_settings", {}) or {})
    try:
        jupyter_state.browser_settings.pop("min_footprints", None)
        out = _hidden(client)
        assert out["min_footprints"] == 5 and out["min_footprints_source"] == "default" and out["is_default"] is True
        assert out["default_min_footprints"] == 5
        jupyter_state.browser_settings["min_footprints"] = 10
        jupyter_state.browser_settings["show_qc_fail_reads"] = True
        out = _hidden(client)
        assert out["min_footprints"] == 10 and out["min_footprints_source"] == "browser"
        assert out["include_qcfail"] is True and out["include_duplicates"] is False
    finally:
        jupyter_state.browser_settings.clear()
        jupyter_state.browser_settings.update(before)


@pytestmark_demo
def test_with_no_tab_it_counts_what_a_notebook_set_as_a_headless_figure_uses(client, demo):
    """set_read_filters(min_footprints=10) with no tab: the count uses 10, as figures from the defaults do."""
    from state.dependencies import get_jupyter_state
    from services.figure import notebook_settings
    jupyter_state = get_jupyter_state()
    before_tab = dict(jupyter_state.browser_settings or {})
    before_nb = dict(getattr(jupyter_state, "notebook_settings", {}) or {})
    try:
        jupyter_state.browser_settings.clear()
        assert client.post("/api/jupyter/settings", json={"min_footprints": 10}).status_code == 200
        assert jupyter_state.notebook_settings.get("min_footprints") == 10
        out = _hidden(client)
        assert out["min_footprints"] == 10 and out["min_footprints_source"] == "notebook"
        fe = notebook_settings.apply({"minFootprints": 5}, None, jupyter_state)
        assert fe["minFootprints"] == out["min_footprints"]
    finally:
        jupyter_state.browser_settings.clear()
        jupyter_state.browser_settings.update(before_tab)
        jupyter_state.notebook_settings = before_nb
