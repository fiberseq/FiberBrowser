"""BrowserClient's feature-hub methods against the real server app on the tracked demo BAM (3.2 API parity).

tests/test_browser_client_hub32.py checks the requests with no server; here the client drives the FastAPI app
(server.app, through Starlette's TestClient) on real DddA data: Find classes (lattice recaller) → the class table and
its TSV → one class's reads → per-read states → Combinations (the Python twin) → Differential between two halves of
the reads. The NFR pack is part of this build, so its methods reach the routes (no refusal).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from browser_client import BrowserClient
from conftest import auth_headers

DEMO_BAM = Path(__file__).resolve().parents[1] / "browser" / "data" / "demo" / "napa_ddda.bam"
# One recaller tile (~25 s on 2 cores) with several classes at the browser's default Min footprints (5), on FiberHMM
# 3.2.2 and 3.3.x: Find classes follows the read filters (3.1.3), as tests/test_consensus_http_roundtrip.py's tile.
REGION = dict(chrom="chr19", start=47515300, end=47515600)

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not DEMO_BAM.exists(), reason="tracked demo BAM browser/data/demo/napa_ddda.bam missing"),
]


class _Session:
    def __init__(self, http):
        self.http, self.headers = http, {}

    def _call(self, method, url, **kw):
        kw.pop("timeout", None)
        return getattr(self.http, method)(url, **kw)

    def get(self, url, **kw):
        return self._call("get", url, **kw)

    def post(self, url, **kw):
        return self._call("post", url, **kw)

    def delete(self, url, **kw):
        return self._call("delete", url, **kw)


class AppClient(BrowserClient):
    def __init__(self, http):
        self.url, self.token = "", None
        self._session = _Session(http)


@pytest.fixture
def hub(standalone_app):
    import server as srv
    from plugins import init_context
    from state import runtime_state
    from state.browser_state import BrowserState
    from state.runtime_state import set_browser_state
    previous, previous_runtime = srv.state, runtime_state._state
    state = BrowserState(None, None, None, None)
    state.add_dataset("demo", str(DEMO_BAM), "demo")
    srv.state = state
    set_browser_state(state)
    init_context(state)
    try:
        yield AppClient(TestClient(standalone_app, headers=auth_headers()))
    finally:
        srv.state = previous
        set_browser_state(previous_runtime)
        init_context(previous)


def test_find_classes_to_combinations_and_differential_through_the_client(hub, tmp_path):
    job = hub.find_classes(datasets=["demo"], parameters={"compute": {"cores": 2}}, timeout=600, poll_interval=0.5, **REGION)
    assert job["status"] == "complete", job.get("message")
    assert job["request"]["region_source"] == "custom" and job["request"]["parameters"]["cr"]["engine"] == "lattice_recaller"

    classes = hub.get_classes()
    assert len(classes) == job["summary"]["demo"]["classes"] >= 2
    first = classes[0]
    assert first["name"].startswith("Class ") and first["refs"][0]["source"] == job["job_id"]
    assert first["pooled"]["demo"]["molecules"] > 0

    text = Path(hub.export_classes_tsv(str(tmp_path / "classes.tsv"))).read_text().splitlines()
    assert text[0].startswith(f"# analysed: chr19:{REGION['start']:,}-{REGION['end']:,}") and text[2].startswith("class\tclass_id\tstart")
    assert sum(1 for line in text[3:] if line) >= len(classes)

    reads = hub.get_class_reads(first["family"], "demo")
    assert reads["read_ids"]

    two = classes[:2]
    states = hub.get_feature_states(two)
    assert len(states["features"]) == 2 and states["by_dataset"]["demo"]
    combos = hub.get_combinations(two, states=states)
    assert combos["datasets"] == ["demo"] and combos["matched"] is False
    callable_ = combos["byDataset"]["demo"]["callable"]
    assert callable_ > 0 and sum(r["perDataset"]["demo"]["count"] for r in combos["rows"]) == callable_
    # Members of class 1 among callable reads equal the carriers' combinations (the twin on the server's states).
    carriers = sum(r["perDataset"]["demo"]["count"] for r in combos["rows"] if r["key"][0] == "1")
    assert carriers == sum(1 for k in combos["keyOf"]["demo"].values() if k[0] == "1")

    names = sorted(states["by_dataset"]["demo"])
    half = len(names) // 2
    diff = hub.run_differential({"label": "first", "datasets": ["demo"], "reads": {"demo": names[:half]}},
                                {"label": "second", "datasets": ["demo"], "reads": {"demo": names[half:]}}, two, min_reads=1)
    assert len(diff["rows"]) == 2 and {r.get("label") for r in diff["rows"]} == {c["name"] for c in two}


def test_nfr_methods_reach_the_pack_routes(hub):
    assert hub.list_nfr_runs() == []
    with pytest.raises(ValueError, match="run find_nfrs"):
        hub.get_nfrs()


# ---------------------------------------------------------------- nucleosomes on a real compute

def test_nucleosome_analyses_through_the_client_on_a_real_compute(tmp_path, monkeypatch):
    """Analyse → regularity → geometries → patches → spacing through the client, on the synthetic chromatin BAM
    (FiberHMM's nuc module decodes it); two named analyses over two windows both stay readable."""
    pytest.importorskip("fiberhmm.scan.modules.nuc")
    from types import SimpleNamespace as NS
    from fastapi import FastAPI
    from models.domain import Dataset
    from nuc_fixtures import chromatin_bam
    from routers.nuc import router
    from services.nuc.regularity import clear_references
    from services.nuc.store import STORE
    from state.browser_state import BrowserState
    from state.dependencies import get_state
    contig, length = "chrR", 70_000
    bam = chromatin_bam(tmp_path / "chromatin.bam", contig=contig, length=length)
    monkeypatch.setenv("FIBERBROWSER_SCAN_CACHE_DIR", str(tmp_path / "cache"))
    STORE.clear()
    clear_references()
    st = BrowserState(None)
    ds = Dataset("ds0", bam, label="Synthetic")
    ds.available_layers = {"footprint": True}
    st.datasets = {"ds0": ds}
    st.chroms = [NS(name=contig, size=length)]
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_state] = lambda: st

    class NucClient(AppClient):
        def get_datasets(self):
            return [{"id": "ds0", "label": "Synthetic"}]

        def get_region(self):
            return {"chrom": contig, "start": 20_000, "end": 45_000}

    try:
        with TestClient(app) as http:
            c = NucClient(http)
            settings = {"calibration": "self", "calibration_population": 300}
            job = c.analyse_nucleosomes(parameters=settings, workers=2, timeout=300, poll_interval=0.2)
            assert job["status"] == "complete", job
            other = c.analyse_nucleosomes("left", parameters=settings, workers=2, chrom=contig, start=20_000, end=32_000,
                                          timeout=300, poll_interval=0.2)
            assert other["status"] == "complete", other
            listing = c.list_nuc_analyses()
            assert listing["active"] == "left" and {a["id"] for a in listing["analyses"]} == {"current", "left"}

            reg = c.get_regularity("current")
            o = reg["observations"][0]
            assert "error" not in o and o["molecules"] > 10 and 150 < o["summary"]["repeatLength"] < 230
            left = c.get_regularity("left")["observations"][0]
            assert "error" not in left and left["obsId"] == "py:left:ds0"

            geo = c.get_geometries("current", patch_params={"min_share": 0.02})
            assert geo["nMolecules"] > 10 and geo["nPatches"] > 0 and geo["geometries"]
            patches = c.get_patches("current", patch_params={"min_share": 0.02})
            assert patches["nPatches"] == geo["nPatches"] and "geometries" not in patches
            scored = c.get_patches("current", score=[{"key": "k", "type": "regular", "chrom": contig, "start": 24_000, "end": 26_000}])
            assert scored["observations"][0]["patches"]["k"]["n"] > 0
            spacing = c.get_spacing("current")["observations"][0]
            assert "error" not in spacing and sum(spacing["spacing"]["nrl"]["counts"]) > 0
    finally:
        for job in list(getattr(st, "nuc_jobs", {}).values()):
            job["_thread"].join(timeout=30)
        STORE.clear()
        clear_references()
