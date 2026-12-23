"""Differential features (the hub's Compare › Differential, /api/plots/differential) on footprint classes and nucleosome
geometries, through the real state providers: ``services.feature_states`` routes a Find classes family to the class
provider (one ref per dataset, membership from ``consensus_occupancy.class_occupancy``) and a nucleosome panel's
geometry to ``provider_states.browser_feature_states`` (``nucgeo.geometry_record_states``). Only the engines' own
per-read answers are planted; the refs, routing, per-dataset merge, counting and statistics are the shipped code.

- planted differences are recovered with their sign (and few false calls);
- two halves of one sample (no planted difference) give 0 called.
As tests/test_differential.py does for peaks and synthetic states.
"""
from __future__ import annotations

import random
import threading
from types import SimpleNamespace

import pytest

N_READS = 160
Q = 0.05


def _plant(rnd, datasets, n_features, planted, shift=0.4, base=0.5):
    """{(dataset, feature): {read: '1' | '0'}}: planted features carry more in the first dataset, fewer in the second."""
    out = {}
    for d, sign in zip(datasets, (1, -1)):
        for f in range(n_features):
            p = base + (sign * shift / 2 if f in planted else 0)
            out[(d, f)] = {f"{d}_read{r:04d}": ("1" if rnd.random() < p else "0") for r in range(N_READS)}
    return out


def _null_halves(rnd, n_features):
    """One sample (one membership rate per feature) split into two halves, as two datasets."""
    out = {}
    for f in range(n_features):
        p = 0.2 + 0.6 * rnd.random()
        reads = {f"r{r:04d}": ("1" if rnd.random() < p else "0") for r in range(2 * N_READS)}
        names = sorted(reads)
        out[("half1", f)] = {n: reads[n] for n in names[:N_READS]}
        out[("half2", f)] = {n: reads[n] for n in names[N_READS:]}
    return out


@pytest.fixture
def classes(monkeypatch):
    """Plant a Find classes run's per-dataset class membership (the class provider's own inputs)."""
    import services.consensus_occupancy as occ
    import services.consensus_workflow as wf
    planted = {}
    job = {"status": "complete", "result": {"manifest": {"region": {"chrom": "chrS", "start": 0, "end": 10_000}}}}
    monkeypatch.setattr(wf, "_session", lambda state: ({"runF": job}, threading.Lock()))
    monkeypatch.setattr(wf, "stage_index", lambda j, ds, stage=None: {"by_name": {n: 1 for (d, _f), reads in planted.items() if d == ds for n in reads}} if any(d == ds for d, _ in planted) else None)
    monkeypatch.setattr(wf, "recaller_tier", lambda j, fam, tier=None: None)

    def occupancy(state, ds, chrom, reads, groups, *a, **k):
        f = int(groups[0]["consensusStateId"].split("_")[1])
        states = planted.get((ds, f), {})
        members = {r["id"] for r in reads if states.get(r["id"]) == "1"}
        eligible = {r["id"] for r in reads if r["id"] in states}
        return {0: members}, {0: eligible}
    monkeypatch.setattr(occ, "class_occupancy", occupancy)
    return planted


@pytest.fixture
def geometries(monkeypatch):
    """Plant a nucleosome panel's geometry states (nucgeo.geometry_record_states, the panel's own analysis)."""
    import services.nuc.nucgeo as nucgeo
    planted = {}

    def record_states(state, request, gid, span=None, kind=None):
        f = int(gid.split("G")[1])
        out = {(d, r): s for (d, g), reads in planted.items() if g == f for r, s in reads.items()}
        return out, sorted({d for d, _ in planted})
    monkeypatch.setattr(nucgeo, "geometry_record_states", record_states)
    return planted


def _state(datasets):
    return SimpleNamespace(datasets={d: SimpleNamespace(data_type="bam") for d in datasets})


def _class_feature(f, datasets):
    fam = f"class_{f:03d}"
    return {"key": f"runF|{fam}", "label": f"Class {f}", "chrom": "chrS", "start": 100 + 50 * f, "end": 130 + 50 * f,
            "refs": [{"kind": "fp-class", "source": "runF", "id": fam, "dataset_id": d} for d in datasets]}


def _geometry_feature(f, datasets):
    set_id = "browser:nuc-geometry:p1"
    hit = {"setId": set_id, "hitId": f"geometry:G{f}", "typeId": "nuc.geometry", "chrom": "chrS", "start": 1000 + 200 * f,
           "end": 1600 + 200 * f, "datasets": list(datasets),
           "stateSpec": {"kind": "nuc-geometry", "geometryId": f"G{f}", "request": {"observations": [{"dataset_id": d} for d in datasets]}}}
    return {"key": f"{set_id}|geometry:G{f}", "label": f"G{f}", "chrom": "chrS", "start": hit["start"], "end": hit["end"],
            "refs": [{"kind": "nuc-geometry", "source": set_id, "id": f"geometry:G{f}", "hub_hit": hit}]}


def _run(state, features, a, b):
    from services.differential_run import run_differential
    return run_differential(state, {"features": features, "groups": {"A": {"label": a, "datasets": [a]}, "B": {"label": b, "datasets": [b]}},
                                    "test": "fisher", "min_reads": 5})["rows"]


def _called(rows):
    return {r["key"] for r in rows if r["q"] is not None and r["q"] < Q}


def test_footprint_classes_planted_differences_are_called_with_their_sign(classes):
    rnd = random.Random(11)
    planted = {0, 5, 10, 15, 20, 25}
    classes.update(_plant(rnd, ("dsA", "dsB"), 30, planted))
    feats = [_class_feature(f, ("dsA", "dsB")) for f in range(30)]
    rows = _run(_state(("dsA", "dsB")), feats, "dsA", "dsB")
    assert all(r["testable"] for r in rows) and all(r["nA"] == N_READS and r["nB"] == N_READS for r in rows)
    want = {f"runF|class_{f:03d}" for f in planted}
    called = _called(rows)
    assert len(called & want) >= 5 and len(called - want) <= 1
    by = {r["key"]: r for r in rows}
    assert all(by[k]["delta"] > 0 and by[k]["log2or"] > 0 for k in called & want)
    # B against A: the same calls, the other sign.
    swapped = {r["key"]: r for r in _run(_state(("dsA", "dsB")), feats, "dsB", "dsA")}
    assert _called(swapped.values()) == called and all(swapped[k]["delta"] < 0 for k in called & want)


def test_footprint_classes_two_halves_of_one_sample_call_nothing(classes):
    classes.update(_null_halves(random.Random(5), 40))
    feats = [_class_feature(f, ("half1", "half2")) for f in range(40)]
    rows = _run(_state(("half1", "half2")), feats, "half1", "half2")
    assert sum(1 for r in rows if r["testable"]) == 40
    assert _called(rows) == set()


def test_a_class_found_in_one_dataset_only_is_untestable_not_called(classes):
    rnd = random.Random(3)
    classes.update({k: v for k, v in _plant(rnd, ("dsA", "dsB"), 3, {0}).items() if not (k[0] == "dsB" and k[1] == 2)})
    feats = [_class_feature(f, ("dsA", "dsB")) for f in range(2)] + [_class_feature(2, ("dsA",))]
    rows = {r["key"]: r for r in _run(_state(("dsA", "dsB")), feats, "dsA", "dsB")}
    lone = rows["runF|class_002"]
    assert lone["nB"] == 0 and not lone["testable"] and lone["q"] is None


def test_nucleosome_geometries_planted_differences_are_called_with_their_sign(geometries):
    rnd = random.Random(23)
    planted = {1, 4, 7}
    geometries.update(_plant(rnd, ("dsA", "dsB"), 12, planted))
    feats = [_geometry_feature(f, ("dsA", "dsB")) for f in range(12)]
    rows = _run(_state(("dsA", "dsB")), feats, "dsA", "dsB")
    assert all(r["testable"] for r in rows)
    want = {f"browser:nuc-geometry:p1|geometry:G{f}" for f in planted}
    called = _called(rows)
    assert len(called & want) >= 3 and len(called - want) <= 1
    assert all(r["delta"] > 0 for r in rows if r["key"] in called & want)


def test_nucleosome_geometries_two_halves_call_nothing(geometries):
    geometries.update(_null_halves(random.Random(9), 30))
    feats = [_geometry_feature(f, ("half1", "half2")) for f in range(30)]
    rows = _run(_state(("half1", "half2")), feats, "half1", "half2")
    assert sum(1 for r in rows if r["testable"]) == 30 and _called(rows) == set()


def test_classes_and_geometries_in_one_run_keep_their_own_answers(classes, geometries):
    rnd = random.Random(31)
    classes.update(_plant(rnd, ("dsA", "dsB"), 4, {2}))
    geometries.update(_plant(rnd, ("dsA", "dsB"), 4, {3}))
    feats = [_class_feature(f, ("dsA", "dsB")) for f in range(4)] + [_geometry_feature(f, ("dsA", "dsB")) for f in range(4)]
    rows = _run(_state(("dsA", "dsB")), feats, "dsA", "dsB")
    assert [r["key"] for r in rows] == [f["key"] for f in feats]
    assert {"runF|class_002", "browser:nuc-geometry:p1|geometry:G3"} <= _called(rows)
