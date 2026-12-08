"""Find classes on DddA data: FiberBrowser's own evidence loader takes the DddA CpG mask from FiberHMM 3.3's resolver
(fiberhmm.inference.consensus.bam.resolve_ddda_cpg_policy), as FiberHMM's BAM loader does; FiberHMM 3.2.2 keeps its
ddda_m5c_correction behaviour. Ported from FiberBrowser 3.2 (tests/test_ddda_cpg_mask.py, recorded masks)."""
import pytest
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
