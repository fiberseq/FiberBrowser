"""Live-lift capability refusals (DESIGN_LIVE_LIFT.md §3.10; Codex P2a review #1).

- The refusal matrix: every /api route that names a dataset, called with a
  lifted dataset, either is a display route (``guard.LIFT_ALLOWED``) or
  answers 409 with one notice, never 200 with data, a 422 with BAM/BigBed
  guidance or a 500.
- The services refuse on their own too (called without the HTTP guard):
  merge, figure read tracks, consensus; compact metaprofiles are suppressed
  with a notice.
"""
import re

import pytest
from starlette.routing import Match  # noqa: F401 - the guard's matcher

from live_lift_fixtures import TARGET
from test_live_lift_endpoints import _add, lift_env  # noqa: F401 - fixture

from services.lift.guard import LIFT_ALLOWED, LIFT_PREFIX, named_dataset_ids


_CARRIERS = {"dataset_id", "dataset_ids", "source_dataset_id", "read_ids_by_dataset", "viewports", "windows",
             "extra_regions", "read_ids", "cluster_assignments", "cluster_patterns"}


def _routes(app):
    """Every (method, route) that can name a dataset: a ``{dataset_id}`` path, a carrier query parameter
    or body field, or an untyped JSON body (``request: dict``)."""
    spec = app.openapi()
    schemas = spec.get("components", {}).get("schemas", {})
    for path, ops in spec["paths"].items():
        if not path.startswith("/api/") or path.startswith(LIFT_PREFIX):
            continue
        for method, op in ops.items():
            names = {p["name"] for p in op.get("parameters", [])}
            body = (op.get("requestBody") or {}).get("content", {}).get("application/json", {}).get("schema", {})
            if "$ref" in body:
                names |= set(schemas.get(body["$ref"].split("/")[-1], {}).get("properties", {}))
            untyped = bool(body) and "$ref" not in body and body.get("type") == "object" and not body.get("properties")
            if names & _CARRIERS or "{dataset_id}" in path or untyped:
                yield method.upper(), path


def _fill(path, did):
    path = path.replace("{dataset_id}", did)
    return re.sub(r"\{[^}]+\}", "x", path)


def test_refusal_matrix(lift_env):
    import server as srv

    client, state, manifest, bam = lift_env
    did = _add(client, manifest, bam)["dataset"]["id"]
    query = dict(chrom=TARGET, start=1000, end=9000, dataset_id=did, dataset_ids=did, pos=4000)
    body = dict(chrom=TARGET, start=1000, end=9000, dataset_id=did, dataset_ids=[did],
                read_ids_by_dataset={did: ["plus"]}, viewports=[dict(chrom=TARGET, start=1000, end=9000,
                                                                      dataset_id=did)])
    checked, allowed = [], []
    for method, path in _routes(srv.app):
        if (method, path) in LIFT_ALLOWED:
            allowed.append((method, path))
            continue
        url = _fill(path, did)
        if method in ("GET", "DELETE"):
            r = client.request(method, url, params=query)
        else:
            r = client.request(method, url, params=query, json=body)
        checked.append((method, path))
        assert r.status_code == 409, (method, path, r.status_code, r.text[:300])
        data = r.json()
        assert data["notice"] and "live-lift" in data["notice"], (method, path, data)
        assert "BigBed" not in data["notice"]
    assert len(checked) > 60, len(checked)
    # The display paths stay open, and the dataset is still a lifted one (nothing merged it away).
    assert client.get("/api/reads/compact", params=dict(query, dataset_ids=None)).status_code == 200
    assert state.datasets[did].data_type == "bam_livelift"


def test_named_dataset_ids_finds_every_carrier():
    class Q:
        def __init__(self, d):
            self.d = d

        def getlist(self, k):
            return self.d.get(k, [])

    ids = named_dataset_ids(Q({"dataset_id": ["a"], "dataset_ids": ["b,c"]}), {"dataset_id": "d"},
                            {"dataset_ids": ["e"], "source_dataset_id": "f", "read_ids_by_dataset": {"g": []},
                             "viewports": [{"dataset_id": "h"}], "windows": [{"dataset_ids": ["i"]}]})
    assert sorted(ids) == list("abcdefghi")


def test_services_refuse_without_the_guard(lift_env):
    """Merge, figures and consensus refuse in the service; compact metaprofiles are left out with a notice."""
    from types import SimpleNamespace

    from models.requests import MergeDatasetsRequest
    from services.dataset_endpoint import merge_datasets_for_request
    from services.lift.capability import LiveLiftUnsupported
    from services.lift.registration import add_live_lift_dataset
    from services.read_endpoint import compact_all_dataset_result, compact_reads_payload_for_request

    client, state, manifest, bam = lift_env
    did = _add(client, manifest, bam)["dataset"]["id"]
    other = add_live_lift_dataset(state, paths=[bam], manifest=manifest, dataset_id="other")["dataset"]["id"]
    with pytest.raises(LiveLiftUnsupported):
        merge_datasets_for_request(state, MergeDatasetsRequest(dataset_ids=[did, other]))
    assert {d: ds.data_type for d, ds in state.datasets.items()} == {did: "bam_livelift", other: "bam_livelift"}

    from services.figure.data import DataCache
    with pytest.raises(LiveLiftUnsupported):
        DataCache(state, SimpleNamespace(fe={}, chrom=TARGET, start=1000, end=9000)).compact_reads(did)

    from services.consensus_workflow import submit
    with pytest.raises(LiveLiftUnsupported):
        submit(state, {"dataset_ids": [did], "chrom": TARGET, "start": 1000, "end": 9000})

    payload = compact_reads_payload_for_request(state, chrom=TARGET, start=1000, end=9000, dataset_id=did,
                                                include_metaprofile=True, include_layers=True)
    assert payload.get("metaprofile") in (None, {}) and payload["live_lift_notices"]
    assert "Metaprofiles" in payload["live_lift_notices"][0]
    from services.analysis_query import AnalysisReadQuery
    query = AnalysisReadQuery.from_request(state, capability="compact_all", chrom=TARGET, start=1000, end=9000,
                                           dataset_ids=[did])
    result = compact_all_dataset_result(
        state=state, query=query, dataset_id=did, chrom=TARGET, start=1000, end=9000, region_width=8000,
        spanning=False, max_reads=100, downsample=None, include_methylation=False, include_layers=False,
        requested_layers=None, include_layer_qualities=False, ml_threshold=125, fill_gap_size=None,
        min_fp_quality=0, min_footprints=0, include_metaprofile=True, profile_max_reads=100, coverage_sample=False,
        hide_terminal_gaps=True, terminal_gap_threshold=500, infer_legacy_layers=True, legacy_nuc_min_size=90,
        sample_seed="s", include_sv_summary=True)
    result = result[1] if isinstance(result, tuple) else result
    assert result["metaprofile"] is None and result["live_lift_notices"]
    assert "sv_summary" not in result or not result["sv_summary"]


@pytest.mark.parametrize('carrier', ['read_ids', 'cluster_assignments', 'cluster_patterns'])
def test_guard_finds_nested_dataset_maps(carrier):
    from starlette.datastructures import QueryParams
    assert named_dataset_ids(QueryParams(), {}, {'extra_regions': [{'windows': [{carrier: {'lift': []}}]}]}) == ['lift']


@pytest.mark.parametrize('extra_only', [False, True])
def test_stats_selected_ids_are_served_for_lifted_datasets(lift_env, extra_only, analyses_at_min_footprints_0):
    """Read Stats takes lifted datasets (graph features): the service and the route answer, in the main region and in
    an extra region alike (tests/test_lift_sort_filter_stats.py checks the statistics)."""
    from models.requests import ReadStatsRequest
    from services.analysis_query import AnalysisReadQuery
    from services.read_stats import compute_read_stats
    client, state, manifest, bam = lift_env
    did = _add(client, manifest, bam)['dataset']['id']
    native = state.add_dataset('native', bam).id
    body = {'read_ids_by_dataset': {native: ['plus']}}
    if extra_only:
        body['extra_regions'] = [dict(chrom=TARGET, start=1000, end=9000, read_ids_by_dataset={did: ['plus']})]
    else:
        body['read_ids_by_dataset'][did] = ['plus']
        AnalysisReadQuery.from_request(state, chrom=TARGET, start=1000, end=9000, capability='read_stats',
                                       read_ids_by_dataset={did: ['plus']})
    out = compute_read_stats(state, TARGET, 1000, 9000, False, ReadStatsRequest(**body))
    assert [e['dataset_id'] for e in out['per_read']] == [did]
    response = client.post('/api/reads/stats', params=dict(chrom=TARGET, start=1000, end=9000), json=body)
    assert response.status_code == 200 and response.json()['found_count'] == 1


def test_analysis_capability_still_refuses_lifted_ids(lift_env):
    from services.analysis_query import AnalysisReadQuery
    from services.lift.capability import LiveLiftUnsupported
    client, state, manifest, bam = lift_env
    did = _add(client, manifest, bam)['dataset']['id']
    with pytest.raises(LiveLiftUnsupported):
        AnalysisReadQuery.from_request(state, chrom=TARGET, start=1000, end=9000, read_ids_by_dataset={did: ['plus']})


@pytest.mark.parametrize('path,method,body', [
    ('/api/insertions/clusters', 'GET', {}), ('/api/insertions/lens', 'GET', {}),
    ('/api/reads/random_window', 'GET', {}), ('/api/reads/top_windows', 'GET', {}),
    ('/api/autozoom', 'POST', {}),
    ('/api/quality/impact', 'POST', {'filters': [{'layer': '*', 'quality_name': 'nq', 'min_value': 1}]}),
    ('/api/footprint/derived_layers/load', 'POST', {'path': 'synthetic.fiberlayers'}),
    *[(f'/api/variants/{kind}', 'POST', {}) for kind in ('snps', 'alleles', 'svs', 'sv_linkage')],
    ('/api/sv/split', 'POST', {'t': 'D', 'ref': 4000, 'len': 100}),
])
def test_omitted_dataset_refuses_lifted_default(lift_env, path, method, body):
    client, state, manifest, bam = lift_env
    did = _add(client, manifest, bam)['dataset']['id']
    assert state.dataset_order[0] == did
    region = dict(chrom=TARGET, start=1000, end=9000, pos=4000, span=1000)
    response = client.request(method, path, params=region, **({'json': {**region, **body}} if method == 'POST' else {}))
    assert response.status_code == 409, response.text
    assert response.json()['notice']


def test_quality_impact_resolved_mixed_scope(lift_env):
    client, state, manifest, bam = lift_env
    _add(client, manifest, bam)
    state.add_dataset('native', bam)
    body = dict(chrom=TARGET, start=1000, end=9000, filters=[])
    for scope in ({}, {'dataset_ids': []}):
        response = client.post('/api/quality/impact', json={**body, **scope})
        assert response.status_code == 409 and response.json()['notice']
    response = client.post('/api/quality/impact', json={**body, 'dataset_ids': ['native']})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize('engine', ['headless', 'numpy', 'figure'])
def test_render_current_refusal_is_409(lift_env, engine, monkeypatch):
    import services.playwright_render as playwright
    client, state, manifest, bam = lift_env
    did = _add(client, manifest, bam)['dataset']['id']
    # A refusal must happen before any renderer/worker starts.
    monkeypatch.setattr(playwright._WORKER, 'submit', lambda *a, **k: pytest.fail('started a render worker'))
    state.live_figure_state = {'viewport': dict(chrom=TARGET, start=1000, end=9000), 'layout': None,
                              'frontend_state': {'panels': [{'id': 'p', 'contentType': 'dataset', 'datasetId': did}]}}
    body = dict(source='current', chrom=TARGET, start=1000, end=9000, tracks=['reads'], width=600)
    if engine != 'figure':
        body['engine'] = engine
    response = client.post('/api/render/figure' if engine == 'figure' else '/api/render', json=body)
    assert response.status_code == 409, response.text
    assert response.json()['notice']


def test_the_guard_resolves_routes_of_included_routers():
    """FastAPI 0.142 keeps included routers as branches without a path: the guard still finds the template and the
    path parameters (it passed every included route through before, 3.1.1 audit)."""
    from fastapi import APIRouter, FastAPI
    from services.lift.guard import _route_match

    app = FastAPI()
    router = APIRouter()

    @router.get("/api/x/{dataset_id}/reads")
    async def _reads(dataset_id: str):
        return {}

    app.include_router(router)
    scope = {"type": "http", "method": "GET", "path": "/api/x/ds1/reads", "root_path": "", "query_string": b"", "headers": []}
    assert _route_match(app, scope) == ("/api/x/{dataset_id}/reads", {"dataset_id": "ds1"})
    assert _route_match(app, dict(scope, path="/api/nothing"))[0] is None


def test_variants_facades_take_lifted_datasets_and_check_their_own_capability(lift_env):
    """3.2.1: /api/variants/carriers and /api/variants/find are open to lifted datasets past the guard (Variants ›
    Inspect counts a lifted dataset's carriers); the carriers' native source still refuses a lifted dataset."""
    client, state, manifest, bam = lift_env
    did = _add(client, manifest, bam)['dataset']['id']
    native = client.post('/api/variants/carriers', json=dict(source='native', dataset_id=did, chrom=TARGET, start=1000, end=9000,
                                                             t='I', ref=4000, len=100))
    assert native.status_code == 409, native.text
    assert native.json().get('code') == 'lifted_unsupported' and 'live_lift_unsupported' not in native.json()
    lifted = client.post('/api/variants/carriers', json=dict(source='lifted', dataset_id=did, chrom=TARGET, pos=4000))
    assert 'live_lift_unsupported' not in lifted.json(), lifted.text
    found = client.post('/api/variants/find', json=dict(chrom=TARGET, start=1000, end=9000, datasets=[did], max_counts=0))
    assert found.status_code == 200, found.text
    cells = {d['dataset_id']: d for d in found.json()['datasets']}
    assert did in cells


def test_graph_quant_routes_take_a_lifted_datasets_displayed_cohort(lift_env):
    """The graph card's cohort map (read_ids / hidden_reads keyed by dataset, Codex audit 63 G4 #4) names the lifted
    dataset: the lift guard must not refuse it (graph_quant is supported for live lift; the route checks it)."""
    client, state, manifest, bam = lift_env
    did = _add(client, manifest, bam)["dataset"]["id"]
    for route in ("/api/graph/quantify", "/api/graph/carriers"):
        r = client.post(route, json={"registration_id": "none", "feature": "ins:t:1-2", "read_ids": {did: []}, "hidden_reads": {did: ["x"]}})
        assert not (r.status_code == 409 and "live_lift_unsupported" in r.text), (route, r.status_code, r.text[:200])
