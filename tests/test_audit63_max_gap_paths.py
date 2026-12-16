"""Hide terminal gaps / Max gap on the remaining paths (audit 63 B-3, coordinator decisions of 14 Dec 2026).

1. Which reads count never depends on the layers a request names: the display leaves out a read the terminal-gap
   rule rejects even when a named MA layer holds calls (3.1.3 kept it as a neutral row).
2. Scans and the nucleosome calibration take Max gap as FiberHMM 3.3.2's opt-in ``filters.max_terminal_gap``; a
   FiberHMM without it refuses them while Hide terminal gaps is on. FiberHMM's port decides as the read loader does.
3. Coverage, Read Stats, SV splits, multi-file BigBed molecules and MSP recovery, Find classes' shared-molecule check,
   DAF-C contacts, Autozoom, the early cluster and consensus samples and lifted exports leave out what Max gap hides.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

pysam = pytest.importorskip("pysam")

ROOT = Path(__file__).resolve().parents[1]
FRAME = ROOT / "tests" / "fixtures" / "fibertools_frame"
FT = str(FRAME / "ft0.6.2_addnuc_fire.bam")             # both reads hidden at Max gap 200, shown at 500
FH = str(FRAME / "fiberhmm3.0.0_call.bam")              # read_rev hidden at 200, read_fwd shown
FT13 = str(FRAME / "ft0.13_addnuc_fire.bam")            # MA nuc / msp layers; both hidden at 200


def _gap(value):
    from services.signal_evidence import max_terminal_gap_for_request
    return max_terminal_gap_for_request(value)


def _names(path):
    with pysam.AlignmentFile(path) as bam:
        return {r.query_name for r in bam.fetch("chrT")}


# ── 1. Named layers (r10 H2) ────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [FT13, FH])
@pytest.mark.parametrize("layers", [None, ("nuc",), ("msp",)])
def test_named_layers_never_keep_a_read_max_gap_hides(path, layers):
    """Red before (3.1.3 rule): with a named MA layer the display kept the rejected reads as neutral rows."""
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.signal_bam_input import terminal_gap_rejected
    gone = {k[0] for k in terminal_gap_rejected(path, "chrT", 0, 8000, 200)}
    assert gone
    rows = build_compact_reads_from_bam(path, "chrT", 0, 8000, spanning_only=False, hide_terminal_gaps=True,
                                       terminal_gap_threshold=200, include_layers=layers is not None,
                                       requested_layers=layers)
    assert {r["id"] for r in rows} == _names(path) - gone


# ── 2. Scans and calibration: FiberHMM 3.3.2's filter ──────────────────────────────────────────────────────────────

def _fiberhmm_takes_max_gap():
    from services.scan.planning import scan_filter_supported
    return scan_filter_supported("max_terminal_gap")


@pytest.mark.skipif(not _fiberhmm_takes_max_gap(), reason="needs FiberHMM 3.3.2 (read_policy.filters.max_terminal_gap)")
@pytest.mark.parametrize("path", [FT, FH, FT13])
@pytest.mark.parametrize("gap", [200, 500])
@pytest.mark.parametrize("quality", [0, 120])
def test_fiberhmm_decides_max_gap_as_the_read_loader(path, gap, quality):
    """Scans and calibrations (FiberHMM's port) and the browser's record loops leave out the same records."""
    from fiberhmm.scan.read_filters import normalize_filters
    from fiberhmm.scan.reads import iter_records
    from services.compact_read_loader import gap_record_key
    from services.signal_bam_input import terminal_gap_rejected
    base = dict(duplicates="include", chimeras="include", min_fp_quality=quality)
    with pysam.AlignmentFile(path) as bam:
        every = {gap_record_key(r) for r, *_ in iter_records(bam, "chrT", 0, 8000, normalize_filters(dict(base)))}
        kept = {gap_record_key(r) for r, *_ in iter_records(bam, "chrT", 0, 8000,
                                                             normalize_filters(dict(base, max_terminal_gap=gap)))}
    gone = terminal_gap_rejected(path, "chrT", 0, 8000, gap, min_fp_quality=quality)
    assert kept == every - gone


def test_scan_filter_and_refusal_text():
    from services.scan import planning
    assert "max_terminal_gap" in planning.BROWSER_FILTER_KEYS
    assert "3.3.2" in planning.MAX_GAP_SCAN_REFUSAL and "Hide terminal gaps" in planning.MAX_GAP_SCAN_REFUSAL
    assert "3.3.2" in planning.scan_filters_note([planning.MAX_GAP_LABEL])
    with _gap(0):
        assert planning.scan_max_terminal_gap() == 0
    with _gap(200):
        assert planning.scan_max_terminal_gap() == 200


def test_the_nucleosome_calibration_is_refused_without_fiberhmm_max_gap(monkeypatch):
    from services.nuc import calibration
    from services.scan import planning
    monkeypatch.setattr(planning, "scan_filter_supported", lambda key: key != "max_terminal_gap")
    with pytest.raises(calibration.CalibrationFilterError) as err:
        calibration.require_calibration_filters({"max_terminal_gap": 500})
    assert "3.3.2" in str(err.value)
    calibration.require_calibration_filters({"max_terminal_gap": 0})
    calibration.require_calibration_filters({})
    # The cache key stays total (a lookup never raises); the filter is not part of it without FiberHMM support.
    assert "max_terminal_gap" not in calibration.calibration_filters({"max_terminal_gap": 500})
    monkeypatch.setattr(planning, "scan_filter_supported", lambda key: True)
    calibration.require_calibration_filters({"max_terminal_gap": 500})
    assert calibration.calibration_filters({"max_terminal_gap": 500})["max_terminal_gap"] == 500
    assert "max_terminal_gap" not in calibration.calibration_filters({"max_terminal_gap": 0})


def test_the_nucleosome_policy_always_carries_max_gap():
    """At the default too (3.1.3 wrote it off the default only, so the panel's record loops kept those reads)."""
    from services.nuc.inputs import browser_filters_key
    base = {"uncalled": "include", "min_footprints": 0, "min_fp_quality": 0}
    assert browser_filters_key({**base, "max_terminal_gap": 500}) != browser_filters_key(base)
    assert browser_filters_key({**base, "max_terminal_gap": 500}) != browser_filters_key({**base, "max_terminal_gap": 0})
    assert browser_filters_key({**base, "max_terminal_gap": 0}) == browser_filters_key(base)    # off: as a CLI scan


# ── 3. The remaining paths ─────────────────────────────────────────────────────────────────────────────────────────

def _bam_dataset(*paths):
    return SimpleNamespace(id="d", data_type="bam", paths=list(paths), label="d")


def test_coverage_counts_only_the_reads_max_gap_shows():
    """Red before: /api/coverage counted both fixture reads at Max gap 200."""
    from services.read_coverage import compute_binned_read_coverage
    def depth():
        out = compute_binned_read_coverage([_bam_dataset(FT)], "chrT", 0, 8000, 8,
                                           bam_handle_getter=lambda p: pysam.AlignmentFile(p),
                                           bigbed_handle_getter=lambda p: None)
        return max(out["coverage"])
    with _gap(500):
        assert depth() == 2
    with _gap(200):
        assert depth() == 0
    with _gap(0):
        assert depth() == 2


def test_dafc_contacts_and_autozoom_leave_out_what_max_gap_hides():
    from services.bam_boundaries import get_read_boundaries_from_bam
    from services.dafc_reads import query_bam_for_dafc
    for gap, want in ((500, 2), (200, 1), (0, 2)):
        with _gap(gap):
            assert len(query_bam_for_dafc(FH, "chrT", 0, 8000, hide_uncalled=False)) == want, gap
            assert len(get_read_boundaries_from_bam(FH, "chrT", 0, 8000)) == want, gap
    with _gap(200):
        # a cap of one read: the shown read, never a slot spent on the hidden one
        with pysam.AlignmentFile(FH) as bam:
            fwd = next(r for r in bam.fetch("chrT") if r.query_name == "read_fwd")
        assert get_read_boundaries_from_bam(FH, "chrT", 0, 8000, max_reads=1) == [(fwd.reference_start,
                                                                                   fwd.reference_end)]


def test_find_classes_checks_shared_molecules_after_max_gap():
    """Red before (r10 H8): the two fixture BAMs share names; at 200 only one copy is read, yet sharing was refused."""
    from services.consensus_molecules import shared_molecules
    datasets = [dict(dataset_id="a", paths=[FT]), dict(dataset_id="b", paths=[FH])]
    region = dict(chrom="chrT", start=0, end=8000)
    from services.signal_evidence import analysis_min_footprints_default, hide_uncalled_for_request
    with analysis_min_footprints_default(0), hide_uncalled_for_request(False):
        assert len(shared_molecules(datasets, region, max_terminal_gap=500)) == 2
        assert shared_molecules(datasets, region, max_terminal_gap=200) == {}
        with _gap(200):
            assert shared_molecules(datasets, region) == {}


def test_the_early_consensus_sample_never_spends_a_slot_on_a_hidden_read():
    """Red before (r10 M2): the capped selection admitted the preferred, hidden read_rev."""
    from services.consensus_evidence import _select_bam_evidence_read_names
    with _gap(200):
        names, _diag = _select_bam_evidence_read_names(FH, "chrT", 0, 8000, selection_start=0, selection_end=8000,
                                                       maximum_reads=1, preferred_read_ids=["read_rev"])
    assert names == ["read_fwd"]
    with _gap(500):
        names, _diag = _select_bam_evidence_read_names(FH, "chrT", 0, 8000, selection_start=0, selection_end=8000,
                                                       maximum_reads=1, preferred_read_ids=["read_rev"])
    assert names == ["read_rev"]


def _bigbed_merge(fp_rest, *, hide, rule, out=None):
    from services import compact_read_loader
    from test_compact_read_loader import FakeBigBed, bed12_rest
    handles = {
        "/a/s.bb": FakeBigBed({"chr2L": [(0, 2000, fp_rest)]}),
        "/a/s_tf.bb": FakeBigBed({"chr2L": [(0, 2000, bed12_rest("r", [20], [1000]))]}),
    }
    types = {"/a/s.bb": "footprint", "/a/s_tf.bb": "tf"}
    return compact_read_loader.build_compact_reads_from_bigbed(
        list(handles), "2L", 0, 2000, spanning_only=False, include_layers=True, requested_layers=["tf", "nuc"],
        hide_terminal_gaps=hide, terminal_gap_threshold=500 if hide else 0, terminal_gap_rule=rule,
        bigbed_handle_getter=lambda p: handles[p], overlay_type_detector=lambda p: types[p], format_cache={},
        terminal_gap_rejected_out=out)


def test_a_multi_file_bigbed_molecule_is_judged_without_the_hidden_gap_drawing():
    """Red before (r10 H10): with the drawing off the rule never saw the merged molecule."""
    from test_compact_read_loader import bed12_rest
    failing = bed12_rest("r", [100], [900])                  # 900 bp leading gap
    passing = bed12_rest("r", [100, 100], [50, 1850])
    out: set = set()
    assert _bigbed_merge(failing, hide=False, rule=500, out=out) == [] and out == {"r"}
    assert len(_bigbed_merge(failing, hide=False, rule=0)) == 1
    kept = _bigbed_merge(passing, hide=False, rule=500)
    assert kept == _bigbed_merge(passing, hide=False, rule=0)      # judged, never redrawn, no placeholder rows


def test_msp_recovery_never_adds_back_a_molecule_max_gap_left_out():
    """Red before (r10 H10): the MSP recovery appended unmatched molecules, the rejected one included."""
    from services.working_sets import _load_broad_reads
    msp = lambda rid: {"id": rid, "intervals": [[0, 10, -10]],
                       "layers": {"msp": {"intervals": [[0, 10, 10]], "qualities": None, "quality_names": []}}}

    def load(paths, *args, **kwargs):
        if paths == ["/a/s.msp.bb"]:
            return [msp("bad"), msp("good")]
        if kwargs.get("terminal_gap_rejected_out") is not None:
            kwargs["terminal_gap_rejected_out"].add("bad")
        return [{"id": "good", "intervals": [[0, 100, 100]]}]

    dataset = SimpleNamespace(data_type="bigbed", paths=["/a/s.bb", "/a/s.msp.bb"],
                              companion_layers={"msp": ["/a/s.msp.bb"]})
    out = _load_broad_reads(dataset=dataset, dataset_id="d", chrom="chr1", broad_start=0, broad_end=1000,
                            broad_width=1000, include_methylation=False, layer_key=("msp",),
                            include_layer_qualities=False, build_bam_reads=None, build_bigbed_reads=load,
                            load_bigbed_marks=lambda *a, **k: {})
    assert [r["id"] for r in out] == ["good"]


# ── Server paths: Read Stats, SV splits, the early cluster sample, lifted exports ───────────────────────────────────

@pytest.fixture
def client(tmp_path):
    import server as srv
    from plugins import init_context
    from services.local_auth import auth_headers
    from starlette.testclient import TestClient
    old = srv.state
    srv.state = srv.BrowserState(None, None, None, None)
    init_context(srv.state)
    srv.state.add_dataset("ft", FT)
    srv.state.add_dataset("fh", FH)
    try:
        yield TestClient(srv.app, headers=auth_headers()), srv.state
    finally:
        srv.state = old
        init_context(old)


def test_read_stats_names_reads_max_gap_hid(client):
    c, _state = client
    body = dict(read_ids_by_dataset={"fh": ["read_fwd", "read_rev"]}, min_footprints=0, hide_uncalled=False)
    query = dict(chrom="chrT", start=0, end=8000, spanning="false", min_footprints="0", hide_uncalled="false")
    r = c.post("/api/reads/stats", json=body, params=dict(query, max_terminal_gap="200"))
    assert r.status_code == 200, r.text
    agg = r.json()["aggregate"]
    assert agg["n_hidden_terminal_gap"] == 1 and agg["max_terminal_gap"] == 200
    assert [x["read_id"] for x in r.json()["per_read"]] == ["read_fwd"]
    r = c.post("/api/reads/stats", json=body, params=query)
    assert r.json()["aggregate"]["n_hidden_terminal_gap"] == 0 and len(r.json()["per_read"]) == 2


def test_sv_split_leaves_out_molecules_max_gap_hides(client):
    """Red before (r10 H7): the SV split classified the hidden reads."""
    c, _state = client
    body = dict(dataset_id="ft", chrom="chrT", start=0, end=8000, t="D", ref=4000, len=100)
    def assigned(**query):
        r = c.post("/api/sv/split", json=body, params={"min_footprints": "0", "hide_uncalled": "false", **query})
        assert r.status_code == 200, r.text
        return set(r.json()["assignments"])
    assert assigned() == _names(FT)
    assert assigned(max_terminal_gap="200") == set()


def test_the_early_cluster_sample_never_spends_a_slot_on_a_hidden_read(client):
    """Red before (r10 M2): target 1, seed "seed": the sample took read_rev, which Max gap 200 hides."""
    from services.cluster_sample import prepare_cluster_sample
    from services.signal_evidence import analysis_min_footprints_default, hide_uncalled_for_request
    _c, state = client
    with analysis_min_footprints_default(0), hide_uncalled_for_request(False):
        with _gap(500):
            first = prepare_cluster_sample(state, "fh", "chrT", 0, 8000, 1, "seed")
        with _gap(200):
            sample = prepare_cluster_sample(state, "fh", "chrT", 0, 8000, 1, "seed")
    assert first is not None and first.names == frozenset({"read_rev"})     # the fixture's draw at 500
    assert sample is None or sample.names == frozenset({"read_fwd"})


from test_audit63_max_gap_and_lift_count import lift_client  # noqa: E402,F401  (the one-record live-lift dataset)


def test_a_lifted_export_follows_max_gap(lift_client):
    """Red before: the lifted export wrote a record whose lifted row Max gap hides (250 bp trailing gap at 200)."""
    c, did = lift_client
    body = dict(dataset_id=did, chrom="chrT", start=1100, end=3100, read_ids=["mol"])
    r = c.post("/api/lift/export_bam", json=body, params={"min_footprints": "0"})
    assert r.status_code == 200 and r.content[:2] == b"\x1f\x8b", r.text[:200]       # a BGZF BAM
    r = c.post("/api/lift/export_bam", json=body, params={"min_footprints": "0", "max_terminal_gap": "200"})
    assert r.status_code == 200, r.text
    assert r.json()["empty"] and r.json()["hidden"] == 1 and "Max gap" in r.json()["message"]


# ── Codex r11 ───────────────────────────────────────────────────────────────────────────────────────────────────────

def _rewritten(tmp_path, src, name, edit):
    """``src``'s chrT records, each passed through ``edit`` (in place), as an indexed BAM."""
    out = str(tmp_path / name)
    with pysam.AlignmentFile(src) as bam:
        records = list(bam.fetch("chrT"))
        with pysam.AlignmentFile(out, "wb", header=bam.header) as w:
            for r in sorted((edit(r) or r for r in records), key=lambda r: r.reference_start):
                w.write(r)
    pysam.index(out)
    return out


def _fh_kept(path, gap, quality):
    from fiberhmm.scan.read_filters import normalize_filters
    from fiberhmm.scan.reads import iter_records
    from services.compact_read_loader import gap_record_key
    base = dict(duplicates="include", chimeras="include", min_fp_quality=quality)
    with pysam.AlignmentFile(path) as bam:
        every = {gap_record_key(r) for r, *_ in iter_records(bam, "chrT", 0, 8000, normalize_filters(dict(base)))}
        kept = {gap_record_key(r) for r, *_ in iter_records(bam, "chrT", 0, 8000,
                                                             normalize_filters(dict(base, max_terminal_gap=gap)))}
    return every, kept


def test_peaks_rows_follow_max_gap_not_their_own_cutoff(tmp_path, monkeypatch):
    """r11 H1, red before: the peaks module kept its own 500 bp cutoff whatever Max gap the view showed."""
    from services.scan import planning
    from services.scan.planning import _peaks_terminal_gap
    peaks = lambda out: out.get("peaks") or {}
    assert peaks(_peaks_terminal_gap({}, {"max_terminal_gap": 1500}, False)[0]) == {"terminal_gap_threshold": 1500}
    assert peaks(_peaks_terminal_gap({}, {"max_terminal_gap": 500}, False)[0]) == {}       # the module's default
    monkeypatch.setattr(planning, "scan_max_terminal_gap", lambda: 0)
    assert peaks(_peaks_terminal_gap({}, {}, False)[0]) == {"hide_terminal_gaps": False}   # Hide terminal gaps off
    out, conflicts = _peaks_terminal_gap({"peaks": {"terminal_gap_threshold": 900}}, {"max_terminal_gap": 1500}, False)
    assert peaks(out) == {"terminal_gap_threshold": 1500} and conflicts and conflicts[0]["used"] == "browser"
    # r12 M1: a winning parameter file whose own Max gap and peaks cutoff disagree is refused, as for the others.
    with pytest.raises(planning.ScanPlanError, match="make them agree"):
        _peaks_terminal_gap({"peaks": {"terminal_gap_threshold": 200}}, {"max_terminal_gap": 500}, True)


@pytest.mark.parametrize("layers", [None, ("nuc",), ("msp",)])
def test_a_supplementary_evidence_row_keeps_its_exemption_at_min_footprints(tmp_path, layers):
    """r11 H5, red before: at Min footprints 5 the display dropped a soft-clipped supplementary the record paths and
    FiberHMM keep (its local evidence row is exempt at Min footprint quality 0)."""
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.signal_bam_input import terminal_gap_rejected

    def supp(r):
        if r.query_name == "read_fwd":
            r.flag = 2048
            r.cigarstring = "500S7500M"
            r.reference_start = 500
        return r
    path = _rewritten(tmp_path, FT13, "supp.bam", supp)
    rows = build_compact_reads_from_bam(path, "chrT", 0, 8000, spanning_only=False, hide_terminal_gaps=True,
                                        terminal_gap_threshold=200, min_footprints=5, include_layers=layers is not None,
                                        requested_layers=layers)
    gone = {k[0] for k in terminal_gap_rejected(path, "chrT", 0, 8000, 200)}
    assert "read_fwd" in {r["id"] for r in rows} and "read_fwd" not in gone
    if _fiberhmm_takes_max_gap():
        every, kept = _fh_kept(path, 200, 0)
        assert kept == every - terminal_gap_rejected(path, "chrT", 0, 8000, 200)


@pytest.mark.parametrize("layers", [None, ("nuc",), ("tf",), ("msp",)])
def test_min_fp_quality_never_brings_back_a_read_max_gap_hides(tmp_path, layers):
    """r11 M3, red before: with every footprint under Min footprint quality, a named layer kept the read as a neutral
    row (and the record paths kept it) where the unlayered load and FiberHMM leave it out."""
    from array import array
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.signal_bam_input import terminal_gap_rejected

    def low(r):
        for tag in ("nq", "AQ"):
            if r.has_tag(tag):
                r.set_tag(tag, array("B", [10] * len(r.get_tag(tag))))
        return r
    path = _rewritten(tmp_path, FH, "low.bam", low)
    rows = build_compact_reads_from_bam(path, "chrT", 0, 8000, spanning_only=False, hide_terminal_gaps=True,
                                        terminal_gap_threshold=50, min_fp_quality=120,
                                        include_layers=layers is not None, requested_layers=layers)
    assert rows == []
    gone = {k[0] for k in terminal_gap_rejected(path, "chrT", 0, 8000, 50, min_fp_quality=120)}
    assert gone == _names(path)
    if _fiberhmm_takes_max_gap():
        every, kept = _fh_kept(path, 50, 120)
        assert kept == every - terminal_gap_rejected(path, "chrT", 0, 8000, 50, min_fp_quality=120)


def test_a_wide_window_is_judged_in_steps_as_in_one(monkeypatch):
    """r11 M4: terminal_gap_rejected steps over a wide window (a record across a step is judged in each, alike)."""
    from services import signal_bam_input
    whole = signal_bam_input.terminal_gap_rejected(FT, "chrT", 0, 8000, 200, screen=False)
    monkeypatch.setattr(signal_bam_input, "GAP_WINDOW_STEP_BP", 777)
    assert signal_bam_input.terminal_gap_rejected(FT, "chrT", 0, 8000, 200, screen=False) == whole and whole
    assert signal_bam_input.terminal_gap_rejected(FT, "chrT", 0, 8000, 200) == whole


def test_a_python_meta_locus_body_rule_wins_over_the_request_default():
    """r11 M2, red before: a body's terminal_gap_threshold lost to the request context's Max gap (500)."""
    import inspect
    from services import meta_locus_jobs
    src = inspect.getsource(meta_locus_jobs)
    assert 'int(opts["terminal_gap_threshold"]) if bool(opts["hide_terminal_gaps"]) else 0' in src


def test_a_lifted_export_never_writes_another_librarys_rejected_record(tmp_path, monkeypatch):
    """r11 H4, red before: the kept set held bare QNAMEs, so library 0's rejected record sharing library 1's kept name
    was written too."""
    import sys
    from array import array
    sys.path.insert(0, str(ROOT / "tests"))
    import server as srv
    from plugins import init_context
    from services.local_auth import auth_headers
    from services.lift import live_lift as ll
    from starlette.testclient import TestClient
    from live_lift_fixtures import MAT, make_record, write_bam, write_toy_sidecar
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    ll.clear_selection_cache()
    ll.clear_primary_cache()
    old = srv.state
    srv.state = srv.BrowserState(None, None, None, None)
    init_context(srv.state)
    try:
        c = TestClient(srv.app, headers=auth_headers())
        manifest = write_toy_sidecar(tmp_path / "map")
        gap = (("ns", array("I", [100, 900, 1600])), ("nl", array("I", [150, 150, 150])))           # 250 bp trailing
        full = (("ns", array("I", [100, 900, 1600, 1850])), ("nl", array("I", [150, 150, 150, 150])))
        a = write_bam(tmp_path / "a.bam", lambda h: [make_record(h, "mol", MAT, 100, "2000M", tags=gap)])
        b = write_bam(tmp_path / "b.bam", lambda h: [make_record(h, "mol", MAT, 100, "2000M", tags=full)])
        did = c.post("/api/lift/datasets", json={"paths": [a, b], "manifest": manifest}).json()["dataset"]["id"]
        body = dict(dataset_id=did, chrom="chrT", start=1100, end=3100, read_ids=["mol"])
        counts = {}
        for g in ("0", "200"):
            r = c.post("/api/lift/export_bam", json=body, params={"min_footprints": "0", "max_terminal_gap": g})
            assert r.status_code == 200 and r.content[:2] == b"\x1f\x8b", r.text[:300]
            out = tmp_path / f"out{g}.bam"
            out.write_bytes(r.content)
            with pysam.AlignmentFile(str(out)) as bam:
                counts[g] = sorted(len(rec.get_tag("ns")) for rec in bam)
        assert counts == {"0": [3, 4], "200": [4]}
    finally:
        srv.state = old
        init_context(old)


def test_lifted_nucleosome_records_take_max_gap_from_the_lifted_rows(monkeypatch):
    """r11 H3, red before: _lifted_records judged Max gap again on the source alignments (view_records), so a map that
    leaves a record's long terminal stretch out still dropped the read its lifted row shows."""
    from services.lift import reads as R
    from services.nuc import inputs as I, live as L, observations as O
    seen = {}
    row = {"id": "q", "strand": None, "live_lift": {"record": "s:0", "library": 0}}
    monkeypatch.setattr(R, "lifted_reads_for_region", lambda ds, c, a, b, opts: seen.setdefault("opts", opts) and [row])
    rec = L.Rec(path="/x.bam", sha="s", occ=0, qname="q", strand=None, supplementary=False, molwins=((0, 110),),
                blocks=((100, 210),))

    def view(source, windows, policy):
        seen.setdefault("policies", []).append(policy)
        return [rec]
    monkeypatch.setattr(L, "view_records", view)
    source = I.NucSource("d", "d", "lifted", ("/x.bam",), ("cid",), None)
    state = SimpleNamespace(datasets={"d": SimpleNamespace(id="d")})
    policy = {"filters": {"max_terminal_gap": 200, "min_fp_quality": 0, "uncalled": "exclude"}}
    got = O._lifted_records(state, source, "chrT", 0, 1000, None, [("src", 0, 1000)], policy)
    assert seen["opts"]["terminal_gap_rule"] == 200
    assert all("max_terminal_gap" not in (p.get("filters") or {}) for p in seen["policies"])
    assert [r.qname for r in got] == ["q"]


def _lift_export_counts(tmp_path, monkeypatch, records_by_library):
    """Export ``mol`` from a toy live-lift dataset (one source BAM per library) at Max gap 0 and 200: per gap, the
    written records' (flag, footprint count)."""
    import sys
    sys.path.insert(0, str(ROOT / "tests"))
    import server as srv
    from plugins import init_context
    from services.local_auth import auth_headers
    from services.lift import live_lift as ll
    from starlette.testclient import TestClient
    from live_lift_fixtures import write_bam, write_toy_sidecar
    monkeypatch.setenv("FIBERBROWSER_LIVE_LIFT", "1")
    ll.clear_selection_cache()
    ll.clear_primary_cache()
    old = srv.state
    srv.state = srv.BrowserState(None, None, None, None)
    init_context(srv.state)
    try:
        c = TestClient(srv.app, headers=auth_headers())
        manifest = write_toy_sidecar(tmp_path / "map")
        paths = [write_bam(tmp_path / f"lib{i}.bam", fn) for i, fn in enumerate(records_by_library)]
        did = c.post("/api/lift/datasets", json={"paths": paths, "manifest": manifest}).json()["dataset"]["id"]
        body = dict(dataset_id=did, chrom="chrT", start=1100, end=3100, read_ids=["mol"])
        counts = {}
        for g in ("0", "200"):
            r = c.post("/api/lift/export_bam", json=body, params={"min_footprints": "0", "max_terminal_gap": g})
            assert r.status_code == 200 and r.content[:2] == b"\x1f\x8b", r.text[:300]
            out = tmp_path / f"out{g}.bam"
            out.write_bytes(r.content)
            with pysam.AlignmentFile(str(out)) as bam:
                counts[g] = sorted((rec.flag, len(rec.get_tag("ns"))) for rec in bam)
        return counts
    finally:
        srv.state = old
        init_context(old)


def test_a_lifted_export_never_writes_the_rejected_segment_of_a_kept_molecule(tmp_path, monkeypatch):
    """r12 H1, red before: keyed by (library, QNAME), the export wrote a molecule's rejected primary beside its kept
    supplementary."""
    from array import array
    from live_lift_fixtures import MAT, make_record
    primary = (("ns", array("I", [100, 400])), ("nl", array("I", [150, 150])))         # 450 bp trailing gap
    supp = (("ns", array("I", [1100, 1500, 1850])), ("nl", array("I", [150, 150, 150])))

    def lib(h):
        return [make_record(h, "mol", MAT, 100, "1000M1000S", tags=primary),
                make_record(h, "mol", MAT, 1100, "1000S1000M", flag=2048, tags=supp)]
    counts = _lift_export_counts(tmp_path, monkeypatch, [lib])
    assert counts == {"0": [(0, 2), (2048, 3)], "200": [(2048, 3)]}


def test_clipped_footprints_are_no_quality_verdict(tmp_path):
    """r12 H3, red before: a supplementary whose footprints all lie in its clip (qualities 255) was rejected under
    Max gap at Min footprint quality 1, as if the quality floor had emptied it; FiberHMM keeps it."""
    from services.signal_bam_input import terminal_gap_rejected

    def clip(r):
        if r.query_name == "read_fwd":
            r.flag = 2048
            r.cigarstring = "7900S100M"
        return r
    path = _rewritten(tmp_path, FH, "clip.bam", clip)
    gone = terminal_gap_rejected(path, "chrT", 0, 8000, 200, min_fp_quality=1)
    assert "read_fwd" not in {k[0] for k in gone}
    if _fiberhmm_takes_max_gap():
        every, kept = _fh_kept(path, 200, 1)
        assert kept == every - gone


def test_two_supplementaries_sharing_name_flag_and_span_get_their_own_verdicts(tmp_path):
    """Codex E10, red before: two supplementaries of one read with the same name, flag, start and end (minimap2 -Y on
    a tandem repeat) shared one record key, so the Max gap verdict of one rejected both."""
    from array import array
    from services.compact_read_loader import gap_record_key
    from services.signal_bam_input import record_exclusion, terminal_gap_rejected
    from services.read_policy import ReadPolicy
    sys_path = str(ROOT / "tests")
    import sys
    sys.path.insert(0, sys_path)
    from live_lift_fixtures import make_record, write_bam
    tags = (("ns", array("I", [150, 1050])), ("nl", array("I", [40, 40])), ("nq", array("B", [255, 255])))
    # Same 1000 reference bases from 2000; A aligns query 100-1100 (both calls), B query 0-1000 (one call, 810 bp
    # trailing gap).
    path = write_bam(tmp_path / "pair.bam", lambda h: [
        make_record(h, "r", "chrS", 2000, "100S1000M", flag=2048, tags=tags),
        make_record(h, "r", "chrS", 2000, "1000M100S", flag=2048, tags=tags)], contigs=(("chrS", 10_000),))
    gone = terminal_gap_rejected(path, "chrS", 0, 10_000, 200, min_fp_quality=1)
    with pysam.AlignmentFile(path) as bam:
        a, b = sorted(bam.fetch("chrS"), key=lambda r: r.cigarstring != "100S1000M")
    assert gap_record_key(a) != gap_record_key(b)
    assert gap_record_key(b) in gone and gap_record_key(a) not in gone
    policy = ReadPolicy(max_terminal_gap=200, min_fp_quality=1)
    whys = [record_exclusion(r, None, ("chrS", 0, 10_000), policy, gap_rejected=gone) for r in (a, b)]
    assert whys[0] != "terminal_gap" and whys[1] == "terminal_gap"
