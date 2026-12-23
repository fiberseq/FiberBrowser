"""Merge audit 63 Codex 321 r1 #17 (blocking): the hub's own SV feed (/api/reads/compact, include_sv_summary) leaves
out the reads hidden with Hide read (``sv_hidden_reads``), so its count never exceeds what the panels show; the display
reads are unchanged, and a summary kept on the working set is never another hidden cohort's (sv_bam: 13 deletion
carriers; tests/test_sv_events.py)."""
import json

import pytest

from test_sv_events import _compact, sv_client, sv_bam  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("all_reads_including_uncalled")


def _deletion(data):
    return next(c for c in data["sv_summary"]["clusters"] if c["t"] == "D")


def test_sv_summary_leaves_out_hidden_reads(sv_client):
    client, _state = sv_client
    full = _compact(client)
    carriers = sorted(r["id"] for r in full["reads"] if any(e["t"] == "D" for e in r.get("sv") or []))
    assert _deletion(full)["support"] == 13
    hidden = _compact(client, sv_hidden_reads=json.dumps(carriers[:2]))
    assert _deletion(hidden)["support"] == 11
    assert {r["id"] for r in hidden["reads"]} == {r["id"] for r in full["reads"]}   # the display reads unchanged
    assert _deletion(_compact(client))["support"] == 13                               # nothing kept from the hidden one
    assert client.get("/api/reads/compact", params=dict(chrom="x", start=0, end=1, sv_hidden_reads="{")).status_code == 422


def test_hidden_reads_leave_the_summary_of_every_candidate_not_the_display_sample(sv_client):
    """Codex 32 r3 #2: with a display cap below the view's reads, a Hide read still counts every other candidate (the
    summary is made before display sampling), never the displayed sample alone."""
    client, _state = sv_client
    full = _compact(client)
    carriers = sorted(r["id"] for r in full["reads"] if any(e["t"] == "D" for e in r.get("sv") or []))
    capped = _compact(client, max_reads=3)
    assert len(capped["reads"]) <= 3 and _deletion(capped)["support"] == 13
    hidden = _compact(client, max_reads=3, sv_hidden_reads=json.dumps(carriers[:1]))
    assert _deletion(hidden)["support"] == 12


def test_a_named_load_leaves_out_hidden_reads(sv_client):
    """3.1.4 merge Codex #1: a load naming its reads (filter_ids, 3.1.4's named-summary memo) counts the summary without
    the Hide-read reads too, never the memo's count of every named read."""
    client, state = sv_client
    full = _compact(client)
    names = sorted(r["id"] for r in full["reads"])
    carriers = sorted(r["id"] for r in full["reads"] if any(e["t"] == "D" for e in r.get("sv") or []))
    getattr(state, "_broad_cache", {}).clear()           # (cold: the named decode, not the view's broad cache)
    named = _compact(client, filter_ids=",".join(names))
    assert named["server_timings"].get("named_ids") == len(names)
    assert _deletion(named)["support"] == 13
    hidden = _compact(client, filter_ids=",".join(names), sv_hidden_reads=json.dumps(carriers[:3]))
    assert _deletion(hidden)["support"] == 10
    assert _deletion(_compact(client, filter_ids=",".join(names)))["support"] == 13
