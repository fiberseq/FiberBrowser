"""Merge audit 63 (3.1.4 into 3.2): Hide terminal gaps / Max gap is a read filter for every 3.2 analysis path.

On ``ft0.6.2_addnuc_fire.bam`` (chrT, two 8 kb reads) the read track shows both reads at Max gap 500 and 0 (off) and
none at 200. Each 3.2 path below must use the same reads: State rules (input, label and the hub's replay of a state
hit), the State BAM export, graph carriers' native evidence and the hub association's haplotypes.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from services import state_rules as sr
from services import state_rules_runtime as rt
from services.signal_evidence import max_terminal_gap_for_request

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = str(ROOT / "tests" / "fixtures" / "fibertools_frame" / "ft0.6.2_addnuc_fire.bam")
ANCHOR = {"id": "a1", "kind": "site", "chrom": "chrT", "pos": 3360, "strand": ".", "label": "a1"}
RULES = sr.normalize_rule_set({"states": [{"id": "fp", "label": "Footprint", "targetLayers": ["nuc"], "sizeMin": 1,
                                           "sizeMax": 100000, "window": {"from": -2000, "to": 2000}}]})
GAPS = [(500, 2), (200, 0), (0, 2)]


def _state(tmp_path):
    from state.browser_state import BrowserState
    bam = tmp_path / "gap.bam"
    shutil.copy(FIXTURE, bam)
    shutil.copy(FIXTURE + ".bai", str(bam) + ".bai")
    state = BrowserState(None, None, None, None)
    return state, state.add_dataset("g", str(bam), label="g").id


@pytest.mark.parametrize("gap, n", GAPS)
def test_state_rules_input_and_label_follow_max_gap(tmp_path, gap, n):
    """Batch 3's e8 H3 probe: State rules scored 2/2 at 3360 while the view showed no read at Max gap 200."""
    st, ds = _state(tmp_path)
    with max_terminal_gap_for_request(gap):
        inp = rt.build_input(st, rules=RULES, anchors=[ANCHOR], dataset_ids=[ds], max_reads=-1)
        assert len(inp["reads"]) == n
        out = rt.label(st, rules=RULES, anchors=[ANCHOR], dataset_ids=[ds], layers=False, max_reads=-1)
    assert out["n_rows"] == n
    with max_terminal_gap_for_request(gap):
        assert rt._request_read_policy()["max_terminal_gap"] == gap     # the layers' provenance (audit 63 C-10)


def test_one_state_after_another_gap_is_not_answered_from_the_first(tmp_path):
    """A second State rules input at another Max gap reads again (the working set's key carries the rule)."""
    st, ds = _state(tmp_path)
    with max_terminal_gap_for_request(500):
        assert len(rt.build_input(st, rules=RULES, anchors=[ANCHOR], dataset_ids=[ds], max_reads=-1)["reads"]) == 2
    with max_terminal_gap_for_request(200):
        assert rt.build_input(st, rules=RULES, anchors=[ANCHOR], dataset_ids=[ds], max_reads=-1)["reads"] == []
    with max_terminal_gap_for_request(500):
        assert len(rt.build_input(st, rules=RULES, anchors=[ANCHOR], dataset_ids=[ds], max_reads=-1)["reads"]) == 2


@pytest.mark.parametrize("gap, n", GAPS)
def test_the_hub_replay_of_a_state_hit_follows_max_gap(tmp_path, gap, n):
    st, ds = _state(tmp_path)
    hit = {"stateSpec": {"rules": RULES, "anchor": ANCHOR, "state": "fp", "mode": "rules"}, "datasets": [ds],
           "start": 3360, "end": 3361}
    with max_terminal_gap_for_request(gap):
        states, *_ = rt.hub_states(st, hit)
    assert len(states) == n


@pytest.mark.parametrize("gap, n", GAPS)
def test_the_state_bam_export_writes_the_reads_the_view_shows(tmp_path, gap, n):
    import pysam
    st, ds = _state(tmp_path)
    out = tmp_path / f"out{gap}.bam"
    with max_terminal_gap_for_request(gap):
        got = rt.write_state_bam(st.datasets[ds].paths, str(out), rules=RULES, anchors=[ANCHOR], chrom="chrT",
                                 start=0, end=8000, state=st, dataset_id=ds)
    assert got["reads"] == 0          # (no MA calls in this file: records copied, no states written)
    with pysam.AlignmentFile(str(out)) as bam:
        assert len(list(bam.fetch())) == n


@pytest.mark.parametrize("gap, n", GAPS)
def test_graph_carrier_native_evidence_follows_max_gap(gap, n):
    from services.graph_panel.carriers import _native_events
    ds = SimpleNamespace(paths=[FIXTURE])
    o = {"min_allele_fraction": 0.5, "native_partial_bp": 10, "native_window": 50}
    with max_terminal_gap_for_request(gap):
        assert len(_native_events(ds, "chrT", 4000, 100, o)) == n


@pytest.mark.parametrize("gap, n", GAPS)
def test_hub_haplotypes_come_only_from_records_the_view_shows(tmp_path, gap, n):
    import pysam
    from services.hub.assoc_inputs import Molecules, native_haplotypes
    path = tmp_path / "hp.bam"
    with pysam.AlignmentFile(FIXTURE) as src, pysam.AlignmentFile(str(path), "wb", header=src.header) as out:
        for r in src.fetch():
            r.set_tag("HP", 1 if r.query_name == "read_fwd" else 2)
            out.write(r)
    pysam.index(str(path))
    state = SimpleNamespace(datasets={"d": SimpleNamespace(paths=[str(path)], data_type="bam")})
    mols = Molecules()
    for name in ("read_fwd", "read_rev"):
        mols.add("d", name, name)
    with max_terminal_gap_for_request(gap):
        assert native_haplotypes(state, mols, [("chrT", 0, 8000)]) == n


def test_records_gap_rejected_is_the_window_decision():
    import pysam
    from services.compact_read_loader import gap_record_key
    from services.signal_bam_input import records_gap_rejected, window_gap_rejected
    with pysam.AlignmentFile(FIXTURE) as bam:
        recs = list(bam.fetch())
    for gap in (0, 200, 500, 5000):
        with max_terminal_gap_for_request(gap):
            assert records_gap_rejected(FIXTURE, recs) == window_gap_rejected(FIXTURE, "chrT", 0, 8000)
    with max_terminal_gap_for_request(200):
        assert records_gap_rejected(FIXTURE, recs) == {gap_record_key(r) for r in recs}
    assert records_gap_rejected(FIXTURE, recs) == frozenset()          # outside a request: off


def test_a_replayed_state_hit_leaves_out_the_reads_its_run_hid(tmp_path):
    """Codex r1 #4: the run left a read out with Hide read; the hub's replay of its state hit leaves it out too."""
    st, ds = _state(tmp_path)
    names = sorted({r["id"] for r in rt.build_input(st, rules=RULES, anchors=[ANCHOR], dataset_ids=[ds], max_reads=-1)["reads"]})
    assert len(names) == 2
    inp = rt.build_input(st, rules=RULES, anchors=[ANCHOR], dataset_ids=[ds], max_reads=-1, hidden_reads={ds: [names[0]]})
    assert [r["id"] for r in inp["reads"]] == [names[1]]
    run = {"start": inp["start"], "end": inp["end"], "datasets": [ds], "rules": RULES, "hidden_reads": {ds: [names[0]]}}
    hit = {"stateSpec": {"rules": RULES, "anchor": ANCHOR, "state": "fp", "mode": "rules", "run": run},
           "datasets": [ds], "start": 3360, "end": 3361}
    states, *_ = rt.hub_states(st, hit)
    assert [k[1] for k in states] == [names[1]]
    run.pop("hidden_reads")
    assert len(rt.hub_states(st, hit)[0]) == 2


@pytest.mark.parametrize("gap, n", GAPS)
def test_differences_native_bundles_follow_max_gap(tmp_path, gap, n):
    """Codex 321 r2 #4 (native side): the Differences workspace's native molecules are the read track's."""
    from services.differences.projected_service import native_bundles
    from services.differences.projection import ProjectionBudget, ProjectionPolicy
    st, ds = _state(tmp_path)
    with max_terminal_gap_for_request(gap):
        bundles, _r, _i = native_bundles(st, ds, "chrT", 3000, 3700, include_sequence=False, include_duplicates=False,
                                         budget=ProjectionBudget(ProjectionPolicy()))
    assert len(bundles) == n
