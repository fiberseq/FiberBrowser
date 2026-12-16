"""One synthetic BAM for the audit-63 read-policy tests: a record of each kind each read filter decides.

Names say what each record is (all on CHROM, mapped, MAPQ 60, legacy ns/nl/nq footprints):

- ``good_<i>``: eight footprints of quality 220, spanning VIEW, detectable signal;
- ``bg_<i>``: like good, background signal (Hide background / Require detectable signal hide it);
- ``dup_<i>``: like good, flagged duplicate (0x400);
- ``qcf_<i>``: like good, flagged QC-fail (0x200), no chimera mark;
- ``few_<i>``: two footprints (Min footprints 5 hides it);
- ``lowq_<i>``: eight footprints of quality 10 (Min footprint quality 200 leaves none);
- ``uncalled_<i>``: no footprint calls;
- ``part_<i>``: like good, covering only the right half of VIEW (Spanning reads only hides it).
"""
from __future__ import annotations

import json
from array import array

import pysam

CHROM = 'chrP'
REF_LEN = 20_000
VIEW = (1_000, 3_000)
N = 3
KINDS = ('good', 'bg', 'dup', 'qcf', 'few', 'lowq', 'uncalled', 'part')


def _fp(n, q, length=2_400):
    # spread over the whole read: the read track trims (and here would drop) reads with long terminal gaps
    step = (length - 200) // max(1, n - 1)
    return [('ns', array('I', [20 + step * k for k in range(n)])), ('nl', array('I', [120] * n)),
            ('nq', array('B', [q] * n))]


def _signal(status):
    code = {'background': 1, 'detectable': 0}[status]
    return [('bg', code), ('me', json.dumps({'schema': 5, 'signal_status': status}))]


def write_bam(path, only=None, rename=None) -> str:
    """``only``: keep that kind's records; ``rename``: {name: new name} (one read name across two libraries)."""
    header = {'HD': {'VN': '1.6', 'SO': 'coordinate'}, 'SQ': [{'SN': CHROM, 'LN': REF_LEN}]}
    rows = []
    for i in range(N):
        good = _fp(8, 220) + _signal('detectable')
        rows += [
            (f'good_{i}', 900 + i, 2_400, 0, good),
            (f'bg_{i}', 901 + i, 2_400, 0, _fp(8, 220) + _signal('background')),
            (f'dup_{i}', 902 + i, 2_400, 0x400, good),
            (f'qcf_{i}', 903 + i, 2_400, 0x200, good),
            (f'few_{i}', 904 + i, 2_400, 0, _fp(2, 220) + _signal('detectable')),
            (f'lowq_{i}', 905 + i, 2_400, 0, _fp(8, 10) + _signal('detectable')),
            (f'uncalled_{i}', 906 + i, 2_400, 0, _signal('detectable')),
            (f'part_{i}', 2_000 + i, 1_600, 0, _fp(8, 220, 1_600) + _signal('detectable')),
        ]
    if only is not None:
        rows = [r for r in rows if r[0].rsplit('_', 1)[0] == only]
    if rename:
        rows = [(rename.get(r[0], r[0]),) + tuple(r[1:]) for r in rows]
    rows.sort(key=lambda r: r[1])
    with pysam.AlignmentFile(str(path), 'wb', header=header) as out:
        for name, start, length, flag, tags in rows:
            read = pysam.AlignedSegment(out.header)
            read.query_name, read.reference_id, read.reference_start = name, 0, start
            read.flag = flag
            read.mapping_quality = 60
            read.query_sequence = 'ACGT' * (length // 4)
            read.cigarstring = f'{length}M'
            for tag, value in tags:
                read.set_tag(tag, value)
            out.write(read)
    pysam.index(str(path))
    return str(path)


def names(kind):
    return {f'{kind}_{i}' for i in range(N)}


def state_for(path, dataset_id='p'):
    from models.domain import Dataset
    from state.browser_state import BrowserState
    state = BrowserState(None)
    state.drop_short_terminal_footprints = False
    ds = Dataset(dataset_id, path, dataset_id, data_type='bam')
    ds.available_layers = {'footprint': True, 'nuc': True}
    ds.has_signal_tags = True
    state.datasets[dataset_id] = ds
    state.dataset_order.append(dataset_id)
    return state


def display_names(state, policy, dataset_id='p', region=VIEW):
    """The reads the read track shows over ``region`` under ``policy`` (a ReadPolicy): the oracle."""
    from services.analysis_query import AnalysisReadQuery
    with policy.applied(state):
        q = AnalysisReadQuery.from_request(state, chrom=CHROM, start=region[0], end=region[1],
                                           dataset_ids=[dataset_id])
        ws = q.build_working_set(state, dataset_id)
    return {str(r.get('id')) for r in ws.reads}
