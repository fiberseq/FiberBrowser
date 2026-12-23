"""Merge of FiberBrowser 3.1.5/3.1.6 into 3.2: a named load's SV summary (3.1.5: kept per reads, deferred for large
loads, and on the direct "methylation" load path too) leaves out the reads hidden with Hide read
(``sv_hidden_reads``, merge audit 63), on both load paths, inline and through the deferred follow-up
(``sv_summary_only``). sv_bam has 13 deletion carriers (tests/test_sv_events.py)."""
import json

import pytest

from test_sv_events import _compact, sv_client, sv_bam  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("all_reads_including_uncalled")

# The working-set path, and the direct (methylation) path a CIGAR request takes (needs_direct_read_load).
PATHS = [(dict(), "named_ids"), (dict(include_cigar="true"), "direct_named_ids")]


def _deletion(data):
    return next(c for c in data["sv_summary"]["clusters"] if c["t"] == "D")


def _clear(state):
    state._methylation_cache = {}
    for name in ("_named_rows_cache", "_named_sv_memo"):
        state.__dict__.pop(name, None)
    for name in ("_broad_cache", "_working_set_cache"):
        getattr(state, name).clear()


@pytest.mark.parametrize("extra,path", PATHS)
def test_named_inline_and_deferred_summaries_leave_out_hidden_reads(sv_client, monkeypatch, extra, path):
    from services import read_endpoint
    client, state = sv_client
    full = _compact(client, **extra)
    names = sorted(r["id"] for r in full["reads"])
    carriers = sorted(r["id"] for r in full["reads"] if any(e["t"] == "D" for e in r.get("sv") or []))
    assert len(carriers) >= 3
    hidden = json.dumps(carriers[:3])
    named = dict(filter_ids=",".join(names), **extra)
    _clear(state)
    inline = _compact(client, **named, sv_hidden_reads=hidden)
    assert path in inline["server_timings"], sorted(inline["server_timings"])
    assert _deletion(inline)["support"] == _deletion(full)["support"] - 3
    # Deferred (3.1.5): the load answers without its summary; the follow-up with the same Hide read counts it
    # without the hidden reads, and is not stale.
    monkeypatch.setattr(read_endpoint, "NAMED_SV_DEFER_MIN_READS", 1)
    _clear(state)
    first = _compact(client, **named, sv_hidden_reads=hidden, defer_sv_summary="true")
    assert first.get("sv_summary_deferred") is True and "sv_summary" not in first
    key = first.get("sv_summary_key")
    assert key
    follow = _compact(client, **named, sv_hidden_reads=hidden, sv_summary_only="true", sv_summary_key=key)
    assert set(follow) <= {"dataset_id", "sv_summary", "server_timings"}, sorted(follow)
    assert _deletion(follow)["support"] == _deletion(full)["support"] - 3
    # Nothing of the hidden cohort is kept for a load without Hide read.
    monkeypatch.setattr(read_endpoint, "NAMED_SV_DEFER_MIN_READS", 3000)
    assert _deletion(_compact(client, **named))["support"] == _deletion(full)["support"]
