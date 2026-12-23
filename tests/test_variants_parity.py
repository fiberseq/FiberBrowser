"""Variants (3.2.1), part 1: the BrowserClient methods over the Variants panel's existing endpoints. The drift table
between the browser's actions and the client's methods, the request each method sends (a Recorder client, no
server), the defaults shared with the panel, the refusals, and a live check against a headless server that the
numbers equal what the endpoints return to the browser."""
from __future__ import annotations

import inspect
import json
import re
from pathlib import Path

import pytest

from browser_client import BrowserClient

ROOT = Path(__file__).resolve().parents[1]
FRONT = ROOT / "browser" / "frontend" / "src"
SECTION_START = "# ---------- Variants (3.2.1) ----------"
SECTION_END = "# ---------- end of the variants (3.2.1) section ----------"

# Browser action (Variants panel, Inspect, the one selection) -> BrowserClient method. A public method of the
# section without a row fails below; so does a row without a method.
VARIANTS_PARITY = {
    "scan_snps": "Find › SNP scan (Scan, Filters ▸: MAF, Depth, strands, Base Q, MapQ, Data; Show; Show failing): POST /api/variants/snps",
    "insertion_lens": "Inspect › Reads (the insertion lens: flank, anchor, reverse, evidence boxes): GET /api/insertions/lens | POST /api/differences/inspect + /api/differences/lens",
    "identify_insertion": "Inspect › Sequence (Identify: Run, RepeatMasker naming, Search Dfam online… with its confirm; Inspect › Graph › Identify this allele: a graph-bubble ref with seq=, refused without it): POST /api/insertions/identify + jobs, /api/insertions/identify/dfam",
    "variant_linkage": "Inspect › Evidence › Linkage (the SV row's SNP linkage): POST /api/variants/sv_linkage",
    "open_alt_allele": "Inspect › Reads › Open as a panel (insert expanded, Preview): POST /api/alt_allele/open; refused with previews off",
    "select_variants": "Find row ticks (the one selection): select_classes with sv / var-snp / var-diff / graph-bubble refs",
    "lens_figure": "refused: the lens is drawn by the browser (its Save PNG raster export)",
    # part 2 (V7b)
    "set_variants_tab": "the panel's tabs, Inspect's views, Find's kind chips, the focus and the shared policy: /api/jupyter/settings variants {op: place}",
    "get_variants_state": "the panel's state as the browser reports it (settings variants_state)",
    "find_variants": "Find's pooled table: POST /api/variants/find (after the pool's SNP scans, as Auto scan)",
    "inspect_variant": "Inspect's variant card: POST /api/variants/find around it, then /api/variants/carriers per alias",
    "carrier_status": "any variant's carriers: POST /api/variants/carriers (graph insertion ids: /api/graph/carriers as in 3.2)",
    "genotype_groups": "Genotype's table: POST /api/variants/genotype",
    "group_by_genotype": "Genotype › Group in this panel (every old Group button): the engine's reply applied by the browser",
    "split_by_genotype": "Genotype › Split into panels… (top 4, asks above 8, at most 16): the pooled split",
    "genotype_op_status": "Group / Split's acknowledgement (variants_state.ops, by op_id)",
    "quantify_variant": "Compare (V6): the docked carriers-vs-non-carriers card for a native SV / lift difference: POST /api/variants/quantify (quantify_window bounds={'variant': ...}); graph deletions / replacements refused",
}

LENS = {"success": True, "chrom": "chrT", "cluster": {"ref": 15000, "len": 2000, "confirmed": 2, "putative": 1},
        "consensus": {"seq": "ACGT" * 10, "length": 40, "method_label": "POA"},
        "carriers": [{"id": "c1", "evidence_level": "confirmed"}, {"id": "c2", "evidence_level": "putative"},
                     {"id": "c3", "evidence_level": "conflicting"}, {"id": "c4", "evidence_level": "ambiguous"},
                     {"id": "c5"}],
        "reference": [{"id": "r1"}]}
SCAN = {"scan_key": "k1", "dataset_id": "ds", "region": {"chrom": "chrSNP", "start": 7000, "end": 11000},
        "n_reads": 35, "median_depth": 34, "mode": "basecall", "cached": False,
        "snps": [{"id": "8000:A>G", "pos": 8000, "kind": "snv", "alleles": ["A", "G"], "alt": "G", "length": 1,
                  "maf": 0.48, "depth": 35, "passes": True},
                 {"id": "8500:+3", "pos": 8500, "kind": "ins", "alleles": ["-", "AAA"], "alt": "AAA", "length": 3,
                  "maf": 0.2, "depth": 30, "passes": True},
                 {"id": "9000:C>T", "pos": 9000, "kind": "snv", "alleles": ["C", "T"], "alt": "T", "length": 1,
                  "maf": 0.05, "depth": 32, "passes": False}]}


class Recorder(BrowserClient):
    def __init__(self, previews=True, jobs=None):
        self.url = "http://test"
        self.calls = []
        self.previews = previews
        self.jobs = list(jobs or [])

    def _get(self, endpoint, params=None):
        self.calls.append(("GET", endpoint, params or {}))
        if endpoint == "/api/preferences/analysis":
            return {"show_preview_features": self.previews} if self.previews is not None else {}
        return {}

    def _post(self, endpoint, data=None, params=None):
        self.calls.append(("POST", endpoint, data or {}))
        return {"success": True}

    def _variants_get(self, path, params):
        self.calls.append(("GET", path, dict(params)))
        if path == "/api/insertions/lens":
            return json.loads(json.dumps(LENS))
        if path.startswith("/api/insertions/identify/jobs/"):
            return self.jobs.pop(0) if self.jobs else {"success": True, "status": "done", "result": {"verdict": "te"}}
        return {}

    def _variants_put(self, path, body):
        self.calls.append(("PUT", path, body))
        self.previews = body.get("show_preview_features", self.previews)
        return {}

    def _post_json_or_raise(self, path, body, timeout=1800):
        self.calls.append(("POST", path, body))
        p = path.partition("?")[0]
        if p == "/api/variants/snps":
            return json.loads(json.dumps(SCAN))
        if p == "/api/differences/inspect":
            return {"schema_version": "differences:v1", "targets": [], "evidence_policy": {}}
        if p == "/api/differences/lens":
            return json.loads(json.dumps(LENS))
        if p == "/api/insertions/identify":
            return {"success": True, "status": "running", "job_id": "j1"}
        if p == "/api/insertions/identify/dfam":
            return {"success": True, "job_id": "d1"}
        if p == "/api/alt_allele/open":
            return {"success": True, "dataset": {"id": "alt1"}, "built": True}
        if p == "/api/variants/sv_linkage":
            return {"sv": {"t": body["t"], "ref": body["ref"], "len": body["len"]}, "counts": {}, "tested": 1, "linked": 1,
                    "snps": [{"id": "8000:A>G", "pos": 8000, "alleles": ["A", "G"], "carriers": {}, "reference": {}, "diff": 0.9, "linked": True}]}
        return {}

    def get_region(self):
        return {"chrom": "chrSNP", "start": 7000, "end": 11000}

    def sent(self, method, path):
        return [c[2] for c in self.calls if c[0] == method and c[1].partition("?")[0] == path]

    def paths(self):
        return [(c[0], c[1]) for c in self.calls]


def test_every_variants_method_is_on_the_client_in_the_table_and_documented():
    doc = (ROOT / "docs" / "jupyter-api.md").read_text(encoding="utf-8")
    for name in VARIANTS_PARITY:
        assert callable(getattr(BrowserClient, name, None)), name
        assert f"`{name}(" in doc, name
    src = inspect.getsource(BrowserClient)
    assert src.count(SECTION_START) == 1 and src.count(SECTION_END) == 1
    section = src.split(SECTION_START, 1)[1].split(SECTION_END, 1)[0]
    added = set(re.findall(r"\n    def ([a-z][a-z0-9_]*)\(", section))
    assert added == set(VARIANTS_PARITY), (sorted(added - set(VARIANTS_PARITY)), sorted(set(VARIANTS_PARITY) - added))
    assert "### Variants (3.2.1)" in doc


# ---------- defaults shared with the panel and the server ----------

def test_snp_defaults_are_the_tabs_and_the_servers():
    ts = (FRONT / "features/variants/api.ts").read_text(encoding="utf-8")
    block = ts.split("export const DEFAULT_SNP_PARAMS: SnpParams = {", 1)[1].split("}", 1)[0]
    pairs = dict(re.findall(r"(\w+): ('[^']*'|[\d.]+|true|false)", block))
    tab = {k: (v.strip("'") if v.startswith("'") else v == "true" if v in ("true", "false") else float(v)) for k, v in pairs.items()}
    assert tab == {k: (float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else v)
                   for k, v in BrowserClient.VARIANT_SNP_DEFAULTS.items()}
    from services.variants_endpoint import scan_params
    server = scan_params({})
    assert {k: server[k] for k in BrowserClient.VARIANT_SNP_DEFAULTS} == BrowserClient.VARIANT_SNP_DEFAULTS
    sig = inspect.signature(BrowserClient.scan_snps).parameters
    assert {k: sig[k].default for k in BrowserClient.VARIANT_SNP_DEFAULTS} == BrowserClient.VARIANT_SNP_DEFAULTS
    link = inspect.signature(BrowserClient.variant_linkage).parameters
    assert {k: link[k].default for k in BrowserClient.VARIANT_SNP_DEFAULTS} == BrowserClient.VARIANT_SNP_DEFAULTS
    # The tab hides calls failing a filter by default (variantsState passingOnly defaults to true).
    state = (FRONT / "features/variants/variantsState.ts").read_text(encoding="utf-8")
    assert "passingOnly: typeof s.passingOnly === 'boolean' ? s.passingOnly : true" in state
    assert sig["passing_only"].default is True


def test_lens_defaults_are_the_lenss_and_the_servers():
    model = (FRONT / "features/insertion/insertionLensModel.ts").read_text(encoding="utf-8")
    assert "flank: previous?.flank ?? 1000" in model and "anchor: previous?.anchor ?? 'consensus'" in model
    assert "lenMin: Math.max(1, Math.floor(cluster.len * 0.8))" in model and "lenMax: Math.ceil(cluster.len * 1.2)" in model
    anchors = re.search(r"export type LensAnchor = ([^;]+);", model).group(1)
    assert set(re.findall(r"'(\w+)'", anchors)) == set(BrowserClient.LENS_ANCHORS)
    from services import insertion_lens as il
    assert (il.DEFAULT_FLANK, il.DEFAULT_TOLERANCE, il.DEFAULT_MIN_LEN) == (
        BrowserClient.LENS_DEFAULT_FLANK, BrowserClient.LENS_DEFAULT_TOLERANCE, BrowserClient.LENS_DEFAULT_MIN_LEN)
    # The lifted workspace opens with no flank, anchored left (MoleculeCalls "Open detailed workspace").
    calls = (FRONT / "features/differences/MoleculeCalls.tsx").read_text(encoding="utf-8")
    assert "flank:0,anchor:'left'" in calls
    # The evidence boxes' defaults: putative in, conflicting and ambiguous out (as the server's lens / linkage).
    sig = inspect.signature(BrowserClient.insertion_lens).parameters
    assert (sig["include_putative"].default, sig["include_conflicting"].default, sig["include_ambiguous"].default) == (True, False, False)


def test_omitted_conflict_options_are_the_browsers_defaults():
    ts = (FRONT / "utils/svConflicts.ts").read_text(encoding="utf-8")
    block = ts.split("export const DEFAULT_SV_CONFLICT_OPTIONS: SvConflictOptions = {", 1)[1].split("}", 1)[0]
    pairs = {k: (v == "true" if v in ("true", "false") else float(v.replace("_", "")))
             for k, v in re.findall(r"(\w+): (true|false|[\d_.]+)", block)}
    from services.sv_conflicts import DEFAULT_CONFLICT_OPTIONS
    assert pairs == {k: (v if isinstance(v, bool) else float(v)) for k, v in DEFAULT_CONFLICT_OPTIONS.items()}


def test_identify_sends_rmsk_on_as_the_tab_does_and_the_server_default_is_off():
    tab = (FRONT / "features/insertion/IdentifyTab.tsx").read_text(encoding="utf-8")
    assert "return window.localStorage.getItem(RMSK_PREF) !== '0'; } catch { return true; }" in tab
    assert inspect.signature(BrowserClient.identify_insertion).parameters["rmsk"].default is True
    from routers.insertions import IdentifyRequest
    assert IdentifyRequest(seq="A").rmsk is False      # why the client always sends it


# ---------- request mapping ----------

def test_scan_snps_sends_the_tabs_body_and_filters_as_the_table_shows():
    c = Recorder()
    df = c.scan_snps("ds", "chrSNP:7,000-11,000")
    body = c.sent("POST", "/api/variants/snps")[-1]
    # features/variants/api.ts body(): dataset, region, the params, the duplicate / QC-fail toggles.
    assert body == {"dataset_id": "ds", "chrom": "chrSNP", "start": 7000, "end": 11000, "min_maf": 0.1, "min_depth": 20,
                    "both_strands": True, "min_bq": 20, "min_mapq": 0, "mode": "auto",
                    "include_duplicates": False, "include_qcfail": False}
    assert list(df.columns) == list(BrowserClient.VARIANT_SNP_COLUMNS)
    assert list(df["id"]) == ["8000:A>G", "8500:+3"]               # the failing call hidden, as the tab hides it
    assert set(df["scan_key"]) == {"k1"} and set(df["chrom"]) == {"chrSNP"} and set(df["dataset_id"]) == {"ds"}
    assert df.attrs["scan"]["n_reads"] == 35 and "snps" not in df.attrs["scan"]
    assert list(c.scan_snps("ds", ("chrSNP", 7000, 11000), passing_only=False)["id"]) == ["8000:A>G", "8500:+3", "9000:C>T"]
    assert list(c.scan_snps("ds", kind="indel")["id"]) == ["8500:+3"]
    assert list(c.scan_snps("ds", kind="snv", passing_only=False)["id"]) == ["8000:A>G", "9000:C>T"]
    assert c.sent("POST", "/api/variants/snps")[-1]["start"] == 7000          # None: the browser's view
    raw = c.scan_snps("ds", "chrSNP:7000-11000", as_dataframe=False)
    assert [s["id"] for s in raw["snps"]] == ["8000:A>G", "8500:+3"] and raw["scan_key"] == "k1"


def test_scan_snps_params_read_policy_read_ids_and_genome():
    c = Recorder()
    c.set_read_policy(include_duplicates=True, hide_uncalled=False)
    c.scan_snps("ds", "chrSNP:7000-11000", min_maf=0.2, min_depth=10, both_strands=False, min_bq=7, min_mapq=20,
                mode="daf", read_ids=["a", "b"], genome="asm1")
    path = [x[1] for x in c.calls if x[1].startswith("/api/variants/snps")][-1]
    body = c.sent("POST", "/api/variants/snps")[-1]
    # One read snapshot on the URL, as the browser's signalFilterUrl sends it (audit 63 D-8); the body's duplicate
    # option from the same snapshot.
    # (hide_uncalled=False is the browser's "All reads, including uncalled": Min footprints -1 with it, Codex m2 #1)
    assert _query_of(path) == {"include_duplicates": "true", "min_footprints": "-1", "hide_uncalled": "false", "panel_genome": "asm1"}
    assert body["read_ids"] == ["a", "b"] and body["include_duplicates"] is True and "hide_uncalled" not in body
    assert (body["min_maf"], body["min_depth"], body["both_strands"], body["min_bq"], body["min_mapq"], body["mode"]) == (0.2, 10, False, 7, 20, "daf")
    with pytest.raises(ValueError, match="kind"):
        c.scan_snps("ds", "chrSNP:1-2", kind="sv")
    with pytest.raises(ValueError, match="mode"):
        c.scan_snps("ds", "chrSNP:1-2", mode="fast")


def test_an_empty_scan_still_has_its_columns():
    class Empty(Recorder):
        def _post_json_or_raise(self, path, body, timeout=1800):
            return {**SCAN, "snps": []}
    df = Empty().scan_snps("ds", "chrSNP:1-100")
    assert df.empty and list(df.columns) == list(BrowserClient.VARIANT_SNP_COLUMNS)


def test_insertion_lens_at_a_position_and_on_an_sv_cluster_sends_the_lens_query():
    c = Recorder()
    out = c.insertion_lens({"chrom": "chrT", "pos": 15000, "dataset": "ins"})
    q = c.sent("GET", "/api/insertions/lens")[-1]
    assert q == {"chrom": "chrT", "pos": 15000, "dataset_id": "ins", "tolerance": 50, "len_min": 50, "flank": 1000,
                 "include_duplicates": "false", "include_qcfail": "false"}
    # The evidence boxes: confirmed + putative drawn (and carriers without a level), conflicting / ambiguous not.
    assert [r["id"] for r in out["carriers"]] == ["c1", "c2", "c5"] and out["hidden_by_policy"] == 2
    assert out["view"] == {"flank": 1000, "anchor": "consensus", "effective_anchor": "consensus", "reversed": False,
                           "policy": {"include_putative": True, "include_conflicting": False, "include_ambiguous": False},
                           "dataset": "ins", "lifted": False}
    assert out["cluster"] == LENS["cluster"] and out["reference"] == LENS["reference"]
    # An SV row FeatureRef: the cluster as targetForCluster opens it (ref, length, len 0.8x-1.2x).
    c.insertion_lens({"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT"},
                     flank=2000, anchor="left", reverse=True, include_conflicting=True, include_putative=False)
    q = c.sent("GET", "/api/insertions/lens")[-1]
    assert (q["pos"], q["ref"], q["length"], q["len_min"], q["len_max"], q["tolerance"], q["flank"]) == (15000, 15000, 2000, 1600, 2400, 50, 2000)
    out = c.insertion_lens({"chrom": "chrT", "pos": 15000, "len": 2000, "dataset": "ins"}, include_putative=False,
                           include_conflicting=True, include_ambiguous=True, max_carriers=5, include_sequences=True,
                           consensus=False, genome="asm", conflict_options={"enabled": False})
    q = c.sent("GET", "/api/insertions/lens")[-1]
    assert [r["id"] for r in out["carriers"]] == ["c1", "c3", "c4", "c5"]
    assert q["max_carriers"] == 5 and q["include_sequences"] == "true" and q["consensus"] == "false"
    assert q["panel_genome"] == "asm" and json.loads(q["conflict_options"]) == {"enabled": False}


def test_lens_anchor_falls_back_to_stretch_without_a_consensus_and_bad_input_is_refused():
    class NoConsensus(Recorder):
        def _variants_get(self, path, params):
            self.calls.append(("GET", path, dict(params)))
            return {**LENS, "consensus": None}
    assert NoConsensus().insertion_lens({"chrom": "chrT", "pos": 1, "dataset": "d"})["view"]["effective_anchor"] == "stretch"
    c = Recorder()
    with pytest.raises(ValueError, match="anchor"):
        c.insertion_lens({"chrom": "chrT", "pos": 1, "dataset": "d"}, anchor="middle")
    with pytest.raises(ValueError, match="deletion"):
        c.insertion_lens({"kind": "sv", "source": "d", "id": "D:100:1500", "chrom": "chrSV"})
    with pytest.raises(ValueError, match="flank"):
        c.insertion_lens({"chrom": "chrT", "pos": 1, "dataset": "d"}, flank=9000)
    with pytest.raises(NotImplementedError, match="computed by the browser"):
        c.insertion_lens({"chrom": "chrT", "pos": 1, "dataset": "d"}, footprint_groups="nucleosome")
    with pytest.raises(ValueError, match="dataset"):
        c.insertion_lens({"chrom": "chrT", "pos": 1})
    with pytest.raises(ValueError, match="insertions"):
        c.insertion_lens({"set_id": "browser:snp:d:k", "hit_id": "snp:d:chrT:1:A>G", "chrom": "chrT", "start": 1})
    assert not c.sent("GET", "/api/insertions/lens")


def test_a_lifted_difference_opens_as_the_detailed_workspace():
    c = Recorder()
    ref = {"kind": "var-diff", "source": "browser:diff:lift1", "id": "d7", "chrom": "chr3", "start": 5000, "end": 5000,
           "alt_bp": 310}
    out = c.insertion_lens(ref, min_mapq=5)
    target = {"target_id": "d7", "revision": 1, "target_type": "geometry", "chrom": "chr3", "ref_start": 5000,
              "ref_end": 5000, "alt_bp": 310}
    inspect_body = c.sent("POST", "/api/differences/inspect")[-1]
    assert inspect_body == {"dataset_id": "lift1", "chrom": "chr3", "start": 4000, "end": 6000, "target": target,
                            "analysis_scope": "lifted_only", "include_qcfail": False, "include_duplicates": False,
                            "include_putative": True, "include_conflicting": False, "include_ambiguous": False,
                            "policy": {"min_mapq": 5}}
    lens_body = c.sent("POST", "/api/differences/lens")[-1]
    assert lens_body["frozen_calls"]["schema_version"] == "differences:v1" and lens_body["flank"] == 0
    assert lens_body["target"] == target and lens_body["consensus"] is True
    assert out["view"]["anchor"] == "left" and out["view"]["flank"] == 0 and out["view"]["lifted"] is True
    # The hub hit of a lifted Difference (its detail carries alt_bp) is the same ref.
    c.insertion_lens({"set_id": "browser:diff:lift1", "hit_id": "d7", "chrom": "chr3", "start": 5000, "end": 5000,
                      "detail": {"alt_bp": 310}}, flank=500)
    assert c.sent("POST", "/api/differences/lens")[-1]["target"] == target
    assert c.sent("POST", "/api/differences/lens")[-1]["flank"] == 500

    class Refused(Recorder):
        def _post_json_or_raise(self, path, body, timeout=1800):
            return {"status": "unsupported", "reason": "topology"}
    with pytest.raises(RuntimeError, match="unsupported: topology"):
        Refused().insertion_lens(ref)


def test_dfam_without_confirm_is_refused_before_any_request():
    c = Recorder()
    with pytest.raises(PermissionError, match="dfam.org") as exc:
        c.identify_insertion({"chrom": "chrT", "pos": 15000, "dataset": "ins"}, dfam=True)
    assert "confirm=True" in str(exc.value)
    with pytest.raises(PermissionError):
        c.identify_insertion(seq="ACGT", dfam=True, confirm="yes")
    assert c.calls == []


def test_identify_runs_on_the_lens_consensus_and_polls_its_job():
    c = Recorder(jobs=[{"success": True, "status": "running", "progress": 0.5},
                       {"success": True, "status": "done", "result": {"verdict": "te"}}])
    out = c.identify_insertion({"chrom": "chrT", "pos": 15000, "dataset": "ins"}, poll=0.01)
    body = c.sent("POST", "/api/insertions/identify")[-1]
    # identifyStore.startIdentify: seq, chrom, ref, length, rmsk, library_id, force (engine left to the server).
    assert body == {"seq": LENS["consensus"]["seq"], "chrom": "chrT", "ref": 15000, "length": 2000, "rmsk": True,
                    "library_id": None, "force": False}
    assert out == {"seq": LENS["consensus"]["seq"], "job_id": "j1", "cached": False, "status": "done", "result": {"verdict": "te"}}
    assert len([p for p in c.paths() if p[1] == "/api/insertions/identify/jobs/j1"]) == 2
    c = Recorder()
    out = c.identify_insertion(seq="acgt", rmsk=False, wait=False, engine="minimap2", genome="asm")
    body = c.sent("POST", "/api/insertions/identify")[-1]
    assert body["rmsk"] is False and body["engine"] == "minimap2" and body["chrom"] is None
    assert [x[1] for x in c.calls if x[1].startswith("/api/insertions/identify")][0] == "/api/insertions/identify?panel_genome=asm"
    assert out["status"] == "running" and out["job_id"] == "j1" and out["result"] is None
    # The server restarted: the job is gone (missing), reported, not hidden.
    c = Recorder(jobs=[{"success": False, "status": "missing", "error": "No such job"}])
    out = c.identify_insertion(seq="ACGT", poll=0.01)
    assert out["status"] == "missing" and out["error"] == "No such job"


def test_identify_a_graph_allele_takes_its_bases_or_refuses():
    """Inspect › Graph › Identify this allele (V4) sends the allele's bases with its target position; the length is
    the bases' (alleleIdentify.ts alleleLens). Without the bases a graph ref is refused before any request: the lens
    consensus of a dataset's reads is not the graph allele."""
    bubble = {"kind": "graph-bubble", "source": "browser:graph:reg1", "id": "b12", "chrom": "chr3", "start": 128_676_366,
              "end": 128_676_366}
    c = Recorder()
    with pytest.raises(ValueError, match="graph allele") as exc:
        c.identify_insertion(bubble)
    assert "seq=" in str(exc.value)
    assert c.calls == []
    c = Recorder(jobs=[{"success": True, "status": "done", "result": {"verdict": "te"}}])
    out = c.identify_insertion(bubble, seq="ACGTACGTAC", poll=0.01)
    assert c.sent("POST", "/api/insertions/identify")[-1] == {
        "seq": "ACGTACGTAC", "chrom": "chr3", "ref": 128_676_366, "length": 10, "rmsk": True, "library_id": None,
        "force": False}
    assert out["status"] == "done" and not c.sent("GET", "/api/insertions/lens")


def test_identify_with_dfam_confirmed_sends_the_opt_in_and_handles_failures():
    c = Recorder(jobs=[{"success": True, "status": "done", "result": {"verdict": "te"}},
                       {"success": True, "status": "done", "result": {"hits": [{"name": "AluY"}], "url": "u"}}])
    out = c.identify_insertion(seq="ACGT", dfam=True, confirm=True, organism="Homo sapiens", poll=0.01)
    assert c.sent("POST", "/api/insertions/identify/dfam")[-1] == {"seq": "ACGT", "opt_in": True, "organism": "Homo sapiens"}
    assert out["dfam"] == {"status": "done", "hits": [{"name": "AluY"}], "url": "u"}

    class NoTools(Recorder):
        def _post_json_or_raise(self, path, body, timeout=1800):
            return {"success": False, "error": "Install BLAST", "missing_tools": True}
    with pytest.raises(RuntimeError, match="Install BLAST"):
        NoTools().identify_insertion(seq="ACGT")

    class NoConsensus(Recorder):
        def _variants_get(self, path, params):
            return {**LENS, "consensus": None}
    with pytest.raises(RuntimeError, match="No consensus"):
        NoConsensus().identify_insertion({"chrom": "chrT", "pos": 1, "dataset": "d"})

    class Slow(Recorder):
        def _variants_get(self, path, params):
            return {"success": True, "status": "running"}
    with pytest.raises(TimeoutError, match="j1"):
        Slow().identify_insertion(seq="ACGT", timeout=0.05, poll=0.01)


def test_variant_linkage_sends_the_sv_tabs_body():
    c = Recorder()
    out = c.variant_linkage({"kind": "sv", "source": "ds", "id": "I:8200:400", "dataset_id": "ds", "chrom": "chrSNP"})
    body = c.sent("POST", "/api/variants/sv_linkage")[-1]
    # features/variants/api.ts svLinkage(): body(target, params, dup) + t, ref, len and the evidence policy; the view.
    assert body == {"dataset_id": "ds", "chrom": "chrSNP", "start": 7000, "end": 11000, "min_maf": 0.1, "min_depth": 20,
                    "both_strands": True, "min_bq": 20, "min_mapq": 0, "mode": "auto", "include_duplicates": False,
                    "include_qcfail": False, "t": "I", "ref": 8200, "len": 400, "include_conflicting": False,
                    "include_putative": True, "include_ambiguous": False}
    assert out["linked"] == 1
    # Off the view: the SV ± LINKAGE_WINDOW.
    c.variant_linkage({"chrom": "chr9", "pos": 50_000, "len": 1500, "t": "D", "dataset": "ds"}, include_ambiguous=True,
                      min_reads=4, conflict_options={"enabled": True})
    body = c.sent("POST", "/api/variants/sv_linkage")[-1]
    assert (body["chrom"], body["start"], body["end"], body["t"]) == ("chr9", 40_000, 61_500, "D")
    assert body["include_ambiguous"] is True and body["min_reads"] == 4 and body["conflict_options"] == {"enabled": True}
    df = c.variant_linkage({"chrom": "chrSNP", "pos": 8200, "len": 400, "dataset": "ds"}, region="chrSNP:7000-9000",
                           as_dataframe=True)
    assert list(df["id"]) == ["8000:A>G"] and df.attrs["linkage"]["tested"] == 1
    assert c.sent("POST", "/api/variants/sv_linkage")[-1]["end"] == 9000
    with pytest.raises(ValueError, match="length"):
        c.variant_linkage({"chrom": "chrSNP", "pos": 8200, "dataset": "ds"})
    with pytest.raises(ValueError, match="an SV"):
        c.variant_linkage({"set_id": "browser:snp:ds:k1", "hit_id": "snp:ds:chrSNP:8000:A>G", "chrom": "chrSNP", "start": 8000})


def test_alt_allele_is_refused_with_previews_off_and_opens_with_them_on():
    c = Recorder(previews=False)
    ins = {"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT"}
    with pytest.raises(RuntimeError, match="Preview feature") as exc:
        c.open_alt_allele(ins)
    assert "enable_preview=True" in str(exc.value) and not c.sent("POST", "/api/alt_allele/open")
    with pytest.raises(RuntimeError, match="Preview feature"):
        Recorder(previews=None).open_alt_allele(ins)          # never set: off, as the browser's default
    out = c.open_alt_allele(ins, enable_preview=True, include_reference=True, flank=800)
    assert c.sent("PUT", "/api/preferences/analysis") == [{"show_preview_features": True}]
    # features/altAllele/altAllelePanel.ts requestAltAllele: dataset, chrom, ref, length, pos, include_reference, flank.
    assert c.sent("POST", "/api/alt_allele/open")[-1] == {"dataset_id": "ins", "chrom": "chrT", "ref": 15000, "length": 2000,
                                                         "pos": 15000, "include_reference": True, "flank": 800,
                                                         "include_duplicates": False, "include_qcfail": False}
    assert out["dataset"] == {"id": "alt1"}
    c = Recorder()
    c.open_alt_allele({"chrom": "chrT", "pos": 15010, "dataset": "ins"})
    assert c.sent("POST", "/api/alt_allele/open")[-1] == {"dataset_id": "ins", "chrom": "chrT", "pos": 15010,
                                                         "include_reference": False, "include_duplicates": False,
                                                         "include_qcfail": False}
    assert not c.sent("PUT", "/api/preferences/analysis")

    class Fails(Recorder):
        def _post_json_or_raise(self, path, body, timeout=1800):
            return {"success": False, "error": "No carriers with inserted bases"}
    with pytest.raises(RuntimeError, match="No carriers"):
        Fails().open_alt_allele(ins)
    with pytest.raises(ValueError, match="insertions"):
        Recorder().open_alt_allele({"kind": "sv", "source": "d", "id": "D:1:1500", "chrom": "c"})


def test_select_variants_sends_variant_refs_through_select_classes():
    c = Recorder()
    scan = c.scan_snps("ds", "chrSNP:7000-11000")
    c.select_variants([
        {"chrom": "chrT", "pos": 15000, "len": 2000, "dataset": "ins"},                       # a simple SV
        {"kind": "sv", "source": "ins", "id": "D:100:1500", "datasetId": "ins", "chrom": "chrT"},  # a FeatureRef
        {"set_id": "browser:graph:g1:{}:t", "hit_id": "browser:graph:g1:{}:t:7", "chrom": "chr3", "start": 1, "end": 1},
        {"dataset": "lift1", "id": "d7", "chrom": "chr3", "ref_start": 5000, "ref_end": 5000, "alt_bp": 310},
        scan.iloc[0],                                                                          # a scan_snps() row
    ], mode="add")
    op = c.sent("POST", "/api/jupyter/settings")[-1]["feature_selection"]
    assert op["mode"] == "add"
    sv, feat, graph, diff, snp = op["refs"]
    assert sv == {"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT",
                  "start": 15000, "end": 15001, "label": "+2,000 bp"}            # svFeatureRef's id, start, end
    assert feat == {"kind": "sv", "source": "ins", "id": "D:100:1500", "dataset_id": "ins", "chrom": "chrT"}
    assert graph["set_id"].startswith("browser:graph:") and "kind" not in graph
    assert diff == {"set_id": "browser:diff:lift1", "hit_id": "d7", "type_id": "var.diff", "chrom": "chr3", "start": 5000, "end": 5000}
    # snpHubProvider: set browser:snp:<ds>:<scan_key>, hit snp:<ds>:<chrom>:<id>; sent as Find's rowRef makes it, a
    # complete var-snp FeatureRef with its hub hit and state spec (audit 63 D-25).
    assert {k: v for k, v in snp.items() if k != "hub_hit"} == {
        "kind": "var-snp", "source": "browser:snp:ds:k1", "id": "snp:ds:chrSNP:8000:A>G", "dataset_id": "ds",
        "chrom": "chrSNP", "start": 8000, "end": 8001, "label": "A/G @ 8001", "colour": "#e11d48"}
    assert snp["hub_hit"] == {"setId": "browser:snp:ds:k1", "hitId": "snp:ds:chrSNP:8000:A>G", "typeId": "var.snp",
                              "chrom": "chrSNP", "start": 8000, "end": 8001, "anchor": 8000, "hasStates": True,
                              "stateSpec": {"kind": "snp", "alleles": ["A", "G"], "variantKind": "snv", "length": 1,
                                            "alt": "G"}, "datasets": ["ds"], "label": "A/G @ 8001"}
    c.select_variants(scan)                                                    # a whole DataFrame
    assert [r["id"] for r in c.sent("POST", "/api/jupyter/settings")[-1]["feature_selection"]["refs"]] == \
        ["snp:ds:chrSNP:8000:A>G", "snp:ds:chrSNP:8500:+3"]
    assert c.sent("POST", "/api/jupyter/settings")[-1]["feature_selection"]["refs"][1]["end"] == 8500   # an insertion: zero width
    with pytest.raises(ValueError, match="Not a variant ref"):
        c.select_variants({"kind": "fp-class", "source": "run", "id": "3"})
    with pytest.raises(ValueError, match="length"):
        c.select_variants({"chrom": "chrT", "pos": 1, "dataset": "ins"})
    with pytest.raises(ValueError, match="scan_snps"):
        c.select_variants({"kind": "var-snp", "chrom": "chrT", "pos": 1})
    with pytest.raises(ValueError, match="mode"):
        c.select_variants([], mode="toggle")


def test_the_hub_selection_kinds_and_set_ids_are_the_providers():
    kinds = (FRONT / "features/hub/kinds.ts").read_text(encoding="utf-8")
    for type_id, kind in (("var.sv", "sv"), ("var.diff", "var-diff"), ("graph.bubble", "graph-bubble"), ("var.snp", "var-snp")):
        assert f"'{type_id}': '{kind}'" in kinds
    assert set(BrowserClient.VARIANT_REF_KINDS) == {"sv", "var-diff", "graph-bubble", "var-snp"}
    snp = (FRONT / "features/variants/snpHubProvider.ts").read_text(encoding="utf-8")
    assert "setId = `browser:snp:${ds}:${scan.scan_key}`" in snp and "hitId: `snp:${ds}:${chrom}:${n.id}`" in snp
    diff = (FRONT / "features/liveLift/hubProvider.ts").read_text(encoding="utf-8")
    assert "const setId = `browser:diff:${datasetId}`;" in diff and "hitId: d.id, setId" in diff
    sv = (FRONT / "features/variants/svFeatures.ts").read_text(encoding="utf-8")
    assert "kind: 'sv', source: datasetId, id: `${sv.t}:${sv.ref}:${sv.len}`, datasetId, chrom," in sv
    assert "start: sv.ref, end: sv.t === 'D' ? sv.ref + sv.len : sv.ref + 1," in sv


def test_the_lens_figure_is_refused_with_a_message_naming_the_raster_export():
    c = Recorder()
    with pytest.raises(NotImplementedError, match="drawn by the browser") as exc:
        c.lens_figure()
    assert "Save PNG" in str(exc.value) and "insertion_lens()" in str(exc.value)
    assert c.calls == []
    panel = (FRONT / "features/insertion/InsertionLensPanel.tsx").read_text(encoding="utf-8")
    assert "const savePng = () => {" in panel


# ---------- live: a headless server on the test ports ----------

@pytest.mark.slow
def test_scan_snps_and_insertion_lens_equal_the_endpoints_the_browser_calls(tmp_path):
    import pysam
    import requests
    import snp_fixtures as sf
    import insertion_fixtures as inf
    from port_list import free_test_port

    snp_bam = sf.write_snp_bam(tmp_path / "snp.bam")
    snp_fa = sf.write_snp_fasta(tmp_path / "snp.fa")
    ins = inf.make_insertion_bam(tmp_path / "ins")
    fasta = tmp_path / "both.fa"
    fasta.write_text(Path(snp_fa).read_text() + Path(ins["fasta"]).read_text())
    pysam.faidx(str(fasta))

    with BrowserClient.headless(bam=snp_bam, dataset=[f"{ins['bam']}:insertion"], fasta=str(fasta),
                                port=free_test_port(), timeout=120, quiet=True) as client:
        ids = {d.get("label") or d.get("id"): d["id"] for d in client.get_datasets()}
        snp_ds = next(i for label, i in ids.items() if "snp" in str(label).lower() or "snp" in str(i).lower())
        ins_ds = next(i for label, i in ids.items() if "insertion" in str(label).lower() or "insertion" in str(i).lower())
        session = client._http_session()

        # scan_snps == /api/variants/snps with the browser's body (features/variants/api.ts body()).
        df = client.scan_snps(snp_ds, f"{sf.CHROM}:{sf.VIEW[0]}-{sf.VIEW[1]}", passing_only=False)
        raw = session.post(f"{client.url}/api/variants/snps", json={
            "dataset_id": snp_ds, "chrom": sf.CHROM, "start": sf.VIEW[0], "end": sf.VIEW[1], "min_maf": 0.1,
            "min_depth": 20, "both_strands": True, "min_bq": 20, "min_mapq": 0, "mode": "auto",
            "include_duplicates": False, "include_qcfail": False}, timeout=120).json()
        assert [s["pos"] for s in raw["snps"]] == [sf.SNP1, sf.SNP2]          # the fixture's two SNPs
        assert df[["id", "pos", "maf", "depth", "minor", "passes"]].to_dict("records") == \
            [{k: s[k] for k in ("id", "pos", "maf", "depth", "minor", "passes")} for s in raw["snps"]]
        assert df.attrs["scan"]["n_reads"] == raw["n_reads"] == 35 and df.attrs["scan"]["scan_key"] == raw["scan_key"]
        shown = client.scan_snps(snp_ds, f"{sf.CHROM}:{sf.VIEW[0]}-{sf.VIEW[1]}")
        assert list(shown["id"]) == [s["id"] for s in raw["snps"] if s["passes"]]

        # insertion_lens == /api/insertions/lens with the lens's query (insertionLensModel.ts lensParams).
        lens = client.insertion_lens({"chrom": inf.CHROM, "pos": inf.SITE, "dataset": ins_ds})
        q = {"chrom": inf.CHROM, "pos": inf.SITE, "dataset_id": ins_ds, "tolerance": 50, "len_min": 50, "flank": 1000,
             "include_duplicates": "false", "include_qcfail": "false"}
        raw = session.get(f"{client.url}/api/insertions/lens", params=q, timeout=300).json()
        assert raw["success"] is True and raw["carriers"]
        drawn = [c for c in raw["carriers"] if not c.get("evidence_level") or c["evidence_level"] in ("confirmed", "putative")]
        assert [c["id"] for c in lens["carriers"]] == [c["id"] for c in drawn]
        assert [r["id"] for r in lens["reference"]] == [r["id"] for r in raw["reference"]]
        assert lens["cluster"] == raw["cluster"] and lens["consensus"]["seq"] == raw["consensus"]["seq"]
        assert lens["hidden_by_policy"] == len(raw["carriers"]) - len(drawn)
        assert abs(lens["cluster"]["ref"] - inf.SITE) <= 50 and abs(lens["cluster"]["alt_len"] - inf.TE_LEN) <= 0.05 * inf.TE_LEN

        # The same insertion as an SV row FeatureRef (cluster ref and length): the lens on that cluster.
        cl = lens["cluster"]
        by_ref = client.insertion_lens({"kind": "sv", "source": ins_ds, "id": f"I:{cl['ref']}:{cl['len']}",
                                        "dataset_id": ins_ds, "chrom": inf.CHROM})
        assert by_ref["cluster"]["ref"] == cl["ref"] and by_ref["cluster"]["len"] == cl["len"]
        assert len(by_ref["carriers"]) == len(lens["carriers"])


# ---------- Codex round 1 (cxb): the uncalled-read rule and the retired lens name ----------

def _query_of(path):
    from urllib.parse import parse_qs
    return {k: v[-1] for k, v in parse_qs(path.partition("?")[2]).items()}


def test_lens_and_alt_allele_forward_the_uncalled_read_rule_as_the_browser_does():
    """The browser sends ``hide_uncalled=false`` on every request while it shows uncalled reads (signalFilterUrl);
    the server reads it from the query (SignalFilterMiddleware). Python sends the client's rule the same way."""
    c = Recorder()
    c.set_read_policy(hide_uncalled=False)
    c.insertion_lens({"chrom": "chrT", "pos": 15000, "dataset": "ins"})
    assert c.sent("GET", "/api/insertions/lens")[-1]["hide_uncalled"] == "false"
    lifted = {"dataset": "lift1", "id": "d7", "chrom": "chr3", "ref_start": 5000, "ref_end": 5000, "alt_bp": 310}
    c.insertion_lens(lifted, genome="asm")
    posts = [p for m, p in c.paths() if m == "POST" and p.partition("?")[0] in ("/api/differences/inspect", "/api/differences/lens")]
    assert len(posts) == 2
    for p in posts:
        assert _query_of(p) == {"panel_genome": "asm", "min_footprints": "-1", "hide_uncalled": "false"}, p
    c.open_alt_allele({"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT"})
    alt = [p for m, p in c.paths() if m == "POST" and p.partition("?")[0] == "/api/alt_allele/open"][-1]
    assert _query_of(alt) == {"min_footprints": "-1", "hide_uncalled": "false"}
    # A per-call min_footprints-free default: the rule is not sent unless set (the server's default, hidden), as the
    # browser sends nothing while uncalled reads are hidden.
    d = Recorder()
    d.insertion_lens({"chrom": "chrT", "pos": 15000, "dataset": "ins"})
    d.open_alt_allele({"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT"})
    assert "hide_uncalled" not in d.sent("GET", "/api/insertions/lens")[-1]
    assert all("hide_uncalled" not in p for _m, p in d.paths())
    # hide_uncalled=True set explicitly is the server's default: not sent, as the browser sends nothing then (one read
    # snapshot, audit 63 D-8).
    e = Recorder()
    e.set_read_policy(hide_uncalled=True)
    e.insertion_lens({"chrom": "chrT", "pos": 15000, "dataset": "ins"})
    assert "hide_uncalled" not in e.sent("GET", "/api/insertions/lens")[-1]


def test_close_panel_of_a_retired_lens_name_sends_what_open_panel_sends():
    """open_panel('lens') sends the retired type (the browser opens Variants › Inspect, or the lens panel under
    ?variants_classic=1); close_panel('lens') must close that same thing, so it sends the same type."""
    c = Recorder()
    for name in BrowserClient.VARIANTS_INSPECT_ALIASES:
        c.open_panel(name)
        assert c.sent("POST", "/api/jupyter/settings")[-1] == {"open_panel": "insertion-lens"}
        c.close_panel(name)
        assert c.sent("POST", "/api/jupyter/settings")[-1] == {"close_panel": "insertion-lens"}, name
    c.close_panel("variants")
    assert c.sent("POST", "/api/jupyter/settings")[-1] == {"close_panel": "variants"}
    c.close_panel("snps")
    assert c.sent("POST", "/api/jupyter/settings")[-1] == {"close_panel": "variants"}


# ---------- part 2 (V7b): state, Find, Inspect, carriers, Genotype ----------

SNP_A = {"id": "8000:snv:A/G", "pos": 8000, "kind": "snv", "alleles": ["A", "G"], "alt": "G", "length": 1}
FIND_ROW_INS = {"variantKey": "chrT|ins|15000|2000", "kind": "ins", "chrom": "chrT", "start": 15000, "end": 15000,
                "length": 2000, "matched": True, "seen_as": ["sv", "diff", "graph"], "findKinds": ["svs", "insertions"],
                "aliases": [{"source": "sv", "id": "I:15000:2000", "dataset": "ins", "t": "I", "ref": 15000, "len": 2000},
                            {"source": "diff", "id": "d7", "dataset": "lift1"},
                            {"source": "graph", "id": "ins:t1:14999-15000:abc", "registration_id": "g1",
                             "revisions": {"graph": "r"}}],
                "cells": {"ins": {"sv": {"carriers": 12, "n": 30, "from": "sv_cluster"}, "graph": {"pending": True}},
                          "lift1": {"sv": {"status": "lifted_not_scanned"}, "diff": {"carriers": 9, "n": 20}},
                          "other": {"all": {"status": "not_applicable"}}}}
FIND_REPLY = {"region": {"chrom": "chrT", "start": 14000, "end": 16000}, "policy": {}, "kinds": [],
              "datasets": [{"dataset_id": "ins", "kind": "native"}, {"dataset_id": "lift1", "kind": "lifted"},
                           {"dataset_id": "other", "kind": "other"}],
              "rows": [FIND_ROW_INS,
                       {"variantKey": "chrT|snv|8000|1", "kind": "snv", "chrom": "chrT", "start": 8000, "end": 8001,
                        "length": 1, "matched": False, "seen_as": ["snp"], "findKinds": ["snps"],
                        "aliases": [{"source": "snp", "id": "8000:snv:A/G", "dataset": "ins"}],
                        "cells": {"ins": {"snp": {"status": "not_scanned"}}}}]}
CARRIERS = {"native": {"source": "native", "counts": {"carrier": 12, "non_carrier": 18, "not_covering": 0}, "variant": {}},
            "lifted": {"source": "lifted", "counts": {"carrier": 9, "non_carrier": 11}, "variant": {}},
            "graph": {"source": "graph", "counts": {"carrier": 9, "non_carrier": 11}, "variant": {"zygosity": "heterozygous"}}}
GENOTYPE = {"source": "selected", "policy": {}, "columns": [], "notes": [], "region": {"chrom": "chrT", "start": 7000, "end": 11000},
            "datasets": [{"dataset_id": "ins", "engine": "alleles", "notes": [], "assignments": {"r1": 0, "r2": 1},
                          "groups": [{"id": 0, "kind": "combo", "label": "+ / G", "alleles": ["+", "G"], "count": 20},
                                     {"id": 1, "kind": "combo", "label": "- / A", "alleles": ["-", "A"], "count": 15},
                                     {"id": 2, "kind": "combo", "label": "+ / A", "alleles": ["+", "A"], "count": 3},
                                     {"id": 3, "kind": "not-informative", "label": "Not informative", "alleles": [], "count": 4}]},
                         {"dataset_id": "lift1", "engine": None, "notes": ["lifted: not scanned"], "groups": []}],
            "table": [{"key": "+|G", "label": "+ / G", "kind": "combo", "alleles": ["+", "G"], "counts": {"ins": 20}, "shares": {"ins": 0.48}},
                      {"key": "-|A", "label": "- / A", "kind": "combo", "alleles": ["-", "A"], "counts": {"ins": 15}, "shares": {"ins": 0.36}},
                      {"key": "+|A", "label": "+ / A", "kind": "combo", "alleles": ["+", "A"], "counts": {"ins": 3}, "shares": {"ins": 0.07}},
                      {"key": "not-informative", "label": "Not informative", "kind": "not-informative", "alleles": [],
                       "counts": {"ins": 4}, "shares": {"ins": 0.1}}]}


class Recorder2(Recorder):
    """Recorder with the 3.2.1 endpoints and a browser snapshot."""

    def __init__(self, snapshot=None, datasets=None, **kw):
        super().__init__(**kw)
        self.snapshot = snapshot or {}
        self.datasets = datasets if datasets is not None else [{"id": "ins", "data_type": "bam"}, {"id": "lift1", "data_type": "bam_livelift"}]

    def get_browser_settings(self):
        return self.snapshot

    def get_datasets(self):
        return list(self.datasets)

    def _get(self, endpoint, params=None):
        self.calls.append(("GET", endpoint, params or {}))
        if endpoint == "/api/lift/differences":
            return {"items": [{"id": "d7", "t_start": 15003, "t_end": 15003}]}
        return {}

    def _post_json_or_raise(self, path, body, timeout=1800):
        p = path.partition("?")[0]
        if not p.startswith("/api/variants/") or p in ("/api/variants/snps", "/api/variants/sv_linkage"):
            return Recorder._post_json_or_raise(self, path, body, timeout)
        self.calls.append(("POST", path, body))
        if p == "/api/variants/find":
            return json.loads(json.dumps(FIND_REPLY))
        if p == "/api/variants/carriers":
            return dict(CARRIERS[body["source"]], reads=[])
        if p == "/api/variants/genotype":
            return json.loads(json.dumps(GENOTYPE))
        return {}

    def ops(self):
        return [c[2]["variants"] for c in self.calls if c[0] == "POST" and c[1] == "/api/jupyter/settings" and "variants" in c[2]]


def _ts(rel):
    return (FRONT / rel).read_text(encoding="utf-8")


def test_the_panels_places_policy_and_tunables_are_the_browsers():
    state = _ts("features/variants/variantsState.ts")
    assert "VARIANTS_TABS: VariantsTab[] = ['find', 'inspect', 'genotype', 'compare']" in state
    assert "INSPECT_VIEWS: InspectView[] = ['reads', 'graph', 'sequence', 'evidence', 'reads+graph']" in state
    assert "FIND_KINDS: FindKind[] = ['all', 'snps', 'indels', 'svs', 'insertions', 'differences', 'bubbles']" in state
    assert BrowserClient.VARIANTS_TABS == ("find", "inspect", "genotype", "compare")
    assert BrowserClient.VARIANTS_INSPECT_VIEWS == ("reads", "graph", "sequence", "evidence", "reads+graph")
    assert BrowserClient.VARIANTS_FIND_KINDS == ("all", "snps", "indels", "svs", "insertions", "differences", "bubbles")
    from services.variant_policy import DEFAULT_POLICY
    from services.variant_find import FIND_KINDS, MAX_COUNTS_DEFAULT
    assert BrowserClient.VARIANT_POLICY_DEFAULTS == DEFAULT_POLICY.as_dict()
    assert set(BrowserClient.VARIANTS_FIND_KINDS) - {"all"} == set(FIND_KINDS) and BrowserClient.FIND_MAX_COUNTS == MAX_COUNTS_DEFAULT
    inspect_ts = _ts("features/variants/inspect/inspectModel.ts")
    for ts, py in (("findPad: 500", "find_pad"), ("maxCarrierRequests: 6", "max_carrier_requests"),
                   ("nativeWindow: 2000", "native_window"), ("fuzzyMarginBp: 10", "fuzzy_margin_bp"),
                   ("zygosityMinReads: 8", "zygosity_min_reads")):
        assert ts in inspect_ts and BrowserClient.INSPECT_DEFAULTS[py] == int(ts.split(": ")[1])
    assert "hetShare: [0.2, 0.8] as const" in inspect_ts and BrowserClient.INSPECT_DEFAULTS["het_share"] == (0.2, 0.8)
    split = _ts("features/variants/variantSplit.ts")
    assert "SPLIT_DEFAULT_TOP = 4" in split and "SPLIT_SOFT_LIMIT = 8" in split and "SPLIT_HARD_LIMIT = 16" in split
    assert (BrowserClient.SPLIT_DEFAULT_TOP, BrowserClient.SPLIT_SOFT_LIMIT, BrowserClient.SPLIT_HARD_LIMIT) == (4, 8, 16)
    state_combo = "DEFAULT_COMBO_OPTIONS: ComboOptions = { source: 'selected', partial: false, minFraction: 0.02, autoPhase: true }"
    assert state_combo in state
    assert BrowserClient.GENOTYPE_DEFAULTS == {"source": "selected", "require_all": True, "min_fraction": 0.02, "label_h1h2": True}
    from services import variant_genotype as vg
    assert BrowserClient.GENOTYPE_SOURCES == vg.SOURCES
    sig = inspect.signature(BrowserClient.split_by_genotype).parameters
    assert sig["top"].default == 4 and sig["max_panels"].default == 8


def test_set_variants_tab_posts_the_place_and_maps_legacy_tabs():
    c = Recorder2()
    c.set_variants_tab("inspect", "graph")
    c.set_variants_tab("find", find_kind="svs", policy={"include_conflicting": True})
    c.set_variants_tab("combos")
    c.set_variants_tab("lens")
    c.set_variants_tab("insertions")
    ops = c.ops()
    assert ops[0] == {"op": "place", "tab": "inspect", "view": "graph"}
    assert ops[1] == {"op": "place", "tab": "find", "find_kind": "svs",
                      "policy": {**BrowserClient.VARIANT_POLICY_DEFAULTS, "includeConflicting": True}}
    assert ops[2] == {"op": "place", "tab": "genotype"}
    assert ops[3] == {"op": "place", "tab": "inspect", "view": "reads"}
    assert ops[4] == {"op": "place", "tab": "find", "find_kind": "insertions"}
    c.set_variants_tab("inspect", "reads", focus={"chrom": "chrT", "pos": 15000, "len": 2000, "dataset": "ins"})
    assert c.ops()[-1]["focus"] == {"kind": "sv", "source": "ins", "id": "I:15000:2000", "datasetId": "ins", "chrom": "chrT",
                                    "start": 15000, "end": 15001, "label": "+2,000 bp"}
    c.set_variants_tab("inspect", focus={"set_id": "browser:diff:lift1", "hit_id": "d7", "chrom": "chr3", "start": 5,
                                         "end": 5, "detail": {"alt_bp": 310}})
    assert c.ops()[-1]["focus"] == {"kind": "var-diff", "source": "browser:diff:lift1", "id": "d7", "datasetId": "lift1",
                                    "chrom": "chr3", "start": 5, "end": 5}
    for bad in (dict(tab="hub"), dict(tab="inspect", view="lens"), dict(tab="find", view="reads"),
                dict(tab="find", find_kind="cnv"), dict(tab="find", policy={"includeAll": True}),
                dict(tab="find", policy={"includePutative": "yes"})):
        with pytest.raises(ValueError):
            c.set_variants_tab(**bad)
    n = len(c.ops())
    assert n == 7


def test_get_variants_state_reads_the_browsers_snapshot_with_defaults():
    assert Recorder2().get_variants_state() == {
        "open": False, "tab": "find", "find_kind": "all", "view": "reads", "focus": None,
        "policy": BrowserClient.VARIANT_POLICY_DEFAULTS, "genotype": BrowserClient.GENOTYPE_DEFAULTS,
        "params": BrowserClient.VARIANT_SNP_DEFAULTS, "passing_only": True, "conflict_options": None, "classic": False}
    snap = {"variants_state": {"open": True, "tab": "genotype", "find_kind": "svs", "view": "evidence", "focus": {"kind": "sv"},
                               "policy": {**BrowserClient.VARIANT_POLICY_DEFAULTS, "includeAmbiguous": True}}}
    got = Recorder2(snapshot=snap).get_variants_state()
    assert got["open"] is True and got["tab"] == "genotype" and got["focus"] == {"kind": "sv"}
    assert got["policy"]["includeAmbiguous"] is True and got["passing_only"] is True
    # The browser reports it (variantsParity.ts variantsSnapshot), the server keeps it (models/requests.py).
    ts = _ts("hooks/jupyterParityBridge.ts")
    assert "variants_state: variantsSnapshot()," in ts and "applyVariantsUpdate(update.variants)" in ts
    from models.requests import JupyterBrowserSettingsRequest, JupyterBrowserSettingsSnapshotRequest
    assert "variants" in JupyterBrowserSettingsRequest.model_fields
    assert "variants_state" in JupyterBrowserSettingsSnapshotRequest.model_fields


def test_find_variants_scans_the_pool_then_asks_the_merge():
    c = Recorder2()
    df = c.find_variants("chrT:14,000-16,000")
    scans = c.sent("POST", "/api/variants/snps")
    assert [b["dataset_id"] for b in scans] == ["ins"]            # aligned datasets only (a lifted one refuses scans)
    assert (scans[0]["chrom"], scans[0]["start"], scans[0]["end"]) == ("chrT", 14000, 16000)
    body = c.sent("POST", "/api/variants/find")[-1]
    # useVariantFind.ts findBody: region, policy, SNP params with the read toggles, Show failing off.
    assert body == {"chrom": "chrT", "start": 14000, "end": 16000, "policy": BrowserClient.VARIANT_POLICY_DEFAULTS,
                    "snp_params": {**BrowserClient.VARIANT_SNP_DEFAULTS, "include_duplicates": False, "include_qcfail": False},
                    "snp_failing": False}
    ts = _ts("features/variants/useVariantFind.ts")
    assert "min_len: q.minLen, snp_params: { ...q.params, include_duplicates: q.duplicates, include_qcfail: q.qcfail }, snp_failing: q.failing," in ts
    assert list(df["variantKey"]) == ["chrT|ins|15000|2000", "chrT|snv|8000|1"]
    first = df.iloc[0]
    assert (first["ins.carriers"], first["ins.n"], first["ins.status"]) == (12, 30, "counted")
    assert (first["lift1.carriers"], first["lift1.n"], first["lift1.status"]) == (9, 20, "counted")
    assert first["other.status"] == "not_applicable" and df.iloc[1]["ins.status"] == "not_scanned"
    assert df.iloc[0]["find_kinds"] == ["svs", "insertions"] and "rows" not in df.attrs["find"]
    # Kinds, filters, datasets, the policy, no scan for SV kinds; the browser's policy when none is given.
    c = Recorder2(snapshot={"variants_state": {"policy": {"includePutative": False}, "passing_only": False}})
    c.set_read_policy(include_duplicates=True, hide_uncalled=False)
    c.find_variants(("chrT", 1, 9), kinds=["svs", "insertions"], datasets=["ins"], filters={"min_maf": 0.2, "min_len": 30},
                    max_counts=5)
    body = c.sent("POST", "/api/variants/find")[-1]
    assert not c.sent("POST", "/api/variants/snps")
    assert body["kinds"] == ["svs", "insertions"] and body["datasets"] == ["ins"] and body["min_len"] == 30
    assert body["max_counts"] == 5 and body["snp_params"]["min_maf"] == 0.2 and body["snp_params"]["include_duplicates"] is True
    assert body["policy"]["includePutative"] is False and body["snp_failing"] is True and "hide_uncalled" not in body
    find_path = [x[1] for x in c.calls if x[1].startswith("/api/variants/find")][-1]
    assert "include_duplicates=true" in find_path and "hide_uncalled=false" in find_path
    raw = c.find_variants(("chrT", 1, 9), kinds="svs", as_dataframe=False)
    assert raw["rows"][0]["variantKey"] == "chrT|ins|15000|2000"
    with pytest.raises(ValueError, match="Unknown filter"):
        c.find_variants(("chrT", 1, 9), filters={"maf": 0.2})
    with pytest.raises(ValueError, match="kinds"):
        c.find_variants(("chrT", 1, 9), kinds="cnvs")


def test_inspect_variant_asks_find_around_it_then_each_alias_s_carriers():
    c = Recorder2()
    ref = {"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT"}
    out = c.inspect_variant(ref)
    find = c.sent("POST", "/api/variants/find")[-1]
    # useInspectData.ts: find ±findPad (its end one past), the policy, no counts, the panel's SNP filters with the
    # view's duplicate / QC-fail reads (audit 63 Codex m2 #5: the scan Find cached is the one looked up).
    assert find == {"chrom": "chrT", "start": 14500, "end": 15501, "policy": BrowserClient.VARIANT_POLICY_DEFAULTS, "max_counts": 0,
                    "snp_params": {**BrowserClient.VARIANT_SNP_DEFAULTS, "include_duplicates": False, "include_qcfail": False}}
    assert out["row"]["variantKey"] == "chrT|ins|15000|2000" and out["ambiguous"] == []
    reqs = c.sent("POST", "/api/variants/carriers")
    assert [r["source"] for r in reqs] == ["native", "lifted", "graph"]
    # Native: the view (chrSNP) does not hold it, so ±nativeWindow; include_reads off for native only.
    assert reqs[0] == {"source": "native", "dataset_id": "ins", "chrom": "chrT", "start": 13000, "end": 17000, "t": "I",
                       "ref": 15000, "len": 2000, "policy": BrowserClient.VARIANT_POLICY_DEFAULTS, "include_reads": False}
    # Lifted: on the difference's own boundary (by its id), as the card places it.
    assert (reqs[1]["dataset_id"], reqs[1]["pos"], reqs[1]["end"], reqs[1]["item_id"], reqs[1]["include_reads"]) == ("lift1", 15003, 15003, "d7", True)
    assert reqs[2]["feature"] == "ins:t1:14999-15000:abc" and reqs[2]["registration_id"] == "g1"
    assert out["zygosity"] == {"word": "heterozygous", "from": "graph"}
    assert [e["source"] for e in out["carriers"]] == ["native", "lifted", "graph"] and "response" in out["carriers"][0]
    c.inspect_variant(ref, graph=False)
    assert [r["source"] for r in c.sent("POST", "/api/variants/carriers")[3:]] == ["native", "lifted"]
    # A SNP's card: its row (allele counts), no carrier request.
    c2 = Recorder2()
    snp = c2.inspect_variant({"set_id": "browser:snp:ins:k1", "hit_id": "snp:ins:chrT:8000:snv:A/G", "chrom": "chrT",
                              "start": 8000, "end": 8001})
    assert snp["row"]["variantKey"] == "chrT|snv|8000|1" and snp["carriers"] == [] and not c2.sent("POST", "/api/variants/carriers")
    # A near miss within the SV row's jitter: taken when unambiguous.
    near = Recorder2().inspect_variant({"chrom": "chrT", "pos": 15004, "len": 2001, "dataset": "x"})
    assert near["row"]["variantKey"] == "chrT|ins|15000|2000"


def test_carrier_status_takes_any_variant_ref_through_the_facade_and_keeps_graph_ids():
    c = Recorder2()
    c.carrier_status({"kind": "sv", "source": "ins", "id": "D:100:1500", "dataset_id": "ins", "chrom": "chrT"},
                     region="chrT:1-5000", policy={"includeAmbiguous": True})
    body = c.sent("POST", "/api/variants/carriers")[-1]
    assert body == {"source": "native", "dataset_id": "ins", "chrom": "chrT", "start": 1, "end": 5000, "t": "D", "ref": 100,
                    "len": 1500, "policy": {**BrowserClient.VARIANT_POLICY_DEFAULTS, "includeAmbiguous": True},
                    "include_reads": True}
    c.carrier_status({"chrom": "chrT", "pos": 15000, "len": 2000, "dataset": "ins"})
    assert c.sent("POST", "/api/variants/carriers")[-1]["start"] == 13000          # the card's window
    c.carrier_status({"dataset": "lift1", "id": "d7", "chrom": "chr3", "ref_start": 5000, "ref_end": 5000, "alt_bp": 310})
    assert {k: v for k, v in c.sent("POST", "/api/variants/carriers")[-1].items() if k != "policy"} == {
        "source": "lifted", "dataset_id": "lift1", "chrom": "chr3", "pos": 5000, "end": 5000, "item_id": "d7", "include_reads": True}
    # The one selection's difference ref (liveLift/hubProvider: no allele size on it) is the same request.
    c.carrier_status({"kind": "var-diff", "source": "browser:diff:lift1", "id": "d7", "datasetId": "lift1", "chrom": "chr3",
                      "start": 5000, "end": 5000})
    assert {k: v for k, v in c.sent("POST", "/api/variants/carriers")[-1].items() if k != "policy"} == {
        "source": "lifted", "dataset_id": "lift1", "chrom": "chr3", "pos": 5000, "end": 5000, "item_id": "d7", "include_reads": True}
    bubble = {"kind": "graph-bubble", "source": 'browser:graph:g1:{"graph":"r","maps":"m"}:t1',
              "id": 'browser:graph:g1:{"graph":"r","maps":"m"}:t1:L7', "chrom": "chr3", "start": 15000, "end": 15000}
    df = c.carrier_status(bubble, datasets=["ins"], as_dataframe=True)
    body = c.sent("POST", "/api/variants/carriers")[-1]
    assert (body["source"], body["registration_id"], body["revisions"], body["feature"], body["datasets"]) == (
        "graph", "g1", {"graph": "r", "maps": "m"}, {"target": "t1", "position": 15000}, ["ins"])
    assert list(df.columns) == ["dataset_id", "id", "status", "tier", "raw", "hap", "read"]
    with pytest.raises(ValueError, match="insertions only"):
        c.carrier_status({**bubble, "end": 15100})
    with pytest.raises(ValueError, match="alleles, not carriers"):
        c.carrier_status({"set_id": "browser:snp:ins:k1", "hit_id": "snp:ins:chrT:8000:snv:A/G", "chrom": "chrT", "start": 8000})
    with pytest.raises(ValueError, match="Graph options"):
        c.carrier_status({"chrom": "chrT", "pos": 1, "len": 5, "dataset": "ins"}, junction=100)
    # A graph insertion id still asks /api/graph/carriers (the 3.2 reply; GRAPH_CARRIERS_PARITY's tests).
    assert BrowserClient._graph_feature_input("ins:t:1-2:abc") and BrowserClient._graph_feature_input({"contig": "chr3", "position": 9})
    assert not BrowserClient._graph_feature_input({"chrom": "chr3", "pos": 9, "len": 3, "dataset": "d"})
    ts = _ts("features/variants/inspect/useInspectData.ts")
    assert "'/api/variants/carriers', { ...request.body, ...scope, ...(shown ? { view: shown } : {}), policy, include_reads: request.source !== 'native'," in ts
    # (on the dataset's own reference, Codex audit 63 G3 #14)
    assert "`/api/variants/carriers?panel_genome=${encodeURIComponent(g)}`" in ts
    # (Codex audit 63 G5 #14: the padded lookup sends each dataset's displayed view, inspect_variant the same)
    assert "views: Object.fromEntries(pooled.map(id => [id, displayedView(id)]))," in ts
    # Codex r1 (cxb): the native requests carry the SV conflict options too; inspect_variant(conflict_options=) does.
    assert "...(request.source === 'native' && conflictOptions ? { conflict_options: conflictOptions } : {})" in ts
    c2 = Recorder()
    c2.inspect_variant({"chrom": "chrT", "pos": 100, "len": 5000, "t": "D", "dataset": "ins"}, conflict_options={"min_clip": 9})
    natives = [b for b in c2.sent("POST", "/api/variants/carriers") if b.get("source") == "native"]
    assert natives and all(b["conflict_options"] == {"min_clip": 9} for b in natives)
    assert c2.sent("POST", "/api/variants/find")[-1]["conflict_options"] == {"min_clip": 9}


def test_genotype_groups_sends_genotypes_request_and_tabulates_it():
    snap = {"variants_state": {"genotype": {"source": "selected", "require_all": False, "min_fraction": 0.05, "label_h1h2": True},
                               "params": {"min_maf": 0.2}, "conflict_options": {"enabled": True}}}
    c = Recorder2(snapshot=snap)
    c.set_read_policy(include_qcfail=True)
    sv = {"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT", "label": "INS 2,000 bp"}
    snp = {**SNP_A, "dataset_id": "ins", "chrom": "chrT", "scan_key": "k1"}
    df = c.genotype_groups([sv, snp], region="chrT:7000-11000")
    body = c.sent("POST", "/api/variants/genotype")[-1]
    # genotypeModel.ts genotypeBody: refs (engineRef), source, partial, min_fraction, auto_phase, effective policy,
    # params, conflict options; the panel's options when none are given.
    assert body == {"chrom": "chrT", "start": 7000, "end": 11000, "datasets": ["ins"], "source": "selected",
                    # (each with its chromosome, as engineRef sends it: Codex audit 63 m1 #4)
                    "refs": [{"kind": "sv", "id": "I:15000:2000", "label": "INS 2,000 bp", "dataset_id": "ins", "chrom": "chrT",
                              "sv": {"t": "I", "ref": 15000, "len": 2000}},
                             {"kind": "snp", "id": "8000:snv:A/G", "label": "A>G @ 8,001", "chrom": "chrT", "dataset_id": "ins", "snp": SNP_A}],
                    "partial": True, "min_fraction": 0.05, "auto_phase": True,
                    "policy": {**BrowserClient.VARIANT_POLICY_DEFAULTS, "includeQcFail": True},
                    "params": {**BrowserClient.VARIANT_SNP_DEFAULTS, "min_maf": 0.2}, "conflict_options": {"enabled": True}}
    assert "return `${sv.t === 'I' ? 'INS' : 'DEL'} ${size}`;" in _ts("features/variants/svFeatures.ts")
    ts = _ts("features/variants/genotypeModel.ts")
    assert "source: r.source, partial: !r.options.requireAll, min_fraction: r.options.minFraction, auto_phase: r.options.labelH1H2," in ts
    assert list(df.columns) == ["key", "label", "kind", "alleles", "ins", "ins.share", "lift1", "lift1.share"]
    assert list(df["ins"]) == [20, 15, 3, 4] and list(df["lift1"]) == [0, 0, 0, 0]
    assert df.attrs["genotype"]["datasets"][1]["notes"] == ["lifted: not scanned"]
    # Options given win; informative SNPs send no refs; the browser's selection is the default refs.
    c.genotype_groups([sv], partial=False, min_fraction=0.1, label_h1h2=False, datasets=["ins", "lift1"], region="chrT:1-9")
    body = c.sent("POST", "/api/variants/genotype")[-1]
    assert (body["partial"], body["min_fraction"], body["auto_phase"], body["datasets"]) == (False, 0.1, False, ["ins", "lift1"])
    c.genotype_groups(source="informative", region="chrT:1-9", datasets=["ins"])
    assert c.sent("POST", "/api/variants/genotype")[-1]["refs"] == []
    c3 = Recorder2(snapshot={"hub": {"selection": {"refs": [sv, {"kind": "fp-class", "source": "r", "id": "3"}]}}})
    c3.genotype_groups(region="chrT:1-9")
    assert [r["kind"] for r in c3.sent("POST", "/api/variants/genotype")[-1]["refs"]] == ["sv"]
    with pytest.raises(ValueError, match="Select variants first"):
        Recorder2().genotype_groups(region="chrT:1-9")
    with pytest.raises(ValueError, match="hub hit"):
        c.genotype_groups([{"dataset": "lift1", "id": "d7", "chrom": "chr3", "ref_start": 5, "ref_end": 5, "alt_bp": 9}],
                          region="chr3:1-9")
    with pytest.raises(ValueError, match="source"):
        c.genotype_groups([sv], source="phase", region="chrT:1-9")
    # A lift difference with its hub hit (get_feature_selection()'s refs) is a states ref.
    hit = {"setId": "browser:diff:lift1", "hitId": "d7", "typeId": "var.diff", "stateSpec": {"kind": "lift"}, "datasets": ["lift1"]}
    c.genotype_groups([{"kind": "var-diff", "source": "browser:diff:lift1", "id": "d7", "dataset_id": "lift1", "chrom": "chr3",
                        "start": 5, "end": 5, "hub_hit": hit}], region="chr3:1-9")
    body = c.sent("POST", "/api/variants/genotype")[-1]
    assert body["refs"] == [{"kind": "difference", "id": "d7", "label": "difference", "hit": hit}] and body["datasets"] == ["lift1"]


class TabRecorder(Recorder2):
    """Recorder2 with a browser tab that applies each genotype operation and acknowledges it (variantsParity.ts
    acknowledge): one panel per group key and source dataset for a split."""

    def __init__(self, refuse=None, **kw):
        super().__init__(snapshot={"variants_state": {"tab": "genotype", "ops": []}}, **kw)
        self.refuse = refuse

    def _post(self, endpoint, data=None, params=None):
        out = super()._post(endpoint, data, params)
        op = (data or {}).get("variants") if endpoint == "/api/jupyter/settings" else None
        if isinstance(op, dict) and op.get("op_id"):
            keys = op.get("group_keys") or []
            ack = {"op_id": op["op_id"], "action": op["action"], "ok": not self.refuse, "message": self.refuse,
                   "panel_ids": [] if self.refuse else [f"p{i}" for i in range(len(keys))], "group_keys": keys}
            self.snapshot["variants_state"]["ops"].append(ack)
        return out


def test_group_and_split_by_genotype_send_the_engines_reply_for_the_browser_to_apply():
    c = TabRecorder()
    sv = {"chrom": "chrT", "pos": 15000, "len": 2000, "dataset": "ins"}
    out = c.group_by_genotype([sv], region="chrT:7000-11000")
    assert out["status"] == "applied"
    op = c.ops()[-1]
    assert op["op"] == "genotype" and op["action"] == "group" and op["title"] == "INS 2k"
    assert op["result"]["datasets"][0]["assignments"] == {"r1": 0, "r2": 1} and out["title"] == "INS 2k"
    out = c.split_by_genotype([sv], region="chrT:7000-11000")
    op = c.ops()[-1]
    assert op["action"] == "split" and op["group_keys"] == ["+|G", "-|A", "+|A"] and out["panels"] == 3
    assert out["status"] == "applied" and out["panel_ids"] == ["p0", "p1", "p2"]   # what the tab opened
    c.split_by_genotype([sv], region="chrT:7000-11000", groups=["- / A"])
    assert c.ops()[-1]["group_keys"] == ["-|A"]
    c.split_by_genotype([sv], region="chrT:7000-11000", top=1)
    assert c.ops()[-1]["group_keys"] == ["+|G"]
    with pytest.raises(ValueError, match="max_panels=3"):
        c.split_by_genotype([sv], region="chrT:7000-11000", max_panels=2)
    with pytest.raises(ValueError, match="No genotype group"):
        c.split_by_genotype([sv], region="chrT:7000-11000", groups=["H3"])

    class Many(TabRecorder):
        def _post_json_or_raise(self, path, body, timeout=1800):
            reply = Recorder2._post_json_or_raise(self, path, body, timeout)
            if path.startswith("/api/variants/genotype"):
                reply["datasets"] = [dict(reply["datasets"][0], dataset_id=f"d{i}") for i in range(6)]
            return reply
    with pytest.raises(ValueError, match="at most 16"):
        Many().split_by_genotype([sv], region="chrT:7000-11000", max_panels=99)

    class Empty(TabRecorder):
        def _post_json_or_raise(self, path, body, timeout=1800):
            reply = Recorder2._post_json_or_raise(self, path, body, timeout)
            if path.startswith("/api/variants/genotype"):
                reply["datasets"] = [reply["datasets"][1]]
            return reply
    e = Empty()
    # No informative read is data, not an error (audit 63 Codex m2 #12): a neutral outcome with the engine's notes.
    out = e.group_by_genotype([sv], region="chrT:7000-11000")
    assert out["status"] == "no_informative_reads" and "lifted: not scanned" in out["op_message"] and out["panels"] == 0
    assert not e.ops()
    bridge = _ts("features/variants/variantsParity.ts")
    assert "runGenotypeAction({ action: 'group', origin: 'genotype', result, title })" in bridge
    assert "openSplitPanels(split, rows, splitSourcePanels(split), SPLIT_HARD_LIMIT)" in bridge


def test_quantify_by_selection_replays_variant_refs_under_the_browsers_policy():
    """The browser reads variant refs' states with the Variants policy (and the SV conflict rules) in their stateSpec
    (api/features.ts withVariantPolicy); the replay of its selection sends the same."""
    hit = {"setId": "browser:sv", "hitId": "sv:chrT:I:15000:2000", "typeId": "var.sv",
           "stateSpec": {"kind": "sv", "t": "I", "length": 2000}, "datasets": ["ins"]}
    refs = [{"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "hub_hit": hit},
            {"kind": "fp-class", "source": "run", "id": "3", "dataset_id": "ins",
             "hub_hit": {"setId": "x", "typeId": "fp.class", "stateSpec": {"kind": "x"}}}]
    policy = {**BrowserClient.VARIANT_POLICY_DEFAULTS, "includeAmbiguous": True}
    sent = []

    class Q(Recorder2):
        def get_feature_states(self, classes, *, params=None):
            sent.append(classes)
            return {"features": [], "by_dataset": {"ins": {"r1": "11", "r2": "01"}}}
    q = Q()
    q.get_feature_selection = lambda: {"classes": [{"short": "SV1", "refs": refs[:1]}, {"short": "FP3", "refs": refs[1:]}],
                                       "params": {}, "states_policy": policy, "states_conflict_options": {"enabled": True},
                                       "states_snp_params": {"min_bq": 20, "min_mapq": 30}}
    try:
        q.quantify(comparison="selection")
    except Exception:  # noqa: BLE001 - the twin's table of this toy input is not under test, the request is
        pass
    sv_ref, fp_ref = sent[-1]
    assert sv_ref["hub_hit"]["stateSpec"] == {"kind": "sv", "t": "I", "length": 2000, "policy": policy,
                                              "conflict_options": {"enabled": True},
                                              "snp_params": {"min_bq": 20, "min_mapq": 30}}
    assert fp_ref["hub_hit"]["stateSpec"] == {"kind": "x"}                       # not a variant ref
    # The classic layout reports no policy: 3.2.0's states, refs as they are.
    q.get_feature_selection = lambda: {"classes": [{"short": "SV1", "refs": refs[:1]}], "params": {}, "states_policy": None}
    try:
        q.quantify(comparison="selection")
    except Exception:  # noqa: BLE001
        pass
    assert sent[-1][0]["hub_hit"]["stateSpec"] == hit["stateSpec"]
    feats = _ts("api/features.ts")
    # (cx2a, Codex r2 HIGH 1: the SNP read filters ride beside the policy and the conflict rules)
    assert ("return { ...hit, stateSpec: { ...hit.stateSpec, policy, ...(conflicts ? { conflict_options: conflicts } : {}),\n"
            "    ...(snpParams ? { snp_params: snpParams } : {}) } };") in feats
    assert "states_policy: variantStatesPolicy()," in _ts("features/hub/selectionParity.ts")
    assert "states_snp_params: variantStatesSnpParams() ?? null," in _ts("features/hub/selectionParity.ts")


@pytest.mark.slow
def test_find_carriers_inspect_and_genotype_equal_the_endpoints_the_browser_calls(tmp_path):
    """Part 2, live: find_variants, carrier_status, inspect_variant and genotype_groups against the replies the
    browser's own requests get (useVariantFind.ts findBody, useInspectData.ts, genotypeModel.ts genotypeBody)."""
    import pysam
    import snp_fixtures as sf
    import insertion_fixtures as inf
    from port_list import free_test_port

    snp_bam = sf.write_snp_bam(tmp_path / "snp.bam")
    snp_fa = sf.write_snp_fasta(tmp_path / "snp.fa")
    ins = inf.make_insertion_bam(tmp_path / "ins")
    fasta = tmp_path / "both.fa"
    fasta.write_text(Path(snp_fa).read_text() + Path(ins["fasta"]).read_text())
    pysam.faidx(str(fasta))
    policy = dict(BrowserClient.VARIANT_POLICY_DEFAULTS)

    with BrowserClient.headless(bam=snp_bam, dataset=[f"{ins['bam']}:insertion"], fasta=str(fasta),
                                port=free_test_port(), timeout=120, quiet=True) as client:
        ids = {d.get("label") or d.get("id"): d["id"] for d in client.get_datasets()}
        snp_ds = next(i for label, i in ids.items() if "snp" in str(label).lower() or "snp" in str(i).lower())
        ins_ds = next(i for label, i in ids.items() if "insertion" in str(label).lower() or "insertion" in str(i).lower())
        s = client._http_session()

        def post(path, body):
            r = s.post(f"{client.url}{path}", json=body, timeout=300)
            assert r.status_code == 200, r.text[:300]
            return r.json()

        # Find on the SNP view: the client scans first (Auto scan), then asks the merge with the browser's body.
        region = f"{sf.CHROM}:{sf.VIEW[0]}-{sf.VIEW[1]}"
        df = client.find_variants(region, datasets=[snp_ds])
        raw = post("/api/variants/find", {"chrom": sf.CHROM, "start": sf.VIEW[0], "end": sf.VIEW[1], "datasets": [snp_ds],
                                          "policy": policy, "snp_params": {**BrowserClient.VARIANT_SNP_DEFAULTS,
                                                                           "include_duplicates": False, "include_qcfail": False},
                                          "snp_failing": False})
        assert list(df["variantKey"]) == [r["variantKey"] for r in raw["rows"]]
        snp_rows = [r for r in raw["rows"] if r["kind"] == "snv"]
        assert {r["start"] for r in snp_rows} == {sf.SNP1, sf.SNP2}
        assert all(r["cells"][snp_ds]["snp"]["from"] == "snp_scan" for r in snp_rows)
        assert list(df.loc[df["kind"] == "snv", f"{snp_ds}.status"]) == ["counted"] * len(snp_rows)

        # The insertion: Find's SV row, its carriers through the façade, Inspect's card.
        lo, hi = inf.SITE - 2000, inf.SITE + 2000
        fdf = client.find_variants(f"{inf.CHROM}:{lo}-{hi}", datasets=[ins_ds], kinds="svs")
        row = next(r for r in fdf.to_dict("records") if r["kind"] == "ins")
        sv = next(a for a in row["aliases"] if a["source"] == "sv")
        ref = {"kind": "sv", "source": ins_ds, "id": f"I:{sv['ref']}:{sv['len']}", "dataset_id": ins_ds, "chrom": inf.CHROM}
        status = client.carrier_status(ref)
        w = BrowserClient.INSPECT_DEFAULTS["native_window"]
        card = {"source": "native", "dataset_id": ins_ds, "chrom": inf.CHROM, "start": sv["ref"] - w, "end": sv["ref"] + w,
                "t": "I", "ref": sv["ref"], "len": sv["len"], "policy": policy}
        raw = post("/api/variants/carriers", {**card, "include_reads": True})
        assert status["counts"] == raw["counts"] and status["counts"]["carrier"] > 0
        assert sorted((r["id"], r["status"]) for r in status["reads"]) == sorted((r["id"], r["status"]) for r in raw["reads"])
        card_data = client.inspect_variant(ref)
        assert card_data["row"]["variantKey"] == row["variantKey"]
        native = next(e for e in card_data["carriers"] if e["source"] == "native")
        assert native["response"]["counts"] == raw["counts"] and native["request"]["include_reads"] is False

        # Genotype: one insertion, and the two SNPs, as genotypeBody sends them.
        g = client.genotype_groups([ref], region=(inf.CHROM, lo, hi))
        raw = post("/api/variants/genotype", {"chrom": inf.CHROM, "start": lo, "end": hi, "datasets": [ins_ds],
                                              "refs": [{"kind": "sv", "id": ref["id"], "label": g.attrs["genotype"]["title"],
                                                        "dataset_id": ins_ds, "sv": {"t": "I", "ref": sv["ref"], "len": sv["len"]}}],
                                              "source": "selected", "partial": False, "min_fraction": 0.02, "auto_phase": True,
                                              "policy": policy, "params": dict(BrowserClient.VARIANT_SNP_DEFAULTS),
                                              "conflict_options": None})
        assert g.attrs["genotype"]["table"] == raw["table"] and sum(g[ins_ds]) > 0
        snps = client.scan_snps(snp_ds, region)
        g2 = client.genotype_groups(snps, region=region)
        body = {"chrom": sf.CHROM, "start": sf.VIEW[0], "end": sf.VIEW[1], "datasets": [snp_ds],
                "refs": [{"kind": "snp", "id": r["id"], "label": "x", "dataset_id": snp_ds,
                          "snp": {k: (list(r[k]) if k == "alleles" else r[k]) for k in ("id", "pos", "kind", "alleles", "alt", "length")}}
                         for r in snps.to_dict("records")],
                "source": "selected", "partial": False, "min_fraction": 0.02, "auto_phase": True, "policy": policy,
                "params": dict(BrowserClient.VARIANT_SNP_DEFAULTS), "conflict_options": None}
        raw = post("/api/variants/genotype", body)
        assert g2.attrs["genotype"]["table"] == raw["table"]
        assert [r for r in raw["table"] if r["kind"] == "combo"] and list(g2[snp_ds]) == [r["counts"].get(snp_ds, 0) for r in raw["table"]]


def test_a_replacements_shape_survives_the_focus_and_reaches_genotype():
    """Codex r2 HIGH 3: the focus converter dropped an SV ref's svShape and genotype_groups sent no explicit end, so
    Genotype read a replacement as a plain t:ref:len SV (genotypeModel.ts engineRef sends the shape's end)."""
    shape = {"end": 2000, "ref_len": 1000, "alt_len": 100}
    ref = {"kind": "sv", "source": "ins", "id": "D:1000:100", "datasetId": "ins", "chrom": "chrT", "start": 1000,
           "end": 1100, "label": "DEL 100", "svShape": shape}
    c = Recorder2()
    c.set_variants_tab("inspect", focus=ref)
    assert c.ops()[-1]["focus"]["svShape"] == shape
    c.genotype_groups([ref], region="chrT:1-3000")
    assert c.sent("POST", "/api/variants/genotype")[-1]["refs"][0]["sv"] == {"t": "D", "ref": 1000, "len": 100, "end": 2000}
    ins = dict(ref, id="I:1000:100", end=1001, svShape={"end": 1040, "ref_len": 40, "alt_len": 140})
    c.genotype_groups([ins], region="chrT:1-3000")
    assert c.sent("POST", "/api/variants/genotype")[-1]["refs"][0]["sv"] == {"t": "I", "ref": 1000, "len": 100, "end": 1040}


def test_genotype_groups_sends_finds_effective_policy_the_read_policy_alone_decides_duplicates():
    """Coordinator (after cx2b): Genotype combined the panel's stored duplicates / QC-fail flags with the read
    policy; Find and the browser take them from the read policy alone (variantsState.ts effectiveEvidencePolicy)."""
    stored = {**BrowserClient.VARIANT_POLICY_DEFAULTS, "includeDuplicates": True, "includeQcFail": True, "includeAmbiguous": True}
    c = Recorder2(snapshot={"variants_state": {"policy": stored}})
    sv = {"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT", "label": "INS 2,000 bp"}
    c.genotype_groups([sv], region="chrT:7000-11000")
    assert c.sent("POST", "/api/variants/genotype")[-1]["policy"] == {**stored, "includeDuplicates": False, "includeQcFail": False}
    c.set_read_policy(include_duplicates=True)
    c.genotype_groups([sv], region="chrT:7000-11000")
    assert c.sent("POST", "/api/variants/genotype")[-1]["policy"] == {**stored, "includeQcFail": False}


def test_variants_requests_carry_footprint_quality_like_the_browser():
    """3.1.3's read filters: the client's Min footprint quality rides on Variants requests (it was dropped)."""
    c = Recorder()
    c._read_policy = {"min_fp_quality": 150, "hide_uncalled": True}
    c._variants_post("/api/variants/find", {})
    path = c.calls[-1][1]
    assert "min_fp_quality=150" in path and "hide_uncalled" not in path    # hidden: the server's default


def test_d14_inspect_and_genotype_bodies_take_the_browsers_pool():
    """Codex audit 63 D-14: inspect_variant's Find asked every dataset and genotype_groups defaulted to the refs' own
    datasets; both now name the tab's pool on the variant's reference (useInspectData / GenotypeTab)."""
    pools = {"dataset_genomes": {"ins": None, "lift1": None, "own": "asm2"},
             "pools": {"": {"find": ["ins", "lift1"], "genotype": ["ins", "lift1"]}, "asm2": {"find": ["own"], "genotype": ["own"]}}}
    c = Recorder2(snapshot={"variants_state": pools})
    sv = {"kind": "sv", "source": "ins", "id": "I:15000:2000", "dataset_id": "ins", "chrom": "chrT", "label": "INS 2,000 bp"}
    c.inspect_variant(sv, graph=False)
    find = [x for x in c.calls if x[0] == "POST" and x[1].startswith("/api/variants/find")][-1]
    assert find[2]["datasets"] == ["ins", "lift1"] and "panel_genome" not in find[1]
    c.genotype_groups([sv], region="chrT:7000-11000")
    assert c.sent("POST", "/api/variants/genotype")[-1]["datasets"] == ["ins", "lift1"]
    own = dict(sv, source="own", dataset_id="own")
    c.inspect_variant(own, graph=False)
    find = [x for x in c.calls if x[0] == "POST" and x[1].startswith("/api/variants/find")][-1]
    assert find[2]["datasets"] == ["own"] and "panel_genome=asm2" in find[1]


def test_g3_19_the_split_limit_counts_every_ticked_group_in_every_pooled_dataset():
    """Codex audit 63 G3 #19: Python counted only nonempty group/dataset pairs; the browser opens a panel per ticked
    group per dataset (two datasets with disjoint groups passed max_panels=2 and opened four)."""
    sv = {"chrom": "chrT", "pos": 15000, "len": 2000, "dataset": "ins"}

    class Disjoint(TabRecorder):
        def _post_json_or_raise(self, path, body, timeout=1800):
            reply = Recorder2._post_json_or_raise(self, path, body, timeout)
            if path.startswith("/api/variants/genotype"):
                reply["datasets"] = [dict(reply["datasets"][0], dataset_id="d0"), dict(reply["datasets"][0], dataset_id="d1")]
                reply["table"] = [{"kind": "combo", "key": "A", "label": "A", "counts": {"d0": 5}},
                                  {"kind": "combo", "key": "B", "label": "B", "counts": {"d1": 5}}]
            return reply
    with pytest.raises(ValueError, match="max_panels=4"):
        Disjoint().split_by_genotype([sv], region="chrT:7000-11000", groups=["A", "B"], max_panels=2)
