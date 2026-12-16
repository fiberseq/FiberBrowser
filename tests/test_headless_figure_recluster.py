"""Re-clustering a session for scripted figures: deterministic, balanced, stored in the session, drawn as stored."""
from __future__ import annotations

import copy

import pytest

import headless_figure_data as hfd
from test_headless_figure_options import by_dataset, paths, render, state  # noqa: F401  (fixtures)


def recluster(state, session, **fields):
    from models.requests import RenderClusterRequest
    from services.figure.recluster import recluster_request
    return recluster_request(RenderClusterRequest(session=copy.deepcopy(session), **fields), state, None)


def _assignments(reply):
    return {r["state_key"]: r["assignments"] for r in reply["results"]}


def test_same_seed_same_assignments(state, paths):
    first = recluster(state, hfd.session(paths), method="kmeans", k=3, seed="fig-seed")
    again = recluster(state, hfd.session(paths), method="kmeans", k=3, seed="fig-seed")
    assert _assignments(first) == _assignments(again)
    assert first["session"]["frontend"]["clusterAssignments"] == again["session"]["frontend"]["clusterAssignments"]
    for r in first["results"]:
        assert set(r["cluster_counts"]) <= {"0", "1", "2"} and r["clustered_read_count"] > 0
    # Canonical labels: 0 is the largest cluster over all panels.
    totals = {}
    for r in first["results"]:
        for c, n in r["cluster_counts"].items():
            totals[c] = totals.get(c, 0) + n
    assert totals["0"] == max(totals.values())


def test_balanced_fit_over_panels(state, paths):
    reply = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s")
    record = reply["cluster"]
    covering = [r["covering_read_count"] for r in reply["results"]]
    assert record["balanced"] is True and record["balanced_fit_reads"] == min(covering)
    assert reply["session"]["headless_cluster"]["seed"] == "s"


def test_features_from_a_bed_interval_separate_open_and_closed_reads(state, paths):
    reply = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s", features=[list(hfd.OPEN_LOCUS)])
    for r in reply["results"]:
        seed = dict((d[0], d[3]) for d in hfd.DATASETS)[r["dataset_id"]]
        names = hfd.read_names(seed)
        closed = {names[k] for k in range(60) if hfd.OPEN_WIDTHS[k % len(hfd.OPEN_WIDTHS)] == 0}
        groups = {}
        for rid, c in r["assignments"].items():
            groups.setdefault(c, set()).add(rid)
        assert sorted(map(len, groups.values())) == sorted([len(closed), len(r["assignments"]) - len(closed)])
        assert closed in groups.values()


def test_the_figure_draws_the_new_clusters(state, paths):
    session = hfd.session(paths)
    session["frontend"]["readSortOrder"] = {"ds-a": ["stale-read"]}
    session["frontend"]["clusterTreeNodes"] = {"n1": {"parentId": "root"}}
    session["frontend"]["activeClusterTreeNodeId"] = "n1"
    reply = recluster(state, session, method="kmeans", k=3, seed="s")
    fe = reply["session"]["frontend"]
    assert "ds-a" not in fe["readSortOrder"] and fe["clusterTreeNodes"] == {} and fe["activeClusterTreeNodeId"] is None
    _pdf, manifest = render(state, reply["session"])
    for r in reply["results"]:
        panel = by_dataset(manifest)[r["dataset_id"]]
        assert panel["reads_drawn"] == r["clustered_read_count"]
        assert "unclustered" not in panel["clusters"]
        assert {k: v for k, v in panel["clusters"].items()} == r["cluster_counts"]


def test_tsv_files(tmp_path, state, paths):
    from browser_client import BrowserClient
    reply = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s")
    a, c = BrowserClient.write_cluster_tsv(reply["results"], str(tmp_path / "clusters.tsv"))
    rows = (tmp_path / "clusters.tsv").read_text().splitlines()
    assert rows[0] == "panel\tdataset_id\tdataset_label\tread_id\tcluster"
    assert len(rows) - 1 == sum(r["clustered_read_count"] for r in reply["results"])
    counts = (tmp_path / "clusters.counts.tsv").read_text().splitlines()
    assert counts[0].startswith("panel\tdataset_id") and len(counts) > 2


def test_bad_inputs(state, paths):
    with pytest.raises(ValueError, match="outside"):
        recluster(state, hfd.session(paths), features=[[100, 200]])
    with pytest.raises(ValueError):
        recluster(state, hfd.session(paths), method="nope")


def test_a_panel_with_no_read_covering_the_features_draws_none(state, paths, monkeypatch):
    """Release audit 3.1.1: with no read covering every feature, the panel was stored with no assignments and no
    filter, so the figure drew its unclustered reads; it draws none now (an empty read filter)."""
    import services.correspondence_clustering as cc
    monkeypatch.setattr(cc, "run", lambda state, req: {"results": {}, "matched": {}})
    reply = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s")
    for r in reply["results"]:
        assert r["clustered_read_count"] == 0
        assert reply["session"]["frontend"]["filteredReadIds"][r["state_key"]] == []
    _pdf, manifest = render(state, reply["session"])
    for r in reply["results"]:
        assert by_dataset(manifest)[r["dataset_id"]]["reads_drawn"] == 0


def test_a_region_reclustering_saves_its_viewport(state, paths):
    """Release audit 3.1.1: recluster_session(region=...) clustered the region but left the session at its old view."""
    session = hfd.session(paths)
    vp = session.get("viewport") or {"chrom": session["frontend"]["chrom"], "start": session["frontend"]["start"], "end": session["frontend"]["end"]}
    region = f"{vp['chrom']}:{vp['start'] + 100}-{vp['end'] - 100}"
    reply = recluster(state, session, method="kmeans", k=2, seed="s", region=region)
    got = reply["session"]["viewport"]
    assert (got["chrom"], got["start"], got["end"]) == (vp["chrom"], vp["start"] + 100, vp["end"] - 100)
    assert reply["session"]["frontend"]["start"] == vp["start"] + 100


def test_every_reclustered_panel_is_limited_to_its_clustered_reads(state, paths):
    """Release audit 3.1.1: only empty panels had an explicit read filter; a large cohort (over the request filter's
    size) drew unassigned reads too. Every panel's filter is its assignments now."""
    reply = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s")
    fe = reply["session"]["frontend"]
    for r in reply["results"]:
        assert fe["filteredReadIds"][r["state_key"]] == sorted(r["assignments"])


def test_a_region_reclustering_keeps_saved_peaks_on_their_chromosome(state, paths):
    session = hfd.session(paths)
    fe0 = session["frontend"]
    vp = session.get("viewport") or {"chrom": fe0["chrom"], "start": fe0["start"], "end": fe0["end"]}
    fe0["peaksByRule"] = {"r1": [{"start": vp["start"] + 10, "end": vp["start"] + 20}]}
    reply = recluster(state, session, method="kmeans", k=2, seed="s", region=f"{vp['chrom']}:{vp['start'] + 100}-{vp['end'] - 100}")
    assert reply["session"]["frontend"]["peaksByRule"]["r1"][0]["chrom"] == vp["chrom"]


def test_hidden_reads_are_never_reclustered_and_saved_read_filters_scope_each_panel(state, paths):
    """Audit 63 B-H10: a panel's hidden reads (Hide read) stay out of the reclustering, and its saved read filter
    scopes its reads; a filter none of whose reads is in the data (a data swap) is left out and reported."""
    base = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s")
    first = base["results"][0]
    key, ids = first["state_key"], sorted(first["assignments"])
    assert len(ids) >= 4
    hidden, kept = ids[:2], ids[2:]
    session = hfd.session(paths)
    session.setdefault("frontend", {}).setdefault("excludedReadIds", {})[key] = hidden
    reply = recluster(state, session, method="kmeans", k=2, seed="s")
    got = {r["state_key"]: r for r in reply["results"]}[key]
    assert not set(hidden) & set(got["assignments"]) and got["hidden_read_count"] == 2
    # a saved read filter scopes the panel
    scoped = hfd.session(paths)
    scoped.setdefault("frontend", {}).setdefault("filteredReadIds", {})[key] = kept[:2]
    reply = recluster(state, scoped, method="kmeans", k=2, seed="s")
    got = {r["state_key"]: r for r in reply["results"]}[key]
    assert set(got["assignments"]) <= set(kept[:2]) and got["saved_read_filter"] == "applied"
    # a filter that names no read of the data now: left out (auto) and said so; "apply" keeps it (nothing clustered)
    swapped = hfd.session(paths)
    swapped.setdefault("frontend", {}).setdefault("filteredReadIds", {})[key] = ["not-a-read-1", "not-a-read-2"]
    reply = recluster(state, swapped, method="kmeans", k=2, seed="s")
    got = {r["state_key"]: r for r in reply["results"]}[key]
    assert got["saved_read_filter"] == "unmatched" and got["clustered_read_count"] > 0
    strict = recluster(state, swapped, method="kmeans", k=2, seed="s", saved_read_filters="apply")
    assert {r["state_key"]: r for r in strict["results"]}[key]["clustered_read_count"] == 0
    ignored = recluster(state, scoped, method="kmeans", k=2, seed="s", saved_read_filters="ignore")
    assert {r["state_key"]: r for r in ignored["results"]}[key]["saved_read_filter"] == "ignored"
    # Codex r8 H1: a filtered-empty population is never widened in auto: an explicit empty filter, a filter whose
    # reads are all hidden, and one whose reads are in the data but filtered out all stay empty ("applied")
    def auto(fe_patch):
        sess = hfd.session(paths)
        for name, value in fe_patch.items():
            sess.setdefault("frontend", {}).setdefault(name, {})[key] = value
        return {r["state_key"]: r for r in recluster(state, sess, method="kmeans", k=2, seed="s")["results"]}[key]
    for patch in ({"filteredReadIds": []},
                  {"filteredReadIds": kept[:1], "excludedReadIds": kept[:1]},
                  {"filteredReadIds": kept[:1] + ["not-a-read"], "excludedReadIds": kept[:1]}):
        got = auto(patch)
        assert got["clustered_read_count"] == 0 and got["saved_read_filter"] == "applied", patch
    # Codex r8 H2: a frozen split panel clusters only its saved reads
    split = hfd.session(paths)
    split.setdefault("frontend", {}).setdefault("splitPanelReads", {})[key] = kept[:3]
    got = {r["state_key"]: r for r in recluster(state, split, method="kmeans", k=2, seed="s", saved_read_filters="apply")["results"]}[key]
    assert 0 < got["clustered_read_count"] <= 3 and set(got["assignments"]) <= set(kept[:3])
    # Codex r9 H1: the presence check ignores ambient signal filters (and display options): reads in the data that
    # the filters hide are not a data swap
    from services.signal_evidence import signal_filters_for_request
    amb = hfd.session(paths)
    amb.setdefault("frontend", {}).setdefault("filteredReadIds", {})[key] = kept[:1]
    with signal_filters_for_request({"excludeUnscored": True, "requireDetectable": True}):
        got = {r["state_key"]: r for r in recluster(state, amb, method="kmeans", k=2, seed="s")["results"]}[key]
    assert got["saved_read_filter"] == "applied" or got["eligible_read_count"], got
    # Codex r9 M1: a large saved filter none of whose reads is in the data is still a data swap
    big = hfd.session(paths)
    big.setdefault("frontend", {}).setdefault("filteredReadIds", {})[key] = [f"absent-read-{i:05d}/ccs" for i in range(1500)]
    got = {r["state_key"]: r for r in recluster(state, big, method="kmeans", k=2, seed="s")["results"]}[key]
    assert got["saved_read_filter"] == "unmatched" and got["clustered_read_count"] > 0
    # its reads are in the data but Min footprints hides them: not a data swap either
    sess = hfd.session(paths)
    sess.setdefault("frontend", {}).setdefault("filteredReadIds", {})[key] = kept[:1]
    sess["frontend"]["minFootprints"] = 100000
    got = {r["state_key"]: r for r in recluster(state, sess, method="kmeans", k=2, seed="s")["results"]}[key]
    assert got["clustered_read_count"] == 0 and got["saved_read_filter"] == "applied"


def test_reclustered_panels_are_one_fit_of_their_own(state, paths):
    """Codex round 1 #24 (shared cluster order): the panels one recluster labels share a new label space, so they
    share one cluster order and are no longer tied to the panels of the fit they came from."""
    session = hfd.session(paths)
    session["frontend"]["clusterLabelSpace"] = {k: "fit:old" for k in session["frontend"].get("clusterAssignments", {})}
    reply = recluster(state, session, method="kmeans", k=2, seed="s")
    spaces = reply["session"]["frontend"]["clusterLabelSpace"]
    keys = [r["state_key"] for r in reply["results"]]
    assert keys and len({spaces[k] for k in keys}) == 1 and spaces[keys[0]] != "fit:old"


def test_reclustering_fits_the_focused_reads_and_drops_split_groups(state, paths):
    """Codex round 2 #16: a panel focused on one cluster was refitted on all its reads, and an SV split's group names
    stayed on the reclustered panel (its order then followed a space of its own)."""
    base = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s")
    first = base["results"][0]
    key, assignments = first["state_key"], first["assignments"]
    focus_cluster = sorted(set(assignments.values()))[0]
    focused_ids = {r for r, c in assignments.items() if c == focus_cluster}
    session = copy.deepcopy(base["session"])
    fe = session["frontend"]
    fe.setdefault("clusterFocus", {})[key] = [focus_cluster]
    fe.pop("filteredReadIds", None)
    fe.setdefault("svSplits", {})[key] = {"sv": "x"}
    fe.setdefault("clusterGroupLabels", {})[key] = {"0": "ref"}
    reply = recluster(state, session, method="kmeans", k=2, seed="s")
    got = {r["state_key"]: r for r in reply["results"]}[key]
    assert set(got["assignments"]) <= focused_ids
    out = reply["session"]["frontend"]
    assert key not in (out.get("svSplits") or {}) and key not in (out.get("clusterGroupLabels") or {})


def test_a_session_whose_view_is_refilled_is_refused(state, paths):
    """Final 3.1.4 audit #5: a saved view with hidden clusters and Fill from all reads on draws the refilled members,
    but reclustering used only the saved fit's reads and restricted the new session to them. Refused, with the way
    out; the same session with the refill off (or nothing hidden) reclusters as before."""
    base = recluster(state, hfd.session(paths), method="kmeans", k=2, seed="s")
    first = base["results"][0]
    key, assignments = first["state_key"], first["assignments"]
    session = copy.deepcopy(base["session"])
    fe = session["frontend"]
    fe.setdefault("clusterFocus", {})[key] = [sorted(set(assignments.values()))[0]]
    fe.pop("filteredReadIds", None)
    # The stored model the browser refills with (a live fit; reclustering clears these).
    fe["clusterModelSignature"] = "sig"
    fe["clusterCentroids"] = {"0": [1.0], "1": [0.0]}
    fe["clusterPeakWidths"] = [1]
    fe["clusterPeakRegions"] = [{"start": 0, "end": 10**9, "mode": "accessibility"}]
    with pytest.raises(ValueError, match="Fill from all reads"):
        recluster(state, session, method="kmeans", k=2, seed="s")
    fe["clusterRefill"] = False
    assert recluster(state, session, method="kmeans", k=2, seed="s")["results"]
