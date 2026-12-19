"""The headless render worker launches Chromium with a fixed font setting.

REGRESSION (CI flake of test_playwright_render.py::test_sample_seed_reproducible,
Dec 2026, after the peak-scan wait of 3.1.6): on Linux, Chromium resolves
subpixel positioning per font while a page loads, and rounds the font's ascent
and descent differently with and without it. A panel header's status line,
whose baseline falls on a rounding boundary, was painted at y 17 in some
renders and 18 in others (and canvas text with it), so two renders of the same
request differed. Running Chromium with --disable-font-subpixel-positioning
made 30/30 same-seed pairs identical in a Linux loop (7 to 15 of 30 differed
without it). This static check keeps the flag from being dropped; the real
behaviour is covered by test_sample_seed_reproducible in the Linux CI job.
"""
from __future__ import annotations

import re
from pathlib import Path

WORKER = Path(__file__).resolve().parents[1] / "browser" / "frontend" / "scripts" / "render-headless.mjs"


def _launch_args() -> list[str]:
    source = WORKER.read_text()
    launch = re.search(r"chromium\.launch\(\{(.*?)\}\);", source, re.S)
    assert launch, "chromium.launch({...}) not found in render-headless.mjs"
    args = re.search(r"args:\s*\[(.*?)\]", launch.group(1), re.S)
    assert args, "no args list in chromium.launch"
    return re.findall(r"'([^']+)'", args.group(1))


def test_render_worker_fixes_font_subpixel_positioning():
    assert "--disable-font-subpixel-positioning" in _launch_args()
