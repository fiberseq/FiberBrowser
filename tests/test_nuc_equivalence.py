"""Nucleosome panel P-B0 gate: loaded = live (NUC §5.2 "Equivalence tests").

1. Live outputs (services/nuc, per record from the complete source record) equal a ``fiberhmm-scan`` run's rows
   for every record: every ``nucsz``/``nucseg`` mark (reference envelope, molecular start and length, bytes, AN name)
   and every ``nucmol`` scalar, with the scan's calibration (opened scan) and with the browser's own calibration.
2. The browser's calibration (scope 'data') equals the scan's record byte for byte.
3. Overlapping views give identical molecule-wide rows.
4. The rows' layers are the same whether they come from the live store or the scan's tables-mode overlay.

Needs FiberHMM with the nuc scan module (skipped otherwise). The data are synthetic Hia5 molecules
(tests/nuc_fixtures.py).
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pysam = pytest.importorskip('pysam')
pytest.importorskip('fiberhmm.scan.modules.nuc')

from nuc_fixtures import chromatin_bam, with_tiles

CONTIG, LENGTH = 'chrS', 160_000
# Self calibration on a small population keeps the test quick; the browser passes the same settings.
SETTINGS = {'calibration': 'self', 'calibration_population': 400}

# Browser scans and live rows compared with FiberHMM CLI scans, which read at FiberHMM's defaults (every read):
# the browser at All reads keeps their read policy (3.1.3; test_scan_read_filters_browser tests the default).
pytestmark = pytest.mark.usefixtures("analyses_with_all_reads")


@pytest.fixture(scope='module')
def bam(tmp_path_factory):
    return chromatin_bam(tmp_path_factory.mktemp('nuc_eq') / 'chromatin.bam', contig=CONTIG, length=LENGTH)


@pytest.fixture(scope='module')
def scan_dir(bam, tmp_path_factory):
    from fiberhmm.scan import run_units
    from fiberhmm.scan.units import plan
    out = tmp_path_factory.mktemp('nuc_scan') / 'scan'
    units = plan({CONTIG: LENGTH}, genome=True, contigs=[CONTIG])
    run_units([{'dataset_id': 'dataset_1', 'paths': [bam]}], units, modules=['nuc'], params={'nuc': SETTINGS},
              out=out, annotate=False, cores=2)
    return out


@pytest.fixture(autouse=True)
def fresh_store(tmp_path, monkeypatch):
    from services.nuc.store import STORE
    monkeypatch.setenv('FIBERBROWSER_SCAN_CACHE_DIR', str(tmp_path / 'cache'))
    STORE.clear()
    yield
    STORE.clear()


def _state(bam):
    from models.domain import Dataset
    ds = Dataset('ds0', bam, label='Synthetic')
    return NS(datasets={ds.id: ds}, chroms=[NS(name=CONTIG, size=LENGTH)], performance={'effective': 'standard'})


def _compute(st, start=0, end=LENGTH, **extra):
    from services.nuc import jobs
    job = jobs.submit(st, dict(datasets=['ds0'], chrom=CONTIG, start=start, end=end, parameters=SETTINGS, workers=2,
                               **extra))
    done = jobs.wait(st, job['job_id'], timeout=900)
    assert done['status'] == 'complete', done
    return done


def _norm(out):
    return ({g: sorted(m) for g, m in out.groups.items()},
            {k: v for k, v in out.scalars.items()})


def test_live_rows_equal_the_scans_rows_with_its_calibration(bam, scan_dir):
    from services.nuc.loaded import scan_rows
    from services.nuc.store import STORE
    from services.scan.registry import open_scan
    st = _state(bam)
    scan = open_scan(st, scan_dir)
    assert scan.bindings['dataset_1']['status'] == 'bound'
    done = _compute(st)
    assert done['results']['ds0']['calibration']['source'] == 'scan'
    loaded = scan_rows(scan, 'ds0', CONTIG, 0, LENGTH)
    live = {(p, *k): with_tiles(p, k, v) for p in (str(Path(bam).resolve()),) for k, v in STORE.rows_of(p).items()}
    assert len(loaded) > 100
    assert set(loaded) == set(live)
    marks = 0
    for key, row in loaded.items():
        assert _norm(row) == _norm(live[key]), key
        marks += sum(len(m) for m in row.groups.values())
    assert marks > 5000


def test_browser_calibration_equals_the_scans_byte_for_byte(bam, scan_dir):
    from services.nuc.loaded import scan_rows
    from services.nuc.store import STORE
    from services.scan.registry import open_scan
    st = _state(bam)
    done = _compute(st)                      # no scan open: the browser calibrates (scope 'data')
    assert done['results']['ds0']['calibration']['source'] == 'computed'
    from services.nuc.jobs import active_config
    mine = active_config(st, 'ds0').calibration.wrapper
    theirs = json.loads((scan_dir / 'nuc' / 'extra' / 'calibration.json').read_text())
    assert json.dumps(mine, sort_keys=True) == json.dumps(theirs, sort_keys=True)
    # and so the live rows equal the scan's
    scan = open_scan(_state(bam), scan_dir)
    st2 = _state(bam)
    st2.datasets = st.datasets
    loaded = scan_rows(scan, 'ds0', CONTIG, 0, LENGTH)
    live = {(str(Path(bam).resolve()), *k): with_tiles(bam, k, v) for k, v in STORE.rows_of(bam).items()}
    assert set(loaded) == set(live) and all(_norm(loaded[k]) == _norm(live[k]) for k in loaded)
    # a second job reuses the cached record
    STORE.clear()
    assert _compute(_state(bam), 40_000, 50_000)['results']['ds0']['calibration']['source'] == 'cache'


def test_overlapping_views_give_identical_molecule_rows(bam):
    from services.nuc.store import STORE
    st = _state(bam)
    _compute(st, 20_000, 60_000)
    first = dict(STORE.rows_of(bam))
    STORE.clear()
    _compute(_state(bam), 40_000, 100_000)
    second = STORE.rows_of(bam)
    shared = set(first) & set(second)
    assert len(shared) > 20
    assert all(_norm(first[k]) == _norm(second[k]) for k in shared)


def _load(bam, start, end):
    from services.compact_read_loader import build_compact_reads_from_bam
    return build_compact_reads_from_bam(bam, CONTIG, start, end, spanning_only=False, include_layers=True,
                                        include_layer_qualities=True)


def test_layers_from_the_store_equal_the_scan_overlay(bam, scan_dir):
    from services.nuc.store import STORE
    from services.scan.overlay import apply_scan_overlays
    from services.scan.registry import open_scan
    st = _state(bam)
    start, end = 40_000, 52_000
    plain = _load(bam, start, end)
    assert not any('nucsz' in (r.get('layers') or {}) for r in plain)
    _compute(st, start, end)
    live = {(r['record_sha256'], r['alignment_occurrence']): r for r in _load(bam, start, end)}
    with_nuc = [r for r in live.values() if 'nucsz' in (r.get('layers') or {})]
    assert len(with_nuc) >= 10
    # the scan's tables-mode overlay on rows without live layers
    STORE.clear()
    st2 = _state(bam)
    open_scan(st2, scan_dir)
    overlaid = apply_scan_overlays(st2, 'ds0', CONTIG, start, end, _load(bam, start, end))
    by_key = {(r['record_sha256'], r['alignment_occurrence']): r for r in overlaid}
    for key, row in live.items():
        for group in ('nucsz', 'nucseg'):
            a = (row.get('layers') or {}).get(group)
            b = (by_key[key].get('layers') or {}).get(group)
            assert (a is None) == (b is None), (key, group)
            if a is None:
                continue
            for field in ('intervals', 'qualities', 'quality_names', 'annotation_names'):
                assert a[field] == b[field], (key, group, field)


def test_rows_carry_contract_quality_names_and_never_nucmol(bam):
    st = _state(bam)
    _compute(st, 40_000, 50_000)
    rows = [r for r in _load(bam, 40_000, 50_000) if 'nucsz' in (r.get('layers') or {})]
    assert rows and all('nucmol' not in r['layers'] for r in rows)
    # No named-class byte (named classes were removed, owner 20 Nov 2026).
    assert rows[0]['layers']['nucsz']['quality_names'] == ['coarse', 'posterior', 'z']
    assert rows[0]['layers']['nucseg']['quality_names'] == ['code', 'posterior_or_llr10', 'q_hat_minus_100_or_count']
    ds = st.datasets['ds0']
    assert ds.derived_layers['nucsz']['kind'] == 'nuc-live' and ds.available_layers['nucseg']


def test_a_genome_nuc_scan_makes_a_view_precomputed(bam, scan_dir):
    """scan-next follow-up: nuc's calibration no longer depends on the plan (scope 'data'), so an open genome scan
    covers a view's units; the old same-plan condition is gone."""
    from services.scan import planning
    from services.scan.registry import open_scan
    st = _state(bam)
    open_scan(st, scan_dir)
    assert json.loads((scan_dir / 'nuc' / 'extra' / 'calibration.json').read_text())['scope'] == 'data'
    plan = planning.build_plan(st, dict(datasets=['ds0'], scope='view', chrom=CONTIG, start=40_000, end=70_000,
                                        modules=['nuc'], parameters={'nuc': SETTINGS}))
    cov = plan['coverage']['nuc']
    assert cov['to_compute'] == [] and len(cov['precomputed']) == len(plan['units'])
    assert '--genome --zones chrS:' in plan['cli']['text']


def _summary(st, ds_id='ds0', start=40_000, end=52_000):
    from services.nuc.observations import summarize
    out = summarize(st, [dict(obsId='o', datasetId=ds_id, chrom=CONTIG, start=start, end=end)])['observations'][0]
    assert 'error' not in out, out
    return out


def _numbers(summary):
    return {k: summary[k] for k in ('records', 'computed', 'molecules', 'lowInformation', 'sizes', 'spacing', 'segments')}


def test_a_loaded_scan_summarises_without_compute_and_equals_live(bam, scan_dir):
    from services.scan.registry import open_scan
    st = _state(bam)
    open_scan(st, scan_dir)
    loaded = _summary(st)
    assert loaded['computed'] > 10 and loaded['notComputed'] == 0
    assert all(s.startswith('scan:') for s in loaded['sources'])
    _compute(st, 40_000, 52_000)
    live = _summary(st)
    assert live['sources'] == ['live']
    assert _numbers(loaded) == _numbers(live)


def test_an_annotated_bam_summarises_from_its_own_groups_and_equals_live(bam, tmp_path):
    from fiberhmm.scan import run_units
    from fiberhmm.scan.units import plan
    out = tmp_path / 'annotated_scan'
    run_units([{'dataset_id': 'dataset_1', 'paths': [bam]}], plan({CONTIG: LENGTH}, genome=True, contigs=[CONTIG]),
              modules=['nuc'], params={'nuc': SETTINGS}, out=out, annotate=True, cores=2)
    manifest = json.loads((out / 'manifest.json').read_text())
    annotated = str(out / manifest['outputs']['annotated'][0]['path'])
    st = _state(annotated)
    loaded = _summary(st)
    assert loaded['computed'] > 10 and loaded['sources'] == ['annotated']
    # live outputs of the annotated records (their calls are the input's) use the scan's calibration
    from services.scan.registry import open_scan
    open_scan(st, out)
    done = _compute(st, 40_000, 52_000)
    assert done['results']['ds0']['calibration']['source'] == 'scan'
    live = _summary(st)
    assert live['sources'] == ['live']
    # Marks are exact in both; nucmol scalars are bytes in an annotated BAM (CONTRACTS §6.4: lossy, the codec's
    # step), so spacing summaries agree to the codec step and the bytes agree exactly.
    a, b = _numbers(loaded), _numbers(live)
    assert {k: a[k] for k in a if k != 'spacing'} == {k: b[k] for k in b if k != 'spacing'}
    for key, step in (('regularity', 0.008), ('gapCv', 0.008)):
        assert all(abs(x - y) <= step for x, y in zip(a['spacing'][key], b['spacing'][key]))
    assert all(abs(x - y) <= 1 for x, y in zip(a['spacing']['nrl']['quantiles'], b['spacing']['nrl']['quantiles']))
    from services.nuc.loaded import loaded_rows
    from services.nuc.inputs import nuc_source
    from services.nuc.store import STORE
    live_rows = {(str(Path(annotated).resolve()), *k): with_tiles(annotated, k, v) for k, v in STORE.rows_of(annotated).items()}
    src = nuc_source(st, 'ds0')
    STORE.clear()
    ann = loaded_rows(_state(annotated), src, [(CONTIG, 40_000, 52_000)], list(live_rows))
    assert len(ann) > 10
    for key, row in ann.items():
        assert row.nucmol == live_rows[key].nucmol, key
        assert {g: sorted(m) for g, m in row.groups.items()} == {g: sorted(m) for g, m in live_rows[key].groups.items()}


def test_a_job_computes_each_columns_own_view(bam):
    """Codex B1-4: a panel at its own view (a linked locus) is computed there, not at the main view."""
    from services.nuc import jobs
    from services.nuc.store import STORE
    st = _state(bam)
    job = jobs.submit(st, dict(datasets=['ds0'], views=[dict(datasetId='ds0', chrom=CONTIG, start=20_000, end=24_000),
                                                         dict(datasetId='ds0', chrom=CONTIG, start=120_000, end=124_000)],
                               parameters=SETTINGS, workers=2))
    done = jobs.wait(st, job['job_id'], timeout=900)
    assert done['status'] == 'complete', done
    assert done['results']['ds0']['regions'] == [[CONTIG, 20_000, 24_000], [CONTIG, 120_000, 124_000]]
    starts = sorted(r.ref_start for r in STORE.rows_of(bam).values())
    assert any(s < 24_000 for s in starts) and any(s > 100_000 for s in starts)


FIRE_RULE = [dict(layer='fire', quality_name='aq', min_value=230)]   # the default colormap's FIRE rule


@pytest.fixture(scope='module')
def annotated_pair(bam, tmp_path_factory):
    """An annotated nuc scan of the chromatin BAM (no FIRE scores) and the same file declared FIRE-scored (an
    ``ft fire`` @PG, which FiberHMM's per-file verdict reads when the MSPs carry no scores)."""
    from fiberhmm.scan import run_units
    from fiberhmm.scan.units import plan
    from fiberhmm.scan.read_filters import file_fire_status
    root = tmp_path_factory.mktemp('nuc_fire')
    out = root / 'scan'
    run_units([{'dataset_id': 'dataset_1', 'paths': [bam]}], plan({CONTIG: LENGTH}, genome=True, contigs=[CONTIG]),
              modules=['nuc'], params={'nuc': SETTINGS}, out=out, annotate=True, cores=2)
    manifest = json.loads((out / 'manifest.json').read_text())
    plain = str(out / manifest['outputs']['annotated'][0]['path'])
    fired = str(root / 'fired.bam')
    with pysam.AlignmentFile(plain) as f:
        h = f.header.to_dict()
        h['PG'] = h.get('PG', []) + [{'ID': 'ft-fire', 'PN': 'fibertools', 'VN': '0.6.2', 'CL': 'ft fire in.bam out.bam'}]
        with pysam.AlignmentFile(fired, 'wb', header=h) as o:
            for r in f.fetch(until_eof=True):
                o.write(r)
    pysam.index(fired)
    assert not file_fire_status(plain) and file_fire_status(fired)
    return plain, fired


def _annotated_keys(path, start=40_000, end=52_000):
    from fiberhmm.scan.reads import iter_records, resolve_read_policy
    with pysam.AlignmentFile(path) as f:
        return [(str(Path(path).resolve()), sha, int(occ))
                for _r, sha, occ in iter_records(f, CONTIG, start, end, resolve_read_policy({})['filters'])]


def _loaded_under(path, rules):
    from services.nuc.inputs import browser_read_policy, nuc_source
    from services.nuc.loaded import loaded_rows
    from services.read_quality_filters import quality_filters_for_request
    st = _state(path)
    with quality_filters_for_request(rules):
        policy = browser_read_policy(st)
        declined: dict = {}
        rows = loaded_rows(st, nuc_source(st, 'ds0'), [(CONTIG, 40_000, 52_000)], _annotated_keys(path), policy, declined)
        summary = _summary(st)
    return rows, declined, summary


def test_the_fire_rule_does_not_decline_an_annotated_bam_without_fire_scores(annotated_pair):
    """Coordinator decision (3.1.4): FiberHMM's gate skips the FIRE aq rule on a file without FIRE scores, so the
    rule changes nothing there: the annotated BAM's own nucleosome outputs are used under it, as in 3.1.3."""
    plain, _fired = annotated_pair
    rows, declined, summary = _loaded_under(plain, FIRE_RULE)
    assert len(rows) > 10 and declined == {}
    assert summary['computed'] > 10 and summary['sources'] == ['annotated'] and 'loadedDeclined' not in summary


def test_the_fire_rule_declines_a_fire_scored_annotated_bam_and_says_why(annotated_pair):
    """On a FIRE-scored file the rule hides MSPs the segmentation used: the stored outputs are not used, and the
    panel says plainly why (its Analyse computes them under the current filters)."""
    _plain, fired = annotated_pair
    rows, declined, summary = _loaded_under(fired, FIRE_RULE)
    assert rows == {} and set(declined) == {'fire'} and declined['fire'] > 10
    note = summary['loadedDeclined']
    assert note['reason'] == 'fire' and note['records'] > 10
    assert note['message'] == "The file's nucleosome calls were made without the current FIRE quality filter."
    assert summary['computed'] == 0 and summary['notComputed'] > 10
    # without the rule the same file's outputs are used
    rows, declined, summary = _loaded_under(fired, [])
    assert len(rows) > 10 and declined == {} and summary['sources'] == ['annotated']


def test_a_cli_scan_table_is_used_under_the_fire_rule_on_a_file_without_fire_scores(bam, scan_dir):
    """The same rule for a CLI-made tables-mode scan (no transforms in its manifest): the FIRE rule, a no-op on this
    file, does not decline its rows."""
    from services.read_quality_filters import quality_filters_for_request
    from services.scan.registry import open_scan
    st = _state(bam)
    open_scan(st, scan_dir)
    with quality_filters_for_request(FIRE_RULE):
        loaded = _summary(st)
    assert loaded['computed'] > 10 and all(s.startswith('scan:') for s in loaded['sources'])


def test_the_declined_note_says_which_way_the_fire_rule_differs():
    """Codex r8 L1: outputs made under a FIRE rule that is now off are not "made without" it."""
    from services.nuc.observations import _declined_note
    assert _declined_note({'fire_off': 3})['message'] == \
        "The file's nucleosome calls were made with a FIRE quality filter that is now off."
    assert _declined_note({'fire': 2})['reason'] == 'fire'
    assert _declined_note({'fire': 2, 'fire_off': 1})['reason'] == 'filters'


def test_an_annotation_is_judged_at_its_producing_scans_read_policy(annotated_pair, monkeypatch):
    """Codex r8 H6: an annotated BAM whose nuc contract names a scan the browser knows is judged at that scan's read
    policy, not assumed at FiberHMM's default: the request's population then decides."""
    import pysam
    from types import SimpleNamespace as NS2
    from fiberhmm.io.scan_ma import scan_contracts
    from services.nuc.inputs import browser_read_policy
    from services.nuc.loaded import _annotation_producers
    import services.scan.registry as registry
    plain, _fired = annotated_pair
    with pysam.AlignmentFile(plain) as f:
        scan_id = next(c['scan_id'] for c in scan_contracts(f.header).values() if c.get('module') == 'nuc')
    st = _state(plain)
    browser = browser_read_policy(st)
    # a producer at another population than the request's (Min 5 vs this request's, or the reverse)
    f = browser.get('filters') or {}
    other = {**browser, 'filters': {**f, **({'min_footprints': 0, 'uncalled': 'include'} if f.get('min_footprints')
                                           else {'min_footprints': 5, 'uncalled': 'exclude'})}}
    for producer, expect_rows in ((browser, True), (other, False)):
        monkeypatch.setattr(registry, 'list_scans', lambda _st, p=producer: [NS2(manifest={'scan_id': scan_id, 'read_policy': p, 'modules': {}})])
        assert _annotation_producers(st, [plain]) == {plain: producer}
        rows, declined, _summary_ = _loaded_under(plain, [])
        assert bool(rows) is expect_rows, (producer, declined)


def test_opening_an_unbound_producer_scan_changes_the_regularity_key(monkeypatch):
    """Codex r9 H6: an annotation's compatibility depends on the registered scans (its producer's read policy), so
    opening a nuc scan, bound or not, changes the response identity: no cached answer of the other verdict."""
    from types import SimpleNamespace as NS2
    import services.scan.registry as registry
    from services.nuc.regularity import bound_scans_identity
    scan = NS2(scan_id='p1', manifest_digest='d', opened_at=1.0, module=lambda m: True, bound_pairs=lambda: [])
    monkeypatch.setattr(registry, 'list_scans', lambda _st: [])
    before = bound_scans_identity(object(), {'ds0': NS2(browser_id='ds0')})
    monkeypatch.setattr(registry, 'list_scans', lambda _st: [scan])
    after = bound_scans_identity(object(), {'ds0': NS2(browser_id='ds0')})
    assert before == [] and after == [['p1', 'd', 1.0, []]]
