"""Plain labels for FiberHMM's consensus schema (services/parameter_labels.py).

FiberHMM 3.3.1 ships short labels, help, ``advanced`` and ``choice_labels`` itself; with an older FiberHMM the
server fills the same wording in from parameter_labels.json. Display only: names, defaults, ranges and choices are
never changed. Run under FiberHMM 3.2.2 and 3.3.0 (run_pytest_both.sh).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from services.parameter_labels import with_plain_labels

TABLE = json.loads((Path(__file__).resolve().parents[1] / 'browser' / 'services' / 'parameter_labels.json').read_text())
#: Implementation names the owner asked to keep out of labels.
INTERNAL = re.compile(r'\b(native|lattice|CR|XCR|LLR|opportunit\w*|correct_native|replay)\b', re.I)


def test_old_fiberhmm_controls_take_the_table_wording_and_keep_everything_else():
    old = {'input': [dict(name='correct_native', label='Replay corrected native TF decoder', help='Re-score fixed MSPs.',
                          type='bool', default=True, minimum=None, maximum=None, step=None, choices=None),
                     dict(name='use_m5c', label='DddA CpG mask (as fiberhmm-call --use-m5c)', help='auto…', type='str',
                          default='auto', minimum=None, maximum=None, step=None, choices=['auto', 'on', 'off']),
                     dict(name='not_in_table', label='Something new', help='', type='int', default=3,
                          minimum=0, maximum=9, step=1, choices=None)]}
    groups, names = with_plain_labels('consensus', old)
    by = {c['name']: c for c in groups['input']}
    assert by['correct_native']['label'] == 'Re-call footprints first'
    assert by['correct_native']['advanced'] is True
    assert by['use_m5c']['label'] == 'CpG mask (DddA)' and by['use_m5c']['advanced'] is False
    assert by['use_m5c']['choice_labels']['auto'].startswith('Automatic')
    assert by['use_m5c']['choices'] == ['auto', 'on', 'off'] and by['use_m5c']['default'] == 'auto'
    assert by['not_in_table']['label'] == 'Something new' and by['not_in_table']['advanced'] is True
    assert names['input'] == 'Reads and footprint calls'
    assert old['input'][0]['label'] == 'Replay corrected native TF decoder'   # the input is not modified


def test_before_fiberhmm_33_the_cpg_switch_is_the_basic_cpg_control():
    old = {'input': [dict(name='ddda_m5c_correction', label='DddA CpG-aware scoring (as fiberhmm-call)', help='…', type='bool',
                          default=True, minimum=None, maximum=None, step=None, choices=None)]}
    groups, _ = with_plain_labels('consensus', old)
    assert groups['input'][0]['label'] == 'Allow CpG masking (DddA)' and groups['input'][0]['advanced'] is False


def test_a_fiberhmm_with_its_own_wording_wins():
    new = {'input': [dict(name='correct_native', label='Its own label', help='Its own help', type='bool', default=True,
                          minimum=None, maximum=None, step=None, choices=None, advanced=False, choice_labels=None)]}
    groups, names = with_plain_labels('consensus', new, {'input': 'Its own group'})
    assert groups['input'][0]['label'] == 'Its own label' and groups['input'][0]['advanced'] is False
    assert names['input'] == 'Its own group'


def test_table_labels_are_short_plain_and_few_are_basic():
    controls = TABLE['consensus']['controls']
    basic = [k for k, c in controls.items() if not c['advanced']]
    assert 1 <= len(basic) <= 5, basic
    for key, c in controls.items():
        words = re.sub(r'\([^)]*\)', '', c['label']).split()   # units and '0 = all' asides do not count
        assert len(words) <= 5, (key, c['label'])
        assert not INTERNAL.search(c['label']), (key, c['label'])
        assert '(as fiberhmm-call' not in c['label'], key
    for group, name in TABLE['consensus']['group_labels'].items():
        assert not INTERNAL.search(name), (group, name)


def test_installed_fiberhmm_schema_is_covered_and_unchanged_except_wording():
    parameters = pytest.importorskip('fiberhmm.inference.consensus.parameters')
    raw = parameters.parameter_schema()
    groups, names = with_plain_labels('consensus', raw, getattr(parameters, 'GROUP_LABELS', None))
    controls = TABLE['consensus']['controls']
    for group, items in raw.items():
        assert group in names
        for before, after in zip(items, groups[group]):
            key = f"{group}.{before['name']}"
            if 'advanced' not in before:
                assert key in controls, f'{key}: add it to parameter_labels.json'
            for field in ('name', 'type', 'default', 'minimum', 'maximum', 'step', 'choices'):
                assert after[field] == before[field], (key, field)
            assert isinstance(after['advanced'], bool)


def test_consensus_schema_endpoint_returns_plain_labels():
    pytest.importorskip('fiberhmm.inference.consensus.parameters')
    from services.consensus_workflow import schema
    try:
        out = schema()
    except ValueError as error:   # a FiberHMM without the staged consensus API
        pytest.skip(str(error))
    labels = {c['name']: c['label'] for c in out['groups']['input']}
    assert labels['correct_native'] == 'Re-call footprints first'
    assert out['group_labels']['recaller'] == 'Class search and read scoring'
    assert all('advanced' in c for g in out['groups'].values() for c in g)


def test_browser_client_show_diagnostic_layers_parity():
    """The layer list's "Show diagnostic layers" switch has its Python twin (a per-viewer display setting)."""
    from browser_client import BrowserClient

    class Recorder(BrowserClient):
        def __init__(self):
            self.url = 'http://test'
            self.calls = []

        def _post(self, endpoint, data=None, params=None):
            self.calls.append((endpoint, data))
            return {'success': True}

    c = Recorder()
    c.set_show_diagnostic_layers()
    assert c.calls[-1] == ('/api/jupyter/settings', {'show_diagnostic_layers': True})
    c.set_show_diagnostic_layers(False)
    assert c.calls[-1] == ('/api/jupyter/settings', {'show_diagnostic_layers': False})
    assert 'show_diagnostic_layers' in BrowserClient.PARITY_SETTING_KEYS
    from models.requests import JupyterBrowserSettingsRequest
    assert JupyterBrowserSettingsRequest(show_diagnostic_layers=True).show_diagnostic_layers is True
