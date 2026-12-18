"""A wildcard-layer quality filter (``*``, e.g. ``*/tq >= 200`` from the Python client) is applied by the read
display exactly as analyses apply it (3.1.5). Before, the display path dropped ``*`` filters for named layers: on the
demo region the compact display returned 30,726 TF intervals and the analysis working set 2,146, over the same reads.
"""
from __future__ import annotations

import pytest

from realpath_helpers import DEMO_BAM, state_client

pytestmark = pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM browser/data/demo/napa_ddda.bam missing")
CHROM, START, END = "chr19", 47_514_000, 47_518_000


def _display(client, layers="nuc,tf,msp"):
    body = client.get(f"/api/reads/compact?chrom={CHROM}&start={START}&end={END}&dataset_id=demo"
                      f"&include_layers=true&layer_names={layers}&max_reads=0").json()
    reads = body.get("reads") or []
    return {r["id"]: len(((r.get("layers") or {}).get("tf") or {}).get("intervals") or []) for r in reads}


def _analysis(state):
    ws = state.build_working_set("demo", CHROM, START, END)
    return {r["id"]: len(((r.get("layers") or {}).get("tf") or {}).get("intervals") or []) for r in ws.reads}


@pytest.mark.parametrize("filters", [
    [{"layer": "*", "quality_name": "tq", "min_value": 200}],
    [{"layer": "tf", "quality_name": "tq", "min_value": 200}],
    [{"layer": "*", "quality_name": "tq", "min_value": 200}, {"layer": "fire", "quality_name": "aq", "min_value": 230}],
])
def test_display_and_analyses_apply_the_same_filters(standalone_app, filters):
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        unfiltered = sum(_display(client).values())
        assert client.post("/api/quality_filters", json={"filters": filters}).status_code == 200
        display, analysis = _display(client), _analysis(state)
        # The display also lists the reads without calls that analyses leave out; on every analysed read the TF
        # calls are the same.
        assert set(analysis) <= set(display)
        assert {read: display[read] for read in analysis} == analysis
        assert 0 < sum(analysis.values()) < unfiltered


@pytest.mark.parametrize("extra", [
    "&layer_names=nuc,tf&min_footprints=5&include_cigar=true&include_layer_qualities=false",  # a direct load (Codex r5 #3)
    "&layer_names=tf&include_layer_qualities=false",
    "&layer_names=nuc,tf,msp",
])
def test_every_display_load_applies_a_wildcard_filter(standalone_app, extra):
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        client.post("/api/quality_filters", json={"filters": [{"layer": "*", "quality_name": "tq", "min_value": 200}]})
        analysis = _analysis(state)
        body = client.get(f"/api/reads/compact?chrom={CHROM}&start={START}&end={END}&dataset_id=demo"
                          f"&include_layers=true&max_reads=0{extra}").json()
        display = {r["id"]: len(((r.get("layers") or {}).get("tf") or {}).get("intervals") or []) for r in body["reads"]}
        shared = set(display) & set(analysis)
        assert len(shared) > 3000
        assert {read: display[read] for read in shared} == {read: analysis[read] for read in shared}


def test_a_wildcard_filter_loads_no_extra_layers_for_the_display(standalone_app):
    """A TF-only view under ``*/tq`` gets TF calls only, not every layer (Codex r5 #11)."""
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        client.post("/api/quality_filters", json={"filters": [{"layer": "*", "quality_name": "tq", "min_value": 200}]})
        body = client.get(f"/api/reads/compact?chrom={CHROM}&start={START}&end={END}&dataset_id=demo"
                          "&include_layers=true&layer_names=tf").json()
        layers = {name for read in body["reads"] for name in (read.get("layers") or {})}
        assert layers <= {"tf"}, layers


def test_the_demo_region_tf_count_under_a_wildcard_filter(standalone_app):
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        client.post("/api/quality_filters", json={"filters": [{"layer": "*", "quality_name": "tq", "min_value": 200}]})
        display, analysis = _display(client), _analysis(state)
        assert len(analysis) == 3173
        assert sum(display[read] for read in analysis) == sum(analysis.values()) == 2146


def test_a_two_dataset_load_applies_a_wildcard_filter_without_layer_qualities(standalone_app):
    """/compact_all, TF only, qualities not asked for, terminal gaps shown (a direct load) (Codex r6 #3)."""
    with state_client(standalone_app, {"demo": str(DEMO_BAM), "demo2": str(DEMO_BAM)}) as (client, state):
        client.post("/api/quality_filters", json={"filters": [{"layer": "*", "quality_name": "tq", "min_value": 200}]})
        analysis = _analysis(state)
        body = client.get(f"/api/reads/compact_all?chrom={CHROM}&start={START}&end={END}&dataset_ids=demo,demo2"
                          "&include_layers=true&layer_names=tf&include_layer_qualities=false&hide_terminal_gaps=false"
                          "&max_reads=0").json()
        assert set(body["datasets"]) == {"demo", "demo2"}
        for payload in body["datasets"].values():
            reads = payload["reads"]
            display = {r["id"]: len(((r.get("layers") or {}).get("tf") or {}).get("intervals") or []) for r in reads}
            shared = set(display) & set(analysis)
            assert len(shared) > 3000
            assert {read: display[read] for read in shared} == {read: analysis[read] for read in shared}


def test_a_view_without_layers_applies_a_nucleosome_quality_filter_to_its_footprints(standalone_app):
    """``*/nq >= 200`` with include_layers=false: no footprint below 200 shown (Codex r6 #3)."""
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        client.post("/api/quality_filters", json={"filters": [{"layer": "*", "quality_name": "nq", "min_value": 200}]})
        body = client.get(f"/api/reads/compact?chrom={CHROM}&start={START}&end={END}&dataset_id=demo"
                          "&include_layers=false&max_reads=0").json()
        low = sum(1 for r in body["reads"] for q in (r.get("qualities") or []) if q is not None and q < 200)
        assert body["reads"] and low == 0


def test_named_reads_under_a_wildcard_filter_load_only_the_asked_layers(standalone_app):
    """A cold request naming reads, TF only (Codex r6 #11)."""
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        ids = list(_analysis(state))[:12]
        state.clear_cache()
        client.post("/api/quality_filters", json={"filters": [{"layer": "*", "quality_name": "tq", "min_value": 200}]})
        body = client.get(f"/api/reads/compact?chrom={CHROM}&start={START}&end={END}&dataset_id=demo"
                          "&include_layers=true&layer_names=tf&filter_ids=" + ",".join(ids))
        reads = body.json()["reads"]
        layers = {name for read in reads for name in (read.get("layers") or {})}
        assert reads and layers <= {"tf"}, layers


@pytest.mark.parametrize("shape", ["named", "direct"])
def test_a_view_without_layers_applies_a_wildcard_filter_on_every_load_shape(standalone_app, shape):
    """``*/nq >= 200`` with include_layers=false on a named-read load and on a direct load (include_cigar=true): no
    footprint below 200 shown, and no read shown that analyses leave out for it (3.1.5 integration audit #3)."""
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        ids = list(_analysis(state))[:400]
        state.clear_cache()
        client.post("/api/quality_filters", json={"filters": [{"layer": "*", "quality_name": "nq", "min_value": 200}]})
        analysed = set(_analysis(state))
        extra = ("&filter_ids=" + ",".join(ids)) if shape == "named" else "&include_cigar=true"
        body = client.get(f"/api/reads/compact?chrom={CHROM}&start={START}&end={END}&dataset_id=demo"
                          f"&include_layers=false&min_footprints=5&max_reads=0{extra}").json()
        reads = body["reads"]
        low = sum(1 for r in reads for q in (r.get("qualities") or []) if q is not None and q < 200)
        called = {r["id"] for r in reads if any(iv[2] > 0 for iv in (r.get("intervals") or []))}
        assert reads and low == 0
        # The same reads as analyses (Codex r2 #3: no read with calls lost on the direct path, none added).
        assert called <= analysed
        assert (analysed & set(ids) if shape == "named" else analysed) <= {r["id"] for r in reads}


@pytest.mark.parametrize("shape", ["named", "direct"])
def test_a_nucleosome_gate_judges_the_footprints_of_a_tf_only_view(standalone_app, shape):
    """``nuc/nq >= 200`` then ``*/nq >= 100``, a TF-only view: the read's own footprints follow the first rule, as in
    analyses (3.1.5 integration audit r2 #4)."""
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        ids = list(_analysis(state))[:400]
        state.clear_cache()
        client.post("/api/quality_filters", json={"filters": [
            {"layer": "nuc", "quality_name": "nq", "min_value": 200},
            {"layer": "*", "quality_name": "nq", "min_value": 100}]})
        extra = ("&filter_ids=" + ",".join(ids)) if shape == "named" else "&include_cigar=true"
        body = client.get(f"/api/reads/compact?chrom={CHROM}&start={START}&end={END}&dataset_id=demo"
                          f"&include_layers=true&layer_names=tf&min_footprints=5&max_reads=0{extra}").json()
        reads = body["reads"]
        low = sum(1 for r in reads for q in (r.get("qualities") or []) if q is not None and q < 200)
        assert reads and low == 0


def test_a_named_load_from_the_broad_cache_counts_after_the_filters(standalone_app):
    """A read the filters drop is in no total, warm or cold (3.1.5 integration audit r2 #6)."""
    with state_client(standalone_app, {"demo": str(DEMO_BAM)}) as (client, state):
        # A 100 bp window: a read whose only call there fails the gate has no intervals left in it.
        base = f"/api/reads/compact?chrom={CHROM}&start=47515400&end=47515500&dataset_id=demo&include_layers=false&max_reads=0"
        everyone = {r["id"] for r in client.get(base).json()["reads"]}
        client.post("/api/quality_filters", json={"filters": [{"layer": "*", "quality_name": "nq", "min_value": 200}]})
        kept = {r["id"] for r in client.get(base).json()["reads"]}
        dropped = sorted(everyone - kept)
        assert dropped
        named = f"{base}&filter_ids={dropped[0]}"
        warm = client.get(named).json()
        state.clear_cache()
        cold = client.get(named).json()
        for body in (warm, cold):
            assert body["reads"] == []
            assert (body.get("total_overlapping", 0), body.get("total_spanning", 0)) == (0, 0)
