"""Python / headless parity & drift tests for BrowserClient.pop_out_clusters (3.2).

Verifies:
- `BrowserClient.headless` `pop_out_clusters` produces byte-for-byte identical membership digests
  and read counts to the browser UI endpoint payload.
- End-to-end headless workflow: 1 BAM -> cluster_all -> pop_out_clusters(combine="separate") ->
  joint TF cluster_all across both pop-outs -> quantify_window(comparison="datasets") shows two
  separate dataset groups with zero parent-only reads.
- `get_dataset_panels`, `get_read_pool`, `refresh_read_pool` (Follow grows on zoom-out),
  `freeze_read_pool` (stops Follow), and `save_session` / `load_session` round-trip.
"""
from __future__ import annotations

import hashlib
import pytest

from browser_client import BrowserClient
from tests.test_cluster_popout import _write_synthetic_cluster_bam

pytestmark = [pytest.mark.integration]


def _py_digest(ids) -> str:
    return hashlib.sha256("\n".join(sorted({str(r) for r in ids if r})).encode("utf-8")).hexdigest()


def test_python_headless_popout_parity_cocluster_follow_and_session(tmp_path, monkeypatch):
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(tmp_path / "read_pools"))
    bam_path = tmp_path / "wt.bam"
    groups = _write_synthetic_cluster_bam(bam_path, prefix="py")

    with BrowserClient.headless(bam=str(bam_path), timeout=60, quiet=True) as client:
        ds_id = client.get_default_dataset_id()
        assert ds_id

        # 1. Cluster on enhancers X and Y in origin 10_000..11_450.
        fit = client.cluster_all(
            dataset_ids=[ds_id],
            chrom="chr1",
            start=10_000,
            end=11_450,
            spanning=False,
            method="combinatorial",
            peak_regions=[
                {"start": 10_400, "end": 10_700, "mode": "accessibility"},
                {"start": 11_200, "end": 11_400, "mode": "accessibility"},
            ],
            sample_seed="parity-seed",
        )
        assigns = fit["results"][ds_id]["assignments"]
        cid_x = assigns[groups["xonly"][0]]
        cid_xy = assigns[groups["xy"][0]]

        # 2. Pop out two clusters separately via Python client.
        children = client.pop_out_clusters(
            cluster_ids=[cid_x, cid_xy],
            source_dataset=ds_id,
            combine="separate",
            mode="follow",
            membership="current",
            chrom="chr1",
            start=10_000,
            end=11_450,
            sync_ui=False,
        )
        assert len(children) == 2
        by_cid = {c["read_pool"]["cluster_ids"][0]: c for c in children}
        cx, cxy = by_cid[cid_x], by_cid[cid_xy]

        # Exact digest & count parity against canonical SHA-256 and direct UI-style HTTP payload.
        assert cx["count"] == len(groups["xonly"])
        assert cxy["count"] == len(groups["xy"])
        assert cx["membership_digest"] == _py_digest(groups["xonly"])
        assert cxy["membership_digest"] == _py_digest(groups["xy"])

        ui_check = client._post(
            "/api/datasets/pop_out_clusters",
            {
                "sources": [{
                    "source_dataset_id": ds_id,
                    "cluster_ids": [cid_x],
                    "combine": "union",
                    "mode": "freeze",
                    "membership": "current",
                    "origin": {"chrom": "chr1", "start": 10_000, "end": 11_450},
                    "assignments": assigns,
                    "fit_assignments": assigns,
                }]
            },
        )["pools"][0]
        assert ui_check["membership_digest"] == cx["membership_digest"]
        assert ui_check["count"] == cx["count"]
        client.remove_dataset(ui_check["dataset_id"])

        # 3. Inspect get_dataset_panels & get_read_pool.
        panels = client.get_dataset_panels()
        panel_by_ds = {p["dataset_id"]: p for p in panels}
        assert panel_by_ds[cx["dataset_id"]]["pop_out_of"] == ds_id
        pool_detail = client.get_read_pool(cx["dataset_id"], include_members=True)
        assert set(pool_detail["members"]) == set(groups["xonly"])

        # 4. Co-cluster TFs across the TWO pop-outs in ONE fit + quantify_window two dataset groups.
        child_ids = [cx["dataset_id"], cxy["dataset_id"]]
        tf_fit = client.cluster_all(
            dataset_ids=child_ids,
            chrom="chr1",
            start=10_000,
            end=11_450,
            spanning=False,
            method="combinatorial",
            peak_regions=[
                {"start": 10_800, "end": 10_860, "mode": "tf"},
                {"start": 11_000, "end": 11_060, "mode": "tf"},
            ],
            sample_seed="parity-tf-seed",
        )
        parent_only = set(groups["closed"]) | set(groups["filtered"]) | set(groups["outer_xy"])
        assert set(tf_fit["results"][cx["dataset_id"]]["assignments"]) == set(groups["xonly"])
        assert set(tf_fit["results"][cxy["dataset_id"]]["assignments"]) == set(groups["xy"])
        assert set(tf_fit["results"][cx["dataset_id"]]["assignments"]).isdisjoint(parent_only)
        assert set(tf_fit["results"][cxy["dataset_id"]]["assignments"]).isdisjoint(parent_only)

        # Export a session containing the two pop-outs (and verify quantify_window produces two separate
        # dataset groups with exact counts and zero parent-only reads).
        q_sess_path = tmp_path / "quant_session.json"
        client.save_session(str(q_sess_path), chrom="chr1", start=10_000, end=11_450, include_frontend_state=False)
        import json as _json
        q_sess = _json.loads(q_sess_path.read_text(encoding="utf-8"))
        # Restrict session panels to the two pop-outs (mirroring minimized source in UI).
        q_sess["datasets"] = [d for d in q_sess["datasets"] if d["id"] in child_ids]
        q = client.quantify_window(
            bounds={"session": q_sess, "window_genomic": [10_000, 11_450]},
            measures=["layer:tf"],
            comparison="datasets",
            readSource="fetch",
            min_footprints=5,
        )
        qgroups = (q.get("result") or {}).get("groups") or []
        assert len(qgroups) == 2
        assert {g["id"] for g in qgroups} == {f"ds:{cx['dataset_id']}", f"ds:{cxy['dataset_id']}"}
        assert sorted(int(v["used"]) for v in (q.get("sampled") or {}).values()) == [len(groups["xonly"]), len(groups["xy"])]

        # 5. Follow mode grows on zoom-out via refresh_read_pool; freeze stops it.
        # Fit on 10_000..11_600 over peak Y (11_200..11_500), pop out at narrower origin 10_000..11_000
        # (so outer_xy starting at 11_010 is excluded initially), then zoom out to 10_000..12_500!
        fit_y = client.cluster_all(
            dataset_ids=[ds_id],
            chrom="chr1",
            start=10_000,
            end=11_600,
            spanning=False,
            method="combinatorial",
            peak_regions=[{"start": 11_200, "end": 11_500, "mode": "accessibility"}],
            sample_seed="parity-follow-seed",
        )
        cid_y = fit_y["results"][ds_id]["assignments"][groups["xy"][0]]
        f_child = client.pop_out_clusters(
            cluster_ids=[cid_y],
            source_dataset=ds_id,
            mode="follow",
            chrom="chr1",
            start=10_000,
            end=11_000,
            sync_ui=False,
        )[0]
        assert f_child["count"] == len(groups["xy"])
        refreshed = client.refresh_read_pool(f_child["dataset_id"], chrom="chr1", start=10_000, end=12_500)
        assert refreshed["changed"] is True
        assert refreshed["added"] == len(groups["outer_xy"])
        assert refreshed["read_pool"]["count"] == len(groups["xy"]) + len(groups["outer_xy"])

        frozen = client.freeze_read_pool(f_child["dataset_id"])
        assert frozen["read_pool"]["mode"] == "freeze"

        # 6. Session save/load round-trip preserves exact membership digests.
        sess_path = tmp_path / "popout_session.json"
        client.save_session(str(sess_path), chrom="chr1", start=10_000, end=11_450, include_frontend_state=False)
        loaded = client.load_session(str(sess_path))
        assert loaded["success"] is True
        restored_detail = client.get_read_pool(cx["dataset_id"], include_members=True)
        assert restored_detail["read_pool"]["membership_digest"] == cx["membership_digest"]
        assert set(restored_detail["members"]) == set(groups["xonly"])
