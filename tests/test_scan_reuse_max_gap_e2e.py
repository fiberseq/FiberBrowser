"""CLI scan reuse across Max gap, end to end (owner, 15 Dec: option A; coordinator: peaks only through the field).

``fiberhmm-scan`` at FiberHMM's defaults writes, per unit, the largest terminal gap among the records it kept, null
where turning the read-track gate on would read a record differently (an MA with no call group beside legacy calls,
a record normalisation changes or drops, a record Min footprint quality empties). A browser view at Max gap 500
reuses that scan module by module. Whenever it does, the reused rows must equal a fresh browser scan at Max gap 500
(gated) on every table, peaks included.

Two fixtures: the synthetic DAF BAMs as they are (every module is reused), and with odd records added
(duplicates, supplementaries, an MA of the wrong length beside a good Ma, an MA with empty call groups beside legacy
calls near both read ends). On the second, without the null, peaks differs (99 vs 103 hit rows) with no record over
Max gap. Skipped until the installed FiberHMM writes the record.
"""
from __future__ import annotations

import gzip
import io
import json
from array import array
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pysam = pytest.importorskip('pysam')
pytest.importorskip('fiberhmm.scan')

from scan_fixtures import multi_locus_daf_bam

CONTIG, LENGTH, MAX_GAP = 'chrT', 140_000, 500
MODULES = ('fp', 'nfr', 'nuc', 'peaks')
NFR = {'nfr': {'nfr': {'bootstrap': 0, 'kmax': 3, 'splits': 2}}}
pytestmark = pytest.mark.usefixtures("analyses_with_all_reads")


def _odd(src: Path, dst: Path) -> Path:
    """``src`` with odd copies of some records (new names): see the module docstring."""
    with pysam.AlignmentFile(str(src)) as bam:
        header = bam.header.to_dict()
        reads = list(bam)
    out = []
    for i, r in enumerate(reads):
        out.append(r)

        def copy(suffix):
            c = pysam.AlignedSegment.from_dict(r.to_dict(), r.header)
            c.query_name += suffix
            out.append(c)
            return c
        if i % 37 == 0:
            copy('_dup').flag |= 1024
        if i % 41 == 1:
            copy('_sup').flag |= 2048
        if i % 43 == 2:
            c, ma = copy('_Ma'), r.get_tag('MA')
            c.set_tag('Ma', ma)
            c.set_tag('MA', str(int(ma.split(';')[0]) + 5) + ma[ma.index(';'):])
        if i % 47 == 3:
            c, n = copy('_empty'), r.query_length
            c.set_tag('MA', f'{n};nuc.:;msp.:')
            c.set_tag('ns', array('I', [10, n - 200]))
            c.set_tag('nl', array('I', [147, 147]))
    out.sort(key=lambda r: (r.reference_id, r.reference_start))
    with pysam.AlignmentFile(str(dst), 'wb', header=header) as w:
        for r in out:
            w.write(r)
    pysam.index(str(dst))
    return dst


def _canonical(paths):
    from services.scan.identity import content_id
    return sorted((str(p) for p in paths), key=content_id)


def _cli(out: Path, bams) -> Path:
    from fiberhmm.scan.cli import main
    params = out.parent / (out.name + '.params.json')
    params.write_text(json.dumps(NFR))
    argv = [x for p in _canonical(bams) for x in ('--bam', p)] + \
        ['--genome', '--contigs', CONTIG, '--modules', ','.join(MODULES), '--no-annotate', '--cores', '2',
         '--parameters', str(params), '-o', str(out)]
    with redirect_stdout(io.StringIO()):
        assert main(argv) == 0
    return out


def _records_gaps(scan_dir: Path) -> bool:
    from services.scan.planning import GAP_SEEN_FIELD
    if GAP_SEEN_FIELD in (json.loads((scan_dir / 'manifest.json').read_text()).get('units') or {}):
        return True
    with gzip.open(scan_dir / 'units.tsv.bgz', 'rt') as handle:
        return GAP_SEEN_FIELD in handle.readline()


def _state(bams):
    from models.domain import Dataset
    st = NS(datasets={}, chroms=[NS(name=CONTIG, size=LENGTH)], performance={'effective': 'standard'})
    for i, p in enumerate(bams):
        ds = Dataset(f'ds{i}', str(p), label=f'DS{i}')
        st.datasets[ds.id] = ds
    return st


def _request(st):
    return dict(datasets=sorted(st.datasets), scope='view', chrom=CONTIG, start=0, end=LENGTH, modules=list(MODULES),
                workers=2, parameters=NFR)


def _rows(path: Path):
    with gzip.open(path, 'rt') as handle:
        return [line for line in handle if not line.startswith('#')]


@pytest.mark.parametrize('odd', [False, True], ids=['clean', 'odd-records'])
def test_a_reused_scan_equals_a_fresh_gated_scan_on_every_table(tmp_path, monkeypatch, odd):
    from services.scan import jobs, planning, registry
    from services.scan.registry import list_scans
    from services.signal_evidence import max_terminal_gap_for_request
    if not planning.scan_filter_supported('max_terminal_gap'):
        pytest.skip('needs FiberHMM 3.3.2 (max_terminal_gap)')
    bams = []
    for name, seed in (('a', 3), ('b', 11)):
        p = multi_locus_daf_bam(tmp_path / f'{name}.bam', seed=seed, contig=CONTIG, length=LENGTH)
        bams.append(_odd(p, tmp_path / f'{name}_odd.bam') if odd else p)
    cli = _cli(tmp_path / 'cli', bams)
    if not _records_gaps(cli):
        pytest.skip('the installed FiberHMM records no terminal gaps in its scans')
    # The plan with the CLI scan opened.
    monkeypatch.setenv('FIBERBROWSER_SCAN_CACHE_DIR', str(tmp_path / 'cache_reuse'))
    st = _state(bams)
    registry.open_scan(st, cli)
    with max_terminal_gap_for_request(MAX_GAP):
        plan = planning.build_plan(st, _request(st))
    reused = {m for m, c in plan['coverage'].items() if c.get('reuse')}
    for m, c in plan['coverage'].items():
        assert c.get('reuse') or c.get('not_reused'), f'{m}: neither reused nor a reason'
    # nuc is never reused across Max gap (its calls are corrected over every window the scan tested; final audit #4).
    assert 'nuc' not in reused and 'same read policy' in plan['coverage']['nuc']['not_reused'][0]['reason']
    if not odd:
        assert reused == set(MODULES) - {'nuc'}, plan['coverage']
    else:
        assert 'peaks' not in reused, 'an MA without call groups beside legacy calls: FiberHMM records null'
    # A fresh browser scan at the same Max gap, with no scan opened (gated).
    monkeypatch.setenv('FIBERBROWSER_SCAN_CACHE_DIR', str(tmp_path / 'cache_fresh'))
    fresh = _state(bams)
    with max_terminal_gap_for_request(MAX_GAP):
        job = jobs.submit(fresh, _request(fresh))
        done = jobs.wait(fresh, job['job_id'], timeout=1800)
    assert done['status'] == 'complete', done
    dirs = {m: Path(s.path) for s in list_scans(fresh) if s.source == 'cache' for m in (s.manifest.get('modules') or {})}
    for m in sorted(reused):
        tables = sorted(p.name for p in (dirs[m] / m).glob('*.tsv.bgz'))
        assert tables, m
        for name in tables:
            assert _rows(dirs[m] / m / name) == _rows(cli / m / name), f'{m}/{name}: reused rows differ from a fresh scan'


PRESET_MODULES = ('fp', 'nuc', 'peaks')


def _cli_preset(out: Path, bams) -> Path:
    """fiberhmm-scan --parameters browser_defaults (FiberHMM's preset); with a FiberHMM that has none, the same read
    policy from the browser's own definition (planning.browser_default_scan_filters)."""
    from fiberhmm.scan.cli import main
    from services.scan.planning import BROWSER_DEFAULTS_PRESET, browser_default_scan_filters
    base = [x for p in _canonical(bams) for x in ('--bam', p)] + \
        ['--genome', '--contigs', CONTIG, '--modules', ','.join(PRESET_MODULES), '--no-annotate', '--cores', '2',
         '-o', str(out)]
    with redirect_stdout(io.StringIO()):
        try:
            if main(base + ['--parameters', BROWSER_DEFAULTS_PRESET]) == 0:
                return out
        except SystemExit:
            pass
    import shutil
    shutil.rmtree(out, ignore_errors=True)
    params = out.parent / (out.name + '.params.json')
    params.write_text(json.dumps({'read_policy': {'filters': browser_default_scan_filters()}}))
    with redirect_stdout(io.StringIO()):
        assert main(base + ['--parameters', str(params)]) == 0
    return out


def test_a_preset_cli_scan_is_reused_at_the_browsers_defaults_and_equals_a_fresh_scan(
        tmp_path, monkeypatch, analyses_at_browser_default):
    """Owner, 15 Dec (option 1): a CLI scan made with FiberHMM's browser_defaults preset has the read policy of a view
    at the browser's defaults, so the view reuses it exactly (no equivalence needed), and its rows are the rows a
    fresh browser scan at those defaults computes, on every table."""
    from services.scan import jobs, planning, registry
    from services.scan.registry import list_scans
    from services.signal_evidence import max_terminal_gap_for_request
    if not planning.scan_filter_supported('max_terminal_gap'):
        pytest.skip('needs FiberHMM 3.3.2 (max_terminal_gap)')
    bams = [multi_locus_daf_bam(tmp_path / f'{n}.bam', seed=s, contig=CONTIG, length=LENGTH)
            for n, s in (('a', 3), ('b', 11))]
    cli = _cli_preset(tmp_path / 'cli', bams)
    req = lambda st: dict(_request(st), modules=list(PRESET_MODULES), parameters={})
    monkeypatch.setenv('FIBERBROWSER_SCAN_CACHE_DIR', str(tmp_path / 'cache_reuse'))
    st = _state(bams)
    registry.open_scan(st, cli)
    with max_terminal_gap_for_request(MAX_GAP):
        plan = planning.build_plan(st, req(st))
    for m, c in plan['coverage'].items():
        assert c['to_compute'] == [] and len(c['precomputed']) == c['total'] and not c.get('reuse'), (m, c)
    monkeypatch.setenv('FIBERBROWSER_SCAN_CACHE_DIR', str(tmp_path / 'cache_fresh'))
    fresh = _state(bams)
    with max_terminal_gap_for_request(MAX_GAP):
        done = jobs.wait(fresh, jobs.submit(fresh, req(fresh))['job_id'], timeout=1800)
    assert done['status'] == 'complete', done
    dirs = {m: Path(s.path) for s in list_scans(fresh) if s.source == 'cache' for m in (s.manifest.get('modules') or {})}
    for m in PRESET_MODULES:
        tables = sorted(p.name for p in (dirs[m] / m).glob('*.tsv.bgz'))
        assert tables, m
        for name in tables:
            assert _rows(dirs[m] / m / name) == _rows(cli / m / name), f'{m}/{name}: the preset scan differs'
