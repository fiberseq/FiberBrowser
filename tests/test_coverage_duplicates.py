"""Coverage counts the molecules the read panel shows (review round 3 follow-up).

fiberhmm-pipeline marks PCR duplicates 0x400 and keeps them (--dedup-mode flag,
the default). The read loaders leave duplicate-flagged molecules out unless the
panel shows duplicates; coverage counted them regardless, on linear and circular
contigs alike, so the zoomed-out coverage disagreed with the reads it stands for.
"""
from array import array
from types import SimpleNamespace

import pysam
import pytest

from models.domain import Dataset
from services.read_coverage import compute_binned_read_coverage
from test_circular_origin_spanning import CONTIG, L, _payload, _record, _sequence, _state


def _bam(tmp_path, *, circular):
    sq = {"SN": CONTIG, "LN": L}
    if circular:
        sq["TP"] = "circular"
    header = pysam.AlignmentHeader.from_dict({"HD": {"VN": "1.6", "SO": "coordinate"}, "SQ": [sq]})
    ext = _sequence() * 2
    tags = {"ns": array("i", [20]), "nl": array("i", [50]), "nq": array("B", [50])}
    records = [_record(header, "keep1", 100, 300, ext, tags=tags),
               _record(header, "keep2", 150, 300, ext, tags=tags),
               _record(header, "dup", 120, 300, ext, tags=tags, flag=0x400)]
    if circular:
        # An origin-spanning duplicate: its tail at 0..100 must follow the same rule.
        records.append(_record(header, "dupwrap", 900, 200, ext, flag=0x400, tags={
            "ns": array("i", [20, 150]), "nl": array("i", [50, 40]), "nq": array("B", [50, 50])}))
    unsorted = tmp_path / "unsorted.bam"
    with pysam.AlignmentFile(str(unsorted), "wb", header=header) as out:
        for record in records:
            out.write(record)
    path = tmp_path / "dups.bam"
    pysam.sort("-o", str(path), str(unsorted))
    pysam.index(str(path))
    return {"bam": str(path), "seq": _sequence()}


@pytest.mark.parametrize("circular", [False, True])
@pytest.mark.parametrize("include_duplicates", [False, True])
def test_coverage_counts_the_reads_the_panel_shows(tmp_path, circular, include_duplicates):
    from services.read_auxiliary_endpoint import get_coverage_payload

    state = _state(_bam(tmp_path, circular=circular))
    _payload_, reads = _payload(state, 0, 400, include_duplicates=include_duplicates, include_cigar=True)
    from services.signal_evidence import min_footprints_for_request
    with min_footprints_for_request(0):   # the payload above's Min footprints (the route's default, 0)
        coverage = get_coverage_payload(state, chrom=CONTIG, start=0, end=400, bins=1,
                                        include_duplicates=include_duplicates)
    assert coverage["coverage"] == [len(reads)]
    expected = {"keep1", "keep2"} | ({"dup"} | ({"dupwrap"} if circular else set())
                                     if include_duplicates else set())
    assert set(reads) == expected


class _BigBed:
    """The pyBigWig calls coverage makes: rows as (start, end, rest)."""

    def __init__(self, rows):
        self.rows = rows

    def chroms(self):
        return {CONTIG: L}

    def entries(self, chrom, start, end):
        return [row for row in self.rows if row[0] < end and row[1] > start]


def _bigbed_coverage(rows, start, end, segments=None, **kwargs):
    dataset = Dataset("bb", "mol.bb", "bb", data_type="bigbed")
    handle = _BigBed(rows)
    return compute_binned_read_coverage(
        [dataset], CONTIG, start, end, 1, bam_handle_getter=lambda p: None,
        bigbed_handle_getter=lambda p: handle, query_segments=segments, **kwargs)["coverage"]


def test_a_bigbed_molecule_across_the_seam_counts_once_per_bin():
    # One molecule written as two rows either side of the origin; the wrapped
    # view merges them into one read, so one coverage bin counts it once.
    rows = [(950, 1000, "mol\t0"), (0, 50, "mol\t0")]
    assert _bigbed_coverage(rows, 900, 1100, [(900, 1000, 0), (0, 100, 1000)]) == [1]
    # A linear window shows the two rows as two reads.
    assert _bigbed_coverage(rows, 0, L) == [2]


def test_bigbed_duplicate_rows_follow_the_panel(monkeypatch):
    import services.bigbed_detection as detection

    monkeypatch.setattr(detection, "bigbed_has_duplicate_field", lambda path: True)
    rows = [(100, 300, "a\t0"), (120, 300, "b\t1")]
    assert _bigbed_coverage(rows, 0, 400) == [1]
    assert _bigbed_coverage(rows, 0, 400, include_duplicates=True) == [2]


def test_coverage_follows_min_footprints_and_spanning_reads_only(tmp_path):
    """Audit 63 B-M9: a read with fewer calls than Min footprints is not counted (the read panel hides it), and under
    Spanning reads only a read not spanning the view is not counted either; both are in the cache key."""
    from services.read_auxiliary_endpoint import get_coverage_payload
    from services.signal_evidence import min_footprints_for_request, read_filters_for_request
    state = _state(_bam(tmp_path, circular=False))
    with min_footprints_for_request(0):
        every = get_coverage_payload(state, chrom=CONTIG, start=0, end=400, bins=1)["coverage"]
    with min_footprints_for_request(2):
        fewer = get_coverage_payload(state, chrom=CONTIG, start=0, end=400, bins=1)["coverage"]
    assert every == [2] and fewer == [0]        # keep1, keep2: one call each
    with min_footprints_for_request(0), read_filters_for_request(None, True):
        spanning = get_coverage_payload(state, chrom=CONTIG, start=120, end=380, bins=1)["coverage"]
    assert spanning == [1]                      # keep1 spans 100-400; keep2 starts at 150


def test_coverage_reads_each_bams_own_legacy_frame(tmp_path, monkeypatch):
    """Codex r8 M1: coverage's call rule took the first BAM's legacy frame for every BAM of a dataset."""
    import shutil
    from types import SimpleNamespace
    from services import legacy_frame
    a = _bam(tmp_path, circular=False)["bam"]
    b = str(tmp_path / "second.bam")
    shutil.copy(a, b)
    shutil.copy(a + ".bai", b + ".bai")
    asked = []
    monkeypatch.setattr(legacy_frame, "bam_legacy_frame_for", lambda path, header=None: asked.append(path) or (False, False))
    dataset = SimpleNamespace(id="d", data_type="bam", paths=[a, b])
    handles = {p: pysam.AlignmentFile(p, "rb") for p in (a, b)}
    compute_binned_read_coverage([dataset], CONTIG, 0, 400, 1, bam_handle_getter=handles.get,
                                 bigbed_handle_getter=lambda p: None)
    assert asked == [a, b]


def test_named_reads_load_unsampled_under_low_memory(tmp_path, monkeypatch):
    """Codex r9 H2: in low memory the direct loader sampled the view before filter_ids, so a saved filter (Quantify's
    fresh sample, the recluster presence check) lost named reads. A request naming its reads loads unsampled."""
    from services import read_endpoint, read_sampling
    state = _state(_bam(tmp_path, circular=False))
    state.performance = {"effective": "low"}
    monkeypatch.setattr(read_sampling, "sample_level", lambda *a, **k: 7)
    levels = []
    import services.working_sets as ws
    inner = ws._load_broad_reads
    monkeypatch.setattr(ws, "_load_broad_reads", lambda *a, **k: levels.append(k.get("sample_level")) or inner(*a, **{**k, "sample_level": 0}))
    _payload(state, 0, 400, hide_terminal_gaps=False, min_footprints=0, sample_seed="a")
    _payload(state, 0, 400, hide_terminal_gaps=False, min_footprints=0, sample_seed="b", filter_ids="keep1")
    assert levels and levels[0] == 7 and levels[-1] == 0
