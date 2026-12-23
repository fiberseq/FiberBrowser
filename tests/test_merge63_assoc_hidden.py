"""Merge audit 63 Codex r2 #5 (blocking): association M1-M4 leave out the reads hidden with Hide read.

The request's ``hidden_reads`` ({dataset: [read ids]}, the browser's any-panel rule) are admitted as no molecule: no
state row, no molecule-table row, no phasing molecule. A segment-suffixed id (``<name>_<n>``) is hidden with its name,
as on the read track. The kept definition carries them (the browser matches kept runs by them)."""
import pytest

from test_hub_assoc import CONTIG, _defn, world  # noqa: F401

# (the fixture's records carry no footprint calls: every record is read, as in test_hub_assoc)
pytestmark = pytest.mark.usefixtures("analyses_with_all_reads")


def _m1(world, **extra):
    from services.hub.assoc import run
    return run(world.state, _defn('M1', dict(kind='scan', setId=world.sets['fp.class'], typeId='fp.class'),
                                  dict(kind='scan', setId=world.sets['nfr.region'], typeId='nfr.region'), **extra))


def test_m1_admits_no_hidden_molecule(world):
    base = _m1(world)
    assert base['status'] == 'ok'
    names = [q for q, *_r in world.reads[:10]]
    hidden = _m1(world, hidden_reads={'ds_a': names})
    assert hidden['inputs']['molecules'] == base['inputs']['molecules'] - 10
    assert hidden['result']['pooled']['n_molecules'] < base['result']['pooled']['n_molecules']
    assert hidden['inputs']['a']['counts'].get('hidden') == 10


def test_hidden_reads_match_segment_suffixes_and_other_datasets_do_not_count(world):
    from services.hub.assoc_inputs import hidden_reads_scope, read_hidden
    with hidden_reads_scope({'ds_a': ['r1']}):
        assert read_hidden('ds_a', 'r1') and read_hidden('ds_a', 'r1_2') and not read_hidden('ds_a', 'r10')
        assert not read_hidden('ds_b', 'r1')
    assert not read_hidden('ds_a', 'r1')
    names = [q for q, *_r in world.reads[:10]]
    other = _m1(world, hidden_reads={'ds_other': names})
    assert other['inputs']['molecules'] == _m1(world)['inputs']['molecules']


def test_the_definition_keeps_the_hidden_reads():
    from services.hub.assoc import normalize_request
    req = dict(mode='M1', a={'kind': 'scan', 'setId': 's'}, b={'kind': 'scan', 'setId': 't'},
               hidden_reads={'d1': ['r2', 'r1', 'r1'], 'd2': [], 'd3': 'x'})
    assert normalize_request(req)['hidden_reads'] == {'d1': ['r1', 'r2']}
    assert 'hidden_reads' not in normalize_request({**req, 'hidden_reads': None})


def test_python_run_association_sends_hidden_reads():
    """BrowserClient.run_association(hidden_reads=...) sends them as the tab does ({dataset: [ids]} or 'browser')."""
    from test_browser_client_hub32 import SET_A, SET_B, Hub
    c = Hub({"post /api/hub/assoc/jobs": {"job_id": "x1", "status": "complete"}})
    c.run_association((SET_A, SET_B), hidden_reads={"dsA": ["r1"], "dsB": []})
    assert c.sent("post", "/api/hub/assoc/jobs")[-1][2]["hidden_reads"] == {"dsA": ["r1"]}
    c.run_association((SET_A, SET_B))
    assert "hidden_reads" not in c.sent("post", "/api/hub/assoc/jobs")[-1][2]
