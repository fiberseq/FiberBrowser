"""State rules: rule-set saves and state BAMs only write where they may, never over a loaded input; a required span is
covered whole whatever the coverage mode; precomputed state layers are read with each dataset's own layer names."""
from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

import pytest

from lab_fixtures import _lab, lab, member_client  # noqa: F401
from services import state_rules as sr
from test_state_rules_live import DEMO_BAM, _anchors, _rules, app  # noqa: F401
from browser_client import HubRequestError

P = 1000
PLUS = {"id": "a", "kind": "tss", "chrom": "c", "pos": P, "strand": "+", "label": "A", "gene": None}
MINUS = dict(PLUS, id="m", strand="-")


def _one(**state):
    return sr.normalize_rule_set({"states": [{"id": "s", **state}]})


def _read(start, end, calls, ds="d", rid="r"):
    return {"dataset": ds, "id": rid, "start": start, "end": end, "calls": calls}


def _digest(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _copy_demo(dest: Path) -> Path:
    shutil.copyfile(DEMO_BAM, dest)
    import pysam
    pysam.index(str(dest))
    return dest


# ------------------------------------------------------------------------------------------- required span

def test_an_explicit_required_span_is_covered_whole_with_overlap_coverage():
    rule = _one(window={"from": -10, "to": 10}, coverage="overlap", requireSpan={"from": -100, "to": 100})
    short = _read(P - 5, P + 5, {"tf": [[P - 2, P + 3]]})
    assert sr.evaluate_read(short, PLUS, rule)[0]["s"] == "."
    assert sr.evaluate_read(short, MINUS, rule)[0]["s"] == "."
    assert sr.evaluate_read(_read(P - 100, P + 100, {"tf": [[P - 2, P + 3]]}), PLUS, rule)[0]["s"] == "1"
    assert sr.evaluate_read(_read(P - 100, P + 99, {"tf": [[P - 2, P + 3]]}), PLUS, rule)[0]["s"] == "."
    assert sr.evaluate_read(short, PLUS, _one(window={"from": -10, "to": 10}, coverage="overlap"))[0]["s"] == "1"
    # Read back from a precomputed layer, the required span still applies.
    from services.state_rules_runtime import precomputed_rules
    pre = precomputed_rules(rule, {"s": "st_s"})
    assert sr.evaluate_read(_read(P - 5, P + 5, {"st_s": [[P - 2, P + 3]]}), PLUS, pre)[0]["s"] == "."
    assert sr.evaluate_read(_read(P - 100, P + 100, {"st_s": [[P - 2, P + 3]]}), PLUS, pre)[0]["s"] == "1"


# ------------------------------------------------------------------------------------------- precomputed aliases

def test_precomputed_layers_use_each_datasets_own_names(monkeypatch):
    from services import state_rules_runtime as rt
    rules = _one(window={"from": -10, "to": 10})
    reads = [_read(0, 5000, {"st_s": [[P - 2, P + 3]]}, ds="A", rid="a1"),
             _read(0, 5000, {"s": [[P - 2, P + 3]]}, ds="B", rid="b1")]
    for order in (["A", "B"], ["B", "A"]):
        inp = {"chrom": "c", "start": 0, "end": 5000, "reads": reads, "anchors": [PLUS], "datasets": order,
               "truncated": {}, "precomputed": {"A": {"s": "st_s"}, "B": {"s": "s"}}}
        monkeypatch.setattr(rt, "build_input", lambda *_a, _inp=inp, **_k: _inp)
        out = rt.label(None, rules=rules, anchors=[PLUS], layers=False)
        assert out["mode"] == "precomputed"
        assert {r["dataset"]: f"{r['k']}/{r['n']}" for r in out["table"]} == {"A": "1/1", "B": "1/1"}, order


# ------------------------------------------------------------------------------------------- state BAM export

def test_the_state_bam_refuses_an_output_that_is_a_link_to_a_loaded_input(app, tmp_path):
    src = _copy_demo(tmp_path / "input.bam")
    app.state_obj.add_dataset("copy", str(src), "copy")
    before = _digest(src)
    sym = tmp_path / "sym.bam"
    sym.symlink_to(src)
    hard = tmp_path / "hard.bam"
    os.link(src, hard)
    for out, dataset in ((sym, "copy"), (hard, "copy"), (hard, "demo"), (sym, "demo")):
        with pytest.raises(HubRequestError, match="new file"):
            app.write_state_bam(str(out), _rules(), _anchors(), dataset=dataset)
    assert _digest(src) == before


def test_the_state_bam_never_writes_over_an_input_named_like_its_temporary_file(app, tmp_path):
    src = _copy_demo(tmp_path / "out.bam.unsorted.bam")
    app.state_obj.add_dataset("odd", str(src), "odd")
    before = _digest(src)
    got = app.write_state_bam(str(tmp_path / "out.bam"), _rules(), _anchors(), dataset="odd")
    assert got["reads"] > 100
    assert _digest(src) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out.bam", "out.bam.bai", "out.bam.unsorted.bam", "out.bam.unsorted.bam.bai"]


def test_the_state_bam_writes_only_in_a_writable_root(lab):
    from services.lab.paths import PathDenied
    from services.lab.users import LabUser
    from services.runtime import lab_request_context
    from services.state_rules_runtime import write_state_bam
    src = _copy_demo(lab.data / "in.bam")
    with lab_request_context(user=LabUser("alice")):
        with pytest.raises(PathDenied):
            write_state_bam([str(src)], str(lab.data / "out.bam"), rules=_rules(), anchors=_anchors(), chrom="chr19",
                            start=47_514_000, end=47_519_000)
    assert not (lab.data / "out.bam").exists()


# ------------------------------------------------------------------------------------------- rule-set saves

def test_rule_set_saves_obey_the_lab_write_roots(lab):
    alice = member_client(lab)
    rules = sr.ILLUSTRATIVE_RULES
    (lab.data / "rules.json").write_text("{}")
    refused = alice.post("/api/state_rules/save", json={"path": str(lab.data / "rules.json"), "rules": rules})
    assert refused.status_code == 403, refused.text
    assert (lab.data / "rules.json").read_text() == "{}"
    # The suffix the route adds makes a new name: that final path is checked too.
    refused = alice.post("/api/state_rules/save", json={"path": str(lab.data / "fresh"), "rules": rules})
    assert refused.status_code == 403, refused.text
    assert not (lab.data / "fresh.staterules.json").exists()
    ok = alice.post("/api/state_rules/save", json={"path": str(lab.runs / "mine"), "rules": rules})
    assert ok.status_code == 200, ok.text
    assert (lab.runs / "mine.staterules.json").is_file()


def test_rule_set_saves_never_write_through_a_symlink(lab, tmp_path):
    alice = member_client(lab)
    rules = sr.ILLUSTRATIVE_RULES
    target = lab.runs / "target.json"
    target.write_text("{}")
    (lab.runs / "link.staterules.json").symlink_to(target)
    refused = alice.post("/api/state_rules/save", json={"path": str(lab.runs / "link"), "rules": rules})
    assert refused.status_code in (403, 422), refused.text
    assert target.read_text() == "{}"
    (lab.runs / "out.staterules.json").symlink_to(lab.data / "sample.bam")
    refused = alice.post("/api/state_rules/save", json={"path": str(lab.runs / "out"), "rules": rules})
    assert refused.status_code in (403, 422), refused.text
    assert (lab.data / "sample.bam").read_bytes() == b"not really a bam"


def test_rule_set_saves_never_write_through_a_symlink_off_the_lab_profile(app, tmp_path):
    target = tmp_path / "target.json"
    target.write_text("{}")
    (tmp_path / "link.staterules.json").symlink_to(target)
    with pytest.raises(HubRequestError, match="symbolic link"):
        app._hub_request("post", "/api/state_rules/save", {"path": str(tmp_path / "link"), "rules": _rules()})
    assert target.read_text() == "{}"


# ------------------------------------------------------------------------------------------- parent-folder swaps

def _swap_parent_on_first_open(monkeypatch, lab, name):
    """Replace ``runs/<name>`` with a link to ``outside/<name>`` just before the first os.open (after every pathname
    check); report whether anything ever appeared in the outside folder."""
    parent, away = lab.runs / name, lab.outside / name
    parent.mkdir()
    away.mkdir()
    real_open = os.open
    seen = {"swapped": False, "leaked": False}

    def opening(*args, **kwargs):
        if not seen["swapped"]:
            seen["swapped"] = True
            parent.rename(lab.runs / (name + ".saved"))
            parent.symlink_to(away, target_is_directory=True)
        try:
            return real_open(*args, **kwargs)
        finally:
            seen["leaked"] = seen["leaked"] or any(away.iterdir())
    monkeypatch.setattr(os, "open", opening)
    return parent, away, seen


def test_rule_set_saves_never_follow_a_parent_folder_swapped_for_a_link(lab, monkeypatch):
    from services.lab.paths import PathDenied
    from services.lab.users import LabUser
    from services.runtime import lab_request_context
    from services.state_rules_runtime import StateRulesError, replace_file
    parent, away, seen = _swap_parent_on_first_open(monkeypatch, lab, "swap")
    with lab_request_context(user=LabUser("alice")):
        with pytest.raises((PathDenied, StateRulesError, OSError)):
            replace_file(str(parent / "rules.staterules.json"), b"{}\n")
    monkeypatch.undo()
    assert seen["swapped"] and parent.is_symlink()
    assert not seen["leaked"] and list(away.iterdir()) == []


def test_the_state_bam_never_follows_a_parent_folder_swapped_for_a_link(lab, monkeypatch):
    from services.lab.paths import PathDenied
    from services.lab.users import LabUser
    from services.runtime import lab_request_context
    from services.state_rules_runtime import StateRulesError, write_state_bam
    src = _copy_demo(lab.data / "in.bam")
    parent, away, seen = _swap_parent_on_first_open(monkeypatch, lab, "bamswap")
    with lab_request_context(user=LabUser("alice")):
        with pytest.raises((PathDenied, StateRulesError, OSError)):
            write_state_bam([str(src)], str(parent / "out.bam"), rules=_rules(), anchors=_anchors(), chrom="chr19",
                            start=47_514_000, end=47_519_000)
    monkeypatch.undo()
    assert seen["swapped"] and parent.is_symlink()
    assert not seen["leaked"] and list(away.iterdir()) == []


def test_the_state_bam_writes_in_a_writable_root_for_a_lab_member(lab):
    from services.lab.users import LabUser
    from services.runtime import lab_request_context
    from services.state_rules_runtime import write_state_bam
    src = _copy_demo(lab.data / "in.bam")
    with lab_request_context(user=LabUser("alice")):
        got = write_state_bam([str(src)], str(lab.runs / "out.bam"), rules=_rules(), anchors=_anchors(),
                              chrom="chr19", start=47_514_000, end=47_519_000)
    assert got["reads"] > 100
    assert sorted(p.name for p in lab.runs.iterdir()) == ["out.bam", "out.bam.bai"]
