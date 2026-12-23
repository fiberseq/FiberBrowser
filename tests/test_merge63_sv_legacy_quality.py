"""Merge audit 63 Codex 321 r1 #4: compact SV entries keep 3.1.4's legacy footprint-quality rule (B-H4): a legacy
ns/nl/nq record (no MA) none of whose calls reach the footprint quality is dropped at any Min footprints, as
bam_tags.record_passes_call_rule drops it."""
from array import array

import pysam

from services.bam_tags import record_passes_call_rule
from services.signal_evidence import min_footprints_for_request, read_filters_for_request
from services.sv_endpoint import _compact_record
from services.sv_evidence import call_rule_keeps, select_cohort


def _read(quals):
    header = pysam.AlignmentHeader.from_dict({"HD": {"VN": "1.6"}, "SQ": [{"SN": "chrQ", "LN": 10000}]})
    r = pysam.AlignedSegment(header)
    r.query_name, r.reference_id, r.reference_start = "legacy", 0, 100
    r.query_sequence = "A" * 1000
    r.cigarstring = "1000M"
    r.mapping_quality = 60
    r.set_tag("ns", array("I", [10, 300]))
    r.set_tag("nl", array("I", [140, 140]))
    r.set_tag("nq", array("B", quals))
    return r


def test_low_quality_legacy_record_is_dropped_at_min_footprints_0():
    low = _read([5, 9])
    with read_filters_for_request(min_fp_quality=20), min_footprints_for_request(0):
        assert not record_passes_call_rule(low, False, 0)
        entry = _compact_record(low, "chrQ", 50)
        assert not call_rule_keeps(entry, False)
        assert select_cohort([entry], include_duplicates=True, include_qcfail=True, hide_uncalled=False) == []
        good = _compact_record(_read([5, 30]), "chrQ", 50)
        assert call_rule_keeps(good, False)
    with min_footprints_for_request(0):                 # no footprint quality: kept
        assert call_rule_keeps(_compact_record(low, "chrQ", 50), False)
