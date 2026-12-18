"""The app window's menu bar with a real GUI (macOS, opt-in).

Runs tests/desktop_menu_harness.py: the real DesktopApp (a stub server in place of
FiberBrowser's) under pywebview, fires the native File menu items on the main
thread as a click or Cmd+N does, and counts the native windows. In 3.0.0-3.1.4
New Window and New Independent Workspace showed nothing.

Opt in with FIBERBROWSER_TEST_GUI=1; FIBERBROWSER_TEST_GUI_PYTHON names an
interpreter with pywebview (default: this one). Windows open on the screen."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from port_list import free_ports

ROOT = Path(__file__).resolve().parents[1]
PYTHON = os.environ.get("FIBERBROWSER_TEST_GUI_PYTHON") or sys.executable

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("FIBERBROWSER_TEST_GUI") != "1",
    reason="GUI test: macOS with FIBERBROWSER_TEST_GUI=1")


def test_file_menu_new_window_and_workspace_open_windows(tmp_path):
    if subprocess.run([PYTHON, "-c", "import webview, AppKit"], capture_output=True).returncode != 0:
        pytest.skip(f"{PYTHON} has no pywebview/pyobjc")
    ports = free_ports()
    if not ports:
        pytest.skip("no free test port")
    out = tmp_path / "result.json"
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), FIBERBROWSER_LOG_DIR=str(tmp_path / "logs"),
               PYTHONPATH=os.pathsep.join([str(ROOT), os.environ.get("PYTHONPATH", "")]).rstrip(os.pathsep))
    proc = subprocess.run([PYTHON, str(ROOT / "tests" / "desktop_menu_harness.py"), str(ports[0]), str(out), "15"],
                          env=env, capture_output=True, text=True, timeout=180)
    assert out.is_file(), proc.stdout + proc.stderr
    result = json.loads(out.read_text())
    assert [s["item"] for s in result["steps"]] == ["New Window", "New Independent Workspace"]
    for step in result["steps"]:
        assert step["fired_on"] == "MainThread"
        assert step["seconds_until_window"] is not None and step["seconds_until_window"] < 10, step
    assert result["js_api_open_window"]["seconds_until_window"] is not None
