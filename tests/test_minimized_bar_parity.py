"""The minimized-panels bar's position (3.2, DESIGN_POPOUT_CHECKPOINTS §2): Python sets and replays it like the tab's
setting (Settings > Reads & Display > Minimized panels), and figures say why they ignore it."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "browser"))

from browser_client import BrowserClient  # noqa: E402


class Recorder(BrowserClient):
    def __init__(self, snapshot=None):
        self.url = "http://test"
        self.calls = []
        self.snapshot = snapshot or {}

    def _get(self, endpoint, params=None):
        self.calls.append(("GET", endpoint, params or {}))
        return {"settings": self.snapshot} if endpoint == "/api/jupyter/settings" else {}

    def _post(self, endpoint, data=None, params=None):
        self.calls.append(("POST", endpoint, data or {}))
        return {"success": True}


def test_set_minimized_bar_position_posts_the_setting_and_takes_short_names():
    c = Recorder()
    c.set_minimized_bar_position("above-datasets")
    assert c.calls[-1] == ("POST", "/api/jupyter/settings", {"minimized_bar_position": "above-datasets"})
    c.set_minimized_bar_position()
    assert c.calls[-1][2] == {"minimized_bar_position": "below-datasets"}
    c.set_minimized_bar_position("Above")
    assert c.calls[-1][2] == {"minimized_bar_position": "above-datasets"}
    c.set_minimized_bar_position("below_datasets")
    assert c.calls[-1][2] == {"minimized_bar_position": "below-datasets"}
    with pytest.raises(ValueError, match="below-datasets"):
        c.set_minimized_bar_position("sideways")


def test_the_key_works_in_set_browser_settings_and_a_replayed_snapshot():
    assert "minimized_bar_position" in BrowserClient.PARITY_SETTING_KEYS
    c = Recorder()
    c.set_browser_settings(minimized_bar_position="above-datasets")
    posted = [call for call in c.calls if call[0] == "POST"]
    assert posted and posted[-1][2].get("minimized_bar_position") == "above-datasets"
    c = Recorder()
    c.apply_browser_settings({"minimized_bar_position": "above-datasets"})
    posted = [call for call in c.calls if call[0] == "POST"]
    assert any(call[2].get("minimized_bar_position") == "above-datasets" for call in posted)
    # Not reported (None) is not a value: nothing is replayed for it.
    c = Recorder()
    c.apply_browser_settings({"minimized_bar_position": None, "min_fp_quality": 5})
    assert all("minimized_bar_position" not in call[2] for call in c.calls if call[0] == "POST")


def test_the_request_model_accepts_only_the_two_positions():
    from models.requests import JupyterBrowserSettingsRequest
    assert JupyterBrowserSettingsRequest(minimized_bar_position="below-datasets").minimized_bar_position == "below-datasets"
    assert JupyterBrowserSettingsRequest(minimized_bar_position="above-datasets").minimized_bar_position == "above-datasets"
    with pytest.raises(Exception):
        JupyterBrowserSettingsRequest(minimized_bar_position="left")


def test_figures_explain_why_they_ignore_the_bar_and_a_queue_merges_it():
    from services.figure.notebook_settings import NOT_FIGURE_FIELDS
    from services.jupyter_endpoint import REPLACING_SETTINGS
    assert "minimized" in NOT_FIGURE_FIELDS["minimized_bar_position"]
    assert "minimized_bar_position" in REPLACING_SETTINGS
