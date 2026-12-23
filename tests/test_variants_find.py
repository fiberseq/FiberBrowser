"""``POST /api/variants/find`` (FiberBrowser 3.2.1 Variants; services/variant_find.py): the server-side merge by
variantKey with a cell per dataset, counts or an explicit reason.

Synthetic data only (tests/sv_fixtures.py, tests/snp_fixtures.py, the live-lift fixture of
tests/variant_golden_builders.py). The cell counts come from the same code the goldens hold (the SV row's clusters,
the carrier façade), so they are compared with tests/fixtures/variants/carriers_golden.json.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

import snp_fixtures as sf
import variant_golden_builders as vb
from services import variant_carriers as vc
from services import variant_find as vf
from services import variants_endpoint as ve
from sv_fixtures import CHROM, VIEW, write_sv_bam

# Synthetic records without footprint calls (they test variant rules, not Min footprints): analyses read every record,
# as at "All reads, including uncalled" (3.1.3; tests/test_min_footprints_analyses.py tests the default itself).
pytestmark = pytest.mark.usefixtures("analyses_with_all_reads")

GOLDEN = json.loads((Path(__file__).resolve().parent / "fixtures" / "variants" / "carriers_golden.json").read_text())


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """No graph package here (a scratch registry), fresh caches."""
    from services.graph_panel import service
    monkeypatch.setenv("FIBERBROWSER_GRAPH_REGISTRY", str(tmp_path / "graph-registry.json"))
    monkeypatch.delenv("FIBERBROWSER_GRAPH_PACKAGES", raising=False)
    service.reset_for_tests()
    vc.clear_cache()
    ve.clear_cache()
    yield
    vc.clear_cache()
    ve.clear_cache()
    service.reset_for_tests()


@pytest.fixture
def two_native(client, tmp_path):
    bam = write_sv_bam(tmp_path / "sv.bam")
    bam2 = write_sv_bam(tmp_path / "sv2.bam", seed=12)
    ids = []
    for path, label in ((bam, "sample_a"), (bam2, "sample_b")):
        r = client.post("/api/datasets/add", json={"path": str(path), "label": label})
        assert r.status_code == 200 and r.json()["success"], r.text
        ids.append(r.json()["dataset"]["id"])
    yield ids
    for i in ids:
        client.delete(f"/api/datasets/{i}")


def _find(client, **body):
    r = client.post("/api/variants/find", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_sv_rows_merge_across_datasets_with_a_cell_each(client, two_native):
    a, b = two_native
    out = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a, b])
    assert [d["kind"] for d in out["datasets"]] == ["native", "native"]
    assert out["graph"]["status"] == "no_graph"
    svs = [r for r in out["rows"] if "sv" in r["seen_as"]]
    by_kind = {r["kind"]: r for r in svs}
    assert set(by_kind) == {"ins", "del"} and len(svs) == 2, [(r["variantKey"], r["aliases"]) for r in svs]
    for kind, t in (("ins", "I"), ("del", "D")):
        row = by_kind[kind]
        assert row["matched"] is True and {x["dataset"] for x in row["aliases"]} == {a, b}
        # the first dataset is the recorded fixture: its cell is the SV row cluster's tiers (putative included by default)
        c = next(c for c in GOLDEN["native_synthetic"]["clusters"] if c["t"] == t)
        cell = row["cells"][a]["sv"]
        assert (cell["carriers"], cell["n"], cell["from"]) == (c["confirmed"] + c["putative"], c["informative"] + c["putative"],
                                                               "sv_cluster")
        # (Find's carriers text reads the cluster's own informative count, as the 3.2.0 SVs tab did.)
        assert cell["informative"] == c["informative"]
        alias = next(x for x in row["aliases"] if x["dataset"] == a)
        assert (alias["t"], alias["ref"], alias["len"]) == (t, c["ref"], c["len"]) and alias["end"] == c["end"]
        assert set(row["cells"][b]["sv"]) >= {"carriers", "n"}
        # a native dataset has no lift differences, and no SNP scan has run (SNP cells only on SNP rows)
        assert row["cells"][a]["graph"]["status"] == "no_graph" if kind == "ins" else "graph" not in row["cells"][a]
        assert "snp" not in row["cells"][a]
    assert out["kind_counts"]["svs"] == 2 and out["kind_counts"]["insertions"] == 1
    assert out["datasets"][0]["sources"]["snp"]["status"] == "not_scanned"
    ins_only = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a], kinds=["insertions"])
    assert [r["kind"] for r in ins_only["rows"]] == ["ins"]


def test_a_native_dataset_without_the_cluster_is_counted_by_the_facade(client, two_native, monkeypatch):
    a, b = two_native
    from services import variants_endpoint
    real = variants_endpoint.svs_payload

    def only_in_a(state, body, cancelled=None):
        out = real(state, body, cancelled)
        return out if body["dataset_id"] == a else dict(out, clusters=[])
    monkeypatch.setattr(variants_endpoint, "svs_payload", only_in_a)
    out = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a, b])
    ins = next(r for r in out["rows"] if r["kind"] == "ins")
    assert ins["matched"] is False and ins["seen_as"] == ["sv"]
    cell = ins["cells"][b]["sv"]
    assert cell["observed"] is False and cell["from"] == "carriers:native" and cell["n"] >= cell["carriers"]
    c = next(c for c in GOLDEN["native_synthetic"]["clusters"] if c["t"] == "I")
    direct = vc.carriers_sync(__import__("server").state, dict(source="native", dataset_id=b, chrom=CHROM, start=VIEW[0],
                                                               end=VIEW[1], t="I", ref=c["ref"], len=c["len"]))
    assert cell["carriers"] == direct["counts"]["carrier"]
    # ... and the cell names that rule, so its per-read states are read by it too (Codex audit 63 G3 #4)
    assert cell["spec"] == {"t": "I", "ref": c["ref"], "len": c["len"]}
    assert out["counted"] >= 1
    none = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a, b], max_counts=0)
    assert next(r for r in none["rows"] if r["kind"] == "ins")["cells"][b]["sv"]["status"] == "not_counted"


@pytest.fixture
def snp_dataset(client, tmp_path, monkeypatch):
    monkeypatch.setattr(ve, "_reference", lambda state, chrom, s, e: __import__("services.snp_scan", fromlist=["x"]).encode(
        sf.reference_sequence()[s:e]))
    bam = sf.write_snp_bam(tmp_path / "snp.bam")
    r = client.post("/api/datasets/add", json={"path": str(bam), "label": "snp"})
    assert r.status_code == 200 and r.json()["success"], r.text
    ds = r.json()["dataset"]["id"]
    yield ds
    client.delete(f"/api/datasets/{ds}")


def test_snp_rows_come_only_from_cached_scans(client, snp_dataset, monkeypatch):
    body = dict(chrom=sf.CHROM, start=sf.VIEW[0], end=sf.VIEW[1], datasets=[snp_dataset])
    calls = []
    real_entry = ve._entry
    monkeypatch.setattr(ve, "_entry", lambda *a, **k: calls.append(1) or real_entry(*a, **k))
    before = _find(client, **body)
    assert calls == [] and before["datasets"][0]["sources"]["snp"]["status"] == "not_scanned"
    assert not [r for r in before["rows"] if "snp" in r["seen_as"]]
    scan = client.post("/api/variants/snps", json={"dataset_id": snp_dataset, "chrom": sf.CHROM, "start": sf.VIEW[0],
                                                   "end": sf.VIEW[1]}).json()
    assert len(calls) == 1
    after = _find(client, **body)
    assert len(calls) == 1   # Find never scans
    src = after["datasets"][0]["sources"]["snp"]
    assert src["status"] == "cached" and src["scan_key"] == scan["scan_key"]
    rows = [r for r in after["rows"] if "snp" in r["seen_as"]]
    assert [r["start"] for r in rows] == [s["pos"] for s in scan["snps"]]
    for row, s in zip(rows, scan["snps"]):
        cell = row["cells"][snp_dataset]["snp"]
        assert (cell["carriers"], cell["n"], cell["maf"]) == (s["minor"], s["depth"], s["maf"])
        assert row["findKinds"] == ["snps"] and row["matched"] is False
        # the call's alleles (Find's label and the per-read state Δ / q reads) and whether it passes
        assert (cell["alleles"], cell["alt"], cell["ref"], cell["variant_kind"], cell["length"], cell["passes"]) == (
            s["alleles"], s["alt"], s["ref"], s["kind"], s["length"], True)
    # calls failing a filter: only with snp_failing (Find's Show failing), marked
    failing = [s for s in scan["snps"] if not s["passes"]]
    shown = _find(client, **dict(body, snp_failing=True))
    assert len([r for r in shown["rows"] if "snp" in r["seen_as"]]) == len(scan["snps"])
    assert sum(not r["cells"][snp_dataset]["snp"]["passes"] for r in shown["rows"] if "snp" in r["seen_as"]) == len(failing)
    # a narrower view inside the scanned one reads the same cached scan
    inner = _find(client, **dict(body, start=sf.SNP1 - 100, end=sf.SNP1 + 100))
    assert [r["start"] for r in inner["rows"] if "snp" in r["seen_as"]] == [sf.SNP1] and len(calls) == 1


def test_small_snp_indels_and_snvs_of_two_datasets_keep_their_identity(client, two_native, monkeypatch):
    """Codex r1 HIGH 1: a +1 bp insertion at 100 in A and one at 120 in B were one row (the SV tolerance); A/G and A/T
    at one base were one row. Below the SV floor a variant is its position, length and alleles; every row key is unique."""
    a, b = two_native
    base = VIEW[0] + 50

    def snp(pos, kind, length, alleles, inserted=None):
        return {"id": f"{pos}:{kind}:{alleles[0]}/{alleles[1]}", "pos": pos, "kind": kind, "length": length, "alleles": alleles,
                "alt": alleles[1], "ref": alleles[0] if kind == "snv" else None, "minor": 5, "depth": 20, "maf": 0.25, "passes": True,
                **({"inserted": inserted} if inserted else {})}
    # (cx2a, Codex r1 HIGH 1 still open in round 2: a SNP scan's insertion carries its inserted bases; +AC in both is
    # one variant, +AC and +AG two, and two of unknown bases are not claimed as one by default.)
    calls = {a: [snp(base, "ins", 1, ["ref", "+1"]), snp(base + 200, "snv", 1, ["A", "G"]), snp(base + 300, "ins", 2, ["ref", "+2"], "AC"),
                 snp(base + 400, "ins", 2, ["ref", "+2"], "AC"), snp(base + 500, "ins", 2, ["ref", "+2"])],
             b: [snp(base + 20, "ins", 1, ["ref", "+1"]), snp(base + 200, "snv", 1, ["A", "T"]), snp(base + 300, "ins", 2, ["ref", "+2"], "AC"),
                 snp(base + 400, "ins", 2, ["ref", "+2"], "AG"), snp(base + 500, "ins", 2, ["ref", "+2"])]}
    monkeypatch.setattr(vf, "_snp_peek", lambda state, ds, *args, **kw: (calls[ds], f"scan-{ds}"))
    out = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a, b], max_counts=0)
    rows = [r for r in out["rows"] if "snp" in r["seen_as"]]
    keys = [r["variantKey"] for r in out["rows"]]
    assert len(keys) == len(set(keys)), keys
    by_start = {}
    for r in rows:
        # (by the SNP's anchor: an insertion's row starts at its boundary, the base after it; Codex audit 63 D-1)
        by_start.setdefault(r["start"] - (r["kind"] == "ins"), []).append(r)
    assert [len(by_start[base]), len(by_start[base + 20])] == [1, 1]
    assert all(not r["matched"] for r in by_start[base] + by_start[base + 20])
    assert len(by_start[base + 200]) == 2 and all(not r["matched"] for r in by_start[base + 200])
    [same] = by_start[base + 300]
    assert same["matched"] and set(same["cells"]) == {a, b} and all("snp" in same["cells"][d] for d in (a, b))
    assert same["variantKey"].endswith("|+AC")
    for apart in (base + 400, base + 500):
        assert len(by_start[apart]) == 2 and all(not r["matched"] for r in by_start[apart]), apart
    assert sorted(r["variantKey"].rsplit("|", 1)[1] for r in by_start[base + 400]) == ["+AC", "+AG"]
    # the 3.2.1 V0 rule (one anchor and length are one variant) stays a match option
    out = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a, b], max_counts=0, match={"unknown_insertion": "match"})
    [joined] = [r for r in out["rows"] if r["start"] == base + 501]
    assert joined["matched"]


@pytest.fixture
def lifted(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    state, ds = vb.lift_evidence(tmp_path)
    try:
        yield state, ds
    finally:
        state.fasta.close()


def _find_sync(state, body):
    return asyncio.run(vf.find(state, body))


def test_lifted_rows_are_differences_with_carrier_counts_and_refused_sources_say_so(lifted):
    state, ds = lifted
    req = GOLDEN["lift_synthetic"]["insertion"]["request"]
    out = _find_sync(state, dict(chrom=req["chrom"], start=1000, end=20000, hide_uncalled=False))
    info = out["datasets"][0]
    assert info["kind"] == "lifted"
    assert info["sources"]["sv"]["status"] == info["sources"]["snp"]["status"] == "lifted_not_scanned"
    assert info["sources"]["diff"]["status"] == "computed"
    ins = next(r for r in out["rows"] if r["kind"] == "ins" and r["start"] == req["pos"] and
               any(a.get("hap") == "MAT" for a in r["aliases"]))
    cell = ins["cells"]["lift"]["diff"]
    summary = GOLDEN["lift_synthetic"]["insertion"]["summary"]["MAT"]
    assert (cell["carriers"], cell["counts"]["not_covering"]) == (summary["hg002"], summary["partial"])
    assert ins["cells"]["lift"]["sv"]["status"] == "lifted_not_scanned" and ins["seen_as"] == ["diff"]
    # the item it was counted by, at its own target span (Codex audit 63 G3 #5)
    assert cell["spec"]["pos"] == req["pos"] and cell["spec"]["item_id"] and cell["spec"]["end"] >= cell["spec"]["pos"]
    assert "differences" in ins["findKinds"] and out["kind_counts"]["differences"] >= 1
    alias = next(x for x in ins["aliases"] if x["source"] == "diff")
    assert alias["alt_bp"] == ins["length"] and alias["ref_bp"] == 0
    snvs = [r for r in out["rows"] if r["kind"] == "snv"]
    assert snvs and all("snps" in r["findKinds"] for r in snvs)
    none = _find_sync(state, dict(chrom=req["chrom"], start=1000, end=20000, max_counts=0, kinds=["insertions"]))
    assert {r["cells"]["lift"]["diff"]["status"] for r in none["rows"]} == {"not_counted"}


def test_lifted_and_graph_parts_are_host_only_for_public_visitors(lifted, monkeypatch):
    state, ds = lifted
    from services import runtime
    monkeypatch.setattr(runtime, "get_public_mode", lambda: True)
    out = _find_sync(state, dict(chrom="chrT", start=1000, end=20000))
    assert out["datasets"][0]["sources"]["diff"]["status"] == "host_only"
    assert out["graph"]["status"] == "host_only" and out["rows"] == []


def test_find_refusals(client):
    for body, status in (({"chrom": "chr1", "start": 10, "end": 5}, 422), ({"start": 1, "end": 5}, 422),
                         ({"chrom": "chr1", "start": 0, "end": 5, "kinds": ["nope"]}, 422),
                         ({"chrom": "chr1", "start": 0, "end": 5, "datasets": ["missing"]}, 404),
                         ({"chrom": "chr1", "start": 0, "end": 5, "policy": {"includePutative": 1}}, 422),
                         ({"chrom": "chr1", "start": 0, "end": 5, "max_counts": -1}, 422)):
        r = client.post("/api/variants/find", json=body)
        assert r.status_code == status, (body, r.text)


def test_public_visitors_and_remote_viewers_reach_both_routes(client, monkeypatch):
    """Both routes are on the public and remote allowlists (their host-only parts are refused in the route)."""
    from services.public_mode_guard import PUBLIC_ALLOWED
    from services.remote_access import REMOTE_ALLOWED
    for route in (("POST", "/api/variants/carriers"), ("POST", "/api/variants/find")):
        assert route in PUBLIC_ALLOWED and route in REMOTE_ALLOWED
    from services import runtime
    monkeypatch.setattr(runtime, "_public_mode", True)
    r = client.post("/api/variants/find", json={"chrom": "chr1", "start": 0, "end": 1000})
    assert r.status_code == 200, r.text
    assert r.json()["graph"]["status"] == "host_only"
    r = client.post("/api/variants/carriers", json={"source": "graph", "registration_id": "x", "feature": "ins:t:1-2:abcdef"})
    assert r.status_code == 403 and "public FiberBrowser server" in r.json()["detail"]


def test_hg002_the_310_bp_insertion_is_one_row_seen_as_sv_difference_and_graph(tmp_path_factory, monkeypatch):
    """The real bridge (skipped without the e2e environment): the heterozygous 310 bp insertion's SV row cluster, its
    lift difference and its graph insertion are one Find row, with counts in every dataset's cells."""
    env = vb.hg002_env()
    if env is None:
        pytest.skip("Set FIBERBROWSER_TEST_GRAPH_HELPER, _GRAPH_HPRC_PACKAGE, _LIFT_BAM, _LIFT_MAP and _LIFT_NATIVE")
    from services.graph_panel import analysis, service
    from services.graph_panel import carriers as gcar
    monkeypatch.setenv("FIBERBROWSER_GRAPH_HELPER", env["helper"])
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    service.reset_for_tests()
    analysis.clear_caches()
    import plugins
    monkeypatch.setattr(plugins, "_context", plugins._context)   # restored after the test (hg002_state re-inits it)
    st = vb.hg002_state(env)

    async def go():
        try:
            reg = await vb.hg002_registration(env["hprc"])
            het = vb.pick_het_insertion(await gcar.list_features(reg, vb.HG002_TARGET, *vb.HG002_WINDOW, min_bp=300))
            out = await vf.find(st, {"chrom": "chr3", "start": het["hi"] - 2000, "end": het["hi"] + 2000, "kinds": ["insertions"]})
            return het, out
        finally:
            await service.shutdown()
    het, out = asyncio.run(go())
    analysis.clear_caches()
    assert out["graph"]["status"] == "computed"
    [row] = [r for r in out["rows"] if any(a["source"] == "graph" and a["id"] == het["id"] for a in r["aliases"])]
    assert row["seen_as"] == ["sv", "diff", "graph"] and row["matched"] and row["length"] == 310
    h = GOLDEN["hg002"]
    nat = row["cells"]["native"]
    assert nat["sv"]["carriers"] == h["native"]["clusters"][0]["confirmed"] + h["native"]["clusters"][0]["putative"]
    assert nat["graph"]["carriers"] == next(o for o in h["graph"]["observations"] if o["dataset"] == "native")["counts"]["carrier"]
    lifted = row["cells"]["lifted"]
    assert lifted["diff"]["carriers"] == h["lift"][0]["summary"]["MAT"]["hg002"]
    assert lifted["graph"]["carriers"] == h["graph"]["counts"]["carrier"] - nat["graph"]["carriers"]
    assert lifted["sv"]["status"] == "lifted_not_scanned" and nat["graph"]["zygosity"] == "heterozygous"


# ---------- Codex round 1 (cxb): conflict options, FiberHMM variant layers, a panel's own reference ----------

def test_conflict_options_reach_the_sv_rows_and_the_facade_counts(client, two_native, monkeypatch):
    """The SV clip-conflict options (View › SVs: Advanced) are sent beside the policy; Find passes them to the SV
    row's clusters and to every native count, as the SV row and the lens classify with them."""
    a, b = two_native
    from services import variants_endpoint
    real_svs, real_carriers = variants_endpoint.svs_payload, vc.carriers
    seen_svs, seen_counts = [], []

    def only_in_a(state, body, cancelled=None):
        seen_svs.append(body.get("conflict_options"))
        out = real_svs(state, body, cancelled)
        return out if body["dataset_id"] == a else dict(out, clusters=[])

    async def carriers(state, body):
        seen_counts.append(body.get("conflict_options"))
        return await real_carriers(state, body)
    monkeypatch.setattr(variants_endpoint, "svs_payload", only_in_a)
    monkeypatch.setattr(vc, "carriers", carriers)
    options = {"enabled": False, "max_distance": 5000, "min_mapq": 10, "min_overlap": 200, "min_clip_fraction": 0.4}
    out = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a, b], conflict_options=options)
    assert seen_svs == [options, options]
    assert seen_counts and all(c == options for c in seen_counts)
    assert out["conflict_options"] == options
    # The policy keeps its frozen shape: the options are never inside it.
    r = client.post("/api/variants/find", json=dict(chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a],
                                                    policy={"conflict_options": options}))
    assert r.status_code == 422
    r = client.post("/api/variants/find", json=dict(chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a], conflict_options=[1]))
    assert r.status_code == 422


@pytest.fixture
def layer_dataset(client, tmp_path):
    """A bigBed dataset with FiberHMM var and sv layers (tests/fiberhmm_variant_fixtures.py; no BAM)."""
    from fire_fixtures import bed_to_bigbed_tool
    if bed_to_bigbed_tool() is None:
        pytest.skip("bedToBigBed is not installed")
    import fiberhmm_variant_fixtures as fx
    from services import bigbed_detection as bd
    from services import fiberhmm_variant_layers as fvl
    for cache in (bd._bigbed_autosql_type_cache, bd._bigbed_autosql_sample_cache, fvl._field_cache, fvl._vcf_cache):
        cache.clear()
    fvl.clear_cache()
    sample = fx.write_sample(tmp_path / "sample")
    r = client.post("/api/datasets/add", json={"path": str(sample["footprint"]), "label": "layers"})
    assert r.status_code == 200 and r.json()["success"], r.text
    ds = r.json()["dataset"]
    yield ds["id"]
    client.delete(f"/api/datasets/{ds['id']}")
    fvl.clear_cache()


def test_a_dataset_of_fiberhmm_variant_layers_is_pooled(client, layer_dataset):
    """3.2.0's SNPs and SVs tabs read a bigBed dataset's FiberHMM var / sv layers; Find pools it too: its SV rows
    from the sv layer, its SNP rows from the var layer (the layer is the call set: nothing to scan), with the scan
    key /api/variants/snps gives (the hub's SNP set id is built from it)."""
    import fiberhmm_variant_fixtures as fx
    view = dict(chrom=fx.CHROM, start=2_000, end=8_000)
    out = _find(client, **view, datasets=[layer_dataset], snp_params={"min_depth": 1})
    info = out["datasets"][0]
    assert info["kind"] == "native" and info.get("layers") == ["var", "sv"]
    assert info["sources"]["sv"]["status"] == "computed"
    scan = client.post("/api/variants/snps", json={"dataset_id": layer_dataset, **view, "min_depth": 1}).json()
    assert info["sources"]["snp"] == {"status": "layer", "scan_key": scan["scan_key"]}
    snp_rows = [r for r in out["rows"] if "snp" in r["seen_as"]]
    passing = [s for s in scan["snps"] if s["passes"]]
    assert sorted(r["start"] for r in snp_rows) == sorted(s["pos"] for s in passing) and 5_000 in [r["start"] for r in snp_rows]
    site = next(r for r in snp_rows if r["start"] == 5_000)
    cell = site["cells"][layer_dataset]["snp"]
    s5 = next(s for s in scan["snps"] if s["pos"] == 5_000)
    assert (cell["carriers"], cell["n"], cell["maf"], cell["alleles"]) == (s5["minor"], s5["depth"], s5["maf"], s5["alleles"])
    assert next(a for a in site["aliases"] if a["source"] == "snp")["scan_key"] == scan["scan_key"]
    svs = client.post("/api/variants/svs", json={"dataset_id": layer_dataset, **view}).json()
    sv_rows = [r for r in out["rows"] if "sv" in r["seen_as"]]
    assert sorted((a["t"], a["ref"], a["len"]) for r in sv_rows for a in r["aliases"] if a["source"] == "sv") == \
        sorted((c["t"], c["ref"], c["len"]) for c in svs["clusters"])
    deletion = next(r for r in sv_rows if r["kind"] == "del" and r["start"] == 6_000)
    assert deletion["cells"][layer_dataset]["sv"]["carriers"] >= 10


def test_a_dataset_on_a_reference_of_its_own_reads_its_cached_scan(client, snp_dataset, tmp_path):
    """A panel on another reference (panel_genomes): its SNP scan is cached under that reference's identity, so
    Find must peek with the dataset's own reference (with or without ``panel_genome`` on the request)."""
    from services import panel_genomes
    from state import runtime_state
    state = runtime_state.get_browser_state()
    fasta = sf.write_snp_fasta(tmp_path / "own.fa")
    panel_genomes.attach(state, [snp_dataset], fasta_path=str(fasta))
    try:
        key = panel_genomes.dataset_genome(state, snp_dataset)
        assert key
        body = dict(chrom=sf.CHROM, start=sf.VIEW[0], end=sf.VIEW[1], datasets=[snp_dataset])
        scan = client.post("/api/variants/snps", json={"dataset_id": snp_dataset, "chrom": sf.CHROM, "start": sf.VIEW[0],
                                                       "end": sf.VIEW[1]}).json()
        assert scan["reference"] == "fasta" and scan["snps"]
        for url in ("/api/variants/find", f"/api/variants/find?panel_genome={key}"):
            r = client.post(url, json=body)
            assert r.status_code == 200, r.text
            out = r.json()
            src = out["datasets"][0]["sources"]["snp"]
            assert src == {"status": "cached", "scan_key": scan["scan_key"]}, (url, src)
            assert [r["start"] for r in out["rows"] if "snp" in r["seen_as"]] == [s["pos"] for s in scan["snps"] if s["passes"]]
            # Graph packages bind the main reference: not of a panel on its own.
            assert out["graph"]["status"] == "not_applicable"
    finally:
        panel_genomes.detach(state, [snp_dataset])


def test_snp_scan_insertions_reach_find_with_their_bases_plus_t_and_plus_g_two_rows(client, tmp_path):
    """Codex r1 HIGH 1 end to end (real scans, no stub): +T in two datasets is one Find row, +G in a third its own."""
    from test_variant_identity import _insertion_bam
    ids = []
    try:
        for name, base in (("ta", "T"), ("tb", "T"), ("gc", "G")):
            r = client.post("/api/datasets/add", json={"path": _insertion_bam(tmp_path, name, [base] * 12), "label": name})
            assert r.status_code == 200 and r.json()["success"], r.text
            ids.append(r.json()["dataset"]["id"])
        region = dict(chrom=sf.CHROM, start=8_000, end=10_000, hide_uncalled=False)   # (plain reads: no FiberHMM calls)
        for ds in ids:
            s = client.post("/api/variants/snps", json=dict(region, dataset_id=ds))
            assert s.status_code == 200, s.text
            assert [x["inserted"] for x in s.json()["snps"] if x["kind"] == "ins"] == (["G"] if ds == ids[2] else ["T"])
        out = _find(client, **region, datasets=ids, max_counts=0)
        rows = [r for r in out["rows"] if "snp" in r["seen_as"] and r["kind"] == "ins"]
        called = lambda r: sorted(d for d, c in r["cells"].items() if "carriers" in (c.get("snp") or {}))  # noqa: E731
        got = sorted((r["variantKey"], called(r)) for r in rows)
        # (anchor 9000: the boundary is 9001, Codex audit 63 D-1)
        assert got == [(f"{sf.CHROM}|ins|9001|1|+G", [ids[2]]), (f"{sf.CHROM}|ins|9001|1|+T", sorted(ids[:2]))]
    finally:
        for i in ids:
            client.delete(f"/api/datasets/{i}")


# ---------- Final fix: one small insertion seen as a MAT and a PAT lift difference and a graph bubble is one row ----------
# Built from the HG002 case (find-aligned-lifted): a homozygous 3 bp insertion whose lift differences have no ALT bases
# (no source FASTA) and whose graph bubble is carried by both haplotype paths with the same bases.

class _Reg:
    id = "g1"
    revisions = {"package": "p1"}
    bindings = [{"key": "mat_c", "path": {"sample": "S", "haplotype": "2", "contig": "c"}},
                {"key": "pat_c", "path": {"sample": "S", "haplotype": "1", "contig": "c"}}]

    def binding(self, key):
        return next((b for b in self.bindings if b["key"] == key), None)


def _small_feature(paths, bp=3, hi=7_000, fid="ins:t:6999-7000:abc"):
    return {"id": fid, "kind": "insertion", "target": "t", "contig": "c", "lo": hi - 1, "hi": hi, "position": hi, "bp": bp,
            "carrier_paths": [k for k, p in paths.items() if p["status"] == "carrier"], "paths": paths, "zygosity": "homozygous"}


def _lift_item(label, hap, src_start, alt=None):
    return {"id": f"{label}:c_{label}:{src_start}-{src_start + 3}:insertion", "hap": hap, "hap_label": label, "kind": "insertion",
            "t_start": 7_000, "t_end": 7_000, "ref_bp": 0, "alt_bp": 3, "src": {"contig": f"c_{label}", "start": src_start,
            "end": src_start + 3}, "alt": alt, "alt_sequence_status": "available" if alt else "unavailable", "strand": "+"}


# The verified graph-to-lift binding (graph_panel/reads.py _lifted_paths): the lifted dataset reads mat_c as its source
# contig c_MAT and pat_c as c_PAT (Codex audit 63 D-2: bases only through it).
BOUND = {("lifted", "g1"): {"mat_c": "c_MAT", "pat_c": "c_PAT"}}


def _records(graph_inserted="TTT", pat_src=200):
    from services.variant_identity import from_graph_feature, from_lift_difference
    out = []
    for label, hap, s in (("MAT", "S#2", 100), ("PAT", "S#1", pat_src)):
        item = _lift_item(label, hap, s)
        out.append(dict(from_lift_difference(item, "chrT", "lifted", "lk"), item=item))
    g = from_graph_feature(_small_feature({}), "chrT")
    g["alias"] = dict(g["alias"], registration_id="g1")
    if graph_inserted:
        g.update(inserted=graph_inserted, carriage=[{"binding": "mat_c", "hap": "S#2", "interior": [100, 103], "reverse": False},
                                                    {"binding": "pat_c", "hap": "S#1", "interior": [200, 203], "reverse": False}])
    out.append(g)
    return out


def test_lift_differences_take_the_graph_bases_through_the_binding_one_row():
    from services.variant_identity import group_variants
    recs = _records()
    vf.bases_from_graph(recs, BOUND)
    groups = group_variants(recs, None)
    assert [g["variantKey"] for g in groups] == ["chrT|ins|7000|3|+TTT"]
    assert sorted(r.get("hap") or r["source"] for r in groups[0]["records"]) == ["MAT", "PAT", "graph"]
    assert all(r["alias"].get("inserted_from") == "graph" for r in recs if r["source"] == "diff")


def test_graph_bases_need_the_bound_haplotype_span_else_the_difference_stays_its_own():
    from services.variant_identity import group_variants
    # PAT's source span is not the graph path's interior: not proven the same allele, PAT stays apart.
    recs = _records(pat_src=500)
    vf.bases_from_graph(recs, BOUND)
    keys = sorted(g["variantKey"] for g in group_variants(recs, None))
    assert keys == ["chrT|ins|7000|3|+TTT", "chrT|ins|7000|3|@lifted:PAT"]
    # The graph has no bases (no helper sequence): nothing is claimed, three rows as before.
    recs = _records(graph_inserted=None)
    vf.bases_from_graph(recs, BOUND)
    assert len(group_variants(recs, None)) == 3


def test_small_graph_insertions_read_their_bases_from_every_carrier_path():
    reg = _Reg()
    carrier = lambda a, rev=False: {"status": "carrier", "interior": [a, a + 3], "reverse": rev, "bp": 3}  # noqa: E731
    seqs = {("mat_c", 100): "TTT", ("pat_c", 200): "aaa", ("pat_c", 300): "TTT", ("pat_c", 400): "TTG"}
    calls = []

    async def fetch(reg_, binding, a, b):
        calls.append((binding, a, b))
        return seqs.get((binding, a))

    def run(feats):
        vf.clear_graph_bases_cache()
        asyncio.run(vf.with_graph_bases(reg, feats, fetch))
        return feats

    # Same bases on both paths (PAT read reverse: AAA -> TTT): the feature's bases and each path's carriage.
    [f] = run([_small_feature({"mat_c": carrier(100), "pat_c": carrier(200, rev=True)})])
    assert f["inserted"] == "TTT"
    assert f["carriage"] == [{"binding": "mat_c", "hap": "S#2", "contig": "c", "interior": [100, 103], "reverse": False},
                             {"binding": "pat_c", "hap": "S#1", "contig": "c", "interior": [200, 203], "reverse": True}]
    # The paths disagree, or one read fails: no bases.
    assert "inserted" not in run([_small_feature({"mat_c": carrier(100), "pat_c": carrier(400)})])[0]
    assert "inserted" not in run([_small_feature({"mat_c": carrier(100), "pat_c": carrier(999)})])[0]
    # SV-scale insertions are matched by geometry: never read.
    calls.clear()
    assert "inserted" not in run([_small_feature({"mat_c": carrier(100)}, bp=300)])[0] and not calls
    # A work budget per request (Codex audit 63 D-20): past GRAPH_BASES_MAX new features the rest wait for the next
    # request, and a feature already resolved keeps its bases however many are in view (panning never changes a key).
    many = [_small_feature({"mat_c": carrier(100)}, fid=f"ins:t:{i}:x", hi=7_000 + i) for i in range(vf.GRAPH_BASES_MAX + 1)]
    calls.clear()
    first = run(many)
    assert len(calls) == vf.GRAPH_BASES_MAX and sum("inserted" in f for f in first) == vf.GRAPH_BASES_MAX
    again = [dict(f, **{}) for f in many]
    for f in again:
        f.pop("inserted", None)
    calls.clear()
    asyncio.run(vf.with_graph_bases(reg, again, fetch))
    assert all("inserted" in f for f in again) and len(calls) == 1


def test_d20_a_transient_graph_sequence_failure_is_tried_again():
    """Codex audit 63 D-20: a failed fetch cached (None, []) for good; the next request returned unknown bases with no
    fetch. A disagreement between paths is settled and stays remembered."""
    reg = _Reg()
    carrier = lambda a: {"status": "carrier", "interior": [a, a + 3], "reverse": False, "bp": 3}  # noqa: E731
    state = {"fail": True, "n": 0}

    async def fetch(reg_, binding, a, b):
        state["n"] += 1
        if state["fail"]:
            raise RuntimeError("helper busy")
        return "TTT"
    vf.clear_graph_bases_cache()
    f = _small_feature({"mat_c": carrier(100)})
    asyncio.run(vf.with_graph_bases(reg, [f], fetch))
    assert "inserted" not in f
    state["fail"] = False
    f = _small_feature({"mat_c": carrier(100)})
    asyncio.run(vf.with_graph_bases(reg, [f], fetch))
    assert f["inserted"] == "TTT" and state["n"] == 2
    asyncio.run(vf.with_graph_bases(reg, [_small_feature({"mat_c": carrier(100)})], fetch))
    assert state["n"] == 2          # a settled answer is remembered


def test_hg002_the_homozygous_3_bp_insertion_is_one_row_with_its_bases(tmp_path_factory, monkeypatch):
    """The real case (skipped without the e2e environment): at 128,675,077 the MAT and PAT lift differences (no ALT
    bases) and the graph bubble (TTT on both haplotype paths) are one Find row, chr3|ins|128675077|3|+TTT."""
    env = vb.hg002_env()
    if env is None:
        pytest.skip("Set FIBERBROWSER_TEST_GRAPH_HELPER, _GRAPH_HPRC_PACKAGE, _LIFT_BAM, _LIFT_MAP and _LIFT_NATIVE")
    from services.graph_panel import analysis, service
    monkeypatch.setenv("FIBERBROWSER_GRAPH_HELPER", env["helper"])
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    service.reset_for_tests()
    analysis.clear_caches()
    vf.clear_graph_bases_cache()
    import plugins
    monkeypatch.setattr(plugins, "_context", plugins._context)
    st = vb.hg002_state(env)

    async def go():
        try:
            await vb.hg002_registration(env["hprc"])
            return await vf.find(st, {"chrom": "chr3", "start": 128_674_868, "end": 128_677_868, "kinds": ["insertions"]})
        finally:
            await service.shutdown()
    out = asyncio.run(go())
    analysis.clear_caches()
    rows = [r for r in out["rows"] if r["start"] == 128_675_077 and r["length"] == 3]
    assert [(r["variantKey"], r["seen_as"]) for r in rows] == [("chr3|ins|128675077|3|+TTT", ["diff", "graph"])]
    assert sorted(a.get("hap") or a["source"] for a in rows[0]["aliases"]) == ["MAT", "PAT", "graph"]


def test_d26_the_insertion_call_and_graph_bases_constants_are_parameters_with_todays_defaults():
    """Audit 63 D-26: the insertion consensus fraction, the unknown-read-bases rule and the graph bases budget were
    constants; each is a request parameter now (today's defaults), part of the scan's identity when not the default."""
    from services import snp_scan
    p = ve.scan_params({})
    assert p["inserted_min_fraction"] == snp_scan.INSERTED_MIN_FRACTION == 0.6
    assert p["unknown_read_bases"] == snp_scan.UNKNOWN_READ_BASES == "length"
    base = ve.scan_key("d", "chr1", 0, 10, p)
    assert ve.scan_key("d", "chr1", 0, 10, ve.scan_params({"inserted_min_fraction": 0.6})) == base
    assert ve.scan_key("d", "chr1", 0, 10, ve.scan_params({"inserted_min_fraction": 0.8})) != base
    assert ve.scan_key("d", "chr1", 0, 10, ve.scan_params({"unknown_read_bases": "other"})) != base
    with pytest.raises(ve.VariantsRequestError, match="unknown_read_bases"):
        ve.scan_params({"unknown_read_bases": "guess"})
    assert vf._parse({"chrom": "chr1", "start": 0, "end": 10})["graph_bases_max"] == vf.GRAPH_BASES_MAX == 200
    assert vf._parse({"chrom": "chr1", "start": 0, "end": 10, "graph_bases_max": 5})["graph_bases_max"] == 5
    with pytest.raises(vf.FindError, match="graph_bases_max"):
        vf._parse({"chrom": "chr1", "start": 0, "end": 10, "graph_bases_max": -1})
    # the call reads it
    called = {}
    pile = type("P", (), {})()
    orig = snp_scan.call_snps
    try:
        snp_scan.call_snps = lambda pile, **kw: called.update(kw) or {}
        ve._called({"pile": pile, "chemistry": None}, dict(ve.scan_params({"inserted_min_fraction": 0.9}), mode="basecall"))
    finally:
        snp_scan.call_snps = orig
    assert called["inserted_min_fraction"] == 0.9


def test_d26_python_sends_the_parameters():
    from test_variants_parity import Recorder2
    c = Recorder2()
    c.scan_snps("ins", ("chrT", 0, 100), inserted_min_fraction=0.8, unknown_read_bases="other", as_dataframe=False)
    body = [b for m, p, b in c.calls if m == "POST" and p.startswith("/api/variants/snps")] or \
        [b for p, b in getattr(c, "posts", [])]
    assert body and body[-1]["inserted_min_fraction"] == 0.8 and body[-1]["unknown_read_bases"] == "other"


def test_g4_10_a_replacements_fallback_count_reads_its_replaced_span(client, two_native, monkeypatch):
    """Codex audit 63 G4 #10: an insertion-classified replacement (its cluster's end past its ref) was counted in a
    dataset without its cluster as a bare insertion at ref (the record is zero-width; the alias holds the span)."""
    a, b = two_native
    from services import variants_endpoint
    real = variants_endpoint.svs_payload

    def replacement_in_a(state, body, cancelled=None):
        out = real(state, body, cancelled)
        if body["dataset_id"] != a:
            return dict(out, clusters=[])
        return dict(out, clusters=[dict(c, end=c["ref"] + 20, ref_len=20, alt_len=c["len"]) if c["t"] == "I" else c
                                   for c in out["clusters"]])
    monkeypatch.setattr(variants_endpoint, "svs_payload", replacement_in_a)
    out = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a, b])
    ins = next(r for r in out["rows"] if r["kind"] == "ins")
    spec = ins["cells"][b]["sv"]["spec"]
    assert spec["t"] == "I" and spec["ref_end"] == spec["ref"] + 20


def test_g5_1_fallback_counts_read_the_displayed_cohort(client, two_native, monkeypatch):
    """Codex audit 63 G5 #1: B (empty Keep only, no cluster of its own) was counted without its subset: 3 of 4."""
    a, b = two_native
    from services import variants_endpoint
    real = variants_endpoint.svs_payload

    def only_in_a(state, body, cancelled=None):
        out = real(state, body, cancelled)
        return out if body["dataset_id"] == a else dict(out, clusters=[])
    monkeypatch.setattr(variants_endpoint, "svs_payload", only_in_a)
    every = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a, b])
    cell = next(r for r in every["rows"] if r["kind"] == "ins")["cells"][b]["sv"]
    assert cell["n"] > 0
    empty = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a, b], read_ids={b: []})
    cell = next(r for r in empty["rows"] if r["kind"] == "ins")["cells"][b]["sv"]
    assert cell.get("n", 0) == 0 and cell.get("carriers", 0) == 0, cell
    from services import variant_carriers as vc
    vc._CACHE.clear()
    names = [r["id"] for r in vc.carriers_sync(__import__("server").state, dict(source="native", dataset_id=b, chrom=CHROM,
                start=VIEW[0], end=VIEW[1], **cell_spec(every, b)))["reads"]]
    hidden = _find(client, chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a, b], hidden_reads={b: names})
    cell = next(r for r in hidden["rows"] if r["kind"] == "ins")["cells"][b]["sv"]
    assert cell.get("n", 0) == 0, cell


def cell_spec(out, ds):
    spec = next(r for r in out["rows"] if r["kind"] == "ins")["cells"][ds]["sv"]["spec"]
    return {k: v for k, v in spec.items()}


def test_g5_14_find_judges_spanning_on_each_datasets_displayed_view(client, two_native):
    """Codex audit 63 G5 #14: Inspect's padded Find lookup was judged as a displayed view under Spanning reads only."""
    a, _b = two_native
    from services import variant_carriers as vc

    def find(views=None, spanning=False):
        vc._CACHE.clear()
        body = dict(chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a], **({"views": views} if views is not None else {}))
        r = client.post("/api/variants/find" + ("?spanning=true" if spanning else ""), json=body)
        assert r.status_code == 200, r.text
        return [(x["kind"], x["start"], x["cells"][a].get("sv", {}).get("n")) for x in r.json()["rows"]]
    plain = find()
    assert plain
    # a search window with no displayed view: never judged
    assert find(views={a: None}, spanning=True) == plain
    # a displayed view no molecule spans: nothing is read
    assert find(views={a: [max(0, VIEW[0] - 10_000_000), VIEW[1] + 10_000_000]}, spanning=True) == []
    bad = client.post("/api/variants/find", json=dict(chrom=CHROM, start=VIEW[0], end=VIEW[1], datasets=[a], views={a: "x"}))
    assert bad.status_code in (400, 422)


def test_g5_21_one_graph_bases_budget_for_every_target_of_a_request():
    """Codex audit 63 G5 #21: the budget reset per target, so two targets with a budget of five fetched up to ten."""
    reg = _Reg()
    carrier = lambda a: {"status": "carrier", "interior": [a, a + 3], "reverse": False, "bp": 3}  # noqa: E731
    calls = []

    async def fetch(reg_, binding, a, b):
        calls.append((binding, a, b))
        return "TTT"
    vf.clear_graph_bases_cache()
    shared = {"left": 5}
    for target in ("t1", "t2"):
        feats = [_small_feature({"mat_c": carrier(100)}, fid=f"ins:{target}:{i}:x", hi=7_000 + i) for i in range(5)]
        asyncio.run(vf.with_graph_bases(reg, feats, fetch, budget=shared))
    assert len(calls) == 5 and shared["left"] == 0
    import inspect
    src = inspect.getsource(vf)
    assert "await with_graph_bases(reg, feats, budget=bases_budget)" in src
