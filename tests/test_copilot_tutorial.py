"""Teach-only Copilot: UI anchor catalog, tutorial actions, gating and the plan filter."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "browser"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import services.natural_language_commands as nlc  # noqa: E402
from services import copilot_tutorial as ct  # noqa: E402
from test_natural_language_commands import (  # noqa: E402
    _collect_events, _fake_app, _state, _stream_chunks,
)

# The ids the troubleshooting diagnostics point at (copilotDiagnostics.ts).
DIAGNOSTIC_FIX_ANCHORS = (
    "search-bar genome-selector load-dataset load-gtf load-fasta zoom-out read-window-setting clear-filter "
    "cluster-focus-bar panel-expand layout-rows quality-filters spanning-toggle strand-chip layer-toggles "
    "scan-peaks-button cluster-button"
).split()


def _plan(actions):
    return nlc._validate_plan(_state(), {"summary": "t", "actions": actions}, context={"chrom": "2R", "start": 1, "end": 2})


def test_anchor_catalog_is_complete_and_consistent():
    anchors = ct.load_anchor_catalog()
    assert 80 <= len(anchors) <= 320
    missing = [a for a in DIAGNOSTIC_FIX_ANCHORS if a not in anchors]
    assert not missing
    panel_types = set(ct.load_milestone_catalog()["panel_types"])
    for anchor in anchors.values():
        assert anchor["label"] and anchor["selector"] and anchor["where"] and anchor["description"]
        reveal = anchor["reveal"]
        assert set(reveal) <= {"panel", "tab", "sidebar", "subsection", "expand"}, anchor["id"]
        if "panel" in reveal:
            assert reveal["panel"] in panel_types, anchor["id"]
        if "sidebar" in reveal:
            assert reveal["sidebar"] in ct.SIDEBAR_SECTIONS, anchor["id"]
        if "expand" in reveal:
            # The toggle is itself a catalog anchor.
            assert reveal["expand"] in anchors, anchor["id"]
        if "needs" in anchor:
            assert ct.valid_condition(anchor["needs"]), anchor["id"]
    for group in ("reads", "layers", "peaks", "cluster", "sort", "filter", "quality"):
        assert f"{group}-controls-expand" in anchors


def test_milestone_and_condition_ids():
    assert ct.valid_milestone("clustered")
    assert ct.valid_milestone("panel_opened:footprint-analysis")
    assert not ct.valid_milestone("panel_opened:nope")
    assert not ct.valid_milestone("clustered:extra")
    assert not ct.valid_milestone("teleported")
    assert ct.valid_condition("has_saved_footprints")
    assert ct.valid_condition("panel_open:cluster-detail")
    assert not ct.valid_condition("clustered")  # a milestone, not a condition


def test_explain_keeps_known_anchors_and_drops_unknown_ones():
    plan = _plan([
        {"type": "explain", "text": "This runs clustering.", "anchor": "cluster-button"},
        {"type": "explain", "text": "Kept without a pointer.", "anchor": "made-up-button"},
    ])
    assert plan["actions"][0]["anchor"] == "cluster-button"
    assert plan["actions"][1]["anchor"] is None
    assert plan["actions"][1]["text"] == "Kept without a pointer."
    assert any("Unknown UI anchor 'made-up-button'" in w for w in plan["warnings"])


def test_try_it_validates_its_milestone_and_timeout():
    plan = _plan([
        {"type": "try_it", "text": "Click Cluster.", "anchor": "cluster-button", "wait_for": "clustered", "timeout_s": 5000},
        {"type": "try_it", "text": "Do a thing.", "anchor": "cluster-button", "wait_for": "teleported"},
    ])
    first, second = plan["actions"]
    assert first == {**first, "type": "try_it", "wait_for": "clustered", "timeout_s": 900}
    assert second["type"] == "explain"  # unknown milestone: a plain explanation
    assert any("Unknown milestone 'teleported'" in w for w in plan["warnings"])


def test_view_actions_normalize():
    plan = _plan([
        {"type": "open_sidebar", "section": "genome", "subsection": "genome.reference"},
        {"type": "open_sidebar", "section": "genome", "subsection": "nowhere"},
        {"type": "close_panel", "panel_type": "cluster-detail"},
        {"type": "zoom_view", "direction": "out", "steps": 40},
        {"type": "pan_view", "direction": "left"},
        {"type": "zoom", "direction": "in"},
    ])
    types = [a["type"] for a in plan["actions"]]
    assert types == ["open_sidebar", "open_sidebar", "close_panel", "zoom_view", "pan_view", "zoom_view"]
    assert plan["actions"][1]["subsection"] is None
    assert plan["actions"][3]["steps"] == 10


def test_gating_is_validated_on_tutorial_steps_only():
    plan = _plan([
        {"type": "try_it", "text": "Cmd+click a footprint.", "anchor": "reads-track",
         "wait_for": "footprint_selected", "skip_if": "has_selected_footprint"},
        {"type": "explain", "text": "x", "requires": "has_nothing"},
        {"type": "scan_peaks", "skip_if": "has_peaks"},
    ])
    assert plan["actions"][0]["skip_if"] == "has_selected_footprint"
    assert "requires" not in plan["actions"][1]
    assert any("Unknown condition 'has_nothing'" in w for w in plan["warnings"])
    assert "skip_if" not in plan["actions"][2]  # not a tutorial step


def test_teach_only_plan_drops_operations_and_says_where():
    plan = ct.teach_only_plan(_plan([
        {"type": "explain", "text": "Scan finds peaks.", "anchor": "scan-peaks-button"},
        {"type": "scan_peaks"},
        {"type": "navigate_gene", "gene": "eve"},
    ]))
    assert [a["type"] for a in plan["actions"]] == ["explain", "navigate_region"]
    assert any("Copilot teaches; do 'scan_peaks' from Scan" in w for w in plan["warnings"])


def test_stream_plan_is_teach_only(monkeypatch):
    # Pinned to the (stubbed) Ollama backend: the module autodetects MLX when an mlx_lm.server is up on
    # :8080 (the owner's Copilot), and this test then asked the real model ("open_panel", or no plan).
    monkeypatch.setattr(nlc, "COPILOT_BACKEND", "ollama")
    monkeypatch.setattr(nlc, "list_ollama_models", lambda timeout=1.0: ["qwen2.5:7b"])
    monkeypatch.setattr(nlc, "resolve_ollama_model", lambda requested, available=None: ("qwen2.5:7b", None))
    monkeypatch.setattr(
        nlc, "_ollama_chat_stream",
        lambda messages, *, model, timeout: iter(_stream_chunks(
            '<think>teach</think>{"summary":"how to cluster","actions":['
            '{"type":"explain","text":"Cluster groups reads.","anchor":"cluster-button"},'
            '{"type":"cluster_selected_peaks"}]}'
        )),
    )
    events = _collect_events(nlc.stream_natural_language_command(
        _state(), "how do I cluster?", {"chrom": "2R", "start": 1, "end": 2}, app=_fake_app(), model="qwen2.5",
    ))
    plan = next(e for e in events if e["event"] == "plan")
    assert [a["type"] for a in plan["actions"]] == ["explain"]
    assert any("Copilot teaches" in w for w in plan["warnings"])


def test_teach_prompt_lists_catalogs_not_routes():
    prompt = nlc.build_copilot_system_prompt(_fake_app([("/api/jupyter/region", ("GET",), "Get region.")]))
    assert prompt == ct.build_teach_system_prompt()  # stable across requests (KV cache)
    assert "/api/jupyter/region" not in prompt
    # The compact catalog (ids only) is what the tiers are trained and served with.
    for needle in ("cluster-controls-expand", "genome-selector", "try_it", "skip_if",
                   "clustered", "has_saved_footprints", "panel_opened:<panel>",
                   "cluster-details-button[needs has_clusters]"):
        assert needle in prompt
    full = ct.build_teach_system_prompt(compact=False)
    for needle in ("cluster-controls-expand — ", "genome-selector — ", "clustered — ", "has_saved_footprints — "):
        assert needle in full
    assert len(prompt) < len(full)


def test_named_gene_out_of_view_gets_navigation():
    from data.copilot_dataset.mock_state import make_mock_state
    state = make_mock_state()
    walk = {"actions": [{"type": "explain", "anchor": "cluster-button", "text": "Click Cluster."}]}
    far = {"chrom": "2L", "start": 14000, "end": 20000}
    out = nlc.ensure_named_gene_navigation(state, "how do I cluster reads at eve?", far, walk)
    assert out["actions"][0] == {"type": "navigate_gene", "gene": "eve", "padding_bp": 5000}
    # Already in view, not a place ("run"), or the plan already navigates: unchanged.
    at_eve = {"chrom": "2R", "start": 9970000, "end": 9980000}
    assert nlc.ensure_named_gene_navigation(state, "how do I cluster reads at eve?", at_eve, walk) == walk
    assert nlc.ensure_named_gene_navigation(state, "how do I run clustering?", far, walk) == walk
    nav = {"actions": [{"type": "navigate_region", "chrom": "2R", "start": 1, "end": 2}]}
    assert nlc.ensure_named_gene_navigation(state, "zoom to eve", far, nav) == nav


def test_stream_plan_act_mode_keeps_validated_operations(monkeypatch):
    monkeypatch.setattr(nlc, "COPILOT_BACKEND", "ollama")
    monkeypatch.setattr(nlc, "list_ollama_models", lambda timeout=1.0: ["qwen2.5:7b"])
    monkeypatch.setattr(nlc, "resolve_ollama_model", lambda requested, available=None: ("qwen2.5:7b", None))
    seen_system = []

    def _fake_stream(messages, *, model, timeout):
        seen_system.append(messages[0]["content"])
        return iter(_stream_chunks(
            '<think>act</think>{"summary":"cluster peaks","actions":['
            '{"type":"set_cluster_method","method":"kmeans"},'
            '{"type":"set_cluster_k","k":4},'
            '{"type":"cluster_selected_peaks"}]}'
        ))

    monkeypatch.setattr(nlc, "_ollama_chat_stream", _fake_stream)
    events = _collect_events(nlc.stream_natural_language_command(
        _state(), "cluster with kmeans k=4", {"chrom": "2R", "start": 1, "end": 2},
        app=_fake_app(), model="qwen2.5", mode="act",
    ))
    plan = next(e for e in events if e["event"] == "plan")
    assert plan["mode"] == "act"
    assert [a["type"] for a in plan["actions"]] == [
        "set_cluster_method", "set_cluster_k", "cluster_selected_peaks",
    ]
    assert not any("Copilot teaches" in w for w in plan["warnings"])
    assert seen_system and "Run actions" not in seen_system[0]
    assert "cluster_selected_peaks" in seen_system[0]


def test_mlx_stream_always_uses_served_default_model(monkeypatch):
    monkeypatch.setattr(nlc, "COPILOT_BACKEND", "mlx")
    monkeypatch.setattr(
        nlc, "_cached_probe_mlx_server",
        lambda timeout=4.0: {"reachable": True, "models": ["mlx-community/unrelated-hf-cache-model"]},
    )
    called_models = []

    def _fake_mlx_stream(messages, *, model, timeout):
        called_models.append(model)
        return iter(_stream_chunks(
            '<think>ok</think>{"summary":"scan","actions":[{"type":"scan_peaks"}]}'
        ))

    monkeypatch.setattr(nlc, "_mlx_chat_stream", _fake_mlx_stream)
    events = _collect_events(nlc.stream_natural_language_command(
        _state(), "scan peaks", {"chrom": "2R", "start": 1, "end": 2},
        app=_fake_app(), model="mlx-community/unrelated-hf-cache-model", mode="act",
    ))
    assert called_models == [nlc.MLX_SERVED_MODEL]
    plan = next(e for e in events if e["event"] == "plan")
    assert [a["type"] for a in plan["actions"]] == ["scan_peaks"]


def test_compact_act_prompt_stays_small_on_full_app():
    from fastapi import FastAPI
    from routers.registry import register_api_routers

    app = FastAPI()
    register_api_routers(app)
    prompt = nlc.build_copilot_system_prompt(app, teach_only=False)
    assert len(prompt) < 25_000, f"Action prompt regressed to {len(prompt)} chars"
    assert "/api/checkpoints" in prompt
    assert "/api/app/performance" in prompt


def test_act_multistep_ordinal_peak_and_viewport_tss():
    from data.copilot_dataset.mock_state import make_mock_state

    state = make_mock_state()
    ctx = {
        "chrom": "2R",
        "start": 9_972_000,
        "end": 9_979_000,
        "currentGenome": "dm6",
        "peaks": [
            {"ordinal": 1, "index": 0, "chrom": "2R", "start": 9_973_800, "end": 9_974_200, "center": 9_974_000, "selected": False},
            {"ordinal": 2, "index": 1, "chrom": "2R", "start": 9_975_500, "end": 9_975_900, "center": 9_975_700, "selected": False},
        ],
    }

    # 1. _user_message includes both Genes in view (eve TSS) and 1-based Detected peaks
    msg = nlc._user_message(state, "cluster the 2nd peak", ctx)
    assert "Genes in view:" in msg and "eve" in msg
    assert "Detected peaks in view (2 total, 1-based left-to-right):" in msg
    assert "#2 9,975,500-9,975,900" in msg

    # 2. Implicit "cluster the tss" resolves to eve from viewport GTF without naming eve
    tss_plan = nlc._validate_plan(state, {"summary": "Cluster TSS", "actions": [{"type": "cluster_peak_at_gene_tss"}]}, context=ctx)
    assert len(tss_plan["actions"]) == 1
    assert tss_plan["actions"][0]["type"] == "cluster_peak_at_gene_tss"
    assert tss_plan["actions"][0]["gene_name"] == "eve"
    assert tss_plan["actions"][0]["tss"] == 9_974_000

    # 3. Direct select_peak_at with peak_index=2 + cluster_selected_peaks validates cleanly
    p2 = nlc._validate_plan(state, {"summary": "Cluster peak #2", "actions": [
        {"type": "select_peak_at", "peak_index": 2},
        {"type": "cluster_selected_peaks"},
    ]}, context=ctx)
    assert p2["actions"][0]["peak_index"] == 2
    assert p2["actions"][1]["type"] == "cluster_selected_peaks"

    # 4. Guessed raw coordinates for "2nd peak" are refined to exact peak_index=2
    guessed = nlc._validate_plan(state, {"summary": "Cluster 2nd peak", "actions": [
        {"type": "scan_peaks"},
        {"type": "select_peak_at", "chrom": "2R", "position": 9_975_000},
        {"type": "cluster_selected_peaks"},
    ]}, context=ctx)
    refined = nlc.refine_act_peak_clustering_plan(state, "cluster the reads based on the 2nd peak", ctx, guessed)
    assert refined["actions"][1]["peak_index"] == 2

    # 5. Missing select_peak_at between navigate_gene(eve) + scan_peaks + cluster_selected_peaks on "cluster the eve tss"
    #    inserts select_peak_at(eve TSS) and drops redundant zoom-out navigate_region because eve TSS is already in view!
    nav_scan_cluster = nlc._validate_plan(state, {"summary": "Cluster eve TSS", "actions": [
        {"type": "navigate_gene", "gene": "eve"},
        {"type": "scan_peaks"},
        {"type": "cluster_selected_peaks"},
    ]}, context=ctx)
    fixed_tss = nlc.refine_act_peak_clustering_plan(state, "cluster the eve tss", ctx, nav_scan_cluster)
    assert [a["type"] for a in fixed_tss["actions"]] == ["scan_peaks", "select_peak_at", "cluster_selected_peaks"]
    assert fixed_tss["actions"][1]["position"] == 9_974_000

    # 6. Two chained select_peak_at calls automatically mark the 2nd additive=True
    multi = nlc._validate_plan(state, {"summary": "Two peaks", "actions": [
        {"type": "select_peak_at", "peak_index": 1},
        {"type": "select_peak_at", "peak_index": 2},
        {"type": "cluster_selected_peaks"},
    ]}, context=ctx)
    assert multi["actions"][0]["additive"] is False
    assert multi["actions"][1]["additive"] is True

    # 7. Hallucinated example gene ("FAKE_HALLUC") not in user's command falls back to viewport gene (eve)
    halluc = nlc._validate_plan(
        state,
        {"summary": "Cluster TSS", "actions": [{"type": "cluster_peak_at_gene_tss", "gene": "FAKE_HALLUC"}]},
        context=ctx,
        command_text="cluster around the tss",
    )
    assert len(halluc["actions"]) == 1
    assert halluc["actions"][0]["gene_name"] == "eve"
    # While an explicitly requested unknown gene still reports an error cleanly
    explicit_missing = nlc._validate_plan(
        state,
        {"summary": "Cluster TSS", "actions": [{"type": "cluster_peak_at_gene_tss", "gene": "FAKE_HALLUC"}]},
        context=ctx,
        command_text="cluster the FAKE_HALLUC tss",
    )
    assert explicit_missing["actions"] == []
    assert any("FAKE_HALLUC" in w for w in explicit_missing["warnings"])


def test_variants_321_panel_names_in_plans():
    # FiberBrowser 3.2.1: the Insertion lens is Variants › Inspect. A plan's names for it (and for Variants) become
    # the panel types the browser places (the lens's: Variants › Inspect › Reads; ?variants_classic=1: its panel).
    assert ct.canonical_panel_type("lens") == "insertion-lens"
    assert ct.canonical_panel_type("Insertion lens") == "insertion-lens"
    assert ct.canonical_panel_type("insertion_lens") == "insertion-lens"
    assert ct.canonical_panel_type("identify") == "insertion-lens"
    assert ct.canonical_panel_type("snps") == "variants"
    assert ct.canonical_panel_type("genotype") == "variants"
    assert ct.canonical_panel_type("graph") == "graph-view"
    assert ct.canonical_panel_type("cluster-detail") == "cluster-detail"
    assert ct.canonical_panel_type(None) is None
    plan = _plan([{"type": "open_panel", "panel_type": "lens"}, {"type": "open_panel", "panel_type": "variants", "tab": "genotype"},
                  {"type": "explain", "text": "The reads inside the insert.", "panel_type": "insertion lens"}])
    opened = [a for a in plan["actions"] if a["type"] == "open_panel"]
    assert [a["panel_type"] for a in opened] == ["insertion-lens", "variants"]
    assert opened[1]["tab"] == "genotype"
    assert [a.get("panel_type") for a in plan["actions"] if a["type"] == "explain"] == ["insertion-lens"]
    # Both planners are told where the lens went.
    assert "the Insertion lens is\n                Variants › Inspect" in ct.TEACH_PROMPT_HEADER
    assert "The Insertion lens has no panel of its own" in nlc.SYSTEM_PROMPT_HEADER
