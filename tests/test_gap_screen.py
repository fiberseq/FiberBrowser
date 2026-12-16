"""The terminal-gap screen and verdict cache (services/gap_screen.py; fix/fb-314 coverage speed).

The screen only ever clears a record (the loader keeps it); the loader stays the only place a record is rejected.
Every fixture here is judged both ways, screened and by the loader alone (``terminal_gap_rejected(screen=False)``),
at several Max gaps and Min footprint qualities: the sets must be equal, and no record the screen clears may be one
the loader rejects.
"""
from __future__ import annotations

import random
import sys
from array import array
from pathlib import Path
from types import SimpleNamespace

import pytest

pysam = pytest.importorskip("pysam")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
FRAME = ROOT / "tests" / "fixtures" / "fibertools_frame"
FIXTURES = [str(FRAME / n) for n in ("ft0.6.2_addnuc_fire.bam", "fiberhmm3.0.0_call.bam", "ft0.13_addnuc_fire.bam",
                                      "ft0.13_predict_m6a.bam")]
GAPS = (50, 100, 200, 500, 1000, 3000)
QUALITIES = (0, 1, 5, 6, 120)


def _records(path):
    with pysam.AlignmentFile(path) as bam:
        return [r for c in bam.references for r in bam.fetch(c)]


def _assert_parity(path, contig, length):
    """Screened == loader-only at every gap and quality; nothing cleared is rejected. Returns the rejection counts."""
    from services import gap_screen
    from services.compact_read_loader import gap_record_key
    from services.signal_bam_input import terminal_gap_rejected
    counts = {}
    with pysam.AlignmentFile(path) as bam:
        screen = gap_screen.GapScreen(bam.header)
        records = list(bam.fetch(contig))
    for gap in GAPS:
        for quality in QUALITIES:
            gap_screen.clear_verdicts()
            exact = terminal_gap_rejected(path, contig, 0, length, gap, min_fp_quality=quality, screen=False)
            gap_screen.clear_verdicts()
            fast = terminal_gap_rejected(path, contig, 0, length, gap, min_fp_quality=quality)
            assert fast == exact, (path, gap, quality)
            # Again, with the verdicts the first passes recorded.
            assert terminal_gap_rejected(path, contig, 0, length, gap, min_fp_quality=quality) == exact
            # A records= call (the record paths) too.
            assert terminal_gap_rejected(path, contig, 0, 0, gap, records=records, min_fp_quality=quality) == exact
            cleared = {gap_record_key(r) for r in records if screen.clears(r, gap, quality)}
            assert not cleared & exact, (path, gap, quality)
            counts[(gap, quality)] = len(exact)
    return counts


# ── The CIGAR walk ──────────────────────────────────────────────────────────────────────────────────────────────────

def test_the_cigar_walk_maps_as_the_coordinate_mapper():
    """aligned_span == CigarCoordMapper.aligned_query_interval_to_ref on random CIGARs (every op, zero lengths, hard
    and soft clips, skips, pads) and query spans on either side of the read middle."""
    from models.domain import CigarCoordMapper
    from services.gap_screen import aligned_span
    rnd = random.Random(7)
    for _ in range(3000):
        cigar = []
        if rnd.random() < 0.3:
            cigar.append((5, rnd.randint(1, 50)))
        if rnd.random() < 0.5:
            cigar.append((4, rnd.randint(0, 80)))
        for _op in range(rnd.randint(0, 9)):
            cigar.append((rnd.choice([0, 0, 0, 1, 2, 3, 6, 7, 8]), rnd.randint(0, 60)))
        if rnd.random() < 0.5:
            cigar.append((4, rnd.randint(0, 80)))
        ref_start = rnd.randint(0, 10_000)
        ref_end = ref_start + sum(n for op, n in cigar if op in (0, 2, 3, 7, 8))
        query_total = sum(n for op, n in cigar if op in (0, 1, 4, 7, 8))
        mapper = CigarCoordMapper(cigar, ref_start)
        for _span in range(8):
            a = rnd.randint(-3, query_total + 3)
            b = a + rnd.randint(-2, 120)
            assert aligned_span(cigar, ref_start, ref_end, query_total, a, b) == \
                mapper.aligned_query_interval_to_ref(a, b), (cigar, a, b)


# ── Fixtures: every one, both ways ──────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", FIXTURES)
def test_every_fixture_is_judged_alike_screened_and_by_the_loader(path):
    counts = _assert_parity(path, "chrT", 8000)
    assert any(counts.values()) and not all(counts.values())   # some rejected, some kept


def _rewritten(tmp_path, src, name, edit):
    out = str(tmp_path / name)
    with pysam.AlignmentFile(src) as bam:
        records = list(bam.fetch("chrT"))
        with pysam.AlignmentFile(out, "wb", header=bam.header) as w:
            for r in sorted((edit(r) or r for r in records), key=lambda r: r.reference_start):
                w.write(r)
    pysam.index(out)
    return out


def _supplementary(r):
    r.flag = r.flag | 2048


def _clipped(r):
    r.cigarstring = "300S7400M300S"


def _indels(r):
    r.cigarstring = "50S900M40I2000M300D1500M200N3000M510S"


def _deleted_ends(r):
    r.cigarstring = "100M1500D5000M1900I1000M"


def _legacy_only(r):
    for tag in ("MA", "AQ", "Ma", "Aq"):
        if r.has_tag(tag):
            r.set_tag(tag, None)


@pytest.mark.parametrize("src", FIXTURES)
@pytest.mark.parametrize("edit", [_supplementary, _clipped, _indels, _deleted_ends, _legacy_only])
def test_rewritten_fixtures_are_judged_alike(tmp_path, src, edit):
    """Supplementaries (exempt at quality 0, judged above it), clips and indels at the ends, records with only
    legacy tags: the screen never clears what the loader rejects."""
    path = _rewritten(tmp_path, src, f"{edit.__name__}.bam", edit)
    _assert_parity(path, "chrT", 8000)


# ── Synthetic records: the cases the screen must not clear, and the frames it must follow ───────────────────────────

def _write(tmp_path, records_fn, name="s.bam", header_extra=None):
    from live_lift_fixtures import write_bam
    return write_bam(tmp_path / name, records_fn, contigs=(("chrS", 20_000),), header_extra=header_extra)


def _rec(h, name, pos, cigar, tags=(), **kw):
    from live_lift_fixtures import make_record
    return make_record(h, name, "chrS", pos, cigar, tags=tags, **kw)


def _synthetic(h):
    ns = lambda starts, lengths, quals=None: (("ns", array("I", starts)), ("nl", array("I", lengths))) + \
        ((("nq", array("B", quals)),) if quals else ())
    ma = lambda text, aq=None: (("MA", text),) + ((("AQ", array("B", aq)),) if aq else ())
    return [
        # Nested legacy footprints, no MA: the last-starting call ends early (terminal_gap_rejects takes its end).
        _rec(h, "nested", 1000, "1000M", ns([100, 200], [800, 50])),
        # An unsorted nuc section: the first call written is the last on the read.
        _rec(h, "unsorted", 1000, "1000M", ma("1000;nuc+:900-60,10-30")),
        # Reverse reads, molecular ('.') and SEQ-frame ('+') groups, calls near one end only.
        _rec(h, "rev_mol", 3000, "1000M", ma("1000;nuc.:20-40"), reverse=True),
        _rec(h, "rev_seq", 3000, "1000M", ma("1000;nuc+:20-40,950-40"), reverse=True),
        # The first call in a soft clip: it maps to nothing; the next one is far in.
        _rec(h, "clip_first", 5000, "100S900M", ma("1000;nuc+:10-50,700-200,960-30")),
        # TF calls at the ends of a read whose nucleosomes sit in the middle.
        _rec(h, "tf_ends", 7000, "1000M", ma("1000;nuc+:400-150;tf+:5-20,980-15")),
        # MA beside Ma (fibertools Ma, molecular), and a non-spec MA beside legacy tags.
        _rec(h, "ma_and_Ma", 9000, "1000M", ma("1000;nuc+:400-100") + (("Ma", "1000;nuc.:5-50,950-40"),)),
        _rec(h, "bad_ma", 11000, "1000M", ma("1000;nuc+:abc") + ns([10, 900], [40, 80])),
        # Two strand characters in a head, an underscore integer: left to the loader.
        _rec(h, "two_strands", 13000, "1000M", ma("1000;nuc+Q.:10-40,950-40")),
        _rec(h, "underscore", 13000, "1000M", ma("1000;nuc+:1_0-40,950-40")),
        # Quality: every call below the floor (rejected at quality > 0), and a supplementary emptied the same way.
        _rec(h, "low_q", 15000, "1000M", ma("1000;nuc+Q:10-40,950-40", [5, 5]) + ns([9, 949], [40, 40], [5, 5])),
        _rec(h, "low_q_supp", 15000, "1000M", ma("1000;nuc+Q:10-40,950-40", [5, 5]) + ns([9, 949], [40, 40], [5, 5]),
             flag=2048),
        # Deletions at both ends: calls near the query ends sit far from the reference ends.
        _rec(h, "del_ends", 17000, "20M900D960M900D20M", ma("1000;nuc+:5-10,990-8")),
        # A read without any call tag (kept as a neutral row).
        _rec(h, "bare", 17000, "1000M"),
    ]


@pytest.mark.parametrize("header_extra", [None, {"PG": [{"ID": "fiberhmm", "PN": "fiberhmm", "VN": "3.3.2",
                                                          "CL": "fiberhmm-call coord=molecular"}]}])
def test_synthetic_records_are_judged_alike(tmp_path, header_extra):
    path = _write(tmp_path, _synthetic, header_extra=header_extra)
    counts = _assert_parity(path, "chrS", 20_000)
    assert counts[(200, 0)] > 0 and counts[(200, 120)] > counts[(200, 0)]


def test_what_the_screen_leaves_to_the_loader(tmp_path):
    """The cases above the screen cannot prove kept are left to the loader, whatever the gap."""
    from services.gap_screen import GapScreen
    path = _write(tmp_path, _synthetic)
    with pysam.AlignmentFile(path) as bam:
        screen = GapScreen(bam.header)
        by_name = {r.query_name: r for r in bam.fetch("chrS") if not r.is_supplementary}
        supp = next(r for r in bam.fetch("chrS") if r.is_supplementary)
    for name in ("nested", "bad_ma", "two_strands", "underscore"):
        assert not screen.clears(by_name[name], 100_000), name
    # Its calls' quality is 5: a floor above it empties the record (the loader rejects it), one at or below does not.
    assert not screen.clears(by_name["low_q"], 100_000, 120) and not screen.clears(by_name["low_q"], 100_000, 6)
    assert screen.clears(by_name["low_q"], 100_000, 5) and screen.clears(by_name["low_q"], 100_000, 0)
    assert not screen.clears(by_name["nested"], 100_000, 1)
    assert screen.clears(supp, 1, 0) and not screen.clears(supp, 100_000, 1)
    assert screen.clears(by_name["bare"], 1, 120)
    assert screen.clears(by_name["tf_ends"], 30) and not screen.clears(by_name["clip_first"], 300)


def test_supplementaries_sharing_name_flag_and_span_keep_their_own_verdicts(tmp_path):
    """Codex E10's pair (same name, flag, start and end; other CIGARs) at Min footprint quality 1 and 0."""
    from services.compact_read_loader import gap_record_key
    from services.signal_bam_input import terminal_gap_rejected
    tags = (("ns", array("I", [150, 1050])), ("nl", array("I", [40, 40])), ("nq", array("B", [255, 255])))
    path = _write(tmp_path, lambda h: [_rec(h, "r", 2000, "100S1000M", tags, flag=2048),
                                        _rec(h, "r", 2000, "1000M100S", tags, flag=2048)])
    _assert_parity(path, "chrS", 20_000)
    with pysam.AlignmentFile(path) as bam:
        a, b = sorted(bam.fetch("chrS"), key=lambda r: r.cigarstring != "100S1000M")
    gone = terminal_gap_rejected(path, "chrS", 0, 20_000, 200, min_fp_quality=1)
    assert gap_record_key(b) in gone and gap_record_key(a) not in gone
    assert not terminal_gap_rejected(path, "chrS", 0, 20_000, 200, min_fp_quality=0)


# ── The verdict cache ───────────────────────────────────────────────────────────────────────────────────────────────

FH = FIXTURES[1]   # read_rev rejected at 200, read_fwd kept


def _loader_spy(monkeypatch, result=None):
    """Record which records reach the loader; ``result``: what it answers (default: the real loader)."""
    from services import signal_bam_input
    real = signal_bam_input._loader_gap_rejected
    seen = []

    def spy(path, chrom, start, end, threshold, records, quality, header=None):
        seen.append(None if records is None else sorted(r.query_name for r in records))
        if result is not None:
            return frozenset(result)
        return real(path, chrom, start, end, threshold, records, quality, header=header)
    monkeypatch.setattr(signal_bam_input, "_loader_gap_rejected", spy)
    return seen


def test_a_display_load_notes_the_records_it_kept_and_the_gap_pass_skips_them(monkeypatch):
    from services import gap_screen
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.signal_bam_input import terminal_gap_rejected
    exact = terminal_gap_rejected(FH, "chrT", 0, 8000, 200, screen=False)
    assert {k[0] for k in exact} == {"read_rev"}
    gap_screen.clear_verdicts()
    monkeypatch.setattr(gap_screen.GapScreen, "_clears", lambda self, read, t, q: False)   # the cache alone
    build_compact_reads_from_bam(FH, "chrT", 2000, 3000, spanning_only=False, hide_terminal_gaps=True,
                                 terminal_gap_threshold=200, include_layers=True, requested_layers=("nuc",))
    seen = _loader_spy(monkeypatch)
    assert terminal_gap_rejected(FH, "chrT", 0, 8000, 200) == exact
    assert seen == [["read_rev"]]       # read_fwd was judged and kept by the display load; read_rev is decoded
    # Another Max gap has no notes yet: both are decoded.
    seen.clear()
    terminal_gap_rejected(FH, "chrT", 0, 8000, 150)
    assert seen == [["read_fwd", "read_rev"]]


def test_the_cache_never_rejects_a_record(monkeypatch):
    """A rejection always comes from the loader (which skips, never rejects, what a signal filter or a graph lift
    hides): with every record left to it and the loader leaving none out, none is left out."""
    from services import gap_screen
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.signal_bam_input import terminal_gap_rejected
    monkeypatch.setattr(gap_screen.GapScreen, "_clears", lambda self, read, t, q: False)
    build_compact_reads_from_bam(FH, "chrT", 0, 8000, spanning_only=False, hide_terminal_gaps=True,
                                 terminal_gap_threshold=200)
    _loader_spy(monkeypatch, result=())
    assert terminal_gap_rejected(FH, "chrT", 0, 8000, 200) == frozenset()


def test_the_cache_keeps_to_its_budget(monkeypatch):
    from services import gap_screen
    monkeypatch.setattr(gap_screen, "VERDICT_BUDGET", 10)
    a = gap_screen.verdict_bucket(("a", 1, 1), "c", 200, 0, create=True)
    for i in range(8):
        gap_screen.record_verdict(a, ("r", i), False)
    b = gap_screen.verdict_bucket(("b", 1, 1), "c", 200, 0, create=True)
    for i in range(8):
        gap_screen.record_verdict(b, ("r", i), False)
    assert len(b) == 8 and gap_screen.verdict_bucket(("a", 1, 1), "c", 200, 0) is None   # the older one went
    for i in range(8, 20):
        gap_screen.record_verdict(b, ("r", i), False)
    assert len(b) == 10 and gap_screen._verdict_total == 10
    gap_screen.record_verdict(b, ("x", 0), True)
    assert not gap_screen.verdict_kept(b, ("x", 0))


def test_no_verdict_from_a_lift_decode_or_a_load_that_dropped_read_end_calls(tmp_path):
    from services import gap_screen
    from services.compact_read_loader import build_compact_reads_from_bam
    build_compact_reads_from_bam(FH, "chrT", 0, 8000, spanning_only=False, terminal_gap_rule=200,
                                 include_lift_meta=True, include_supplementary=True)
    assert not gap_screen.verdict_bucket(gap_screen.file_identity(FH), "chrT", 200, 0)
    # Read-end calls shorter than 50 bp at both ends: dropped from the drawing, so no verdict; without the drop, one.
    path = _write(tmp_path, lambda h: [_rec(h, "ends", 1000, "1000M", (("MA", "1000;nuc+:1-20,400-100,985-15"),))])
    load = lambda drop: build_compact_reads_from_bam(path, "chrS", 0, 20_000, spanning_only=False,
                                                     hide_terminal_gaps=True, terminal_gap_threshold=200,
                                                     short_terminal_footprint_bp=drop)
    load(50)
    assert not gap_screen.verdict_bucket(gap_screen.file_identity(path), "chrS", 200, 0)
    load(0)
    assert len(gap_screen.verdict_bucket(gap_screen.file_identity(path), "chrS", 200, 0)) == 1   # kept


def test_a_changed_file_is_never_answered_from_old_verdicts(tmp_path, monkeypatch):
    import os
    import shutil
    from services import gap_screen
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.signal_bam_input import terminal_gap_rejected
    path = str(tmp_path / "c.bam")
    shutil.copy(FH, path)
    shutil.copy(FH + ".bai", path + ".bai")
    monkeypatch.setattr(gap_screen.GapScreen, "_clears", lambda self, read, t, q: False)
    build_compact_reads_from_bam(path, "chrT", 0, 8000, spanning_only=False, hide_terminal_gaps=True,
                                 terminal_gap_threshold=200)
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    seen = _loader_spy(monkeypatch)
    terminal_gap_rejected(path, "chrT", 0, 8000, 200)
    assert seen == [["read_fwd", "read_rev"]]


# ── Coverage decides inline ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("gap", [100, 200, 500])
def test_coverage_counts_alike_with_and_without_the_screen(tmp_path, monkeypatch, gap):
    from services import gap_screen
    from services.read_coverage import compute_binned_read_coverage
    from services.signal_evidence import max_terminal_gap_for_request
    paths = FIXTURES + [_write(tmp_path, _synthetic)]

    def depth(path, contig, length):
        ds = SimpleNamespace(id="d", data_type="bam", paths=[path], label="d")
        with max_terminal_gap_for_request(gap):
            return compute_binned_read_coverage([ds], contig, 0, length, 40,
                                                bam_handle_getter=lambda p: pysam.AlignmentFile(p),
                                                bigbed_handle_getter=lambda p: None)["coverage"]
    places = [(p, "chrT", 8000) for p in FIXTURES] + [(paths[-1], "chrS", 20_000)]
    screened = [depth(*place) for place in places]
    gap_screen.clear_verdicts()
    monkeypatch.setattr(gap_screen.GapScreen, "_clears", lambda self, read, t, q: False)
    assert [depth(*place) for place in places] == screened


# ── Min footprints: the count screen ────────────────────────────────────────────────────────────────────────────────

def _count_cases(tmp_path):
    paths = list(FIXTURES) + [_write(tmp_path, _synthetic)]
    for src in FIXTURES:
        for edit in (_supplementary, _clipped, _indels, _deleted_ends, _legacy_only):
            paths.append(_rewritten(tmp_path, src, f"{edit.__name__}_{Path(src).stem}.bam", edit))
    return paths


def test_the_footprint_count_screen_never_passes_a_record_the_count_fails(tmp_path):
    """footprints_at_least(read, n, q) only when record_footprint_count(read, q) >= n; and record_passes_call_rule
    answers alike with and without it (every fixture, rewritten fixtures and synthetic records)."""
    from services import gap_screen
    from services.bam_tags import record_footprint_count, record_passes_call_rule
    proven = 0
    for path in _count_cases(tmp_path):
        for r in _records(path):
            for q in (0, 1, 5, 6, 120):
                count = record_footprint_count(r, q)
                for n in (1, 2, 5, 10, 20, 40, 80):
                    if gap_screen.footprints_at_least(r, n, q):
                        proven += 1
                        assert count >= n, (path, r.query_name, n, q, count)
    assert proven > 0
    every = [(p, r) for p in _count_cases(tmp_path) for r in _records(p)]
    fast = [[record_passes_call_rule(r, True, n, q) for n in (1, 5, 40) for q in (0, 6, 120)] for _p, r in every]
    original = gap_screen.footprints_at_least
    gap_screen.footprints_at_least = lambda *a, **k: False
    try:
        exact = [[record_passes_call_rule(r, True, n, q) for n in (1, 5, 40) for q in (0, 6, 120)] for _p, r in every]
    finally:
        gap_screen.footprints_at_least = original
    assert fast == exact
