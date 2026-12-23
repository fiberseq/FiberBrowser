"""Merge audit 63 Codex 321 r1 #2: the insertion lens's records (_site_records) follow the request's Max gap as the
read track does. On ft0.6.2_addnuc_fire.bam (chrT, two reads): both at Max gap 500 and 0, none at 200."""
from __future__ import annotations

from pathlib import Path

import pysam
import pytest

FIX = Path(__file__).resolve().parents[1] / "tests/fixtures/fibertools_frame/ft0.6.2_addnuc_fire.bam"


@pytest.mark.parametrize("gap, n", [(500, 2), (200, 0), (0, 2), (None, 2)])
def test_site_records_follow_max_gap(gap, n):
    from services import signal_evidence as se
    from services.insertion_lens import _site_records
    tok = se._max_terminal_gap.set(gap) if gap is not None else None
    try:
        with pysam.AlignmentFile(str(FIX)) as bam:
            names = {r.query_name for r, *_ in _site_records([str(FIX)], "chrT", 1, 8_000, bam_handle_getter=lambda _p: bam,
                                                             chrom_map={}, contig_links=None, hide_uncalled=False)}
        assert len(names) == n
    finally:
        if tok is not None:
            se._max_terminal_gap.reset(tok)
