"""BrowserClient's feature-hub methods (3.2 API parity): the requests each sends (no server), the refusals, and that
the bodies are ones the server's own validation accepts.

The live round trip on the demo BAM is in tests/test_browser_client_hub32_live.py.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from browser_client import BrowserClient, HubRequestError, NfrPackUnavailable

FIX = Path(__file__).resolve().parent / "fixtures" / "class_combinations"


class Hub(BrowserClient):
    """Records hub requests; answers from ``replies`` (path -> value or callable(method, body, params))."""

    def __init__(self, replies=None, datasets=("dsA", "dsB")):
        self.url = "http://test"
        self.calls = []
        self.replies = dict(replies or {})
        self._datasets = [dict(id=d, label=f"Sample {d[-1]}") for d in datasets]

    def _hub_request(self, method, path, body=None, params=None, timeout=120):
        self.calls.append((method, path, body, params))
        for key in (f"{method} {path}", path):
            if key in self.replies:
                v = self.replies[key]
                return v(method, body, params) if callable(v) else json.loads(json.dumps(v))
        return {"job_id": "j1", "status": "complete"} if method == "post" else {}

    def _post(self, endpoint, data=None, params=None):
        self.calls.append(("post", endpoint, data, params))
        return {"success": True}

    def _get(self, endpoint, params=None):
        self.calls.append(("get", endpoint, None, params))
        return {}

    def get_datasets(self):
        return list(self._datasets)

    def get_region(self):
        return {"chrom": "chrS", "start": 1000, "end": 3000}

    def get_peaks(self, selected_only=False, as_dataframe=True):
        return [{"chrom": "chrS", "start": 1500, "end": 1600}, {"chrom": "chrS", "start": 1700, "end": 1750}]

    def sent(self, method, path):
        return [c for c in self.calls if c[0] == method and c[1] == path]


# ---------------------------------------------------------------- Find classes

def test_find_classes_maps_scope_stringency_engine_and_waits():
    polls = iter([{"job_id": "c1", "status": "running"}, {"job_id": "c1", "status": "complete", "summary": {}}])
    c = Hub({"post /api/footprint/consensus/jobs": {"job_id": "c1", "status": "queued"},
             "get /api/footprint/consensus/jobs/c1": lambda *a: next(polls)})
    job = c.find_classes(stringency=0.8, datasets="dsA", parameters={"compute": {"cores": 2}}, poll_interval=0)
    assert job["status"] == "complete"
    body = c.sent("post", "/api/footprint/consensus/jobs")[0][2]
    assert body["dataset_ids"] == ["dsA"] and (body["chrom"], body["start"], body["end"]) == ("chrS", 1000, 3000)
    assert body["region_source"] == "view"
    p = body["parameters"]
    assert p["recaller"] == {"stringency": 0.8} and p["cr"] == {"engine": "lattice_recaller", "enabled": True}
    assert p["compute"] == {"cores": 2} and p["input"] == {"correct_native": True, "minimum_nfr_length": 0}
    assert all(p[g] == {"enabled": False} for g in ("rescue", "split", "comparability"))
    assert set(body["explicit_parameters"]) == {"compute.cores", "cr.engine", "recaller.stringency"}
    assert len(c.sent("get", "/api/footprint/consensus/jobs/c1")) == 2

    c.find_classes("peaks", wait=False)
    body = c.sent("post", "/api/footprint/consensus/jobs")[-1][2]
    assert (body["start"], body["end"], body["region_source"]) == (1500, 1750, "peaks")
    assert body["dataset_ids"] == ["dsA", "dsB"] and "recaller" not in body["parameters"]
    c.find_classes(region="meta:p1:0-1000", wait=False)
    body = c.sent("post", "/api/footprint/consensus/jobs")[-1][2]
    assert (body["chrom"], body["start"], body["end"]) == ("meta:p1", 0, 1000)    # a contig with a colon
    c.find_classes(region="chrS:2,000-2,400", engine="staged_native_families", wait=False)
    body = c.sent("post", "/api/footprint/consensus/jobs")[-1][2]
    assert (body["chrom"], body["start"], body["end"], body["region_source"]) == ("chrS", 2000, 2400, "custom")
    assert body["parameters"]["families"] == {"stop_after": "resolved"}


def test_find_classes_refusals():
    c = Hub()
    with pytest.raises(ValueError, match="Matched windows"):
        c.find_classes("matched")
    with pytest.raises(ValueError, match="engine must be"):
        c.find_classes(engine="call_harmonization")
    with pytest.raises(ValueError, match="staged engine"):
        c.find_classes(stringency=0.8, engine="staged_native_families")
    with pytest.raises(ValueError, match="needs chrom"):
        c.find_classes("region")
    with pytest.raises(ValueError, match="Matched windows"):
        c.find_classes("matched", chrom="chrS", start=1, end=9)        # the scope is checked before coordinates
    with pytest.raises(ValueError, match="scope must be"):
        c.find_classes("veiw", chrom="chrS", start=1, end=9)
    assert not c.sent("post", "/api/footprint/consensus/jobs")


def test_find_classes_body_passes_fiberhmm_validation():
    """The body's parameters through the server's own steps (automatic_parameters, parse_options)."""
    from services.consensus_workflow import _runtime
    from fiberhmm.inference.consensus.regions import automatic_parameters
    _, parameters = _runtime()
    c = Hub()
    c.find_classes(stringency=0.7, datasets=["dsA", "dsB"], wait=False)
    body = c.sent("post", "/api/footprint/consensus/jobs")[-1][2]
    strata = [dict(dataset_id=d, chemistry="ddda") for d in body["dataset_ids"]]
    options = parameters.parse_options(automatic_parameters(body["parameters"], strata))
    assert options["recaller"].stringency == 0.7
    assert getattr(options["cr"], "engine") == "lattice_recaller"


def _catalog():
    case = json.loads((FIX / "input.json").read_text())["tables"][0]
    return case["catalog"]


def test_get_classes_and_tsv_use_the_twin_and_the_newest_run(tmp_path):
    golden = json.loads((FIX / "golden.json").read_text())["tables"]["daf_and_pacbio"]
    c = Hub({"/api/footprint/consensus/jobs": {"active_job": None, "jobs": [
                {"job_id": "old", "status": "complete", "created_at": 1}, {"job_id": "new", "status": "complete", "created_at": 2},
                {"job_id": "run", "status": "running", "created_at": 3}]},
             "/api/footprint/consensus/jobs/new/catalog": _catalog()}, datasets=("dsA", "dsB"))
    c._datasets = [dict(id="dsA", label="DAF sample"), dict(id="dsB", label="PacBio")]
    rows = c.get_classes()
    assert [r["family"] for r in rows] == [r["family"] for r in golden["rows"]]
    assert rows[0]["name"] == golden["names"][0] and rows[0]["flags"] == [f["text"] for f in golden["flags"][0]]
    ref = rows[0]["refs"][0]
    assert ref == {"kind": "fp-class", "source": "new", "id": rows[0]["family"], "dataset_id": rows[0]["datasets"][0],
                   "label": rows[0]["name"], "chrom": "chrS", "start": rows[0]["start"], "end": rows[0]["end"]}
    path = c.export_classes_tsv(str(tmp_path / "classes.tsv"))
    text = Path(path).read_text()
    # The browser's table under our two header lines (golden's own note line differs).
    assert text.split("\n", 2)[0] == "# analysed: chrS:0-3,000" and text.split("\n", 2)[1] == "# run: new"
    assert text.split("\n", 2)[2] == golden["tsv"].split("\n", 1)[1]


def test_staged_catalog_rows_and_tsv(tmp_path):
    cat = {"cr_mode": "staged_native_families", "region": {"chrom": "chrS", "start": 0, "end": 900},
           "datasets": {"dsA": {"catalog": [{"family": "F0004", "consensus_start": 10, "consensus_end": 30.5}]},
                        "dsB": {"catalog": [{"family": "F0004", "consensus_start": 10, "consensus_end": 30.5}]}}}
    c = Hub({"/api/footprint/consensus/jobs/s1/catalog": cat})
    rows = c.get_classes("s1")
    assert rows[0]["name"] == "Class 004" and rows[0]["datasets"] == ["dsA", "dsB"] and len(rows[0]["refs"]) == 2
    text = Path(c.export_classes_tsv(str(tmp_path / "s.tsv"), "s1")).read_text().splitlines()
    assert text[2] == "class\tclass_id\tdataset\tstart\tend\tbp" and text[3] == "Class 004\tF0004\tdsA\t10\t30.5\t21"


def test_class_reads_runs_and_cancel():
    c = Hub({"/api/footprint/consensus/jobs": {"active_job": "c9", "jobs": []}})
    c.get_class_reads("class_003", "dsA", strand="CT", tier="core+edge")
    assert c.calls[-1] == ("get", "/api/footprint/consensus/jobs/c9/state-reads", None,
                           {"dataset_id": "dsA", "family_id": "class_003", "strand": "CT", "tier": "core+edge"})
    assert c.list_class_runs() == {"active_job": "c9", "jobs": []}
    with pytest.raises(ValueError, match="job_id"):
        c.cancel_class_run()
    c.cancel_class_run("c9")
    assert c.calls[-1][:2] == ("delete", "/api/footprint/consensus/jobs/c9")
    empty = Hub({"/api/footprint/consensus/jobs": {"active_job": None, "jobs": []}})
    with pytest.raises(ValueError, match="run find_classes"):
        empty.get_classes()


# ---------------------------------------------------------------- NFR families

def test_find_nfrs_maps_the_request_and_reads_results():
    result = {"nfrs": [{"id": "N1"}], "pairs": [{"a": "N1:V1", "b": "class_001"}], "elements": []}
    c = Hub({"get /api/accessibility/schema": {"defaults": {}},
             "post /api/accessibility/jobs": {"job_id": "a1", "status": "complete"},
             "get /api/accessibility/jobs": {"jobs": [{"job_id": "a1", "status": "complete", "created_at": 1}]},
             "get /api/accessibility/jobs/a1": {"job_id": "a1", "status": "complete", "result": result}})
    c.find_nfrs(datasets=["dsA"], nfr_regions=[(1450, 1760)], parameters={"bootstrap": 20})
    body = c.sent("post", "/api/accessibility/jobs")[0][2]
    assert body == {"dataset_ids": ["dsA"], "chrom": "chrS", "start": 1000, "end": 3000,
                    "parameters": {"bootstrap": 20, "nfr_regions": [[1450, 1760]]}, "region_source": "view",
                    "region_label": "this view"}
    assert c.get_nfrs() == result["nfrs"] and c.get_nfr_pairs("a1") == result["pairs"]
    assert c.list_nfr_runs()[0]["job_id"] == "a1"
    assert len(c.sent("get", "/api/accessibility/schema")) == 1     # the pack check is remembered


def test_nfr_body_passes_the_workflow_validation():
    from lab.services.accessibility_workflow import clean_parameters
    c = Hub({"get /api/accessibility/schema": {}})
    c.find_nfrs(nfr_regions=[[1450, 1760]], parameters={"bootstrap": 20}, wait=False)
    params = clean_parameters(c.sent("post", "/api/accessibility/jobs")[0][2]["parameters"])
    assert params["nfr_regions"] == [[1450, 1760]] or params["nfr_regions"] == [(1450, 1760)]


class _Session:
    def __init__(self, http):
        self.http, self.headers = http, {}

    def get(self, url, **kw):
        kw.pop("timeout", None)
        return self.http.get(url, **kw)

    def post(self, url, **kw):
        kw.pop("timeout", None)
        return self.http.post(url, **kw)

    def delete(self, url, **kw):
        kw.pop("timeout", None)
        return self.http.delete(url, **kw)


class AppClient(BrowserClient):
    def __init__(self, app):
        self.url, self.token = "", None
        self._session = _Session(TestClient(app))

    def get_datasets(self):
        return [{"id": "dsA", "label": "A"}]

    def get_region(self):
        return {"chrom": "chrS", "start": 0, "end": 1000}


def test_nfrs_are_refused_with_a_message_when_the_pack_is_absent():
    """A server without the NFR pack (its routes are not mounted): every NFR method refuses, before any request."""
    app = FastAPI()                       # a server whose packs did not load: no /api/accessibility routes
    c = AppClient(app)
    for call in (lambda: c.find_nfrs(), lambda: c.get_nfrs(), lambda: c.get_nfr_pairs(), lambda: c.list_nfr_runs()):
        with pytest.raises(NfrPackUnavailable, match="NFR analysis pack"):
            call()


def test_nfr_errors_other_than_a_missing_pack_pass_the_servers_message(monkeypatch):
    from lab.routers.accessibility import router
    from state.dependencies import get_state
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_state] = lambda: object()
    import lab.services.accessibility_workflow as aw

    def too_old():
        raise ValueError("The Accessibility preview needs FiberHMM with the accessibility engine")
    monkeypatch.setattr(aw, "schema", too_old)
    with pytest.raises(HubRequestError, match="needs FiberHMM") as info:
        AppClient(app).find_nfrs()
    assert info.value.status == 422 and not isinstance(info.value, NfrPackUnavailable)

    monkeypatch.setattr(aw, "schema", lambda: {"defaults": {}})
    seen = {}

    def submit(state, request):
        seen.update(request)
        return {"job_id": "a2", "status": "queued"}
    monkeypatch.setattr(aw, "submit", submit)
    assert AppClient(app).find_nfrs(wait=False)["job_id"] == "a2"
    assert seen["dataset_ids"] == ["dsA"] and seen["end"] == 1000


# ---------------------------------------------------------------- Nucleosomes

def test_analyse_nucleosomes_and_the_read_side_requests():
    c = Hub({"post /api/nuc/jobs": {"job_id": "n1", "status": "complete"},
             "get /api/nuc/jobs": {"jobs": [{"job_id": "n1", "status": "complete", "created_at": 1}]},
             "post /api/nuc/geometries": {"geometries": [], "nPatches": 3, "nMolecules": 9, "stack": [], "patchStats": {}}})
    c.set_read_policy(include_qcfail=True)
    c.analyse_nucleosomes(datasets=["dsA"], parameters={"min_nuc": 90}, workers=2)
    assert c.sent("post", "/api/nuc/jobs")[0][2] == {"datasets": ["dsA"], "chrom": "chrS", "start": 1000, "end": 3000,
                                                     "include_duplicates": False, "include_qcfail": True,
                                                     "parameters": {"min_nuc": 90}, "workers": 2}
    listing = c.list_nuc_analyses()
    assert listing["active"] == "current" and listing["analyses"][0]["status"] == "complete"
    c.get_regularity(parameters={"window": 1000}, cohort="spanning", per_molecule=True)
    body = c.sent("post", "/api/nuc/regularity")[0][2]
    assert body["observations"] == [{"obsId": "py:current:dsA", "label": "Sample A", "datasetId": "dsA", "kind": "linear",
                                     "chrom": "chrS", "start": 1000, "end": 3000}]
    assert body["adopt"] is False and "requestScope" not in body       # a script never moves the browser's lanes
    assert body["parameters"] == {"window": 1000} and body["spanning"] is True and body["per_molecule"] is True
    geo = c.get_geometries(site=1500, site_state="tf", reference={"dsA": 180.0})
    body = c.sent("post", "/api/nuc/geometries")[0][2]
    assert body["site"] == 1500 and body["site_state"] == "tf" and body["reference"] == {"dsA": 180.0}
    assert body["patches"] == {} and body["show"] == "patch" and body["adopt"] is False and geo["nPatches"] == 3
    patches = c.get_patches()
    assert patches == {"nPatches": 3, "nMolecules": 9, "stack": [], "patchStats": {}}
    c.get_patches(score=[{"key": "p1", "type": "high", "chrom": "chrS", "start": 1100, "end": 1500}], fdr=0.1)
    body = c.sent("post", "/api/nuc/patches")[0][2]
    assert body["patches"][0]["key"] == "p1" and body["fdr"] == 0.1 and len(body["observations"]) == 1
    with pytest.raises(ValueError, match="site_state"):
        c.get_geometries(site_state="open")


def test_list_nuc_analyses_without_local_analyses_is_the_sessions_current_one():
    c = Hub({"get /api/nuc/jobs": {"jobs": [
        {"job_id": "a", "status": "complete", "created_at": 1, "datasets": [{"datasetId": "dsA"}], "view": {"chrom": "chrS", "start": 5, "end": 9}},
        {"job_id": "b", "status": "cancelled", "created_at": 2, "datasets": [{"datasetId": "dsB"}], "view": {}}]}})
    out = c.list_nuc_analyses()
    assert out["active"] == "current" and len(out["analyses"]) == 1
    assert out["analyses"][0]["job_id"] == "a" and out["analyses"][0]["config"]["datasets"] == ["dsA"]
    assert Hub({"get /api/nuc/jobs": {"jobs": []}}).list_nuc_analyses() == {"active": None, "analyses": []}
    with pytest.raises(ValueError, match="analyse_nucleosomes"):
        Hub({"get /api/nuc/jobs": {"jobs": []}}).get_regularity()


def test_list_nuc_analyses_reads_the_browsers_hub_analyses():
    """3.2: the hub's Nucleosomes tab keeps several analyses; the browser syncs them (jupyterParityBridge hubSnapshot)."""
    snap = {"hub": {"nuc_analyses": {"active": "panel-nucleosomes-7", "view": {"chrom": "chrS", "start": 10, "end": 90},
                                     "datasets": ["dsA", "dsB"], "analyses": [
        {"id": "panel-nucleosomes-7", "label": "Old panel", "set_id": "browser:nuc-geometry:panel-nucleosomes-7",
         "legacy_panel_id": "panel-nucleosomes-7", "settings": {"parameters": {"min_nuc": 90}}},
        {"id": "hub-1", "label": "Analysis 2", "set_id": "browser:nuc-geometry:hub-1", "settings": {}}]}}}
    c = Hub({"get /api/nuc/jobs": {"jobs": [{"job_id": "a", "status": "complete", "created_at": 1}]}})
    c.get_browser_settings = lambda: snap
    out = c.list_nuc_analyses()
    assert out["active"] == "panel-nucleosomes-7" and [a["id"] for a in out["analyses"]] == ["panel-nucleosomes-7", "hub-1"]
    first = out["analyses"][0]
    assert first["source"] == "browser" and first["set_id"] == "browser:nuc-geometry:panel-nucleosomes-7"
    assert first["legacy_panel_id"] == "panel-nucleosomes-7" and "legacy_panel_id" not in out["analyses"][1]
    assert first["config"] == {"datasets": ["dsA", "dsB"], "chrom": "chrS", "start": 10, "end": 90, "parameters": {"min_nuc": 90}}
    assert first["job_id"] == "a" and first["status"] == "complete"
    c.get_regularity(analysis="hub-1")
    body = c.sent("post", "/api/nuc/regularity")[0][2]
    assert [o["obsId"] for o in body["observations"]] == ["py:hub-1:dsA", "py:hub-1:dsB"]
    # Analyses this client started come first, then the browser's (never hidden by them).
    c.analyse_nucleosomes("mine")
    both = c.list_nuc_analyses()
    assert [a["id"] for a in both["analyses"]] == ["mine", "panel-nucleosomes-7", "hub-1"]
    assert both["active"] == "mine"


def test_geometry_body_passes_the_servers_parsers():
    from services.nuc.nucgeo import parse_params as parse_patch
    c = Hub({"post /api/nuc/jobs": {"job_id": "n1", "status": "complete"},
             "get /api/nuc/jobs": {"jobs": [{"job_id": "n1", "status": "complete"}]}})
    c.analyse_nucleosomes()
    c.get_geometries()
    parse_patch(c.sent("post", "/api/nuc/geometries")[0][2]["patches"])


# ---------------------------------------------------------------- Combinations

def test_get_combinations_fetches_states_and_densities_like_the_tab():
    case = next(x for x in json.loads((FIX / "input.json").read_text())["combinations"] if x["name"] == "fp_two_datasets_geometry_matched")
    golden = json.loads((FIX / "golden.json").read_text())["combinations"][case["name"]]["stats"]
    molecules = {ds: {r: {"m6a_per_kb": d} for r, d in reads.items()} for ds, reads in case["density"].items()}
    c = Hub({"post /api/features/states": case["states"], "post /api/cluster_molecules": {"molecules": molecules}})
    out = c.get_combinations(case["refs"])
    body = c.sent("post", "/api/features/states")[0][2]
    assert body["features"][0] == {"kind": "fp-class", "source": "runA", "id": "class_003", "dataset_id": "dsA"}
    assert body["features"][4] == {"kind": "nuc-geometry", "source": "browser:nuc-geometry:p1", "id": "geometry:G1"}
    dm = c.sent("post", "/api/cluster_molecules")[0]
    assert dm[3] == {"chrom": "chrS", "start": 400, "end": 2100, "spanning": "false"} and dm[2]["dataset_ids"] == ["dsA", "dsB"]
    assert out["matched"] is True and [r["key"] for r in out["rows"]] == [r["key"] for r in golden["rows"]]
    assert out["rows"][0]["perDataset"]["dsA"] == pytest.approx(golden["rows"][0]["perDataset"]["dsA"])
    assert out["notCoveredGroup"]["label"] == "Not covered"
    # given states: no request; more than max_k classes: the tab's message
    failed = Hub({"post /api/features/states": case["states"],
                  "post /api/cluster_molecules": lambda *a: (_ for _ in ()).throw(HubRequestError(500, "boom"))})
    out = failed.get_combinations(case["refs"])
    assert out["matched"] is False and out["densityNote"].startswith("Density matching: no m6A densities")
    c2 = Hub()
    c2.get_combinations(case["refs"], states=case["states"], density_match="off")
    assert not c2.calls
    with pytest.raises(ValueError, match="combinations take up to 1"):
        c2.get_combinations(case["refs"], states=case["states"], max_k=1)


def test_feature_states_are_fetched_16_at_a_time_and_merged():
    refs = [{"kind": "nfr-variant", "source": "j", "id": f"N{i}:V1"} for i in range(20)]

    def answer(method, body, params):
        n = len(body["features"])
        return {"features": [dict(f, datasets=["dsA"]) for f in body["features"]], "by_dataset": {"dsA": {"r1": "1" * n}}}
    c = Hub({"post /api/features/states": answer})
    out = c.get_feature_states(refs)
    assert [len(call[2]["features"]) for call in c.sent("post", "/api/features/states")] == [16, 4]
    assert len(out["features"]) == 20 and out["by_dataset"]["dsA"]["r1"] == "1" * 20


# ---------------------------------------------------------------- Associate and Differential

SET_A = {"kind": "inline", "setId": "browser:class-select:fp.class", "typeId": "fp.class", "label": "FP3",
         "hits": [{"chrom": "chrS", "start": 1000, "end": 1040, "id": "h1"}], "coverage": [["chrS", 500, 2500]]}
SET_B = {"kind": "scan", "setId": "hub:0123456789abcdef"}


def test_run_association_one_pair_and_several():
    c = Hub({"post /api/hub/assoc/jobs": {"job_id": "x1", "status": "complete"}})
    job = c.run_association((SET_A, SET_B), options={"nPerm": 200}, datasets="dsA", label="FP3 vs scan")
    assert job["job_id"] == "x1"
    body = c.sent("post", "/api/hub/assoc/jobs")[0][2]
    assert body == {"mode": "M1", "a": SET_A, "b": SET_B, "options": {"nPerm": 200}, "datasets": ["dsA"], "label": "FP3 vs scan"}
    jobs = c.run_association([{"a": SET_A, "b": SET_B}, (SET_B, SET_A)], mode="M4")
    assert len(jobs) == 2 and [x[2]["mode"] for x in c.sent("post", "/api/hub/assoc/jobs")[1:]] == ["M4", "M4"]
    c.run_association(SET_A, mode="M2", response={"kind": "phasing"})
    assert "b" not in c.sent("post", "/api/hub/assoc/jobs")[-1][2]
    with pytest.raises(ValueError, match="needs feature B"):
        c.run_association(SET_A)
    with pytest.raises(ValueError, match="one association at a time"):
        c.run_association([(SET_A, SET_B), (SET_A, SET_B)], wait=False)
    c.get_association_runs(), c.get_association_run("x1"), c.cancel_association("x1"), c.get_association_modes()
    assert [x[:2] for x in c.calls[-4:]] == [("get", "/api/hub/assoc/jobs"), ("get", "/api/hub/assoc/jobs/x1"),
                                            ("delete", "/api/hub/assoc/jobs/x1"), ("get", "/api/hub/assoc/modes")]


def test_association_body_passes_the_servers_validation():
    from services.hub.assoc import normalize_request
    c = Hub()
    c.run_association((SET_A, SET_B), options={"maxDistance": 800}, group={"kind": "dataset"})
    defn = normalize_request(c.sent("post", "/api/hub/assoc/jobs")[0][2])
    assert defn["mode"] == "M1" and defn["options"]["maxDistance"] == 800 and defn["group"] == {"kind": "dataset"}


def test_run_differential_folds_class_refs_into_features():
    c = Hub({"post /api/plots/differential": {"success": True, "rows": []}})
    refs = [{"kind": "fp-class", "source": "c1", "id": "class_003", "dataset_id": d, "label": "Class 003", "chrom": "chrS",
             "start": 1000, "end": 1040} for d in ("dsA", "dsB")]
    row = {"family": "class_011", "name": "Class 011", "start": 1200, "end": 1230,
           "refs": [{"kind": "fp-class", "source": "c1", "id": "class_011", "dataset_id": "dsA", "chrom": "chrS", "start": 1200, "end": 1230}]}
    c.run_differential("dsA", {"label": "B", "datasets": ["dsB"], "reads": {"dsB": ["r1"]}}, refs + [row],
                       test="chi2", density_match=True)
    body = c.sent("post", "/api/plots/differential")[0][2]
    assert body["groups"] == {"A": {"label": "dsA", "datasets": ["dsA"]}, "B": {"label": "B", "datasets": ["dsB"], "reads": {"dsB": ["r1"]}}}
    assert [f["label"] for f in body["features"]] == ["Class 011", "Class 003"]
    assert body["features"][1]["refs"] == [{"kind": "fp-class", "source": "c1", "id": "class_003", "dataset_id": d} for d in ("dsA", "dsB")]
    assert body["test"] == "chi2" and body["density_match"] is True and body["min_reads"] == 5
    with pytest.raises(ValueError, match="needs datasets"):
        c.run_differential({"label": "A"}, "dsB", refs)
    with pytest.raises(ValueError, match="Give features"):
        c.run_differential("dsA", "dsB", [])


def test_differential_body_passes_the_servers_validation():
    """run_differential's own checks (before any state is read) accept the body."""
    from services import differential_run as dr
    c = Hub()
    c.run_differential(["dsA", "dsC"], ["dsB", "dsD"], [{"kind": "fp-class", "source": "c1", "id": "class_003", "dataset_id": "dsA"}],
                       replicate_aware=True)
    body = c.sent("post", "/api/plots/differential")[0][2]

    class Stop(Exception):
        pass

    def stop(*a, **k):
        raise Stop()
    orig = dr._states_for
    dr._states_for = stop
    try:
        with pytest.raises(Stop):
            dr.run_differential(object(), body)      # validation passed: it went on to read the states
    finally:
        dr._states_for = orig


# ---------------------------------------------------------------- Quantify

def test_quantify_refusals_say_what_works_instead():
    c = Hub()
    with pytest.raises(ValueError, match="windows or hits"):
        c.quantify(hits=[{"chrom": "chrS", "start": 1, "end": 2}], windows=[{"window": [-1, 1]}])
    with pytest.raises(ValueError, match="bounds must be one of"):
        c.quantify({"bounds": "nope"})
    with pytest.raises(NotImplementedError, match="Quantify by selection"):
        c.quantify_window(comparison="selection")
    with pytest.raises(ValueError, match="comparison must be"):
        c.quantify(comparison="nope")
    assert not c.calls


def test_quantify_by_selection_goes_through_the_twin_with_golden_values():
    """comparison='selection' (P5): the hub Quantify tab's table from the classes' states, through the twin; the
    values are the browser engine's (tests/fixtures/window_quant/selection_golden.json)."""
    from test_window_quant_twin import SEL_GOLDEN, close, jsonish

    def uncoloured(golden):   # the golden's datasets carry the browser panels' colours; the client has none
        return {**golden, "result": {**golden["result"], "groups": [{k: v for k, v in g.items() if k != "color"} for g in golden["result"]["groups"]]}}
    combo = next(x for x in json.loads((FIX / "input.json").read_text())["combinations"] if x["name"] == "fp_two_datasets_geometry_matched")
    want = uncoloured(SEL_GOLDEN["first_class_carriers_two_datasets"])
    c = Hub({"post /api/features/states": combo["states"]})
    c._datasets = [{"id": "dsA", "label": "Sample dsA"}, {"id": "dsB", "label": "Sample dsB"}]
    out = c.quantify(comparison="selection", classes=combo["refs"])
    assert [x[1] for x in c.calls] == ["/api/features/states"]
    close(jsonish(out["result"]), want["result"], "selection")
    assert [g["id"] for g in out["groups"]] == [g["id"] for g in want["groups"]] and out["counts"] == want["counts"]
    assert out["comparison"] == "selection" and out["tsv"].startswith("# Quantify by selection: FP003, FP011, G1; groups from FP003 carriers")
    # Every combination, a measure by short name, states given (no request), the TSV written.
    c2 = Hub()
    c2._datasets = c._datasets
    every = uncoloured(SEL_GOLDEN["every_combination_measures_given"])
    out2 = c2.quantify({"comparison": "selection", "selectionGroupBy": ["*"], "measures": ["FP011"], "compare": "diff"},
                       classes=combo["refs"], states=combo["states"])
    assert not c2.calls
    close(jsonish(out2["result"]), every["result"], "every")
    # The browser's selection when no classes are given; nothing selected says what to do.
    sel = Hub({"post /api/features/states": combo["states"]})
    sel._datasets = c._datasets
    sel.get_feature_selection = lambda: {"classes": [{"short": "FP003", "refs": combo["refs"][:2]}, {"short": "FP011", "refs": combo["refs"][2:4]},
                                                     {"short": "G1", "refs": combo["refs"][4:]}]}
    close(jsonish(sel.quantify(comparison="selection")["result"]), want["result"], "from the browser's selection")
    empty = Hub()
    empty.get_feature_selection = lambda: {"classes": []}
    with pytest.raises(ValueError, match="no classes selected"):
        empty.quantify(comparison="selection")
    with pytest.raises(ValueError, match="Layer measures by selection"):
        Hub().quantify(comparison="selection", classes=combo["refs"], states=combo["states"], measures=["layer:nuc"])
    with pytest.raises(NotImplementedError, match="selected hits"):
        Hub().quantify(comparison="selection", classes=combo["refs"], states=combo["states"], hits=[{"chrom": "chrS", "start": 1, "end": 9}])
    with pytest.raises(NotImplementedError, match="selected hits"):
        Hub().quantify({"comparison": "selection", "bounds": "hits"}, classes=combo["refs"], states=combo["states"])
    with pytest.raises(NotImplementedError, match="drawn by the browser"):
        out.figure()
    with pytest.raises(ValueError, match="not_covered"):
        Hub().quantify(comparison="selection", classes=combo["refs"], states=combo["states"], not_covered="x")


def test_quantify_over_hits_sends_them_and_its_reply_refuses_a_figure():
    """bounds='hits' (HUB_32 P6): quantify(spec, hits=[...]) sends the hits (a query_hits() row's hit unwrapped,
    from/to as start/end); the reply's figure() is a refusal. The table itself: tests/test_window_quant_hits.py."""
    seen = {}

    class Q(Hub):
        def _post_json_or_raise(self, path, body, timeout=1800):
            seen.update(path=path, body=body)
            return {"result": {"cells": [], "hits": []}, "tsv": ""}

        def _meta_numbers_body(self, *a):
            return {}
    out = Q().quantify({"measures": ["layer:nuc"]}, hits=[{"hit": {"chrom": "chrS", "start": 1, "end": 9, "hit_id": "a"}},
                                                         {"chrom": "chrS", "from": 20, "to": 30, "label": "B"}])
    assert seen["path"] == "/api/meta_locus/quantify"
    assert seen["body"]["hits"] == [{"chrom": "chrS", "start": 1, "end": 9, "hit_id": "a", "id": "a"},
                                    {"chrom": "chrS", "start": 20, "end": 30, "label": "B"}]
    with pytest.raises(NotImplementedError, match="drawn by the browser"):
        out.figure()


def test_set_quant_spec_takes_bounds_hits_and_its_options():
    c = Hub()
    c.set_quant_spec(bounds="hits", hit_union=True, hit_cap=50)
    assert c.calls[-1][2]["window_quant"]["spec"] == {"bounds": "hits", "hitUnion": True, "hitCap": 50}
    with pytest.raises(ValueError, match="bounds must be one of"):
        c.set_quant_spec(bounds="everywhere")


def test_quantify_goes_through_quantify_window():
    seen = {}

    class Q(Hub):
        def quantify_window(self, **kw):
            seen.update(kw)
            return {"result": {"cells": []}}
    out = Q().quantify({"measures": ["layer:nuc"], "comparison": "clusters"}, seed=3,
                       bounds={"meta_locus": "p1", "window": [-200, 50]}, out_tsv="x.tsv")
    assert out == {"result": {"cells": []}}
    assert seen["spec"] == {"measures": ["layer:nuc"], "comparison": "clusters", "seed": 3}
    assert seen["bounds"] == {"meta_locus": "p1", "window": [-200, 50]} and seen["out_tsv"] == "x.tsv"


def test_quantify_by_selection_reads_the_browsers_inputs():
    """The browser's selection replays with the browser's inputs: its class-selection parameters (k cap, Not covered)
    and the read settings its states request carries (signal filters, all reads), so both compute the same groups."""
    combo = next(x for x in json.loads((FIX / "input.json").read_text())["combinations"] if x["name"] == "fp_two_datasets_geometry_matched")
    classes = [{"short": "FP003", "refs": combo["refs"][:2]}, {"short": "FP011", "refs": combo["refs"][2:4]}, {"short": "G1", "refs": combo["refs"][4:]}]
    query = {"signal_filters": '{"hideBackground":true}', "hide_uncalled": "false"}
    sel = Hub({"post /api/features/states": combo["states"]})
    sel.get_feature_selection = lambda: {"classes": classes, "params": {"max_k": 6, "not_covered": "exclude"}, "states_query": query}
    out = sel.quantify(comparison="selection")
    assert [(x[1], x[3]) for x in sel.calls] == [("/api/features/states", query)]
    assert out["header"][0].endswith("not covered: exclude") and not any(g["id"].startswith("sel:na|") for g in out["groups"])
    # A value given in the call wins over the browser's.
    again = Hub({"post /api/features/states": combo["states"]})
    again.get_feature_selection = sel.get_feature_selection
    assert again.quantify(comparison="selection", not_covered="separate")["header"][0].endswith("not covered: separate")
    capped = Hub({"post /api/features/states": combo["states"]})
    capped.get_feature_selection = lambda: {"classes": classes, "params": {"max_k": 2, "not_covered": "separate"}}
    with pytest.raises(ValueError, match="3 classes"):
        capped.quantify(comparison="selection")


def test_quantify_by_selection_leaves_out_the_browsers_hidden_reads():
    """Parity with the browser's Quantify by selection (selectionSource.ts withoutHiddenReads): reads hidden with Hide
    read in the browser's panels (the snapshot's hidden_reads) are left out of the states, also by a lifted key's QNAME."""
    from services.window_quant_selection import without_hidden_reads
    key = 'lift-record:v1 ' + json.dumps(["lib.bam", "r5", "chr1", 100])
    states = {"features": [], "by_dataset": {"dL": {key: "1", "r6": "0"}, "dB": {"r5": "1"}}}
    assert without_hidden_reads(states, {"dL": ["r5"]})["by_dataset"] == {"dL": {"r6": "0"}, "dB": {"r5": "1"}}
    assert without_hidden_reads(states, {}) is states
    combo = next(x for x in json.loads((FIX / "input.json").read_text())["combinations"] if x["name"] == "fp_two_datasets_geometry_matched")
    classes = [{"short": "FP003", "refs": combo["refs"][:2]}, {"short": "FP011", "refs": combo["refs"][2:4]}, {"short": "G1", "refs": combo["refs"][4:]}]
    ds, reads = next(iter(combo["states"]["by_dataset"].items()))
    hidden_read = next(iter(reads))
    plain = Hub({"post /api/features/states": combo["states"]})
    plain.get_feature_selection = lambda: {"classes": classes}
    hid = Hub({"post /api/features/states": combo["states"]})
    hid.get_feature_selection = lambda: {"classes": classes, "hidden_reads": {ds: [hidden_read]}}
    n = lambda out: sum(c.get("n") or 0 for c in out["result"]["cells"])  # noqa: E731
    assert n(hid.quantify(comparison="selection")) < n(plain.quantify(comparison="selection"))


def test_set_quant_spec_accepts_selection_and_its_grouping():
    c = Hub()
    c.set_quant_spec(comparison="selection", selection_group_by="fp-class|c1|class_003|*")
    endpoint, body = c.calls[-1][1], c.calls[-1][2]
    assert endpoint == "/api/jupyter/settings"
    assert body["window_quant"]["spec"] == {"comparison": "selection", "selectionGroupBy": ["fp-class|c1|class_003|*"]}
    c.set_quant_spec(comparison="datasets")
    assert c.calls[-1][2]["window_quant"]["spec"] == {"comparison": "datasets"}
    with pytest.raises(ValueError, match="comparison must be one of"):
        c.set_quant_spec(comparison="by-gene")


def test_hub_request_raises_with_the_servers_message():
    app = FastAPI()

    @app.post("/api/footprint/consensus/jobs")
    def busy(request: dict):
        from fastapi import HTTPException
        raise HTTPException(status_code=422, detail="A consensus job is already running in this session; cancel it or wait")
    with pytest.raises(HubRequestError, match="already running") as info:
        AppClient(app).find_classes()
    assert info.value.status == 422 and info.value.path == "/api/footprint/consensus/jobs"


def test_open_plot_differential_opens_the_hub_tab_and_says_so():
    """3.2 (P5): Differential left the Plots builder; open_plot(type="differential") sends the plot as before (the
    browser opens the hub's Compare › Differential with it) and the reply carries a note."""
    c = Hub()
    out = c.open_plot(type="differential", group_by="cluster", diff={"features": "peaks"})
    assert c.calls[-1][1:3] == ("/api/jupyter/settings", {"plot": {"type": "differential", "groupBy": "cluster", "diff": {"features": "peaks"}}})
    assert out["success"] is True and "Feature hub" in out["note"] and "Compare › Differential" in out["note"]
    assert "run_differential" in out["note"]
    assert "note" not in c.open_plot(type="metaprofile")
