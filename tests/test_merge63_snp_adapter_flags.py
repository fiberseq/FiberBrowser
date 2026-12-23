"""Merge audit 63 Codex 321 r2 #17 (blocking, classic SNP adapter half): the hub's SNP state adapter decodes the
reads the read track shows: a duplicate shown by choice is decoded (read_alleles gets the request's flags, not its
defaults), and with Spanning reads only and the browser's view given, a read not spanning the view is left out."""
import pysam

from test_hub_completion import _called
from test_scan_hub import _state, _dataset
from services.feature_states import states_view
from services.hub.provider_states import browser_feature_states
from services.signal_evidence import read_filters_for_request, read_policy_for_request

HIT = dict(setId='browser:snp', hitId='hit', chrom='chrT', start=150, end=151, datasets=['sample'],
           stateSpec=dict(kind='snp', variantKind='snv', alleles=['A', 'C'], alt='C'))


def _bam(tmp_path):
    path = tmp_path / 'snps.bam'
    header = dict(HD=dict(VN='1.6', SO='coordinate'), SQ=[dict(SN='chrT', LN=1000)])
    with pysam.AlignmentFile(str(path), 'wb', header=header) as bam:
        for name, base, flag, start, n in [('dup', 'C', 1024, 100, 100), ('long', 'A', 0, 100, 100), ('short', 'C', 0, 140, 100)]:
            r = pysam.AlignedSegment()
            r.query_name = name
            r.reference_id, r.reference_start, r.flag, r.mapping_quality = 0, start, flag, 60
            r.query_sequence, r.cigarstring, r.query_qualities = base*n, f'{n}M', pysam.qualitystring_to_array('I'*n)
            _called(r)
            bam.write(r)
    pysam.index(str(path))
    return _state([_dataset('sample', str(path))], chroms=[('chrT', 1000)])


def _states(state):
    return browser_feature_states(state, HIT['setId'], dict(id='hit', hub_hit=HIT))[0]


def test_duplicates_shown_are_decoded(tmp_path):
    state = _bam(tmp_path)
    assert ('sample', 'dup') not in _states(state)
    with read_policy_for_request(include_duplicates=True):
        assert _states(state)[('sample', 'dup')] == '1'


def test_spanning_view_leaves_out_reads_not_spanning_it(tmp_path):
    state = _bam(tmp_path)
    assert _states(state)[('sample', 'short')] == '1'
    with read_filters_for_request(spanning=True), states_view({'chrom': 'chrT', 'start': 120, 'end': 190}):
        got = _states(state)
    assert ('sample', 'short') not in got and got[('sample', 'long')] == '0'
