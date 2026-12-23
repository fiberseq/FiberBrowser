"""DddA CpG mask in the run wizard, the Library re-call and Find classes, with its Python twins.

FiberHMM's names: a policy, ``--cpg-mask-policy {unmethylated-only,methylated-only}`` (unmethylated-only is the
default), and the switch that turns the mask off, ``--no-use-m5c`` (for organisms without CpG methylation; from
FiberHMM 3.3 it is recorded in @PG and inherited downstream). In consensus: ``input.ddda_cpg_mask_policy`` (3.3),
``input.use_m5c`` auto/on/off (newer) and ``input.ddda_m5c_correction=false`` (off, every version). FiberBrowser's one
control offers unmethylated-only / methylated-only / off. These tests read the installed FiberHMM's own --help, parser
and schema; run them under FiberHMM 3.2.2 and 3.3 (run_pytest_both.sh).
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from library_fixtures import pipeline_settings
from services import library_jobs as jobs
from services import pipeline_inputs as pi

FAKE = Path(__file__).parent / "fake_fiberhmm_pipeline.py"


@pytest.fixture(scope="module")
def real_help() -> str:
    saved = os.environ.pop(pi.PIPELINE_ENV, None)
    try:
        command = pi.pipeline_command()
    finally:
        if saved is not None:
            os.environ[pi.PIPELINE_ENV] = saved
    assert command["argv"], command
    text = pi.pipeline_help(command["argv"], command.get("env"))
    assert text and "--cpg-mask-policy" in text
    return text


def without_off(help_text: str) -> str:
    """The same help from a pipeline without --use-m5c/--no-use-m5c."""
    return help_text.replace("--no-use-m5c", "--no-xx").replace("--use-m5c", "--xx")


def _parse(args, enzyme="ddda"):
    from fiberhmm.cli.pipeline import build_parser
    return vars(build_parser().parse_args(["r.fq", "--reference", "x.fa", "--enzyme", enzyme, "-o", "o", *args]))


# ------------------------------------------------------------------------------------------- detection

def test_the_values_are_the_real_pipelines(real_help):
    from fiberhmm.cli.pipeline import build_parser
    actions = {o: a for a in build_parser()._actions for o in a.option_strings}
    expected = list(actions["--cpg-mask-policy"].choices) + (["off"] if "--no-use-m5c" in actions else [])
    assert pi.cpg_mask_policies(real_help) == expected
    assert pi.cpg_mask_policies(without_off(real_help)) == list(actions["--cpg-mask-policy"].choices)
    assert pi.cpg_mask_policies(None) is None
    assert pi.cpg_mask_policies("usage: fiberhmm-pipeline --min-mapq MIN_MAPQ") is None


def test_status_reports_what_the_installed_pipeline_takes(client, monkeypatch):
    monkeypatch.setenv(pi.PIPELINE_ENV, f"{shlex.quote(sys.executable)} {shlex.quote(str(FAKE))}")
    for no_m5c, expected in ((None, ["unmethylated-only", "methylated-only", "off"]),
                             ("1", ["unmethylated-only", "methylated-only"])):
        if no_m5c:
            monkeypatch.setenv("FAKE_PIPELINE_NO_M5C", no_m5c)
        pi._help_cache.clear()
        status = client.get("/api/pipeline/status").json()
        assert status["cpg_mask_policies"] == expected
        assert status["default_options"]["cpg_mask_policy"] == "unmethylated-only"
    pi._help_cache.clear()


# ------------------------------------------------------------------------------------------- the wizard's flags

def _args(help_text, enzyme="ddda", **opts):
    return pi.option_args(pi.normalize_options(opts), enzyme, help_text)


def test_the_default_is_fiberhmms_and_never_passed(real_help):
    assert pi.DEFAULT_OPTIONS["cpg_mask_policy"] == pi.CPG_DEFAULT_POLICY == "unmethylated-only"
    for policy in (None, "", "default", "unmethylated-only"):
        args = _args(real_help, cpg_mask_policy=policy)
        assert "--cpg-mask-policy" not in args and "--no-use-m5c" not in args


def test_off_is_no_use_m5c_read_back_by_the_real_parser(real_help):
    args = _args(real_help, cpg_mask_policy="off")
    assert "--no-use-m5c" in args and "--cpg-mask-policy" not in args and args.count("--no-use-m5c") == 1
    parsed = _parse(args)
    assert parsed["use_m5c"] is False and parsed["cpg_mask_policy"] is None
    assert "CpG mask off" in pi.changed_options(pi.normalize_options({"cpg_mask_policy": "off"}), "ddda")
    assert not any(label.startswith("CpG mask switch") for label in
                   pi.changed_options(pi.normalize_options({"cpg_mask_policy": "off"}), "ddda"))


def test_off_is_never_sent_blind(real_help):
    with pytest.raises(pi.InputError, match="--no-use-m5c"):
        _args(without_off(real_help), cpg_mask_policy="off")
    with pytest.raises(pi.InputError, match="--no-use-m5c"):
        _args(None, cpg_mask_policy="off")  # the pipeline's --help could not be read


def test_methylated_only_still_works(real_help):
    args = _args(real_help, cpg_mask_policy="methylated-only")
    assert _parse(args)["cpg_mask_policy"] == "methylated-only"


def test_off_and_cpg_aware_recall(real_help):
    with pytest.raises(pi.InputError, match="contradict"):
        pi.normalize_options({"cpg_mask_policy": "off", "use_m5c": "on"})
    assert pi.normalize_options({"cpg_mask_policy": "off"})["use_m5c"] == "off"
    assert _args(real_help, cpg_mask_policy="off", use_m5c="off").count("--no-use-m5c") == 1
    with pytest.raises(pi.InputError):
        pi.normalize_options({"cpg_mask_policy": "partial"})


@pytest.mark.parametrize("enzyme", ["dddb", "hia5"])
def test_never_for_other_chemistries(real_help, enzyme):
    args = _args(real_help, enzyme, cpg_mask_policy="off")
    assert "--cpg-mask-policy" not in args and "--no-use-m5c" not in args


def _body(tmp_path, options):
    reads = tmp_path / "s_a.fastq"
    reads.write_text("@r\nACGT\n+\nIIII\n")
    ref = tmp_path / "ref.fa"
    ref.write_text(">chrT\n" + "ACGT" * 50 + "\n")
    return {"samples": [{"name": "s_a", "files": [{"path": str(reads), "kind": "fastq", "size": 1}]}],
            "reference": {"kind": "file", "path": str(ref)}, "enzyme": "ddda", "output_root": str(tmp_path / "out"),
            "regions": [], "cores": 1, "options": options, "input_kind": "reads"}


def test_validate_builds_the_command_or_refuses(client, monkeypatch, tmp_path):
    monkeypatch.setenv(pi.PIPELINE_ENV, f"{shlex.quote(sys.executable)} {shlex.quote(str(FAKE))}")
    pi._help_cache.clear()
    ok = client.post("/api/pipeline/validate", json=_body(tmp_path, {"cpg_mask_policy": "off"})).json()
    assert not any("CpG" in e["message"] for e in ok["errors"]), ok["errors"]
    assert "--no-use-m5c" in ok["jobs"][0]["command"] and "--cpg-mask-policy" not in ok["jobs"][0]["command"]
    monkeypatch.setenv("FAKE_PIPELINE_NO_M5C", "1")
    pi._help_cache.clear()
    refused = client.post("/api/pipeline/validate", json=_body(tmp_path, {"cpg_mask_policy": "off"})).json()
    assert not refused["ok"] and any("--no-use-m5c" in e["message"] for e in refused["errors"])
    pi._help_cache.clear()


# ------------------------------------------------------------------------------------------- Library re-call

def _entry(**changed):
    return {"pipeline": {"settings": pipeline_settings("ddda", **changed)}}


def test_a_recall_keeps_the_recorded_mask_unless_another_is_chosen(real_help):
    kept = jobs.recall_settings(_entry(), "ddda", real_help)
    assert kept["cpg_mask"] == {"recorded": "unmethylated-only", "chosen": None,
                                "choices": pi.cpg_mask_policies(real_help)}
    assert "--cpg-mask-policy" not in kept["extra"] and "--no-use-m5c" not in kept["extra"]
    chosen = jobs.recall_settings(_entry(), "ddda", real_help, cpg_mask_policy="methylated-only")
    assert chosen["cpg_mask"]["chosen"] == "methylated-only"
    assert chosen["extra"][chosen["extra"].index("--cpg-mask-policy") + 1] == "methylated-only"
    assert "CpG mask methylated-only (your choice; the original used unmethylated-only)" in chosen["labels"]
    back = jobs.recall_settings(_entry(cpg_mask_policy="methylated-only"), "ddda", real_help,
                                cpg_mask_policy="unmethylated-only")
    assert "--cpg-mask-policy" not in back["extra"]  # FiberHMM's default: not passed
    assert any(label.startswith("CpG mask unmethylated-only (your choice") for label in back["labels"])


def test_a_recall_with_off(real_help):
    result = jobs.recall_settings(_entry(use_m5c=True), "ddda", real_help, cpg_mask_policy="off")
    assert "--no-use-m5c" in result["extra"] and "--use-m5c" not in result["extra"]
    assert "CpG mask off (your choice; the original used unmethylated-only)" in result["labels"]
    with pytest.raises(jobs.RecallError, match="--no-use-m5c"):
        jobs.recall_settings(_entry(), "ddda", without_off(real_help), cpg_mask_policy="off")
    # A run called with --no-use-m5c is recorded as off, re-called as off, and a policy turns it back on.
    recorded = jobs.recall_settings(_entry(use_m5c=False), "ddda", real_help)
    assert recorded["cpg_mask"]["recorded"] == "off" and "--no-use-m5c" in recorded["extra"]
    on = jobs.recall_settings(_entry(use_m5c=False), "ddda", real_help, cpg_mask_policy="unmethylated-only")
    assert "--no-use-m5c" not in on["extra"] and "--use-m5c" not in on["extra"]


def test_the_mask_is_a_ddda_setting(real_help):
    entry = {"pipeline": {"settings": pipeline_settings("dddb")}}
    assert jobs.recall_settings(entry, "dddb", real_help)["cpg_mask"] is None
    with pytest.raises(jobs.RecallError, match="DddA setting"):
        jobs.recall_settings(entry, "dddb", real_help, cpg_mask_policy="off")


def test_the_route_checks_the_value_and_passes_it_on(client, monkeypatch):
    seen = {}

    def fake_recall(entry_id, options):
        seen.update(options)
        return {"success": True}
    import services.library_endpoint as endpoint
    monkeypatch.setattr(endpoint, "recall_entry", fake_recall)
    assert client.post("/api/library/entries/e1/recall", json={"dry_run": True, "cpg_mask_policy": "partial"}
                       ).status_code == 400
    assert client.post("/api/library/entries/e1/recall", json={"dry_run": True, "cpg_mask_policy": "off"}
                       ).status_code == 200
    assert seen["cpg_mask_policy"] == "off"


def _call_table():
    from services import recall_header as rh
    proc = subprocess.run([sys.executable, "-c", rh.PARSER_PROBE, "fiberhmm.cli.call", "", "table"],
                          capture_output=True, text=True, timeout=120)
    return rh.Table("fiberhmm-call", json.loads(proc.stdout.strip().splitlines()[-1]))


def test_a_header_recall_lists_the_chosen_mask_as_a_rewrite(tmp_path):
    from library_fixtures import make_bam
    from services import recall_header as rh
    from fiberhmm.pipeline.runner import _call_parser
    table = _call_table()
    reads = make_bam(tmp_path / "aligned.bam")

    def build(extra, **kw):
        cl = f"fiberhmm-call -i {reads} -o calls/out.bam --enzyme ddda --mode daf {extra} -c 4"
        return rh.build(tool="fiberhmm-call", cl=cl, table=table, entry_path=str(tmp_path / "entry.bam"),
                        enzyme=kw.pop("enzyme", "ddda"), platform="nanopore", outdir=str(tmp_path / "out"), cores=2,
                        ds="tf_decoder=multi_interval_v1 primary_only=on cpg_mask=unmethylated-only daf_run_mask=>=2",
                        **kw)

    def unlisted(result):
        before, after = (vars(_call_parser().parse_args(a)) for a in (result["original_args"], result["args"]))
        return after, rh.silent_changes(before, after, rh.allowed_changes("fiberhmm-call", result))

    kept = build("--use-m5c")
    assert kept["cpg_mask"] == {"recorded": "unmethylated-only", "chosen": None,
                                "choices": [*table.by_option["--cpg-mask-policy"]["choices"], "off"]}
    policy = build("--use-m5c", cpg_mask_policy="methylated-only")
    assert {"flag": "--cpg-mask-policy", "from": None, "to": "methylated-only",
            "why": "you chose this CpG mask"} in policy["rewrites"]
    after, silent = unlisted(policy)
    assert after["cpg_mask_policy"] == "methylated-only" and silent == []

    off = build("--use-m5c --cpg-mask-policy methylated-only", cpg_mask_policy="off")
    after, silent = unlisted(off)
    assert after["use_m5c"] is False and after["cpg_mask_policy"] is None and silent == []
    assert "--use-m5c" not in off["args"]

    recorded_off = build("--no-use-m5c")
    assert recorded_off["cpg_mask"]["recorded"] == "off"
    back = build("--no-use-m5c", cpg_mask_policy="unmethylated-only")
    after, silent = unlisted(back)
    assert after["use_m5c"] is None and silent == []
    with pytest.raises(rh.CommandError, match="DddA setting"):
        build("", enzyme="dddb", cpg_mask_policy="methylated-only")


def test_a_header_from_before_the_cpg_mask_offers_only_keeping_the_original(tmp_path):
    """A DddA call with no CpG mask record (before FiberHMM 3.0): the listed default change is the one choice."""
    from library_fixtures import make_bam
    from services import recall_header as rh
    table = _call_table()
    reads = make_bam(tmp_path / "aligned.bam")
    common = dict(tool="fiberhmm-call", cl=f"fiberhmm-call -i {reads} -o calls/out.bam --enzyme ddda --mode daf -c 4",
                  table=table, entry_path=str(tmp_path / "entry.bam"), enzyme="ddda", platform="nanopore",
                  outdir=str(tmp_path / "out"), cores=2, ds="tf_decoder=multi_interval_v1 primary_only=on")
    plain = rh.build(**common)
    assert plain["cpg_mask"] is None and any(c["id"] == "ddda_cpg" for c in plain["changed_defaults"])
    kept = rh.build(**common, keep_old=["ddda_cpg"])
    assert "--no-use-m5c" in kept["args"] and kept["cpg_mask"] is None
    with pytest.raises(rh.CommandError, match="keep the original behaviour"):
        rh.build(**common, cpg_mask_policy="off")


def test_a_pipeline_header_recall_takes_the_mask_on_the_pipeline(tmp_path):
    from library_fixtures import make_bam
    from services import recall_header as rh
    from fiberhmm.cli.pipeline import build_parser
    probe = subprocess.run([sys.executable, "-c", rh.PARSER_PROBE, "fiberhmm.cli.pipeline", "", "table"],
                           capture_output=True, text=True, timeout=120)
    table = rh.Table("fiberhmm-pipeline", json.loads(probe.stdout.strip().splitlines()[-1]))
    reads = make_bam(tmp_path / "aligned.bam")
    common = dict(tool="fiberhmm-pipeline", table=table, entry_path=str(tmp_path / "entry.bam"), enzyme="ddda",
                  platform="nanopore", outdir=str(tmp_path / "out"), cores=2, ds="", call_table=_call_table())
    cl = f"fiberhmm-pipeline {reads} --reference {reads} --enzyme ddda -o run --use-m5c"
    off = rh.build(cl=cl, **common, cpg_mask_policy="off")
    before, after = (vars(build_parser().parse_args(a)) for a in (off["original_args"], off["args"]))
    assert after["use_m5c"] is False
    assert rh.silent_changes(before, after, rh.allowed_changes("fiberhmm-pipeline", off)) == []
    nested = f"fiberhmm-pipeline {reads} --reference {reads} --enzyme ddda -o run --call-args='--no-use-m5c'"
    with pytest.raises(rh.CommandError, match="--call-args"):
        rh.build(cl=nested, **common, cpg_mask_policy="methylated-only")


# ------------------------------------------------------------------------------------------- Find classes

def test_find_classes_takes_only_what_this_fiberhmms_consensus_has():
    from services import consensus_workflow as cw
    _workflow, parameters = cw._runtime()
    groups = parameters.parameter_schema()
    names = {c["name"]: c for c in groups.get("input", [])}
    assert "ddda_m5c_correction" in names  # off, in every version
    parameters.parse_options({"input": {"ddda_m5c_correction": False}})
    cw.check_ddda_cpg_mask({"input": {"ddda_m5c_correction": False}}, groups)
    for name, value in ((cw.CPG_MASK_PARAMETER, "methylated-only"), (cw.CPG_OFF_PARAMETER, "off")):
        request = {"input": {name: value}}
        if name in names:
            cw.check_ddda_cpg_mask(request, groups)
            parameters.parse_options(request)
        else:
            with pytest.raises(ValueError, match="needs a newer FiberHMM"):
                cw.check_ddda_cpg_mask(request, groups)


# ------------------------------------------------------------------------------------------- Python twins

def _client():
    from browser_client import BrowserClient
    return object.__new__(BrowserClient)


def test_run_and_validate_map_ddda_cpg_mask():
    client = _client()
    body = client._run_body([], {}, "ddda", "", [], 0, {}, 0, "reads", None, ddda_cpg_mask="off")
    assert body["options"]["cpg_mask_policy"] == "off"
    assert "cpg_mask_policy" not in client._run_body([], {}, "ddda", "", [], 0, {}, 0, "reads", None)["options"]
    with pytest.raises(ValueError, match="DddA"):
        client._run_body([], {}, "dddb", "", [], 0, {}, 0, "reads", None, ddda_cpg_mask="off")
    with pytest.raises(ValueError, match="ddda_cpg_mask"):
        client._run_body([], {}, "ddda", "", [], 0, {}, 0, "reads", None, ddda_cpg_mask="partial")
    sent = {}
    client._post = lambda path, body: sent.update(path=path, body=body) or {}
    client.validate_fiberhmm_run([], {}, "ddda", ddda_cpg_mask="methylated-only")
    assert sent["path"] == "/api/pipeline/validate" and sent["body"]["options"]["cpg_mask_policy"] == "methylated-only"
    client.run_fiberhmm([], {}, "ddda", ddda_cpg_mask="off")
    assert sent["path"] == "/api/pipeline/jobs" and sent["body"]["options"]["cpg_mask_policy"] == "off"


def test_recall_library_entry_maps_ddda_cpg_mask():
    client = _client()
    sent = {}
    client._post = lambda path, body: sent.update(path=path, body=body) or {}
    client.recall_library_entry("e1", ddda_cpg_mask="off")
    assert sent["path"] == "/api/library/entries/e1/recall" and sent["body"]["cpg_mask_policy"] == "off"
    client.recall_library_entry("e1")
    assert "cpg_mask_policy" not in sent["body"]


def test_get_pipeline_status_reads_the_route():
    client = _client()
    client._get = lambda path: {"path": path}
    assert client.get_pipeline_status() == {"path": "/api/pipeline/status"}


def test_find_classes_maps_ddda_cpg_mask():
    client = _client()
    sent = {}
    client._hub_datasets = lambda datasets: ["d1"]
    client._hub_region = lambda *a: dict(chrom="chrT", start=0, end=100, region_source="region", region_label="x")
    client._hub_request = lambda method, path, body=None, **k: sent.update(body=body) or {"job_id": "j1"}
    client.find_classes(scope="region", chrom="chrT", start=0, end=100, wait=False, ddda_cpg_mask="off")
    assert sent["body"]["parameters"]["input"]["ddda_m5c_correction"] is False
    assert "input.ddda_m5c_correction" in sent["body"]["explicit_parameters"]
    assert sent["body"]["parameters"]["input"]["correct_native"] is True  # the panel's preset still applies
    client.find_classes(scope="region", chrom="chrT", start=0, end=100, wait=False, ddda_cpg_mask="methylated-only")
    assert sent["body"]["parameters"]["input"]["ddda_cpg_mask_policy"] == "methylated-only"
    assert sent["body"]["parameters"]["input"]["use_m5c"] == "on"  # explicit: never an inherited off
    client.find_classes(scope="region", chrom="chrT", start=0, end=100, wait=False)
    assert {"ddda_cpg_mask_policy", "ddda_m5c_correction"}.isdisjoint(sent["body"]["parameters"]["input"])


# ------------------------------------------------------------------------------------------- recorded masks (3.3)

def _called_bam(path, *mask_records):
    """A DddA BAM whose header carries fiberhmm-call records: 'off' (--no-use-m5c, recorded explicit), 'on', or
    'inherited-off' (a replay that inherited off). Several records without PP are separate merged histories."""
    from library_fixtures import make_bam
    programs = []
    for i, mask in enumerate(mask_records):
        cl = "fiberhmm-call -i in.bam -o out.bam --enzyme ddda --mode daf" + (" --no-use-m5c" if "off" in mask else "")
        ds = ("mode=daf enzyme=ddda cpg_mask=off cpg_mask_source=" + ("inherited" if "inherited" in mask else "explicit")
              if "off" in mask else "mode=daf enzyme=ddda cpg_mask=unmethylated-only cpg_mask_source=default")
        programs.append({"ID": f"fiberhmm-call.{i}" if i else "fiberhmm-call", "PN": "fiberhmm-call", "CL": cl, "DS": ds})
    return make_bam(path, programs=programs)


def _ds(label, *paths):
    from types import SimpleNamespace
    return SimpleNamespace(id=label, label=label, data_type="bam", path=paths[0], paths=list(paths))


def _options(**inp):
    from services import consensus_workflow as cw
    _workflow, parameters = cw._runtime()
    return parameters.parse_options({"input": inp} if inp else {})


def _has_resolver():
    try:
        from fiberhmm.inference.consensus.bam import resolve_ddda_cpg_policy  # noqa: F401
        return True
    except ImportError:
        return False


def test_the_loader_inherits_a_recorded_off_through_fiberhmms_resolver(tmp_path):
    from services import consensus_workflow as cw
    off = _called_bam(tmp_path / "off.bam", "off")
    inherited = _called_bam(tmp_path / "inh.bam", "inherited-off")
    on = _called_bam(tmp_path / "on.bam", "on")
    if not _has_resolver():  # FiberHMM 3.2.2: no resolver, ddda_m5c_correction decides as before
        assert cw.resolve_dataset_cpg_mask(_options(), _ds("fly", off), "ddda", [None]) is None
        return
    assert cw.resolve_dataset_cpg_mask(_options(), _ds("fly", off), "ddda", [None]) == "off"
    assert cw.resolve_dataset_cpg_mask(_options(), _ds("fly", inherited), "ddda", [None]) == "off"
    assert cw.resolve_dataset_cpg_mask(_options(), _ds("mouse", on), "ddda", [None]) == "unmethylated-only"
    # Explicit beats recorded.
    assert cw.resolve_dataset_cpg_mask(_options(use_m5c="on"), _ds("fly", off), "ddda", [None]) == "unmethylated-only"
    assert cw.resolve_dataset_cpg_mask(_options(use_m5c="off"), _ds("mouse", on), "ddda", [None]) == "off"
    assert cw.resolve_dataset_cpg_mask(_options(), _ds("dddb", on), "dddb", [None]) is None


def test_a_mixed_history_is_refused_with_fiberhmms_message_unless_set_explicitly(tmp_path):
    from services import consensus_workflow as cw
    off = _called_bam(tmp_path / "off.bam", "off")
    on = _called_bam(tmp_path / "on.bam", "on")
    merged = _called_bam(tmp_path / "merged.bam", "off", "on")  # two histories merged into one BAM
    if not _has_resolver():
        assert cw.resolve_dataset_cpg_mask(_options(), _ds("both", off, on), "ddda", [None]) is None
        return
    for ds in (_ds("both", off, on), _ds("merged", merged)):
        with pytest.raises(ValueError) as refused:
            cw.resolve_dataset_cpg_mask(_options(), ds, "ddda", [None])
        assert any(marker in str(refused.value) for marker in cw.CPG_MIXED_MARKERS), refused.value
        assert cw.resolve_dataset_cpg_mask(_options(use_m5c="off"), ds, "ddda", [None]) == "off"
    # Two datasets of one run that record different masks.
    run = [None]
    assert cw.resolve_dataset_cpg_mask(_options(), _ds("fly", off), "ddda", run) == "off"
    with pytest.raises(ValueError) as refused:
        cw.resolve_dataset_cpg_mask(_options(), _ds("mouse", on), "ddda", run)
    assert any(marker in str(refused.value) for marker in cw.CPG_MIXED_MARKERS)


def test_fiberhmms_own_loader_refuses_with_the_same_words(tmp_path):
    """FiberHMM's BAM loader (all-BAM runs) words the refusal as FiberBrowser's panel expects."""
    if not _has_resolver():
        pytest.skip("FiberHMM 3.2.2 has no DddA CpG mask resolver")
    from fiberhmm.inference.consensus.bam import resolve_ddda_cpg_policy
    from services import consensus_workflow as cw
    with pytest.raises(ValueError) as refused:
        resolve_ddda_cpg_policy(_options()["input"], ("off", "unmethylated-only"))
    assert any(marker in str(refused.value) for marker in cw.CPG_MIXED_MARKERS)
