"""Merge audit 63 Codex 321 r1 #5: a Variants call's read snapshot is final on the wire. Explicit default values in
the call (Max gap 500, Min footprints 5, quality 0, Spanning off, no signal filter) are not replaced by the client's
read policy when the HTTP session adds it (_with_read_policy); without a policy the URL is as the browser sends it.
Snake-case signal filter names are stored by the server's names."""
from __future__ import annotations

import json

from test_audit63_client_read_policy import _client, recorded  # noqa: F401


def _snps_call(calls):
    return next(c for c in calls if c["path"] == "/api/variants/snps")


def test_explicit_defaults_survive_the_client_policy(recorded):
    c = _client()
    c._settings_snapshot = lambda: {}
    c._browser_read_scope = lambda *a, **k: None
    c._browser_hidden_reads = lambda *a, **k: {}
    c.set_read_policy(max_terminal_gap=200, min_footprints=-1, min_fp_quality=20, spanning=True,
                      signal_filters={"hideBackground": True})
    c.scan_snps("d", ("chr1", 0, 100), read_filters=dict(max_terminal_gap=500, min_footprints=5, min_fp_quality=0,
                                                         spanning=False, signal_filters={}))
    q = _snps_call(recorded)["params"]
    assert q["max_terminal_gap"] == "500" and q["min_footprints"] == "5" and q["min_fp_quality"] == "0"
    assert q["spanning"] == "false" and q.get("hide_uncalled", "true") == "true"
    assert not any(json.loads(q["signal_filters"]).values())


def test_without_a_policy_the_url_is_the_browsers(recorded):
    c = _client()
    c._settings_snapshot = lambda: {}
    c._browser_read_scope = lambda *a, **k: None
    c._browser_hidden_reads = lambda *a, **k: {}
    c.scan_snps("d", ("chr1", 0, 100))
    q = _snps_call(recorded)["params"]
    assert {k: q[k] for k in q if k in ("max_terminal_gap", "spanning", "min_fp_quality", "signal_filters")} == {}


def test_snake_case_signal_filters_are_stored_by_the_servers_names():
    c = _client()
    c.set_read_policy(signal_filters={"hide_background": True})
    assert c.get_read_policy()["signal_filters"] == {"hideBackground": True}
