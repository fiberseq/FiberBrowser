"""Audit 63 B-H14: the selected-read BAM export writes only records the read track shows under the read policy."""
from array import array

import pysam

from audit63_fixtures import CHROM, REF_LEN, VIEW, _fp, _signal, state_for
from services.read_policy import ReadPolicy


def _bam(path):
    header = {'HD': {'VN': '1.6', 'SO': 'coordinate'}, 'SQ': [{'SN': CHROM, 'LN': REF_LEN}]}
    rows = [(0, 900, _fp(8, 220)), (0x400, 950, _fp(8, 220)), (0x100, 960, _fp(8, 220)), (0, 1_000, _fp(2, 220))]
    with pysam.AlignmentFile(str(path), 'wb', header=header) as out:
        for k, (flag, start, tags) in enumerate(rows):
            read = pysam.AlignedSegment(out.header)
            # The first three share the name of the shown read; the fourth (two calls) is another shown name.
            read.query_name = 'r' if k < 3 else 'f'
            read.reference_id, read.reference_start, read.flag, read.mapping_quality = 0, start, flag, 60
            read.query_sequence, read.cigarstring = 'A' * 2_400, '2400M'
            for tag, value in tags + _signal('detectable'):
                read.set_tag(tag, value)
            out.write(read)
    pysam.index(str(path))
    return str(path)


def _export(state, tmp_path, policy, ids=('r', 'f')):
    from services.read_bam_subset import write_read_subset_bam
    out = tmp_path / 'out.bam'
    with policy.applied(state):
        write_read_subset_bam(state, 'p', CHROM, VIEW[0], VIEW[1], list(ids), str(out))
    with pysam.AlignmentFile(str(out), 'rb') as bam:
        return sorted((r.query_name, r.flag) for r in bam)


def test_hidden_records_sharing_a_shown_name_are_not_written(tmp_path):
    state = state_for(_bam(tmp_path / 'p.bam'))
    assert _export(state, tmp_path, ReadPolicy()) == [('r', 0)]
    assert _export(state, tmp_path, ReadPolicy(include_duplicates=True, min_footprints=0)) == [('f', 0), ('r', 0),
                                                                                                 ('r', 0x400)]


def test_export_applies_spanning_and_the_footprint_floor(tmp_path):
    """Codex r2 H9: with Spanning reads only, a partial record of a selected name is not written; Min footprints
    counts calls at Min footprint quality, as on the read track."""
    from audit63_fixtures import CHROM, VIEW, names, state_for, write_bam
    from services.read_bam_subset import write_read_subset_bam
    from services.read_policy import ReadPolicy
    state = state_for(write_bam(tmp_path / 'p.bam'))
    ids = names('part') | names('good')
    with ReadPolicy(spanning=True, hide_uncalled=True, min_footprints=5).applied(state):
        out = write_read_subset_bam(state, 'p', CHROM, VIEW[0], VIEW[1], ids, str(tmp_path / 'o.bam'))
    assert out['reads'] == len(names('good')) and out['filtered'].get('spanning') == len(names('part'))
    assert out['missing'] == []
    # Min footprints counts calls at Min footprint quality; a layer nq rule transforms a written row's calls on the
    # read track but does not hide it (Codex r3 H1, r4 H1).
    with ReadPolicy(hide_uncalled=True, min_footprints=5, min_fp_quality=190).applied(state):
        out = write_read_subset_bam(state, 'p', CHROM, VIEW[0], VIEW[1], names('lowq'), str(tmp_path / 'q.bam'))
    assert out['reads'] == 0 and out['hidden'] == len(names('lowq'))
    with ReadPolicy(hide_uncalled=True, min_footprints=5, quality=(('nuc', 'nq', 190),)).applied(state):
        out = write_read_subset_bam(state, 'p', CHROM, VIEW[0], VIEW[1], names('lowq'), str(tmp_path / 'r.bam'))
    assert out['reads'] == len(names('lowq'))


def test_an_export_the_filters_empty_is_a_neutral_result():
    """Codex r2 M5: not a 404 'None of these reads align in this region'."""
    import json
    from services.read_bam_subset import filtered_empty_response
    r = filtered_empty_response({'reads': 0, 'hidden': 3, 'filtered': {'fewer': 3}})
    body = json.loads(r.body)
    assert r.status_code == 200 and body['empty'] and body['message'].startswith('No reads pass the current filters')
