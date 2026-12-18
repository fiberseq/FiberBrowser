"""In-app nucleosome layers on rows decoded by decode workers (worker vs in-process parity).

The nucleosome outputs an Analyse computes live in the server process (``services.nuc.store.STORE``, the regularity
tiles and references, the patch geometry). Decode workers are spawned processes without any of it, so rows they
decoded (a first paint's drawn reads, a view's full set on the background pool, pooled files, meta-locus chunks)
used to come back without the live ``nucsz``/``nucseg``/``nucreg``/``nucpatch`` layers and the molecule scalars.
Each worker path must give exactly the rows the in-process decode gives, internal fields included, under every read
filter. Real spawned workers throughout: an in-process stand-in shares the store and would hide the bug.
Synthetic Hia5 molecules (tests/nuc_fixtures.py).
"""
from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest

pytest.importorskip('pysam')
pytest.importorskip('fiberhmm.scan.modules.nuc')

from nuc_fixtures import chromatin_bam

CONTIG, LENGTH = 'chrR', 70_000
VIEW = (20_000, 45_000)
SETTINGS = {'calibration': 'self', 'calibration_population': 300}
NUC_GROUPS = ('nucsz', 'nucseg', 'nucreg', 'nucpatch')


def _state(bam):
    from models.domain import Dataset
    from state.browser_state import BrowserState
    st = BrowserState(None)
    ds = Dataset('ds0', bam, label='Synthetic')
    ds.available_layers = {'footprint': True}
    st.datasets = {'ds0': ds}
    st.chroms = [NS(name=CONTIG, size=LENGTH)]
    return st


@pytest.fixture(scope='module')
def computed(tmp_path_factory):
    import os
    from services.nuc import jobs, nucgeo
    from services.nuc.regularity import clear_references
    from services.nuc.store import STORE
    root = tmp_path_factory.mktemp('nuc_worker_parity')
    bam = chromatin_bam(root / 'chromatin.bam', contig=CONTIG, length=LENGTH)
    old = os.environ.get('FIBERBROWSER_SCAN_CACHE_DIR')
    os.environ['FIBERBROWSER_SCAN_CACHE_DIR'] = str(root / 'cache')
    STORE.clear()
    clear_references()
    nucgeo.clear()
    st = _state(bam)
    job = jobs.submit(st, dict(datasets=['ds0'], chrom=CONTIG, start=VIEW[0], end=VIEW[1], parameters=SETTINGS,
                               workers=2))
    assert jobs.wait(st, job['job_id'], timeout=900)['status'] == 'complete'
    path = st.datasets['ds0'].paths[0]
    assert STORE.has_rows(path)
    _regularity_reference(path)
    yield st
    from services import meta_locus_decode as md
    md.shutdown_workers(wait=True, timeout=30)
    STORE.clear()
    clear_references()
    nucgeo.clear()
    if old is None:
        os.environ.pop('FIBERBROWSER_SCAN_CACHE_DIR', None)
    else:
        os.environ['FIBERBROWSER_SCAN_CACHE_DIR'] = old


def _regularity_reference(path):
    """The dataset's random-packing regularity reference, ready before any comparison: a load naming the nucreg layer
    starts it in the background, and a row built before it lands has the fallback lane scale (on either path)."""
    import time
    from services.compact_read_loader import build_compact_reads_from_bam
    from services.nuc.regularity import digest8, path_params, reference_for_path
    build_compact_reads_from_bam(path, CONTIG, VIEW[0], VIEW[1], spanning_only=False, requested_layers=['nucreg'])
    d8 = digest8(path_params(path))
    deadline = time.time() + 600
    while reference_for_path(path, d8) is None and time.time() < deadline:
        time.sleep(0.2)
    assert reference_for_path(path, d8) is not None


def _plain(value):
    if hasattr(value, 'tolist'):
        return value.tolist()
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    if hasattr(value, '__iter__'):
        return list(value)
    return repr(value)


def _digest(rows) -> str:
    """Every field of every row, in order (internal fields included: nuc_live, the molecule scalars, the nucreg
    reference median, the lane scale, reach)."""
    return json.dumps(list(rows), sort_keys=True, default=_plain)


def _nuc_layer_count(rows) -> int:
    return sum(1 for r in rows for g in NUC_GROUPS if g in (r.get('layers') or {}))


def _path(st):
    return st.datasets['ds0'].paths[0]


def _inline(path, **options):
    from services.compact_read_loader import build_compact_reads_from_bam
    return build_compact_reads_from_bam(path, CONTIG, VIEW[0], VIEW[1], **options)


LAYER_REQUESTS = [
    pytest.param(None, id='all-layers'),
    pytest.param(['nucsz', 'nucseg', 'nucmol'], id='sizes-segments-scalars'),
    pytest.param(['nucreg'], id='regularity'),
    pytest.param(['nucpatch', 'nucsz'], id='patches'),
]
def _filtering(path, key, candidates, **fixed):
    """The first value of a read filter that leaves out some, not all, of the view's reads (in process)."""
    every = len(_inline(path, spanning_only=False, include_layers=True))
    for value in candidates:
        kept = len(_inline(path, spanning_only=False, include_layers=True, **fixed, **{key: value}))
        if 0 < kept < every:
            return {**fixed, key: value}
    pytest.fail(f'no {key} in {candidates} filters the fixture view')


FILTERS = [
    pytest.param(lambda path: {}, id='no-filters'),
    pytest.param(lambda path: _filtering(path, 'min_footprints', (40, 50, 60, 70, 80, 100, 120)), id='min-footprints'),
    pytest.param(lambda path: _filtering(path, 'terminal_gap_threshold', (300, 150, 80, 40, 20, 10, 5, 1),
                                         hide_terminal_gaps=True), id='max-gap'),
    # (the fixture writes calls on every read, so the rule keeps them all: parity of the option, not of removal)
    pytest.param(lambda path: {'hide_uncalled': True}, id='uncalled'),
]


@pytest.mark.parametrize('requested', LAYER_REQUESTS)
def test_worker_partitions_give_the_in_process_rows_with_their_nuc_layers(computed, requested):
    """parallel_bam_reads (a view's full set on the background pool, a large analysis load): digest-equal rows."""
    from services.parallel_reads import parallel_bam_reads
    path = _path(computed)
    options = dict(spanning_only=False, include_layers=True, requested_layers=requested)
    here = _inline(path, **options)
    for group in (requested or ('nucsz', 'nucseg')):
        if group in NUC_GROUPS:
            assert any(group in (r.get('layers') or {}) for r in here), group
    workers = parallel_bam_reads(path, CONTIG, VIEW[0], VIEW[1], dict(options), 2)
    assert len(workers) == len(here)
    assert _digest(workers) == _digest(here)


@pytest.mark.parametrize('filters', FILTERS)
def test_worker_rows_follow_the_read_filters_like_the_in_process_rows(computed, filters):
    """Max gap and min footprints leave out the same reads on both paths, and the rows kept carry the same layers
    (uncalled: the option's parity)."""
    from services.parallel_reads import parallel_bam_reads
    path = _path(computed)
    filters = filters(path)
    options = dict(spanning_only=False, include_layers=True, requested_layers=None, **filters)
    here = _inline(path, **options)
    assert _nuc_layer_count(here) > 0
    workers = parallel_bam_reads(path, CONTIG, VIEW[0], VIEW[1], dict(options), 2)
    assert [r['id'] for r in workers] == [r['id'] for r in here]
    assert _digest(workers) == _digest(here)


def test_first_paint_scoped_worker_decode_keeps_the_nuc_layers(computed):
    """A first paint's drawn reads decoded by name on workers (``_only_ids``)."""
    from services.parallel_reads import parallel_bam_reads
    from services.read_sampling import Sampler, sampling
    path = _path(computed)
    options = dict(spanning_only=False, include_layers=True)
    every = _inline(path, **options)
    ids = sorted({r['id'] for r in every})[::3]
    with sampling(Sampler(1, only_ids=frozenset(ids), exact_ids=True)):
        here = _inline(path, **options)
    workers = parallel_bam_reads(path, CONTIG, VIEW[0], VIEW[1], dict(options, _only_ids=ids), 2)
    assert _nuc_layer_count(here) > 0
    assert _digest(workers) == _digest(here)


@pytest.mark.parametrize('retain_packed', [False, True])
def test_pooled_files_on_workers_keep_the_nuc_layers(computed, retain_packed):
    """parallel_bam_files (a pooled dataset's files, one per worker), as rows and as retained display blocks."""
    from services.packed_reads import PackedReads
    from services.parallel_reads import parallel_bam_files
    path = _path(computed)
    options = dict(spanning_only=False, include_layers=True)
    here = _inline(path, **options) + _inline(path, **options)
    got = parallel_bam_files([path, path], CONTIG, VIEW[0], VIEW[1], [dict(options), dict(options)], 2,
                             retain_packed=retain_packed)
    if retain_packed:
        assert isinstance(got, PackedReads)
        # the display index covers the added layers, as a block built in this process does
        reference = PackedReads(here)
        assert got._display_index.bounds.tolist() == reference._display_index.bounds.tolist()
        span = VIEW[1] - VIEW[0]       # (the display index is region-relative)
        for start, end in ((0, 500), (10_000, 10_400), (span - 300, span)):
            near = list(reference.overlapping(start, end))
            assert len(near) > 0
            assert _digest(list(got.overlapping(start, end))) == _digest(near)
    assert _nuc_layer_count(here) > 0
    assert _digest(got) == _digest(here)


def test_the_display_loader_full_set_on_workers_equals_the_in_process_full_set(computed, monkeypatch):
    """build_direct_bam_reads, the display loader every view and analysis uses: a full set on the background pool
    (full_set_on_workers) equals the in-process decode, nuc layers and scalars included."""
    from services.read_route_helpers import build_direct_bam_reads, full_set_on_workers
    from services import parallel_reads
    st = computed
    path = _path(st)
    calls = []
    original = parallel_reads.parallel_bam_reads
    monkeypatch.setattr(parallel_reads, 'parallel_bam_reads', lambda *a, **k: calls.append(a[5]) or original(*a, **k))
    options = dict(spanning_only=False, include_layers=True, requested_layers=None)
    monkeypatch.setitem(st.performance, 'decode_workers', 1)
    here = build_direct_bam_reads(st, path, CONTIG, VIEW[0], VIEW[1], **options)
    assert not calls
    monkeypatch.setitem(st.performance, 'decode_workers', 2)
    token = full_set_on_workers.set(2)
    try:
        workers = build_direct_bam_reads(st, path, CONTIG, VIEW[0], VIEW[1], **options)
    finally:
        full_set_on_workers.reset(token)
    assert calls == [2]
    assert _nuc_layer_count(here) > 0
    assert _digest(workers) == _digest(here)


def test_meta_locus_worker_chunks_equal_the_in_process_decode(computed):
    """decode_entries_parallel (meta-locus chunks on the persistent pool) equals decode_entries here: rows are finished
    in the server process before they are clipped to their windows (plus- and minus-strand sites)."""
    from services import meta_locus_decode as md
    from services import meta_locus_pool as mp
    path = _path(computed)
    flank = 600
    regions = [[CONTIG, 22_000 + i * 1_700, 22_001 + i * 1_700, '+' if i % 2 else '-', f's{i}'] for i in range(12)]
    sites = mp.build_sites(regions, 'centre', flank)
    spec = dict(mp.DEFAULTS, regions_sha256=mp.regions_sha256(regions), flank_bp=flank)
    ix = mp.enumerate_dataset('ds0', [path], sites, spec)
    ents = [int(e) for e in ix.ranked(1)[:200]]
    assert ents
    loader = dict(include_methylation=False, include_layers=True, requested_layers=None)
    here_stats, par_stats = {}, {}
    here = md.decode_entries([path], ix, sites, ents, loader_options=loader, stats=here_stats)
    assert _nuc_layer_count(here.values()) > 0
    par = md.decode_entries_parallel([path], ix, sites, ents, loader_options=loader, stats=par_stats,
                                     options={'workers': 2, 'parallel_min_reads': 1})
    assert sorted(par) == sorted(here)
    assert _digest(par[e] for e in sorted(par)) == _digest(here[e] for e in sorted(here))
    assert par_stats.get('filtered', 0) == here_stats.get('filtered', 0)


def test_the_compact_all_background_full_set_equals_the_in_process_set(computed, monkeypatch):
    """The HTTP route the browser, the Python client and notebooks read (compact_all; background=true: the full set
    after a first paint, decoded on workers) answers the same rows as the in-process decode."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers.reads import router
    from services import parallel_reads
    from state.dependencies import get_state
    st = computed
    calls = []
    original = parallel_reads.parallel_bam_reads
    monkeypatch.setattr(parallel_reads, 'parallel_bam_reads', lambda *a, **k: calls.append(a[5]) or original(*a, **k))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_state] = lambda: st
    params = {'chrom': CONTIG, 'start': VIEW[0], 'end': VIEW[1], 'dataset_ids': 'ds0', 'max_reads': 0,
              'include_layers': 'true', 'include_metaprofile': 'false', 'min_footprints': 0}

    def reads(**extra):
        st.clear_cache()
        with TestClient(app) as client:
            resp = client.get('/api/reads/compact_all', params={**params, **extra})
        assert resp.status_code == 200, resp.text
        return resp.json()['datasets']['ds0']['reads']

    monkeypatch.setitem(st.performance, 'decode_workers', 1)
    here = reads()
    assert not calls
    monkeypatch.setitem(st.performance, 'decode_workers', 2)
    workers = reads(background='true')
    assert calls
    assert _nuc_layer_count(here) > 0
    assert json.dumps(workers, sort_keys=True) == json.dumps(here, sort_keys=True)


def test_meta_locus_clip_and_mirror_carry_per_interval_layer_fields():
    """Clipping keeps a layer's per-interval names and calls with their intervals; mirroring (minus-strand sites)
    reverses them, swaps a patch's start/end flags and flips a regularity layer's reach."""
    from services import meta_locus_decode as md
    from services.nuc.layers import flip_patch_flags
    read = {'intervals': [[0, 900, 147]], 'layers': {
        'nucpatch': {'intervals': [[0, 100, 100], [200, 400, 200], [700, 950, 250]],
                     'qualities': [[1, 2, 3], [1, 2, 9], [4, 5, 6]], 'quality_names': ['score', 'period', 'flags'],
                     'annotation_names': ['a', 'b', 'c'], 'circular_ids': ['a', 'b', 'c'],
                     '_fiberbrowser_calls': [['p:0', 0, 1], ['p:1', 1, 2], ['p:2', 2, 3]]},
        'nucreg': {'intervals': [[100, 600, 500]], 'reach': [50, 800]}}}
    clipped = md.clip_compact_read(read, -100, 800)
    patch = clipped['layers']['nucpatch']
    assert patch['intervals'] == [[100, 300, 200], [600, 800, 250]]
    assert patch['annotation_names'] == ['b', 'c'] and patch['circular_ids'] == ['b', 'c']
    assert [c[0] for c in patch['_fiberbrowser_calls']] == ['p:1', 'p:2']
    assert clipped['layers']['nucreg']['reach'] == [-50, 700]
    mirrored = md.mirror_compact_read(clipped, 800)
    mp_ = mirrored['layers']['nucpatch']
    assert mp_['intervals'] == [[0, 200, 250], [500, 700, 200]]
    assert mp_['annotation_names'] == ['c', 'b']
    # (the flags column [4, 5, 6] clipped to [5, 6], reversed, each flag flipped)
    assert mp_['qualities'][2] == [flip_patch_flags(6), flip_patch_flags(5)]
    assert flip_patch_flags(1) == 2
    assert mirrored['layers']['nucreg']['reach'] == [100, 850]
