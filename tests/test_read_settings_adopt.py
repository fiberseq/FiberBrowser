"""A page that opens on a workspace whose read settings a client already set adopts them (3.1.5).

The three workspace read settings (quality filters, legacy layer inference, read-end footprints) are one per
workspace. A page used to send its own (default) values on load, so a second window (File > New Window, Open in
Web Browser) or a reload replaced what every other open window showed. The GETs now say whether a client set them
(``set``); the page adopts them then, and sends its own only to a workspace nobody has set yet."""
from __future__ import annotations

from test_workspaces import _in, _new, workspaces  # noqa: F401  (fixture)

GETS = ("/api/quality_filters", "/api/legacy_layer_inference", "/api/read_end_footprints")


def test_a_fresh_state_has_no_read_settings_set():
    from services.read_auxiliary_endpoint import (
        get_legacy_layer_inference_payload, get_quality_filters_payload, get_read_end_footprints_payload)
    from state.browser_state import BrowserState
    state = BrowserState(None, None, None, None)
    assert get_quality_filters_payload(state) == {"filters": [], "set": False}
    assert get_legacy_layer_inference_payload(state) == {"enabled": True, "nuc_min_size": 90, "set": False}
    assert get_read_end_footprints_payload(state)["set"] is False


def test_each_setting_is_marked_set_by_its_post(client, workspaces):  # noqa: F811
    assert [client.get(p).json()["set"] for p in GETS] == [False, False, False]
    client.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "zq", "min_value": 200}]})
    body = client.get("/api/quality_filters").json()
    assert body == {"filters": [{"layer": "nuc", "quality_name": "zq", "min_value": 200}], "set": True}
    # Setting the same value as the default still marks it: a page chose it.
    client.post("/api/legacy_layer_inference", json={"enabled": True, "nuc_min_size": 90})
    client.post("/api/read_end_footprints", json={"hide_short": False})
    assert [client.get(p).json()["set"] for p in GETS] == [True, True, True]
    assert client.get("/api/read_end_footprints").json()["hide_short"] is False


def test_a_new_workspace_starts_unset_and_is_set_on_its_own(client, workspaces):  # noqa: F811
    client.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "zq", "min_value": 200}]})
    workspace_id = _new(client)
    assert [client.get(p, headers=_in(workspace_id)).json()["set"] for p in GETS] == [False, False, False]
    client.post("/api/read_end_footprints", json={"hide_short": False}, headers=_in(workspace_id))
    assert client.get("/api/read_end_footprints", headers=_in(workspace_id)).json()["set"] is True
    # The main workspace's own marks are unchanged by the workspace's.
    assert [client.get(p).json()["set"] for p in GETS] == [True, False, False]


# --- the join (Codex r4: one step on the server) ---------------------------------------------------------------
PAGE = {"quality_filters": {"filters": [{"layer": "fire", "quality_name": "aq", "min_value": 230}]},
        "legacy_layer_inference": {"enabled": True, "nuc_min_size": 90},
        "read_end_footprints": {"hide_short": True}}


def test_a_fresh_workspace_takes_the_joining_pages_settings(client, workspaces):  # noqa: F811
    body = client.post("/api/read_settings/join", json=PAGE).json()
    assert body["quality_filters"] == {"filters": [{"layer": "fire", "quality_name": "aq", "min_value": 230}],
                                       "adopted": False, "changed": True}
    assert body["legacy_layer_inference"]["adopted"] is False and body["read_end_footprints"]["adopted"] is False
    assert [client.get(p).json()["set"] for p in GETS] == [True, True, True]


def test_a_joining_page_never_replaces_what_a_client_set(client, workspaces):  # noqa: F811
    client.post("/api/quality_filters", json={"filters": [{"layer": "nuc", "quality_name": "zq", "min_value": 200}]})
    client.post("/api/legacy_layer_inference", json={"enabled": False, "nuc_min_size": 120})
    client.post("/api/read_end_footprints", json={"hide_short": False})
    body = client.post("/api/read_settings/join", json=PAGE).json()
    assert body["quality_filters"] == {"filters": [{"layer": "nuc", "quality_name": "zq", "min_value": 200}],
                                       "adopted": True, "changed": False}
    assert (body["legacy_layer_inference"]["enabled"], body["legacy_layer_inference"]["nuc_min_size"],
            body["legacy_layer_inference"]["adopted"]) == (False, 120, True)
    assert (body["read_end_footprints"]["hide_short"], body["read_end_footprints"]["adopted"]) == (False, True)
    assert client.get("/api/quality_filters").json()["filters"] == [{"layer": "nuc", "quality_name": "zq", "min_value": 200}]


def test_a_join_sends_only_the_settings_it_names(client, workspaces):  # noqa: F811
    body = client.post("/api/read_settings/join", json={"read_end_footprints": {"hide_short": False}}).json()
    assert sorted(body) == ["read_end_footprints", "revision"]
    assert [client.get(p).json()["set"] for p in GETS] == [False, False, True]


def test_filter_layers_are_stored_as_pages_name_them(client, workspaces):  # noqa: F811
    """A page that adopts the server's filters confirms what the server applies (Codex r4 #6)."""
    client.post("/api/quality_filters", json={"filters": [
        {"layer": "nucleosome", "quality_name": "nq", "min_value": 200},
        {"layer": "msp", "quality_name": "aq", "min_value": 100},
        {"layer": "*", "quality_name": "tq", "min_value": 50}]})
    assert [f["layer"] for f in client.get("/api/quality_filters").json()["filters"]] == ["nuc", "fire", "*"]


def test_a_genome_view_marks_its_workspace(tmp_path):
    """A first write through panel_genome=... marks the workspace, not the request's view (Codex r4 #7)."""
    from services import panel_genomes
    from services.read_auxiliary_endpoint import read_settings_set, set_read_end_footprints_payload
    from state.browser_state import BrowserState
    state = BrowserState(None, None, None, None)
    ctx = panel_genomes._empty_context()
    state.genome_contexts = {"fasta:other": ctx}
    view = panel_genomes.genome_view(state, "fasta:other")
    set_read_end_footprints_payload(view, {"hide_short": False})
    assert "read_end_footprints" in read_settings_set(state)
    assert "read_end_footprints" in read_settings_set(panel_genomes.genome_view(state, "fasta:other"))


def test_a_fork_of_a_marked_state_starts_unmarked():
    """The mark is per state: a session or workspace forked from one a client set starts unset."""
    from services.read_auxiliary_endpoint import read_settings_set, set_quality_filters_payload
    from state.browser_state import BrowserState
    template = BrowserState(None, None, None, None)
    set_quality_filters_payload(template, {"filters": []})
    assert "quality_filters" in read_settings_set(template)
    fork = BrowserState.fork_for_session(template)
    assert read_settings_set(fork) == set() and "quality_filters" in read_settings_set(template)


def test_the_revision_counts_changes_to_any_read_setting(client, workspaces):  # noqa: F811
    """Open windows compare it on focus and on a poll (3.1.5): it moves only when a setting changes."""
    r0 = client.get("/api/read_settings").json()["revision"]
    nuc = {"filters": [{"layer": "nuc", "quality_name": "zq", "min_value": 200}]}
    assert client.post("/api/quality_filters", json=nuc).json()["revision"] == r0 + 1
    assert client.post("/api/quality_filters", json=nuc).json()["revision"] == r0 + 1  # unchanged
    assert client.post("/api/legacy_layer_inference", json={"enabled": False, "nuc_min_size": 120}).json()["revision"] == r0 + 2
    assert client.post("/api/read_end_footprints", json={"hide_short": False}).json()["revision"] == r0 + 3
    body = client.get("/api/read_settings").json()
    assert body["revision"] == r0 + 3
    assert body["quality_filters"]["filters"] == nuc["filters"] and body["quality_filters"]["set"] is True
    assert (body["legacy_layer_inference"]["enabled"], body["legacy_layer_inference"]["nuc_min_size"]) == (False, 120)
    assert body["read_end_footprints"]["hide_short"] is False
    assert client.post("/api/read_settings/join", json=PAGE).json()["revision"] == r0 + 3  # adopted: no change


def test_a_genome_view_made_before_a_change_counts_on_the_workspace_revision():
    """A view copies the state's attributes: the revision is one shared counter, never a stale copy (Codex r5 #10)."""
    from services import panel_genomes
    from services.read_auxiliary_endpoint import read_settings_revision, set_quality_filters_payload
    from state.browser_state import BrowserState
    state = BrowserState(None, None, None, None)
    state.genome_contexts = {"fasta:other": panel_genomes._empty_context()}
    read_settings_revision(state)  # the counter exists before the view is made
    view = panel_genomes.genome_view(state, "fasta:other")
    r1 = set_quality_filters_payload(state, {"filters": [{"layer": "nuc", "quality_name": "zq", "min_value": 150}]})["revision"]
    r2 = set_quality_filters_payload(view, {"filters": [{"layer": "nuc", "quality_name": "zq", "min_value": 200}]})["revision"]
    assert r2 == r1 + 1 == read_settings_revision(state)
    assert BrowserState.fork_for_session(state).__dict__.get("read_settings_counter") is not state.read_settings_counter


def test_read_requests_without_legacy_params_use_the_workspace_setting(client, workspaces, monkeypatch):  # noqa: F811
    """A headless compact read after set_legacy_layer_inference(False, 120) used the fixed True/90 (Codex r6 #12)."""
    import routers.reads as reads
    seen = {}

    def capture(**kwargs):
        seen.update(infer=kwargs.get("infer_legacy_layers"), size=kwargs.get("legacy_nuc_min_size"))
        return {"reads": []}

    monkeypatch.setattr(reads, "compact_reads_payload_for_request", capture)
    client.post("/api/legacy_layer_inference", json={"enabled": False, "nuc_min_size": 120})
    client.get("/api/reads/compact?chrom=chr1&start=0&end=100")
    assert seen == {"infer": False, "size": 120}
    client.get("/api/reads/compact?chrom=chr1&start=0&end=100&infer_legacy_layers=true&legacy_nuc_min_size=90")
    assert seen == {"infer": True, "size": 90}  # an explicit request keeps its own
