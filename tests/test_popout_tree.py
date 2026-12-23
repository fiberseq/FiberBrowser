"""Backend & Python parity tests for the Pop-out Tree (lineage, lazy reopen, trim/undo, sessions,
standalone Save/Open tree whole & branch, missing saved read-ID warning when source BAM changed).
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pandas as pd
import pysam
import pytest
from fastapi.testclient import TestClient

import server as srv
from state.browser_state import BrowserState
from state.dependencies import get_jupyter_state, get_state
from models.domain import JupyterState


def _write_two_window_bam(
    path: Path,
    *,
    prefix: str = "r",
    drop_ids: set[str] | None = None,
    extra_new_ids: int = 0,
) -> dict[str, list[str]]:
    """Create an indexed BAM with reads spanning two distinct synthetic windows on chr1."""
    drop = drop_ids or set()
    header = {
        "HD": {"VN": "1.6", "SO": "coordinate"},
        "SQ": [{"SN": "chr1", "LN": 2_000_000}],
    }
    win1_ids: list[str] = []
    win2_ids: list[str] = []

    def _make_read(name: str, start: int, length: int = 2500) -> pysam.AlignedSegment:
        a = pysam.AlignedSegment()
        a.query_name = name
        a.query_sequence = "A" * length
        a.flag = 0
        a.reference_id = 0
        a.reference_start = start
        a.mapping_quality = 60
        a.cigar = ((0, length),)
        a.query_qualities = pysam.qualitystring_to_array("I" * length)
        nucs = [(p, p + 150) for p in range(60, length - 200, 210)]
        a.set_tag("ns", [s for s, _ in nucs])
        a.set_tag("nl", [e - s for s, e in nucs])
        a.set_tag("as", [300, 1200])
        a.set_tag("al", [200, 200])
        a.set_tag(
            "MA",
            f"{length};nuc.:" + ",".join(f"{s + 1}-{e - s}" for s, e in nucs),
            "Z",
        )
        return a

    records = []
    # Window 1 (GeneA): chr1:100,000-103,800 — 24 reads long enough to overlap Window 2 for nested sub-clustering
    for i in range(24):
        rid = f"{prefix}_locA_{i:02d}"
        win1_ids.append(rid)
        if rid not in drop:
            records.append(_make_read(rid, 101_000 + i * 20, length=6000))
    # Window 2 (GeneB): chr1:104,000-107,500
    for i in range(12):
        rid = f"{prefix}_only2_{i:02d}"
        win2_ids.append(rid)
        if rid not in drop:
            records.append(_make_read(rid, 104_500 + i * 15, length=3500))
    for i in range(extra_new_ids):
        records.append(_make_read(f"{prefix}_brandnew_{i:02d}", 101_000 + i * 10, length=6000))

    records.sort(key=lambda r: (r.reference_id, r.reference_start))
    with pysam.AlignmentFile(str(path), "wb", header=header) as out:
        for rec in records:
            out.write(rec)
    pysam.index(str(path))
    return {"win1": win1_ids, "win2": win2_ids}


def _attach_synthetic_gtf(state: BrowserState) -> None:
    state.gtf_data = {
        "transcripts": pd.DataFrame([
            {"chrom": "chr1", "start": 100_500, "end": 103_500, "gene_name": "GeneA", "biotype": "protein_coding"},
            {"chrom": "chr1", "start": 104_500, "end": 107_000, "gene_name": "GeneB", "biotype": "protein_coding"},
        ])
    }


def _make_client(state: BrowserState) -> TestClient:
    from services.local_auth import auth_headers
    jstate = JupyterState()
    srv.app.dependency_overrides[get_state] = lambda: state
    srv.app.dependency_overrides[get_jupyter_state] = lambda: jstate
    return TestClient(srv.app, headers=auth_headers())


@pytest.fixture
def isolated_pool_dir(tmp_path, monkeypatch):
    pdir = tmp_path / "read_pools"
    pdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FIBERBROWSER_READ_POOL_DIR", str(pdir))
    yield pdir


def test_nested_popout_tree_close_keeps_greyed_lazy_reopen_trim_undo_and_twins(tmp_path, isolated_pool_dir):
    wt_bam = tmp_path / "wt.bam"
    ko_bam = tmp_path / "ko.bam"
    wt_ids = _write_two_window_bam(wt_bam, prefix="wt")["win1"]
    ko_ids = _write_two_window_bam(ko_bam, prefix="ko")["win1"]

    state = BrowserState(None, reference_only=True)
    _attach_synthetic_gtf(state)
    wt = state.add_dataset("wt", str(wt_bam), label="WT")
    ko = state.add_dataset("ko", str(ko_bam), label="KO")
    client = _make_client(state)
    try:
        win_a = {"chrom": "chr1", "start": 100_000, "end": 103_800}
        win_b = {"chrom": "chr1", "start": 104_000, "end": 107_500}

        # 1. Linked two-dataset pop-out at window A (GeneA) -> paired twins
        wt_assign = {rid: (0 if i < 14 else 1) for i, rid in enumerate(wt_ids)}
        ko_assign = {rid: (0 if i < 12 else 1) for i, rid in enumerate(ko_ids)}
        r1 = client.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [
                {"source_dataset_id": wt.id, "cluster_ids": [0], "combine": "union", "mode": "freeze", "origin": win_a, "assignments": wt_assign},
                {"source_dataset_id": ko.id, "cluster_ids": [0], "combine": "union", "mode": "freeze", "origin": win_a, "assignments": ko_assign},
            ],
        })
        assert r1.status_code == 200, r1.text
        pop_wt_c0 = r1.json()["datasets"][0]
        pop_ko_c0 = r1.json()["datasets"][1]
        assert pop_wt_c0["read_pool"]["twin_group_id"]
        assert pop_wt_c0["read_pool"]["twin_group_id"] == pop_ko_c0["read_pool"]["twin_group_id"]
        assert pop_wt_c0["read_pool"]["window_gene_label"] == "GeneA"

        # 2. Nested pop-out of WT·Cluster 0 at window B (GeneB)
        nested_assign = {rid: (1 if i < 7 else 2) for i, rid in enumerate(wt_ids[:14])}
        r2 = client.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [
                {"source_dataset_id": pop_wt_c0["id"], "cluster_ids": [1], "combine": "union", "mode": "freeze", "origin": win_b, "assignments": nested_assign},
            ],
        })
        assert r2.status_code == 200, r2.text
        nested = r2.json()["datasets"][0]
        assert nested["read_pool"]["window_gene_label"] == "GeneB"

        tree = client.get("/api/popout_tree").json()
        assert tree["nodes"][pop_wt_c0["id"]]["parent_id"] == wt.id
        assert tree["nodes"][nested["id"]]["parent_id"] == pop_wt_c0["id"]
        assert tree["nodes"][nested["id"]]["root_dataset_id"] == wt.id
        assert tree["nodes"][pop_wt_c0["id"]]["twin_group_id"] == tree["nodes"][pop_ko_c0["id"]]["twin_group_id"]
        assert tree["nodes"][nested["id"]]["cache_bytes"] > 0

        # 3. Closing pop-out datasets NEVER deletes them from the tree (nodes stay greyed/closed)
        assert client.delete(f"/api/datasets/{pop_wt_c0['id']}").json()["success"] is True
        assert client.delete(f"/api/datasets/{nested['id']}").json()["success"] is True
        tree_closed = client.get("/api/popout_tree").json()
        assert pop_wt_c0["id"] in tree_closed["nodes"]
        assert nested["id"] in tree_closed["nodes"]
        assert tree_closed["nodes"][pop_wt_c0["id"]]["status"] == "closed"
        assert tree_closed["nodes"][nested["id"]]["status"] == "closed"
        assert tree_closed["nodes"][nested["id"]]["count"] == 7

        # 4. Lazily reopen nested grandchild EVEN WHILE its parent pop-out is still closed
        reopened = client.post("/api/popout_tree/open", json={"node_ids": [nested["id"]]}).json()
        assert reopened["success"] is True
        assert reopened["datasets"][0]["id"] == nested["id"]
        assert reopened["datasets"][0]["read_pool"]["membership_digest"] == nested["read_pool"]["membership_digest"]
        assert reopened["datasets"][0]["read_pool"]["count"] == 7
        assert reopened["tree"]["nodes"][nested["id"]]["status"] == "open"
        assert reopened["tree"]["nodes"][nested["id"]]["cache_bytes"] > 0

        # 5. Notes, renames, folders, window rename
        f_res = client.post("/api/popout_tree/folders", json={"name": "Main figures"}).json()
        fid = f_res["folder"]["id"]
        patch_res = client.patch(
            f"/api/popout_tree/nodes/{nested['id']}",
            json={"custom_name": "GeneB active subcluster", "note": "Strong promoter opening", "folder_id": fid},
        ).json()
        assert patch_res["node"]["custom_name"] == "GeneB active subcluster"
        assert patch_res["node"]["note"] == "Strong promoter opening"
        assert patch_res["node"]["folder_id"] == fid
        assert state.datasets[nested["id"]].label == "GeneB active subcluster"

        w_res = client.patch("/api/popout_tree/window_name", json={"window_key": "chr1:100000-103800", "name": "GeneA enhancer"}).json()
        assert w_res["window_names"]["chr1:100000-103800"] == "GeneA enhancer"

        # 6. Trim this on parent pop_wt_c0 -> re-parents nested child to root wt! Undo restores parent link!
        dry = client.post("/api/popout_tree/trim", json={"node_ids": [pop_wt_c0["id"]], "mode": "this", "dry_run": True}).json()
        assert dry["freed"]["datasets"] == 1
        assert dry["freed"]["reads"] == 14
        assert dry["reparented_node_ids"] == [nested["id"]]

        trimmed = client.post("/api/popout_tree/trim", json={"node_ids": [pop_wt_c0["id"]], "mode": "this"}).json()
        assert trimmed["success"] is True
        assert pop_wt_c0["id"] not in trimmed["tree"]["nodes"]
        assert trimmed["tree"]["nodes"][nested["id"]]["parent_id"] == wt.id
        assert trimmed["tree"]["can_undo"] is True

        undone = client.post("/api/popout_tree/undo").json()
        assert undone["success"] is True
        assert pop_wt_c0["id"] in undone["tree"]["nodes"]
        assert undone["tree"]["nodes"][nested["id"]]["parent_id"] == pop_wt_c0["id"]
        assert undone["tree"]["can_redo"] is True

        # 7. Trim branch on open pop_ko_c0 + closed pop_wt_c0 (multi-select) frees open BAM cache + removes descendants
        trim_branch = client.post(
            "/api/popout_tree/trim",
            json={"node_ids": [pop_wt_c0["id"], pop_ko_c0["id"]], "mode": "branch"},
        ).json()
        assert trim_branch["freed"]["datasets"] == 3  # pop_wt_c0 + nested + pop_ko_c0
        assert trim_branch["freed"]["reads"] == 14 + 7 + 12
        assert trim_branch["freed"]["cache_bytes"] > 0
        assert trim_branch["tree"]["nodes"] == {}
        # Original source datasets stay open in browser state!
        assert wt.id in state.datasets and ko.id in state.datasets

        # Undo branch trim restores all 3 pop-outs (and reopens nested & pop_ko_c0 which were open before trim!)
        undone2 = client.post("/api/popout_tree/undo").json()
        assert set(undone2["tree"]["nodes"].keys()) >= {wt.id, ko.id, pop_wt_c0["id"], pop_ko_c0["id"], nested["id"]}
        assert nested["id"] in state.datasets and pop_ko_c0["id"] in state.datasets
        assert pop_wt_c0["id"] not in state.datasets  # was closed before the branch trim!
    finally:
        srv.app.dependency_overrides.clear()


def test_standalone_save_load_whole_and_branch_and_missing_id_warning_and_session_roundtrip(tmp_path, isolated_pool_dir):
    bam_path = tmp_path / "sample.bam"
    ids = _write_two_window_bam(bam_path, prefix="s")["win1"]

    state1 = BrowserState(None, reference_only=True)
    _attach_synthetic_gtf(state1)
    src = state1.add_dataset("src", str(bam_path), label="sample_a")
    c1 = _make_client(state1)
    try:
        win_a = {"chrom": "chr1", "start": 100_000, "end": 103_800}
        assign = {rid: (0 if i < 12 else 1) for i, rid in enumerate(ids)}
        r1 = c1.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [{
                "source_dataset_id": src.id,
                "cluster_ids": [0, 1],
                "combine": "separate",
                "mode": "freeze",
                "origin": win_a,
                "assignments": assign,
            }],
        })
        assert r1.status_code == 200, r1.text
        c0_ds, c1_ds = r1.json()["datasets"]

        # Nested child under c0_ds
        nested_assign = {rid: (0 if i < 6 else 1) for i, rid in enumerate(ids[:12])}
        r2 = c1.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [{
                "source_dataset_id": c0_ds["id"],
                "cluster_ids": [0],
                "combine": "union",
                "mode": "freeze",
                "origin": {"chrom": "chr1", "start": 104_000, "end": 107_500},
                "assignments": nested_assign,
            }],
        })
        assert r2.status_code == 200, r2.text
        nested_ds = r2.json()["datasets"][0]

        # Add a folder and custom rename so session & standalone import verify seq advance + live metadata sync
        f_orig = c1.post("/api/popout_tree/folders", json={"name": "Saved Branch"}).json()["folder"]
        c1.patch(f"/api/popout_tree/nodes/{c0_ds['id']}", json={"custom_name": "Renamed C0", "folder_id": f_orig["id"]})

        # Close c1_ds so we verify both open & closed nodes persist in sessions and standalone exports
        assert c1.delete(f"/api/datasets/{c1_ds['id']}").json()["success"] is True

        # Export whole tree AND export only c0 branch
        whole_tree = c1.post("/api/popout_tree/export", json={}).json()
        branch_tree = c1.post("/api/popout_tree/export", json={"branch_node_id": c0_ds["id"]}).json()

        assert whole_tree["schema"] == "fiberbrowser.popout_tree/1"
        assert whole_tree["scope"] == "whole"
        assert set(whole_tree["nodes"].keys()) == {src.id, c0_ds["id"], c1_ds["id"], nested_ds["id"]}
        assert str(isolated_pool_dir) not in json.dumps(whole_tree)  # NEVER leaks private scratch BAM paths!
        assert len(whole_tree["read_pools"]) >= 3

        assert branch_tree["scope"] == "branch"
        assert set(branch_tree["nodes"].keys()) == {src.id, c0_ds["id"], nested_ds["id"]}
        assert c1_ds["id"] not in branch_tree["nodes"]

        # Export full session (v2.1) and verify closed c1_ds node is included in session["popout_tree"]!
        sess = c1.post("/api/session/export", json={"chrom": "chr1", "start": 100_000, "end": 108_000}).json()
        assert sess["version"] == "2.1"
        assert c1_ds["id"] in sess["popout_tree"]["nodes"]
        assert sess["popout_tree"]["nodes"][c1_ds["id"]]["status"] == "closed"
    finally:
        srv.app.dependency_overrides.clear()

    # Restore full session into a brand-new state2 (verify open + closed tree nodes, custom_name, & seq advance)
    state2 = BrowserState(None, reference_only=True)
    c2 = _make_client(state2)
    try:
        imp = c2.post("/api/session/import", json={"session": sess}).json()
        assert imp["success"] is True
        tree2 = c2.get("/api/popout_tree").json()
        assert set(tree2["nodes"].keys()) == {src.id, c0_ds["id"], c1_ds["id"], nested_ds["id"]}
        assert tree2["nodes"][c1_ds["id"]]["status"] == "closed"
        assert state2.datasets[c0_ds["id"]].label == "Renamed C0"
        # Creating a new folder after import must NOT collide with imported folder_1!
        f_new = c2.post("/api/popout_tree/folders", json={"name": "After Restore"}).json()["folder"]
        assert f_new["id"] != f_orig["id"]
        # Lazily open closed c1_ds from restored session tree!
        reopen_c1 = c2.post("/api/popout_tree/open", json={"node_ids": [c1_ds["id"]]}).json()
        assert reopen_c1["datasets"][0]["read_pool"]["membership_digest"] == c1_ds["read_pool"]["membership_digest"]
    finally:
        srv.app.dependency_overrides.clear()

    # Load standalone whole_tree into fresh state3 with a FRESH empty pool dir -> ZERO eager BAM builds!
    fresh_pool_dir = tmp_path / "lazy_pools"
    fresh_pool_dir.mkdir()
    os.environ["FIBERBROWSER_READ_POOL_DIR"] = str(fresh_pool_dir)
    state3 = BrowserState(None, reference_only=True)
    c3 = _make_client(state3)
    try:
        loaded_ok = c3.post("/api/popout_tree/import", json={"tree": whole_tree}).json()
        assert loaded_ok["success"] is True
        assert loaded_ok["total_missing_reads"] == 0
        assert loaded_ok["warnings"] == []
        # Private BAMs are ONLY a disposable lazily-built cache: none built on tree load!
        assert list(fresh_pool_dir.iterdir()) == []
    finally:
        srv.app.dependency_overrides.clear()

    # Now MODIFY the source BAM on disk: drop 5 of c0's 12 saved read IDs and add 15 brand-new reads!
    dropped = set(ids[:5])
    _write_two_window_bam(bam_path, prefix="s", drop_ids=dropped, extra_new_ids=15)

    state4 = BrowserState(None, reference_only=True)
    c4 = _make_client(state4)
    try:
        loaded_changed = c4.post("/api/popout_tree/import", json={"tree": branch_tree}).json()
        assert loaded_changed["success"] is True
        assert loaded_changed["total_missing_reads"] == 10  # 5 missing in c0_ds (ids[0..4]) + 5 missing in nested_ds (ids[0..4])
        assert c0_ds["id"] in loaded_changed["source_changed_nodes"]
        c0_miss = loaded_changed["missing_reads_by_node"][c0_ds["id"]]
        assert c0_miss["missing"] == 5
        assert c0_miss["expected"] == 12
        assert c0_miss["available"] == 7
        assert any("5 of 12 saved read IDs are missing" in w for w in loaded_changed["warnings"])

        # Open c0_ds lazily after source BAM changed: keeps ONLY the 7 surviving saved read IDs (NO re-clustering, NO new reads!)
        opened = c4.post("/api/popout_tree/open", json={"node_ids": [c0_ds["id"]], "allow_missing": True}).json()
        assert opened["success"] is True
        assert opened["datasets"][0]["read_pool"]["count"] == 7
        detail = c4.get(f"/api/datasets/{c0_ds['id']}/read_pool?include_members=true").json()
        assert set(detail["members"]) == set(ids[5:12])
        assert not any("brandnew" in m for m in detail["members"])
    finally:
        srv.app.dependency_overrides.clear()


def test_python_browser_client_popout_tree_save_load_parity(tmp_path, isolated_pool_dir):
    """Verify Python client.popout_tree(), client.save_tree(), and client.load_tree() parity."""
    from browser_client import BrowserClient

    bam_path = tmp_path / "py_src.bam"
    ids = _write_two_window_bam(bam_path, prefix="py")["win1"]

    with BrowserClient.headless(bam=str(bam_path), timeout=60, quiet=True) as client:
        src_id = client.get_default_dataset_id()
        assert src_id

        win_a = {"chrom": "chr1", "start": 100_000, "end": 103_800}
        assign = {rid: (0 if i < 10 else 1) for i, rid in enumerate(ids)}
        pools = client.pop_out_clusters(
            [0],
            source_dataset=src_id,
            mode="freeze",
            chrom=win_a["chrom"],
            start=win_a["start"],
            end=win_a["end"],
            fit={"results": {src_id: {"assignments": assign}}},
            sync_ui=False,
        )
        assert len(pools) == 1
        pop_id = pools[0]["dataset_id"]

        # 1. client.popout_tree()
        tree = client.popout_tree(include_members=True)
        assert pop_id in tree["nodes"]
        assert tree["nodes"][pop_id]["parent_id"] == src_id
        assert set(tree["nodes"][pop_id]["members"]) == set(ids[:10])

        # 2. client.save_tree(path) — whole and branch
        tree_file = tmp_path / "saved_tree.json"
        saved = client.save_tree(tree_file)
        assert tree_file.is_file()
        assert saved["schema"] == "fiberbrowser.popout_tree/1"
        assert pop_id in saved["nodes"]

        branch_file = tmp_path / "branch_tree.json"
        branch = client.save_tree(branch_file, branch_node_id=pop_id)
        assert branch["scope"] == "branch"
        assert pop_id in branch["nodes"]

        # 3. Modify BAM to drop 3 saved read IDs, then client.load_tree(tree_file) warns with exact missing count!
        _write_two_window_bam(bam_path, prefix="py", drop_ids=set(ids[:3]))
        loaded = client.load_tree(tree_file, merge=False, sync_ui=False)
        assert loaded["success"] is True
        assert loaded["total_missing_reads"] == 3
        assert loaded["missing_reads_by_node"][pop_id]["missing"] == 3
        assert any("3 of 10 saved read IDs are missing" in w for w in loaded["warnings"])


def test_meta_locus_bed_name_grouping_and_missing_source_relink(tmp_path, isolated_pool_dir):
    """Meta-locus pop-out BED name metadata and relinking moved source BAMs via path_mapping."""
    bam_path = tmp_path / "orig_dir" / "meta_src.bam"
    bam_path.parent.mkdir(parents=True)
    ids = _write_two_window_bam(bam_path, prefix="ml")["win1"]

    state = BrowserState(None, reference_only=True)
    src = state.add_dataset("ml_src", str(bam_path), label="K562")
    client = _make_client(state)
    try:
        win_a = {"chrom": "chr1", "start": 100_000, "end": 103_800}
        assign = {rid: (0 if i < 8 else 1) for i, rid in enumerate(ids)}
        r = client.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [{
                "source_dataset_id": src.id,
                "cluster_ids": [0],
                "combine": "union",
                "mode": "freeze",
                "origin": win_a,
                "assignments": assign,
                "meta_locus_name": "CTCF_peaks.bed",
            }],
        })
        assert r.status_code == 200, r.text
        pop_id = r.json()["datasets"][0]["id"]
        tree = client.get("/api/popout_tree").json()
        assert tree["nodes"][pop_id]["meta_locus_name"] == "CTCF_peaks.bed"
        assert tree["nodes"][pop_id]["window_key"] == "meta:CTCF_peaks.bed"

        exported = client.post("/api/popout_tree/export", json={}).json()
    finally:
        srv.app.dependency_overrides.clear()

    # Copy BAM to a new directory and point the exported tree at a nonexistent old path (simulate move)
    moved_bam = tmp_path / "moved_dir" / "meta_src.bam"
    moved_bam.parent.mkdir(parents=True)
    import shutil
    shutil.copy2(bam_path, moved_bam)
    shutil.copy2(str(bam_path) + ".bai", str(moved_bam) + ".bai")

    fake_old = str(tmp_path / "gone_dir" / "meta_src.bam")
    moved_export = json.loads(json.dumps(exported).replace(str(bam_path), fake_old))

    state2 = BrowserState(None, reference_only=True)
    c2 = _make_client(state2)
    try:
        missing_res = c2.post("/api/popout_tree/import", json={"tree": moved_export, "check_only": True}).json()
        assert missing_res["total_missing_reads"] == 8
        assert missing_res["missing_reads_by_node"][pop_id]["source_missing"] is True

        relinked_res = c2.post(
            "/api/popout_tree/import",
            json={"tree": moved_export, "path_mapping": {fake_old: str(moved_bam)}},
        ).json()
        assert relinked_res["success"] is True
        assert relinked_res["total_missing_reads"] == 0
        assert relinked_res["tree"]["nodes"][pop_id]["meta_locus_name"] == "CTCF_peaks.bed"
    finally:
        srv.app.dependency_overrides.clear()


def test_popout_tree_security_concurrency_undo_collision_and_multibam_regressions(tmp_path, isolated_pool_dir):
    """Regression suite covering remote export redaction, scoped undo, ID collision remapping,
    damaged source BAM tolerance, multi-BAM partial recovery, lock ordering, and shared cache refcounts."""
    from services import popout_tree as pt
    from services.local_auth import auth_headers

    bam_a = tmp_path / "a.bam"
    bam_b = tmp_path / "b.bam"
    ids_a = _write_two_window_bam(bam_a, prefix="a")["win1"]
    ids_b = _write_two_window_bam(bam_b, prefix="b")["win1"]
    win_a = {"chrom": "chr1", "start": 100_000, "end": 103_800}
    win_b = {"chrom": "chr1", "start": 104_000, "end": 107_500}

    state = BrowserState(None, reference_only=True)
    _attach_synthetic_gtf(state)
    ds_a = state.add_dataset("ds_a", str(bam_a), label="A")
    ds_b = state.add_dataset("ds_b", str(bam_b), label="B")
    client = _make_client(state)
    try:
        # M2: Unlinked sources passing twin_pair_key="" MUST NOT pair even with identical cluster_ids=[0]
        r_unlinked = client.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [
                {"source_dataset_id": ds_a.id, "cluster_ids": [0], "combine": "union", "mode": "freeze", "origin": win_a,
                 "assignments": {rid: (0 if i < 10 else 1) for i, rid in enumerate(ids_a)}, "twin_pair_key": ""},
                {"source_dataset_id": ds_b.id, "cluster_ids": [0], "combine": "union", "mode": "freeze", "origin": win_a,
                 "assignments": {rid: (0 if i < 10 else 1) for i, rid in enumerate(ids_b)}, "twin_pair_key": ""},
            ],
        }).json()
        pop_a0, pop_b0 = r_unlinked["datasets"]
        t0 = client.get("/api/popout_tree").json()
        assert t0["nodes"][pop_a0["id"]]["twin_group_id"] is None
        assert t0["nodes"][pop_b0["id"]]["twin_group_id"] is None

        # H3: Scoped undo preserves intervening edits (notes, new folder, new pop-out C)
        client.patch(f"/api/popout_tree/nodes/{pop_a0['id']}", json={"note": "Original A note"})
        assert client.post("/api/popout_tree/trim", json={"node_ids": [pop_a0["id"]], "mode": "this"}).json()["success"]
        # Intervening edits AFTER trimming pop_a0:
        client.patch(f"/api/popout_tree/nodes/{pop_b0['id']}", json={"note": "Intervening B note"})
        f_mid = client.post("/api/popout_tree/folders", json={"name": "Intervening Folder"}).json()["folder"]
        pop_c = client.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [{
                "source_dataset_id": ds_a.id, "cluster_ids": [1], "combine": "union", "mode": "freeze", "origin": win_a,
                "assignments": {rid: (0 if i < 10 else 1) for i, rid in enumerate(ids_a)}, "twin_pair_key": "",
            }],
        }).json()["datasets"][0]
        # Undo trim of pop_a0: restores pop_a0 WITHOUT wiping pop_c, f_mid, or pop_b0's note!
        undo_res = client.post("/api/popout_tree/undo").json()
        assert undo_res["success"] is True
        tn = undo_res["tree"]["nodes"]
        assert pop_a0["id"] in tn
        assert pop_c["id"] in tn and pop_c["id"] in state.datasets
        assert tn[pop_b0["id"]]["note"] == "Intervening B note"
        assert any(f["id"] == f_mid["id"] for f in undo_res["tree"]["folders"])

        # H8: Closing pop_a0 and creating another pop-out with the EXACT same source + membership MUST allocate a new ID
        assert client.delete(f"/api/datasets/{pop_a0['id']}").json()["success"] is True
        pop_a0_dup = client.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [{
                "source_dataset_id": ds_a.id, "cluster_ids": [0], "combine": "union", "mode": "freeze", "origin": win_a,
                "assignments": {rid: (0 if i < 10 else 1) for i, rid in enumerate(ids_a)}, "twin_pair_key": "",
            }],
        }).json()["datasets"][0]
        assert pop_a0_dup["id"] != pop_a0["id"]
        t_h8 = client.get("/api/popout_tree").json()
        assert t_h8["nodes"][pop_a0["id"]]["note"] == "Original A note"
        assert t_h8["nodes"][pop_a0["id"]]["status"] == "closed"

        # H1: Remote viewer session export MUST NOT leak closed pop-out history/notes/pools!
        remote_client = TestClient(
            srv.app,
            headers={**auth_headers(), "X-Forwarded-For": "198.51.100.42"},
        )
        remote_sess = remote_client.post("/api/session/export", json={"chrom": "chr1", "start": 100_000, "end": 108_000}).json()
        assert "popout_tree" not in remote_sess
        assert "Original A note" not in json.dumps(remote_sess)

        # M3: Trim this on parent P in S -> P -> C followed by sync_popout_node(C) NEVER re-synthesizes P as a source!
        nested_c = client.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [{
                "source_dataset_id": pop_a0_dup["id"], "cluster_ids": [0], "combine": "union", "mode": "freeze", "origin": win_b,
                "assignments": {rid: 0 for rid in ids_a[:5]}, "twin_pair_key": "",
            }],
        }).json()["datasets"][0]
        assert client.post("/api/popout_tree/trim", json={"node_ids": [pop_a0_dup["id"]], "mode": "this"}).json()["success"]
        pt.sync_popout_node(state, nested_c["id"])
        t_m3 = client.get("/api/popout_tree").json()
        assert pop_a0_dup["id"] not in t_m3["nodes"]
        assert t_m3["nodes"][nested_c["id"]]["parent_id"] == ds_a.id

        # L1: Forked workspace sharing artifact -> dry-run trim in one workspace reports 0 cache_bytes reclaimed!
        forked = BrowserState.fork_for_session(state, include_data=True)
        dry_shared = pt.trim_nodes(state, [nested_c["id"]], mode="this", dry_run=True)
        assert dry_shared["freed"]["cache_bytes"] == 0
        del forked

        # M1 & H2: Merging two independent trees with colliding twin_1/folder_1 and colliding dataset IDs remaps safely
        exp_current = client.post("/api/popout_tree/export", json={}).json()
        # Craft a conflicting tree with same folder_id and different membership under pop_b0["id"]
        other_tree = json.loads(json.dumps(exp_current))
        other_tree["nodes"][pop_b0["id"]]["twin_group_id"] = "twin_99"
        # Change saved members of pop_b0 in other_tree so identity differs from live pop_b0!
        pref = other_tree["nodes"][pop_b0["id"]]["pool_ref"]
        other_tree["read_pools"][pref]["members"] = list(ids_b[:4])
        # First stamp twin_99 onto an existing node in state so merge tests twin collision remapping too
        state.__dict__["_popout_tree"]["nodes"][pop_c["id"]]["twin_group_id"] = "twin_99"
        imp_conflict = client.post("/api/popout_tree/import", json={"tree": other_tree, "merge": True}).json()
        assert imp_conflict["success"] is True
        assert pop_b0["id"] in imp_conflict["id_remap"]
        remapped_b0 = imp_conflict["id_remap"][pop_b0["id"]]
        assert imp_conflict["tree"]["nodes"][remapped_b0]["twin_group_id"] != "twin_99"
        # Live pop_b0 keeps its 10 members untouched!
        assert len(state.__dict__["_popout_tree"]["payloads"][pop_b0["id"]]["members"]) == 10
        assert len(state.__dict__["_popout_tree"]["payloads"][remapped_b0]["members"]) == 4

        # M5: import_tree(..., merge=False) closes live pop-outs outside imported tree & clears undo/redo
        empty_import = client.post("/api/popout_tree/import", json={
            "tree": {"schema": "fiberbrowser.popout_tree/1", "nodes": {}, "folders": [{"id": "f_keep", "name": "KeepOnly", "parent_id": None, "created_at": "2026-01-01T00:00:00Z"}], "window_names": {"chr1:1-100": "SavedWin"}},
            "merge": False,
        }).json()
        assert empty_import["success"] is True
        assert pop_b0["id"] in empty_import["closed_dataset_ids"]
        assert pop_b0["id"] not in state.datasets
        assert empty_import["tree"]["can_undo"] is False

        # L2: Empty folders + window_names persist across session export/import
        sess_meta_only = client.post("/api/session/export", json={"chrom": "chr1", "start": 100_000, "end": 108_000}).json()
        assert "popout_tree" in sess_meta_only
        assert any(f["name"] == "KeepOnly" for f in sess_meta_only["popout_tree"]["folders"])
        assert sess_meta_only["popout_tree"]["window_names"]["chr1:1-100"] == "SavedWin"
    finally:
        srv.app.dependency_overrides.clear()

    # H6: Corrupt/truncated source BAM for a closed node MUST NOT abort session import!
    bad_bam = tmp_path / "corrupt.bam"
    bad_ids = _write_two_window_bam(bad_bam, prefix="bad")["win1"]
    s_bad = BrowserState(None, reference_only=True)
    ds_bad = s_bad.add_dataset("bad_src", str(bad_bam), label="BadSrc")
    cb = _make_client(s_bad)
    try:
        r_bad = cb.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [{
                "source_dataset_id": ds_bad.id, "cluster_ids": [0], "combine": "union", "mode": "freeze", "origin": win_a,
                "assignments": {rid: 0 for rid in bad_ids[:6]},
            }],
        }).json()
        bad_pop_id = r_bad["datasets"][0]["id"]
        cb.delete(f"/api/datasets/{bad_pop_id}")
        sess_bad = cb.post("/api/session/export", json={"chrom": "chr1", "start": 100_000, "end": 108_000}).json()
    finally:
        srv.app.dependency_overrides.clear()

    # Overwrite BAM with garbage bytes (keep file existing so it triggers BAM-open failure)
    bad_bam.write_bytes(b"NOT A VALID BAM FILE")
    s_restore = BrowserState(None, reference_only=True)
    cr = _make_client(s_restore)
    try:
        imp_bad = cr.post("/api/session/import", json={"session": sess_bad}).json()
        assert imp_bad["success"] is True
        assert imp_bad["results"]["popout_tree_missing_reads"] == 6
        assert any("Unreadable" in w for w in imp_bad["results"]["popout_tree_warnings"])
    finally:
        srv.app.dependency_overrides.clear()

    # M7: Multi-BAM node where 1 of 2 source BAMs is missing still verifies & reopens surviving reads!
    s_multi = BrowserState(None, reference_only=True)
    m_bam1 = tmp_path / "m1.bam"
    m_bam2 = tmp_path / "m2.bam"
    m1_ids = _write_two_window_bam(m_bam1, prefix="m1")["win1"]
    m2_ids = _write_two_window_bam(m_bam2, prefix="m2")["win1"]
    ds_m = s_multi.add_dataset("multi", [str(m_bam1), str(m_bam2)], label="Multi")
    cm = _make_client(s_multi)
    try:
        m_assign = {**{r: 0 for r in m1_ids[:5]}, **{r: 0 for r in m2_ids[:5]}}
        r_m = cm.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [{
                "source_dataset_id": ds_m.id, "cluster_ids": [0], "combine": "union", "mode": "freeze", "origin": win_a,
                "assignments": m_assign,
            }],
        }).json()
        mpop_id = r_m["datasets"][0]["id"]
        exp_multi = cm.post("/api/popout_tree/export", json={}).json()
    finally:
        srv.app.dependency_overrides.clear()

    # Point m_bam2 to a nonexistent path while m_bam1 remains intact -> 5 available, 5 missing!
    partial_export = json.loads(json.dumps(exp_multi).replace(str(m_bam2), str(tmp_path / "missing_m2.bam")))
    s_multi2 = BrowserState(None, reference_only=True)
    cm2 = _make_client(s_multi2)
    try:
        imp_m = cm2.post("/api/popout_tree/import", json={"tree": partial_export}).json()
        assert imp_m["success"] is True
        assert imp_m["missing_reads_by_node"][mpop_id]["available"] == 5
        assert imp_m["missing_reads_by_node"][mpop_id]["missing"] == 5
        assert imp_m["missing_reads_by_node"][mpop_id]["source_missing"] is False
        reopen_m = cm2.post("/api/popout_tree/open", json={"node_ids": [mpop_id], "allow_missing": True}).json()
        assert reopen_m["success"] is True
        assert reopen_m["datasets"][0]["read_pool"]["count"] == 5
    finally:
        srv.app.dependency_overrides.clear()

    # M9: Panel-genome session export respects STATE -> CONTEXT lock ordering (no LockOrderError)
    from services import lock_order, panel_genomes
    s_pg = BrowserState(None, reference_only=True)
    ctx = BrowserState(None, reference_only=True)
    object.__setattr__(ctx, "_panel_context", True)
    panel_genomes.contexts(s_pg)["alt_ref"] = ctx
    pg_view = panel_genomes.genome_view(s_pg, "alt_ref")
    cp = _make_client(pg_view)
    prev_check = lock_order.CHECK
    lock_order.CHECK = True
    try:
        resp_pg = cp.post("/api/session/export", json={"chrom": "chr1", "start": 0, "end": 1000})
        assert resp_pg.status_code == 200
    finally:
        lock_order.CHECK = prev_check
        srv.app.dependency_overrides.clear()

    # H4 & H5: Strict post-materialization mismatch rejection + concurrent trim during reopen prevents resurrection!
    s_h5 = BrowserState(None, reference_only=True)
    bam_h5 = tmp_path / "h5.bam"
    h5_ids = _write_two_window_bam(bam_h5, prefix="h5")["win1"]
    ds_h5 = s_h5.add_dataset("src_h5", str(bam_h5), label="H5")
    c_h5 = _make_client(s_h5)
    try:
        r_h5 = c_h5.post("/api/datasets/pop_out_clusters?min_footprints=5", json={
            "sources": [{
                "source_dataset_id": ds_h5.id, "cluster_ids": [0], "combine": "union", "mode": "freeze", "origin": win_a,
                "assignments": {rid: 0 for rid in h5_ids[:6]},
            }],
        }).json()
        h5_pop_id = r_h5["datasets"][0]["id"]
        c_h5.delete(f"/api/datasets/{h5_pop_id}")

        # H4: Force materializer to return only 3 of 6 requested IDs -> allow_missing=False MUST raise 409!
        real_mat = pt.materialize_read_pool_bams

        def _short_mat(*args, **kwargs):
            out = real_mat(*args, **kwargs)
            out["matched_members"] = out["matched_members"][:3]
            return out

        pt.materialize_read_pool_bams = _short_mat
        try:
            with pytest.raises(pt.ReadPoolError) as exc_info:
                pt.open_tree_nodes(s_h5, [h5_pop_id], allow_missing=False)
            assert exc_info.value.status_code == 409
            assert h5_pop_id not in s_h5.datasets
        finally:
            pt.materialize_read_pool_bams = real_mat

        # H5: Trim h5_pop_id while materialization is in flight -> reopen MUST reject (409) and NOT resurrect it!
        def _trim_mid_mat(*args, **kwargs):
            out = real_mat(*args, **kwargs)
            pt.trim_nodes(s_h5, [h5_pop_id], mode="this")
            return out

        pt.materialize_read_pool_bams = _trim_mid_mat
        try:
            with pytest.raises(pt.ReadPoolError) as exc_info2:
                pt.open_tree_nodes(s_h5, [h5_pop_id], allow_missing=True)
            assert exc_info2.value.status_code == 409
            assert h5_pop_id not in s_h5.datasets
            assert h5_pop_id not in pt.get_tree_payload(s_h5)["nodes"]
        finally:
            pt.materialize_read_pool_bams = real_mat
    finally:
        srv.app.dependency_overrides.clear()
