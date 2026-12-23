"""ReadTrack's quantActive in the headless read track: while named windows are saved or the Quantify card is open, the
browser computes the curve from the panel's reads (no server metaprofile), so the headless figure, profile export and
Quantify read the same pool the browser does (features/windowQuant; ReadTrack canUseServerMetaprofile)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "browser"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from services.figure.tracks import reads as rt  # noqa: E402
from test_b5r7 import _ctx  # noqa: E402

META = {'compositeTracks': [{'id': 'm', 'kind': 'metaprofile', 'visible': True,
                            'sources': [{'visible': True, 'ref': {'kind': 'metaprofile', 'ruleId': 'nuc'}}]}]}
READS = [{'id': 'a', 'intervals': [[0, 10, 10]]}, {'id': 'b', 'intervals': [[0, 10, 10]]}]


def test_quant_active_reads_the_saved_windows_and_the_open_card():
    assert rt.quant_active({}) is False
    assert rt.quant_active({'windowQuant': None}) is False
    assert rt.quant_active({'windowQuant': {'windows': [], 'openIn': None}}) is False
    assert rt.quant_active({'windowQuant': {'windows': [], 'openIn': 'track'}}) is True
    assert rt.quant_active({'windowQuant': {'windows': [{'id': 'w1', 'from': -200, 'to': 50}], 'openIn': None}}) is True


def test_an_open_card_or_saved_windows_turn_the_server_metaprofile_off():
    plain = rt._display(_ctx(READS, META))
    assert plain['use_server_meta'] is True
    for wq in ({'windows': [], 'openIn': 'track'}, {'windows': [{'id': 'w1', 'from': 0, 'to': 10}], 'openIn': None}):
        assert rt._display(_ctx(READS, {**META, 'windowQuant': wq}))['use_server_meta'] is False


def test_quantifying_reads_the_card_open_pool_and_leaves_the_sessions_view_alone():
    ctx = _ctx(READS, META)
    assert rt._display(ctx, quantifying=True)['use_server_meta'] is False
    # The session's own view (what a figure and the manifest read) is unchanged by a Quantify call.
    assert rt._display(ctx)['use_server_meta'] is True
