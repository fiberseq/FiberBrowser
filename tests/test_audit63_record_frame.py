"""Audit 63 D-9 (FiberBrowser part): the bam_tags record helpers count legacy ns/nl calls in the file's frame."""
from array import array

import pysam


def _read(header_pg):
    header = pysam.AlignmentHeader.from_dict({'HD': {'VN': '1.6'}, 'SQ': [{'SN': 'c', 'LN': 10_000}],
                                              'PG': header_pg})
    read = pysam.AlignedSegment(header)
    read.query_name, read.reference_id, read.reference_start = 'r', 0, 1_000
    read.flag = 16                                    # reverse: the two frames place the calls differently
    read.query_sequence = 'A' * 1_000
    read.cigarstring = '200S800M'
    read.set_tag('ns', array('I', [20, 300]))         # molecular 20 is SEQ 860 (aligned); SEQ 20 is soft-clipped
    read.set_tag('nl', array('I', [100, 100]))
    read.set_tag('nq', array('B', [220, 220]))
    return read


MOLECULAR_PG = [{'ID': 'fiberhmm-apply', 'PN': 'fiberhmm-apply', 'CL': 'fiberhmm-apply -i in.bam coord=molecular'}]


def test_the_record_count_uses_the_header_frame():
    from services.bam_tags import (bam_legacy_frame, footprint_call_count, record_footprint_count,
                                   record_legacy_frame, record_passes_call_rule)
    read = _read(MOLECULAR_PG)
    frame = bam_legacy_frame(read.header)
    assert frame == (True, False)
    assert record_legacy_frame(read) == frame
    file_count = footprint_call_count(read, frame)
    assert file_count != footprint_call_count(read, None)       # the frame matters for this record
    assert record_footprint_count(read) == file_count
    assert record_footprint_count(read, 200) == file_count       # the quality path too
    assert record_passes_call_rule(read, True, file_count, 0) is True


def test_an_explicit_file_frame_wins():
    from services.bam_tags import footprint_call_count, record_footprint_count
    read = _read(MOLECULAR_PG)
    seq = (False, False)
    assert record_footprint_count(read, 0, seq) == footprint_call_count(read, seq)
