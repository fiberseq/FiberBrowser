"""Audit 63 B-H11: the Python client sends its whole read policy with every read and analysis request.

``set_read_policy`` sets the read track's filters for this client (duplicates, QC-fail, Min footprints incl. -1, Min
footprint quality, Spanning reads only, the signal filters); the client's HTTP session adds them to every /api/
request that does not give its own value. Each method is exercised against a recording transport (no server)."""
from __future__ import annotations

import inspect
import json
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from browser_client import BrowserClient

POLICY = dict(include_duplicates=True, include_qcfail=True, min_fp_quality=200, min_footprints=7, spanning=True,
              signal_filters={'hideBackground': True}, max_terminal_gap=200)
WANT = {'include_duplicates': 'true', 'include_qcfail': 'true', 'min_fp_quality': '200', 'min_footprints': '7',
        'spanning': 'true', 'signal_filters': json.dumps({'hideBackground': True}), 'max_terminal_gap': '200'}


def _on_filters(value):
    """The signal filters a request's signal_filters turns on (the policy sends the ones on; Variants' read snapshot
    sends all four, as the browser does: the same filters to the server)."""
    return None if value is None else sorted(k for k, v in json.loads(value).items() if v)


class _Reply:
    status_code = 200
    headers = {'content-type': 'application/json'}
    content = b'{}'
    text = '{}'

    def json(self):
        return {}

    def raise_for_status(self):
        return None

    def iter_lines(self, **_k):
        return iter(())


@pytest.fixture
def recorded(monkeypatch):
    calls = []

    def request(self, method, url, params=None, json=None, **_kw):
        q = {k: v[-1] for k, v in parse_qs(urlsplit(url).query).items()}
        q.update({k: str(v) for k, v in (params or {}).items()})
        calls.append(dict(method=method, path=urlsplit(url).path, params=q, json=json))
        return _Reply()
    monkeypatch.setattr(requests.Session, 'request', request)
    return calls


def _client():
    b = BrowserClient.__new__(BrowserClient)
    b.url, b.token, b._session = 'http://127.0.0.1:1', None, None
    b.get_region = lambda: dict(chrom='chr1', start=0, end=100)
    b.get_datasets = lambda: [dict(id='d')]
    return b


def _sent(call, key):
    return call['params'].get(key)


# The read and analysis methods named by the audit, each with a minimal call.
METHODS = {
    'get_reads': dict(),
    'get_compact_reads': dict(chrom='chr1', start=0, end=100),
    'get_all_reads': dict(chrom='chr1', start=0, end=100),
    'get_read_stats': dict(read_ids_by_dataset={'d': ['r1']}, chrom='chr1', start=0, end=100),
    'get_coverage': dict(chrom='chr1', start=0, end=100),
    'cluster': dict(peak_indices=[0], chrom='chr1', start=0, end=100),
    'scan_peaks': dict(chrom='chr1', start=0, end=100),
}


@pytest.mark.parametrize('name', sorted(METHODS))
def test_each_read_method_sends_the_whole_policy(recorded, name):
    b = _client()
    b.set_read_policy(**POLICY)
    try:
        getattr(b, name)(**METHODS[name])
    except Exception:
        pass   # the empty reply may not parse; the request is what is tested
    api = [c for c in recorded if c['path'].startswith('/api/') and c['path'] != '/api/status']
    assert api, f'{name} made no request'
    for call in api:
        for key, value in WANT.items():
            assert _sent(call, key) == value, (name, call['path'], key, call['params'])


def test_a_call_value_wins_over_the_client_policy(recorded):
    b = _client()
    b.set_read_policy(**POLICY)
    b.cluster([0], chrom='chr1', start=0, end=100, spanning=False, min_footprints=-1)
    call = recorded[-1]
    assert _sent(call, 'spanning') == 'false' and _sent(call, 'min_footprints') == '-1'
    assert _sent(call, 'hide_uncalled') == 'false'


def test_all_reads_is_never_sent_as_min_footprints_5(recorded):
    """The audit's reproduction: cluster() sent min_footprints=5 when the client asked for All reads."""
    b = _client()
    b.set_read_policy(hide_uncalled=False)
    b.cluster([0], chrom='chr1', start=0, end=100)
    call = recorded[-1]
    assert _sent(call, 'min_footprints') == '-1' and _sent(call, 'hide_uncalled') == 'false'


def test_scan_peaks_min_footprints_is_a_query_parameter(recorded):
    b = _client()
    b.scan_peaks(chrom='chr1', start=0, end=100, min_footprints=0)
    call = recorded[-1]
    assert _sent(call, 'min_footprints') == '0' and 'min_footprints' not in (call['json'] or {})


def test_without_a_policy_nothing_is_added(recorded):
    b = _client()
    b.get_compact_reads(chrom='chr1', start=0, end=100)
    call = recorded[-1]
    for key in ('include_duplicates', 'include_qcfail', 'min_fp_quality', 'signal_filters', 'hide_uncalled'):
        assert _sent(call, key) is None, key
    assert _sent(call, 'spanning') == 'false'      # the browser's default, as before


def test_every_api_request_of_any_method_carries_the_policy(recorded):
    """Completeness: whatever public method makes an /api/ request, the request carries the policy (it is added by
    the client's session, not per method)."""
    b = _client()
    b.set_read_policy(**POLICY)
    for name, fn in inspect.getmembers(b, inspect.ismethod):
        if name.startswith('_') or name in ('close', 'set_read_policy', 'get_read_policy', 'open_in_browser'):
            continue
        sig = inspect.signature(fn)
        if any(p.default is p.empty and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
               for p in sig.parameters.values()):
            continue      # needs arguments of its own; covered by METHODS where it reads reads
        try:
            fn()
        except Exception:
            pass
    api = [c for c in recorded if c['path'].startswith('/api/') and c['path'] != '/api/status']
    assert len(api) > 20
    print(len(api), 'requests from', len({c['path'] for c in api}), 'endpoints')
    for call in api:
        for key, value in WANT.items():
            if key in ('spanning', 'min_footprints') and key in (call['json'] or {}):
                continue      # sent in the body by the method itself
            if key == 'signal_filters':
                assert _on_filters(_sent(call, key)) == _on_filters(value), (call['path'], key)
                continue
            assert _sent(call, key) == value, (call['path'], key)


def test_the_jupyter_reads_route_follows_the_request_filters():
    """/api/jupyter/reads no longer defaults to spanning on and Min footprints 0 (the request's filters apply)."""
    from routers import jupyter
    sig = inspect.signature(jupyter.jupyter_get_reads)
    assert sig.parameters['spanning'].default.default is None
    assert sig.parameters['min_footprints'].default.default is None


def test_a_call_threshold_returns_to_called_reads_under_an_all_reads_policy(recorded):
    """Codex r1: after set_read_policy(min_footprints=-1), get_reads(min_footprints=0) must not send hide_uncalled=false."""
    b = _client()
    b.set_read_policy(min_footprints=-1)
    try:
        b.get_reads(min_footprints=0, as_dataframe=False)
    except Exception:
        pass
    call = recorded[-1]
    assert _sent(call, 'min_footprints') == '0' and _sent(call, 'hide_uncalled') is None


def test_sync_browser_refuses_what_it_cannot_set_before_changing_the_policy(recorded):
    b = _client()
    with pytest.raises(ValueError, match='Spanning reads only'):
        b.set_read_policy(reset=True, spanning=True, sync_browser=True)
    assert b.get_read_policy() == {}


def test_cluster_keeps_all_reads_when_the_policy_shows_uncalled_reads_at_min_0(recorded):
    """Advisor review: set_read_policy(hide_uncalled=False, min_footprints=0) is All reads for cluster() too."""
    b = _client()
    b.set_read_policy(hide_uncalled=False, min_footprints=0)
    b.cluster([0], chrom='chr1', start=0, end=100)
    call = recorded[-1]
    assert _sent(call, 'min_footprints') == '-1' and _sent(call, 'hide_uncalled') == 'false'


def test_the_jupyter_reads_payload_follows_the_request_filters_end_to_end(tmp_path):
    """/api/jupyter/reads with no spanning / min_footprints: the request's read filters (the browser's), as the read
    track shows them."""
    from audit63_fixtures import CHROM, VIEW, display_names, names, state_for, write_bam
    from services.jupyter_endpoint import get_reads_payload
    from services.read_policy import ReadPolicy
    state = state_for(write_bam(tmp_path / 'p.bam'))
    for policy in (ReadPolicy(), ReadPolicy(spanning=True), ReadPolicy(hide_uncalled=False, min_footprints=0)):
        with policy.applied(state):
            got = {r['id'] for r in get_reads_payload(state, dataset_id='p', chrom=CHROM, start=VIEW[0],
                                                      end=VIEW[1])['reads']}
        assert got == display_names(state, policy), policy


def test_set_read_policy_keeps_its_positional_prefix():
    """Codex r2 L1: the 3.1.3 positional arguments (..., reset, sync_browser) mean what they meant; the new ones are
    keyword-only."""
    import inspect
    params = list(inspect.signature(BrowserClient.set_read_policy).parameters.values())[1:]
    assert [p.name for p in params[:6]] == ['include_duplicates', 'include_qcfail', 'hide_uncalled', 'min_fp_quality',
                                            'reset', 'sync_browser']
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in params[6:])


def test_scan_peaks_and_read_stats_read_hide_uncalled_false_as_all_reads():
    """Codex r3 M9: scan_peaks(hide_uncalled=False) sends All reads (-1), as cluster() does; a Read Stats request with
    hide_uncalled=False and no threshold resolves to every read (0, uncalled shown)."""
    from browser_client import BrowserClient
    from models.requests import ReadStatsRequest
    from services.read_stats import resolve_read_stats_request
    sent = []
    client = BrowserClient.__new__(BrowserClient)
    client.get_read_policy = lambda: {"min_footprints": 5, "hide_uncalled": True}
    client._spanning_param = lambda s: "false"
    client._list_param = lambda x: x
    client.get_region = lambda: {"chrom": "c", "start": 0, "end": 10}
    client._post = lambda path, body=None, params=None, **kw: sent.append(params) or {}
    client._request = lambda *a, **kw: sent.append(kw.get("params")) or {}
    try:
        client.scan_peaks(chrom="c", start=0, end=10, hide_uncalled=False)
    except Exception:
        pass
    assert sent and sent[0]["min_footprints"] == -1 and sent[0]["hide_uncalled"] == "false"
    req = resolve_read_stats_request(ReadStatsRequest(chrom="c", start=0, end=10, read_ids_by_dataset={"d": ["r"]}, hide_uncalled=False))
    assert (req.min_footprints, req.hide_uncalled) == (0, False)
