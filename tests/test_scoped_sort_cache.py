"""Scoped sorts (3.1.5): a sort of named reads (the focused clusters' members under cluster refill) decodes them once.
Repeats are served from the working-set cache under the unscoped cache's own key (view, filters, read policy, layers,
source generation) plus the read ids, and give exactly the cold answer; any change of those decodes again."""
from __future__ import annotations

import random

import pytest

from realpath_helpers import DEMO_BAM, state_client

Q = "chrom=chr19&start=47514500&end=47518500"

pytestmark = pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM missing")


def _clear(state):
    state._methylation_cache = {}
    for name in ("_named_rows_cache", "_named_sv_memo"):
        state.__dict__.pop(name, None)
    for name in ("_broad_cache", "_working_set_cache"):
        getattr(state, name).clear()


def _decodes(monkeypatch):
    """Counts scoped (named-read) decodes."""
    from services import working_sets
    from services.read_sampling import decode_read_scope
    calls = []
    real = working_sets._load_broad_reads

    def spy(*a, **k):
        if decode_read_scope.get() is not None:
            calls.append(1)
        return real(*a, **k)
    monkeypatch.setattr(working_sets, "_load_broad_reads", spy)
    return calls


def _members(client, n=300):
    every = client.get(f"/api/reads/compact?{Q}&dataset_id=demo&max_reads=0&min_footprints=0&spanning=false").json()["reads"]
    names = sorted({r["id"] for r in every})
    rng = random.Random(5)
    picked = rng.sample(names, n)
    labels = {name: (0 if name in set(picked) else 1 + rng.randrange(3)) for name in names}
    return picked, labels


@pytest.mark.parametrize("sort_by,layer", [("occupancy", "fire"), ("occupancy", "nuc")])
def test_a_repeated_scoped_sort_is_served_from_cache_and_matches_the_cold_one(standalone_app, monkeypatch, sort_by, layer):
    calls = _decodes(monkeypatch)
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        picked, labels = _members(client)
        body = {"dataset_ids": ["demo"], "sort_by": sort_by, "read_ids": {"demo": picked},
                "cluster_assignments": {"demo": labels}, "sample_seed": "fiberbrowser-analysis", "descending": True}
        if layer:
            body["layer"] = layer
        for params in ("spanning=false&min_footprints=0", "spanning=true&min_footprints=5"):
            url = f"/api/sort_reads?{Q}&{params}"
            _clear(state)
            calls.clear()
            cold = client.post(url, json=body).json()
            assert cold.get("error") is None and cold["results"]["demo"]["read_sort_order"], params
            cold_decodes = len(calls)
            assert cold_decodes >= 1, params
            again = client.post(url, json=body).json()
            third = client.post(url, json=body).json()
            assert again == cold and third == cold, params
            assert len(calls) == cold_decodes, (params, "a repeat decoded again")
            # The same reads in another order are the same scope.
            shuffled = dict(body, read_ids={"demo": sorted(picked, reverse=True)})
            assert client.post(url, json=shuffled).json() == cold
            assert len(calls) == cold_decodes


def test_the_scoped_cache_follows_the_view_filters_policy_and_source(standalone_app, monkeypatch):
    from services.dataset_registration import invalidate_dataset_caches, invalidate_dataset_layer_caches
    calls = _decodes(monkeypatch)
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        picked, labels = _members(client)
        body = {"dataset_ids": ["demo"], "sort_by": "occupancy", "layer": "fire", "read_ids": {"demo": picked},
                "cluster_assignments": {"demo": labels}, "sample_seed": "fiberbrowser-analysis", "descending": True}
        base = f"/api/sort_reads?{Q}&spanning=false&min_footprints=0"
        _clear(state)
        first = client.post(base, json=body).json()
        n = len(calls)

        def decoded_again(url=base, payload=body):
            before = len(calls)
            out = client.post(url, json=payload).json()
            return len(calls) > before, out

        # Another read policy, another scope, another view: decoded again, never the cached answer.
        for url, payload in ((f"/api/sort_reads?{Q}&spanning=false&min_footprints=12", body),
                             (base, dict(body, read_ids={"demo": picked[:-7]})),
                             (f"/api/sort_reads?chrom=chr19&start=47514600&end=47518500&spanning=false&min_footprints=0", body)):
            again, out = decoded_again(url, payload)
            assert again, url
        # Each of those is cached in turn: the first is served again without a decode.
        again, out = decoded_again()
        assert not again and out == first
        # The source reloaded (a new FiberHMM run under the same id), its layers recomputed, quality filters moved:
        # decoded again, and the answer is the cold one.
        invalidate_dataset_caches(state, "demo")
        again, out = decoded_again()
        assert again and out == first
        invalidate_dataset_layer_caches(state, "demo", ["fire"])
        again, out = decoded_again()
        assert again and out == first
        state.set_quality_filters([{"layer": "fire", "quality_name": "score", "min_value": 0}])
        again, _ = decoded_again()
        assert again
        assert n >= 1


@pytest.mark.parametrize("layer", ["fire", "nuc"])
def test_a_scoped_sort_served_from_the_broad_cohort_is_kept_too(standalone_app, monkeypatch, layer):
    """After a pass loaded the whole cohort (the refill pass), a scoped sort filters it for the named reads; a repeat
    is served from the scoped entry, not filtered again, and is the same answer."""
    from services import working_sets
    calls = _decodes(monkeypatch)
    filtered = []
    real = working_sets._viewport_reads_from_broad
    monkeypatch.setattr(working_sets, "_viewport_reads_from_broad",
                        lambda *a, **k: filtered.append(k.get("read_ids") is not None) or real(*a, **k))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        picked, labels = _members(client)
        body = {"dataset_ids": ["demo"], "sort_by": "occupancy", "layer": layer, "read_ids": {"demo": picked},
                "cluster_assignments": {"demo": labels}, "sample_seed": "fiberbrowser-analysis", "descending": True}
        url = f"/api/sort_reads?{Q}&spanning=false&min_footprints=0"
        _clear(state)
        # The whole cohort first (as the refill pass loads it), then the scoped sort over it.
        whole = client.post(url, json={k: v for k, v in body.items() if k != "read_ids"}).json()
        assert whole.get("error") is None
        calls.clear(); filtered.clear()
        first = client.post(url, json=body).json()
        assert filtered.count(True) >= 1 and not calls, "served from the broad cohort, not decoded"
        filtered.clear()
        again = client.post(url, json=body).json()
        assert again == first and filtered.count(True) == 0 and not calls
        # The cold answer (no cohort cached): the same order.
        _clear(state)
        cold = client.post(url, json=body).json()
        assert cold["results"] == first["results"]


def test_a_scoped_hit_has_its_own_read_list(standalone_app):
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        picked, _ = _members(client, n=50)
        from services.scoped_read_analysis import scoped_analysis
        build = scoped_analysis(state.build_working_set)
        a = build("demo", "chr19", 47514500, 47518500, read_ids=picked, min_footprints=0)
        b = build("demo", "chr19", 47514500, 47518500, read_ids=picked, min_footprints=0)
        assert a.reads == b.reads and a.reads is not b.reads
        b.reads.clear()
        c = build("demo", "chr19", 47514500, 47518500, read_ids=picked, min_footprints=0)
        assert c.reads == a.reads and len(c.reads) > 0


def test_scoped_entries_only_for_ordinary_loads():
    """3.1.5 audit: no scoped entry in Low memory, under a cluster sample or an outer decode scope, for lifted
    datasets or for datasets with qualified molecule rows; the id digest tells id sets apart."""
    from types import SimpleNamespace
    from services import working_sets
    from services.read_sampling import decode_read_scope
    plain = SimpleNamespace(data_type="bam")
    ok = working_sets._scoped_cacheable
    assert ok(None, plain, ["a"], False, None)
    assert not ok(None, plain, ["a"], True, None)
    assert not ok(None, plain, ["a"], False, object())
    assert not ok(None, SimpleNamespace(data_type="bam_livelift", live_lift=object()), ["a"], False, None)
    assert not ok(None, SimpleNamespace(data_type="bam", molecule_groups={"m": ["x"]}), ["a"], False, None)
    token = decode_read_scope.set({"only_ids": {"a"}})
    try:
        assert not ok(None, plain, ["a"], False, None)
    finally:
        decode_read_scope.reset(token)
    digest = working_sets._read_ids_digest
    assert digest(["a", "b"]) != digest(["a\x00b"]) and digest(["a", "b"]) == digest(["b", "a", "a"])


def test_an_empty_scoped_answer_is_not_kept(standalone_app):
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        _clear(state)
        body = {"dataset_ids": ["demo"], "sort_by": "occupancy", "layer": "fire", "read_ids": {"demo": ["no-such-read"]},
                "cluster_assignments": {"demo": {"no-such-read": 0}}, "sample_seed": "fiberbrowser-analysis"}
        client.post(f"/api/sort_reads?{Q}&spanning=false&min_footprints=0", json=body)
        assert not [k for k in state._working_set_cache if isinstance(k[-1], tuple) and k[-1][:1] == ("scoped-read-ids",)]


def _warm_bodies(picked, labels):
    """The two sorts a refill pass warms: the chosen occupancy layer, and the projection with the fit's map reads."""
    occupancy = {"dataset_ids": ["demo"], "sort_by": "occupancy", "layer": "fire", "read_ids": {"demo": picked},
                 "cluster_assignments": {"demo": labels}, "sample_seed": "fiberbrowser-analysis", "descending": True}
    fit = sorted(picked)[: len(picked) // 2] + sorted(n for n, c in labels.items() if c)[:200]
    projection = {"dataset_ids": ["demo"], "sort_by": "projection", "read_ids": {"demo": picked},
                  "cluster_assignments": {"demo": labels}, "sample_seed": "fiberbrowser-analysis", "descending": True,
                  "projection": {"peak_regions": [{"start": 47515000, "end": 47516500, "mode": "accessibility"},
                                                  {"start": 47516500, "end": 47518000, "mode": "accessibility"}],
                                 "cluster_assignments": {"demo": labels}, "map_read_ids": {"demo": fit}}}
    return occupancy, projection


def test_a_warm_up_leaves_the_cold_answer_ready(standalone_app, monkeypatch):
    """3.1.5: ``warm=true`` answers no results, and the same sort then decodes nothing and gives exactly the cold
    answer (occupancy, and the projection with the fit's map reads, whose map it also leaves cached)."""
    from services import read_projection
    calls = _decodes(monkeypatch)
    maps = []
    real_embed = read_projection._embed
    monkeypatch.setattr(read_projection, "_embed", lambda *a, **k: maps.append(1) or real_embed(*a, **k))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        picked, labels = _members(client)
        url = f"/api/sort_reads?{Q}&spanning=false&min_footprints=0"
        for body in _warm_bodies(picked, labels):
            _clear(state)
            read_projection._cache.clear()
            cold = client.post(url, json=body).json()
            assert cold.get("error") is None and cold["results"]["demo"], body["sort_by"]
            _clear(state)
            read_projection._cache.clear()
            calls.clear(); maps.clear()
            warmed = client.post(url + "&warm=true", json=body).json()
            assert warmed == {"success": True, "warmed": True}
            warm_work = (len(calls), len(maps))
            assert warm_work[0] >= 1 and (body["sort_by"] != "projection" or warm_work[1] == 1)
            after = client.post(url, json=body).json()
            assert (len(calls), len(maps)) == warm_work, (body["sort_by"], "the sort after the warm-up worked again")
            strip = lambda r: {ds: {k: v for k, v in res.items() if k != "projection_params"} for ds, res in r["results"].items()}
            assert strip(after) == strip(cold), body["sort_by"]


def test_a_warm_up_over_the_cached_cohort_leaves_the_sort_nothing_to_extract(standalone_app, monkeypatch):
    """The owner's path: the refill pass has the whole cohort cached; the warm-up (a speculative prefetch) extracts the
    members from it, and the user's sort then neither decodes nor filters the cohort again, with the cold answer."""
    from services import working_sets
    calls = _decodes(monkeypatch)
    filtered = []
    real = working_sets._viewport_reads_from_broad
    monkeypatch.setattr(working_sets, "_viewport_reads_from_broad",
                        lambda *a, **k: filtered.append(k.get("read_ids") is not None) or real(*a, **k))
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        picked, labels = _members(client)
        url = f"/api/sort_reads?{Q}&spanning=false&min_footprints=0"
        for body in _warm_bodies(picked, labels):
            _clear(state)
            cold = client.post(url, json=body).json()
            _clear(state)
            whole = {k: v for k, v in body.items() if k not in ("read_ids", "projection")}
            assert client.post(url, json=dict(whole, sort_by="occupancy", layer=body.get("layer", "fire"))).json().get("error") is None
            calls.clear(); filtered.clear()
            assert client.post(url + "&warm=true", json=body).json() == {"success": True, "warmed": True}
            assert filtered.count(True) >= 1 and not calls, (body["sort_by"], "the warm-up decoded instead of using the cohort")
            filtered.clear()
            after = client.post(url, json=body).json()
            assert filtered.count(True) == 0 and not calls, (body["sort_by"], "the sort extracted again")
            strip = lambda r: {ds: {k: v for k, v in res.items() if k != "projection_params"} for ds, res in r["results"].items()}
            assert strip(after) == strip(cold), body["sort_by"]
