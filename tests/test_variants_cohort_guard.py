"""Guard (Codex audit 63 G5): every Variants route reads the displayed cohort only. An empty panel subset
(``read_ids`` []) or every read hidden (``hidden_read_ids`` / ``hidden_reads``) leaves nothing in any count or summary a
route returns: SV lists, Find, carriers, the SV split (its group counts and evidence counts), SNP linkage, the SNP
scan and Genotype.

Not here: the insertion lens clusters route (a GET; its read subsets and hidden reads are a recorded deferral).

Synthetic data only (tests/sv_fixtures.py)."""
from __future__ import annotations

import pytest

from services import variant_carriers as vc
from services import variants_endpoint as ve
from sv_fixtures import CHROM, VIEW, write_sv_bam

pytestmark = pytest.mark.usefixtures("analyses_with_all_reads")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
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
def native(client, tmp_path):
    r = client.post("/api/datasets/add", json={"path": str(write_sv_bam(tmp_path / "sv.bam")), "label": "guard"})
    assert r.status_code == 200 and r.json()["success"], r.text
    ds = r.json()["dataset"]["id"]
    yield ds
    client.delete(f"/api/datasets/{ds}")


def _post(client, path, body):
    r = client.post(path, json=body)
    assert r.status_code == 200, (path, r.text)
    return r.json()


def _region():
    return {"chrom": CHROM, "start": VIEW[0], "end": VIEW[1]}


def _cluster(client, ds):
    out = _post(client, "/api/variants/svs", {"dataset_id": ds, **_region(), "min_len": 50})
    return next(c for c in out["clusters"] if c["t"] == "I")


def _every_read(client, ds, c):
    out = _post(client, "/api/variants/carriers", {"source": "native", "dataset_id": ds, **_region(), "t": c["t"],
                                                   "ref": c["ref"], "len": c["len"], "include_reads": True})
    names = sorted({r["id"] for r in out["reads"]})
    assert names
    return names


# Each route: (its request for one dataset under a scope, what it counts in its answer).
def _svs(client, ds, c, scope):
    out = _post(client, "/api/variants/svs", {"dataset_id": ds, **_region(), "min_len": 50, **scope})
    return len(out["clusters"]) + int(out.get("n_reads") or 0)


def _find(client, ds, c, scope):
    body = {**_region(), "datasets": [ds]}
    if "read_ids" in scope:
        body["read_ids"] = {ds: scope["read_ids"]}
    if "hidden_read_ids" in scope:
        body["hidden_reads"] = {ds: scope["hidden_read_ids"]}
    out = _post(client, "/api/variants/find", body)
    return sum(int((cell.get("sv") or {}).get("n") or 0) + int((cell.get("sv") or {}).get("carriers") or 0)
               for r in out["rows"] for cell in r["cells"].values())


def _carriers(client, ds, c, scope):
    out = _post(client, "/api/variants/carriers", {"source": "native", "dataset_id": ds, **_region(), "t": c["t"],
                                                   "ref": c["ref"], "len": c["len"], "include_reads": True, **scope})
    raw = out.get("raw") or {}
    return (len(out["reads"]) + sum(out["counts"].values())
            + sum((raw.get("counts") or {}).values() if isinstance(raw.get("counts"), dict) else raw.get("counts") or [])
            + sum((raw.get("evidence_counts") or {}).values()))


def _split(client, ds, c, scope):
    out = _post(client, "/api/sv/split", {"dataset_id": ds, **_region(), "t": c["t"], "ref": c["ref"], "len": c["len"], **scope})
    return sum(out["counts"]) + len(out["assignments"]) + sum((out.get("evidence_counts") or {}).values())


def _linkage(client, ds, c, scope):
    out = _post(client, "/api/variants/sv_linkage", {"dataset_id": ds, **_region(), "t": c["t"], "ref": c["ref"], "len": c["len"],
                                                     "min_depth": 1, **scope})
    return sum(out["counts"].values())


def _genotype(client, ds, c, scope):
    body = {**_region(), "datasets": [ds],
            "refs": [{"kind": "sv", "id": f"I:{c['ref']}:{c['len']}", "dataset_id": ds, "sv": {"t": "I", "ref": c["ref"], "len": c["len"]}}]}
    if "read_ids" in scope:
        body["read_ids"] = {ds: scope["read_ids"]}
    if "hidden_read_ids" in scope:
        body["hidden_reads"] = {ds: scope["hidden_read_ids"]}
    out = _post(client, "/api/variants/genotype", body)
    return sum(int(g.get("n") or g.get("count") or len(g.get("reads") or [])) for d in out["datasets"] for g in d.get("groups") or []
               if g.get("id") not in ("not-informative",))


def _snp_scan(client, ds, c, scope):
    out = _post(client, "/api/variants/snps", {"dataset_id": ds, **_region(), "min_maf": 0.0, "min_depth": 1, **scope})
    return int(out.get("n_reads") or 0) + sum(int(s.get("depth") or 0) for s in out.get("snps") or [])


ROUTES = {"svs": _svs, "find": _find, "carriers": _carriers, "sv_split": _split, "sv_linkage": _linkage,
          "snp_scan": _snp_scan, "genotype": _genotype}


@pytest.mark.parametrize("route", sorted(ROUTES))
@pytest.mark.parametrize("scope_kind", ["empty_subset", "all_hidden"])
def test_g5_every_route_reads_the_displayed_cohort_only(client, native, route, scope_kind):
    c = _cluster(client, native)
    fn = ROUTES[route]
    # (no cache clearing between the requests: an answer cached under every read must not serve the scoped one)
    assert fn(client, native, c, {}) > 0, "the route counts something with every read shown"
    scope = {"read_ids": []} if scope_kind == "empty_subset" else {"hidden_read_ids": _every_read(client, native, c)}
    assert fn(client, native, c, scope) == 0


def test_g6_8_the_sv_split_follows_spanning_reads_only_on_its_view(client, native):
    """Codex audit 63 G6 #8: the split classified reads that do not span the panel's view with Spanning reads only on."""
    c = _cluster(client, native)
    body = {"dataset_id": native, **_region(), "t": c["t"], "ref": c["ref"], "len": c["len"]}
    every = _post(client, "/api/sv/split", body)["assignments"]
    spanning = _post(client, "/api/sv/split?spanning=true", body)["assignments"]
    listed = _post(client, "/api/variants/svs?spanning=true", {"dataset_id": native, **_region(), "min_len": 50})
    # (some reads span the view and keep their group, some do not and leave: neither an empty nor an unchanged answer, G7 #20)
    assert spanning and set(spanning) < set(every), (spanning, every)
    assert {r: every[r] for r in spanning} == spanning
    # (a known molecule spanning the whole view stays; one ending inside it leaves: G8 #13)
    assert "sv/ref0/ccs" in spanning and "sv/ni1/ccs" not in spanning, sorted(spanning)
    assert "n_reads" in listed and len(spanning) <= int(listed["n_reads"])
