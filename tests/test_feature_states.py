"""Per-read states of selected features (footprint classes) for the read panel's Cluster, Sort and Filter: the
engine's own states, per dataset and read name, with '.' for reads a feature did not evaluate."""
from types import SimpleNamespace

import pytest

from services import consensus_workflow as cw
from services.feature_states import MAX_FEATURES, feature_states


def test_bad_requests_are_refused_with_a_reason():
    state = SimpleNamespace()
    with pytest.raises(ValueError, match='list of features'):
        feature_states(state, [])
    with pytest.raises(ValueError, match='dataset_id'):
        feature_states(state, [dict(kind='fp-class', source='x', id='A')])
    with pytest.raises(ValueError, match='At most'):
        feature_states(state, [dict(kind='fp-class', source='x', id='A', dataset_id='d')] * (MAX_FEATURES + 1))
    with pytest.raises(ValueError, match='kind'):
        feature_states(state, [dict(kind='no-such-kind', source='x', id='A')])



def test_client_batches_match_the_server_limit():
    """The browser (api/features.ts) and the Python client batch /api/features/states at the server's limit: six classes
    across three datasets (18 refs) go in two requests instead of failing."""
    import re
    from pathlib import Path
    import browser_client
    root = Path(__file__).resolve().parents[1]
    ts = (root / 'browser/frontend/src/api/features.ts').read_text()
    assert int(re.search(r'export const FEATURE_STATES_BATCH = (\d+);', ts).group(1)) == MAX_FEATURES
    assert browser_client.BrowserClient.HUB_FEATURE_STATE_BATCH == MAX_FEATURES

def _class_job(state, monkeypatch):
    jobs, _ = cw._session(state)
    jobs['j'] = {'status': 'complete', 'filters': {}, 'result': {'manifest': {'region': {'chrom': 'chrT'}}},
                 'index': {'d': {'by_name': {'r1': ['u1'], 'r2': ['u2'], 'r3': ['u3'], 'twice': ['u4', 'u5']},
                                 'per_unit': {
                                     'u1': {'tf_cr': [{'family': 'A'}]},
                                     'u2': {'tf_cr': [{'family': 'B'}]},
                                     'u3': {'tf_cr': [{'family': 'A', 'classification_status': 'provisional_unresolved'}]},
                                     'u4': {'tf_cr': [{'family': 'A'}]},
                                     'u5': {'tf_cr': [{'family': 'B'}]},
                                 }}}}
    monkeypatch.setattr(cw, '_visible', lambda *args: True)
    # A name with two alignments matches neither (as an ambiguous identity does).
    monkeypatch.setattr(cw, '_match_projection_unit', lambda index, read:
                        (index['by_name'][read['id']][0] if len(index['by_name'].get(read['id'], ())) == 1 else None, '', 0))


def test_class_states_are_exact_primary_membership(monkeypatch):
    state = SimpleNamespace()
    _class_job(state, monkeypatch)
    out = feature_states(state, [dict(kind='fp-class', source='j', id='A', dataset_id='d'),
                                 dict(kind='fp-class', source='j', id='B', dataset_id='d')])
    assert out['by_dataset'] == {'d': {'r1': '10', 'r2': '01', 'r3': '00', 'twice': '..'}}
    assert out['features'][0]['members'] == {'d': 1} and out['features'][0]['evaluated'] == {'d': 3}
    with pytest.raises(ValueError, match='not from dataset'):
        feature_states(state, [dict(kind='fp-class', source='j', id='A', dataset_id='other')])
    with pytest.raises(ValueError, match='not available'):
        feature_states(state, [dict(kind='fp-class', source='gone', id='A', dataset_id='d')])


def test_class_states_leave_out_run_reads_the_view_now_hides(monkeypatch):
    """3.1.3's read filters: a run's reads that the view's filters now hide (a stricter Min footprints after the
    run) are not evaluated, so Combinations and Quantify by selection count only the reads shown."""
    shown = {'r1', 'r2', 'twice'}   # r3 is hidden now

    class WS:
        def __init__(self, ids):
            self.reads = [{'id': i} for i in ids]

    asked = {}
    state = SimpleNamespace(build_working_set=lambda *a, **k: asked.update(k) or WS(sorted(shown)))
    _class_job(state, monkeypatch)
    jobs, _ = cw._session(state)
    jobs['j']['result']['manifest']['region'].update(start=0, end=1000)
    out = feature_states(state, [dict(kind='fp-class', source='j', id='A', dataset_id='d')])
    assert 'r3' not in out['by_dataset']['d'] and out['by_dataset']['d']['r1'] == '1'
    assert out['features'][0]['evaluated'] == {'d': 2}   # r1 and r2 (3 with r3, before)
    assert sorted(asked['read_ids']) == ['r1', 'r2', 'r3', 'twice']   # asked by name: never a sampled working set


def test_a_run_population_keeps_every_read_the_run_evaluated(monkeypatch):
    """Quantify's "Family shares over: Run" (3.1.4 owner decision 6) asks population='run': the run's reads a stricter
    filter now hides stay evaluated (merge audit 63 Codex r1 #3); 'current' stays the default."""
    asked = []

    class WS:
        reads = [{'id': 'r1'}, {'id': 'r2'}, {'id': 'twice'}]   # r3 hidden now

    state = SimpleNamespace(build_working_set=lambda *a, **k: asked.append(k) or WS())
    _class_job(state, monkeypatch)
    jobs, _ = cw._session(state)
    jobs['j']['result']['manifest']['region'].update(start=0, end=1000)
    ref = [dict(kind='fp-class', source='j', id='A', dataset_id='d')]
    run = feature_states(state, ref, population='run')
    assert run['by_dataset']['d']['r3'] == '0' and run['features'][0]['evaluated'] == {'d': 3}
    assert not asked                                   # the view's filters are not asked
    assert 'r3' not in feature_states(state, ref)['by_dataset']['d']
    with pytest.raises(ValueError, match='population'):
        feature_states(state, ref, population='other')


def test_the_route_passes_the_population(monkeypatch):
    import asyncio
    from routers import features as route
    seen = {}
    monkeypatch.setattr('services.feature_states.feature_states', lambda state, f, policy=None, population='current', view=None: seen.update(p=population, v=view) or {})
    asyncio.run(route.feature_states({'features': [], 'population': 'run'}, state=None))
    assert seen['p'] == 'run'
    asyncio.run(route.feature_states({'features': []}, state=None))
    assert seen['p'] == 'current'


def test_spanning_reads_only_keeps_the_run_reads_spanning_the_view(monkeypatch):
    """Merge audit 63 Codex r1 #7: with Spanning reads only on and the browser's view given, a class's states cover the
    run's reads that span the view (asked over the view, spanning); without a view, or on another chromosome, the
    run's region as before."""
    from services import signal_evidence as se
    asked = []

    class WS:
        def __init__(self, k):
            self.reads = [{'id': 'r1'}] if k.get('spanning') else [{'id': 'r1'}, {'id': 'r2'}, {'id': 'r3'}, {'id': 'twice'}]

    state = SimpleNamespace(build_working_set=lambda *a, **k: asked.append((a, k)) or WS(k))
    _class_job(state, monkeypatch)
    jobs, _ = cw._session(state)
    jobs['j']['result']['manifest']['region'].update(start=0, end=1000)
    ref = [dict(kind='fp-class', source='j', id='A', dataset_id='d')]
    tok = se._spanning.set(True)
    try:
        out = feature_states(state, ref, view={'chrom': 'chrT', 'start': 200, 'end': 600})
        assert set(out['by_dataset']['d']) == {'r1'}
        assert asked[-1][0][2:4] == (200, 600) and asked[-1][1]['spanning'] is True
        assert len(feature_states(state, ref, view={'chrom': 'chrX', 'start': 200, 'end': 600})['by_dataset']['d']) == 4
        assert len(feature_states(state, ref)['by_dataset']['d']) == 4
        # Codex r2 #7: an aliased chromosome (T for chrT) is the same; a view set by the caller (Differential,
        # association: states_view) applies to every call inside it.
        assert set(feature_states(state, ref, view={'chrom': 'T', 'start': 200, 'end': 600})['by_dataset']['d']) == {'r1'}
        from services.feature_states import states_view
        with states_view({'chrom': 'chrT', 'start': 200, 'end': 600}):
            assert set(feature_states(state, ref)['by_dataset']['d']) == {'r1'}
        assert len(feature_states(state, ref)['by_dataset']['d']) == 4
    finally:
        se._spanning.reset(tok)
    assert len(feature_states(state, ref, view={'chrom': 'chrT', 'start': 200, 'end': 600})['by_dataset']['d']) == 4
    with pytest.raises(ValueError, match='view'):
        feature_states(state, ref, view={'chrom': 'chrT'})
