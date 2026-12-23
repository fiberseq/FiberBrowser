/**
 * Variants filter parity (3.2.1):
 * 1. Every Variants / Insertion Lens / Differences request identity and stamped snapshot carries
 *    confirmed workspace read settings (quality filters, legacy-layer inference, read-end cutoff)
 *    so local confirmation AND another window's change (3.1.5 read_settings_revision) re-ask.
 * 2. Compare / Graph Quantify (`useQuantEvidenceKey`) reacts to confirmed quality filters and read settings.
 * 3. Variants requests stamp read filters via `signalFilterUrl`, go through the activity tracker
 *    (`useActivityStore`), and are listed in `READ_SAFE_ANALYSIS_POSTS`.
 */
import '../testSetup';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useBrowserStore } from '../../stores/browserStore';
import { currentActivities, flushActivities, useActivityStore } from '../../stores/activityStore';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useConfirmedReadSettings } from '../../hooks/useReadSettingsSync';
import { useQuantEvidenceKey } from '../graphPanel/carriers/GraphQuantCard';
import { qualityFiltersCanDropReads, useWorkspaceSettingsKey, workspaceSettingsKeyNow } from './workspaceSettingsKey';
import { scanIsCurrent, scanPopulationKey, snpScanPopulation } from './useSnpScan';
import { readPopulationNow, samePopulation } from './genotypeActions';
import { refreshSvSplit, svSplitCohort } from '../../utils/svAlleleSplit';
import { snpReadIdentity, snpRefetchRegion } from './inspect/SnpFocus';
import { compareViews, fetchVariantQuant, variantQuantBody } from './compare/compareModel';
import { differenceSpanView } from '../liveLift/api';
import { overlayQuery, DEFAULT_LAYER_SETTINGS } from '../fiberhmmLayers/model';
import { fetchInsertedSequence } from '../../utils/svInsertedSequence';
import { inspectDifference, getAlternateBlocks } from '../differences/api';
import { READ_SAFE_ANALYSIS_POSTS } from '../../api/sharedFetch';
import { DEFAULT_SNP_PARAMS, scanSnps } from './api';

const SRC = join(__dirname, '../..');

function resetConfirmed() {
  useConfirmedQualityFilters.setState({ key: null, revision: 0, pending: 0, failed: null });
  useConfirmedReadSettings.setState({ legacy: null, readEnd: null, revision: 0 });
}

describe('Variants workspace read-settings stamping and re-asking (3.2.1)', () => {
  beforeEach(resetConfirmed);
  afterEach(() => {
    resetConfirmed();
    vi.restoreAllMocks();
  });

  it('useQuantEvidenceKey (Compare & Graph Quantify) moves on confirmed quality filters and read settings', async () => {
    const keys: string[] = [];
    function Probe() { keys.push(useQuantEvidenceKey()); return null; }
    const host = document.createElement('div');
    const root = createRoot(host);
    await act(async () => root.render(<Probe />));
    const k0 = keys.at(-1)!;

    // Another window (or local confirmation) sets a wildcard quality filter
    await act(async () => useConfirmedQualityFilters.setState(s => ({
      key: '[{"layer":"*","quality_name":"tq","min_value":240}]',
      revision: s.revision + 1,
    })));
    const k1 = keys.at(-1)!;
    expect(k1).not.toBe(k0);

    // Another window toggles legacy layer inference
    await act(async () => useConfirmedReadSettings.setState(s => ({
      legacy: '[false,90]',
      revision: s.revision + 1,
    })));
    const k2 = keys.at(-1)!;
    expect(k2).not.toBe(k1);

    // Another window toggles read-end footprints
    await act(async () => useConfirmedReadSettings.setState(s => ({
      readEnd: false,
      revision: s.revision + 1,
    })));
    const k3 = keys.at(-1)!;
    expect(k3).not.toBe(k2);

    await act(async () => root.unmount());
  });

  it('useWorkspaceSettingsKey moves on quality key adoption as well as revision bumps', async () => {
    const keys: string[] = [];
    function Probe() { keys.push(useWorkspaceSettingsKey()); return null; }
    const host = document.createElement('div');
    const root = createRoot(host);
    await act(async () => root.render(<Probe />));
    const k0 = keys.at(-1)!;

    // Initial join adopts server quality filters (key moves even if revision stayed 0)
    await act(async () => useConfirmedQualityFilters.setState({
      key: '[{"layer":"*","quality_name":"nq","min_value":200}]',
    }));
    const k1 = keys.at(-1)!;
    expect(k1).not.toBe(k0);
    expect(workspaceSettingsKeyNow()).toBe(k1);

    await act(async () => root.unmount());
  });

  it('stamped populations (SNP scans, SV split cohort, Genotype actions, SnpFocus) invalidate when workspace read settings change', () => {
    const state = useBrowserStore.getState();
    const pop0 = scanPopulationKey(state, 'ds');
    const snpPop0 = snpScanPopulation(state, 'ds');
    const sv0 = svSplitCohort('ds', 'ds').key;
    const geno0 = readPopulationNow(['ds']);
    const focus0 = snpReadIdentity(state, 'ds');

    // Simulate a scan stamped under pop0
    const scan = { population: pop0, region: { chrom: state.chrom, start: Math.floor(state.start), end: Math.ceil(state.end) } };
    expect(scanIsCurrent(scan, state, 'ds')).toBe(true);

    // Another window changes quality filters -> confirmed revision advances
    useConfirmedQualityFilters.setState(s => ({
      key: '[{"layer":"*","quality_name":"nq","min_value":200}]',
      revision: s.revision + 1,
    }));
    expect(scanPopulationKey(state, 'ds')).not.toBe(pop0);
    expect(snpScanPopulation(state, 'ds')).not.toBe(snpPop0);
    expect(scanIsCurrent(scan, state, 'ds')).toBe(false);
    expect(svSplitCohort('ds', 'ds').key).not.toBe(sv0);
    expect(samePopulation(geno0, readPopulationNow(['ds']))).toBe(false);
    expect(snpReadIdentity(state, 'ds')).not.toBe(focus0);

    // Legacy layer inference change invalidates them too
    const pop1 = scanPopulationKey(state, 'ds');
    const geno1 = readPopulationNow(['ds']);
    useConfirmedReadSettings.setState(s => ({ legacy: '[false,90]', revision: s.revision + 1 }));
    expect(scanPopulationKey(state, 'ds')).not.toBe(pop1);
    expect(samePopulation(geno1, readPopulationNow(['ds']))).toBe(false);
  });

  it('every Variants, Insertion Lens and Differences component subscribes to confirmed workspace read settings', () => {
    const read = (rel: string) => readFileSync(join(SRC, rel), 'utf8');
    const mustUseWorkspaceKey = [
      'features/variants/FindTab.tsx',
      'features/variants/useSnpScan.ts',
      'features/variants/SvTab.tsx',
      'features/variants/CombosTab.tsx',
      'features/variants/inspect/useInspectData.ts',
      'features/variants/inspect/InspectGraphView.tsx',
      'features/variants/inspect/InspectEvidenceView.tsx',
      'features/variants/inspect/SnpFocus.tsx',
      'features/insertion/InsertionLensPanel.tsx',
      'features/graphPanel/carriers/GraphQuantCard.tsx',
      'components/tracks/read-track/useSvSplitRefresh.ts',
      'features/differences/NativeInspector.tsx',
      'features/differences/AssemblyInspection.tsx',
      'features/differences/MoleculeCalls.tsx',
      'features/differences/DifferenceLanes.tsx',
    ];
    for (const rel of mustUseWorkspaceKey) {
      expect(read(rel), rel).toContain('useWorkspaceSettingsKey');
    }
    // FindTab passes findIdentity (with workspaceKey) to BOTH useVariantFind and usePoolSnpScans
    expect(read('features/variants/FindTab.tsx')).toMatch(/usePoolSnpScans\(\{[^}]*identity:\s*findIdentity/);
    // GenotypeTab already tracks both confirmed quality filters and confirmed read settings
    const geno = read('features/variants/GenotypeTab.tsx');
    expect(geno).toContain('useConfirmedQualityFilters');
    expect(geno).toContain('useConfirmedReadSettings');
  });

  it('Variants POST routes go through the activity tracker, stamp read filters on URL, and are READ_SAFE_ANALYSIS_POSTS', async () => {
    for (const path of [
      '/api/variants/snps',
      '/api/variants/alleles',
      '/api/variants/svs',
      '/api/variants/sv_linkage',
      '/api/variants/find',
      '/api/variants/carriers',
      '/api/variants/genotype',
      '/api/variants/quantify',
      '/api/sv/split',
    ]) {
      expect(READ_SAFE_ANALYSIS_POSTS, path).toContain(path);
    }

    // Verify scanSnps stamps read filters on the URL and registers in useActivityStore while in flight
    const prevMinFp = useBrowserStore.getState().minFootprints;
    const prevGap = useBrowserStore.getState().terminalGapThreshold;
    useBrowserStore.setState({ minFootprints: 3, terminalGapThreshold: 250 });

    let release!: (res: Response) => void;
    const seenUrls: string[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation((input: RequestInfo | URL) => {
      seenUrls.push(typeof input === 'string' ? input : input instanceof URL ? input.href : input.url);
      return new Promise<Response>(resolve => { release = resolve; });
    });

    try {
      const promise = scanSnps(
        { datasetId: 'ds', chrom: 'chrV', start: 9900, end: 10250 },
        DEFAULT_SNP_PARAMS,
        false,
      );
      // While in flight: tracked in activity store!
      flushActivities();
      const active = Object.values(currentActivities());
      expect(active.some(e => e.path === '/api/variants/snps')).toBe(true);
      expect(Object.values(useActivityStore.getState().activities).some(e => e.path === '/api/variants/snps')).toBe(true);
      expect(seenUrls[0]).toContain('min_footprints=3');
      expect(seenUrls[0]).toContain('max_terminal_gap=250');

      release(new Response(JSON.stringify({
        scan_key: 'k', dataset_id: 'ds', region: { chrom: 'chrV', start: 9900, end: 10250 },
        params: DEFAULT_SNP_PARAMS, mode: 'basecall', chemistry: null, reference: 'none',
        n_reads: 0, median_depth: 0, fixed: 0, snps: [],
        directions: { CT: 0, GA: 0, none: 0 }, hp: { tagged: 0, values: {}, untagged: 0 },
        daf_policy: '', elapsed_ms: 1, cached: false,
      }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      await promise;
      flushActivities();
      expect(Object.values(useActivityStore.getState().activities).some(e => e.path === '/api/variants/snps')).toBe(false);
    } finally {
      useBrowserStore.setState({ minFootprints: prevMinFp, terminalGapThreshold: prevGap });
    }
  });

  it('qualityFiltersCanDropReads gates viewport propagation for Compare, Differences, SNP scans, and SV split zoom', async () => {
    const prev = useBrowserStore.getState();
    useBrowserStore.setState({
      chrom: 'chrV', start: 9900, end: 10250, spanningOnly: false,
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds', stateKey: 'ds', strand: 'CT' } as never],
      datasets: [{ id: 'ds', label: 'DS', data_type: 'bam' } as never],
      svSplits: {},
      clusterAssignments: {},
    });
    try {
      // Unfiltered & Spanning off: views omitted (matches legacy tests)
      expect(qualityFiltersCanDropReads()).toBe(false);
      expect(compareViews(useBrowserStore.getState(), ['ds'], 'chrV')).toBeNull();
      expect(differenceSpanView('ds', 'chrV')).toBeNull();

      // */tq >= 240 cannot drop whole reads -> still viewport-insensitive
      useConfirmedQualityFilters.setState({ key: '[{"layer":"*","quality_name":"tq","min_value":240}]', revision: 1 });
      expect(qualityFiltersCanDropReads()).toBe(false);
      expect(compareViews(useBrowserStore.getState(), ['ds'], 'chrV')).toBeNull();

      // */nq >= 200 CAN drop whole reads -> views propagated even with Spanning off!
      useConfirmedQualityFilters.setState({ key: '[{"layer":"*","quality_name":"nq","min_value":200}]', revision: 2 });
      expect(qualityFiltersCanDropReads()).toBe(true);
      expect(compareViews(useBrowserStore.getState(), ['ds'], 'chrV')).toEqual({ ds: [9900, 10250] });
      expect(differenceSpanView('ds', 'chrV')).toEqual([9900, 10250]);

      // variantQuantBody carries DAF strands
      const body = variantQuantBody({
        ref: { kind: 'sv', chrom: 'chrV', dataset_id: 'ds', sv: { t: 'I', ref: 10000, len: 400 } },
        datasets: [{ dataset_id: 'ds' }],
        comparison: 'carriers-datasets',
        options: {},
        measures: ['layer:tf'],
        policy: { includeDuplicates: false, includeQcFail: false, includePutative: true, includeConflicting: false, includeAmbiguous: false },
        views: { ds: [9900, 10250] },
      });
      expect(body.strands).toEqual({ ds: 'CT' });

      // scanIsCurrent & snpRefetchRegion reject old-view scans when zoomed under */nq>=200 (Spanning off)
      const widePop = scanPopulationKey(useBrowserStore.getState(), 'ds');
      const wideScan = { population: widePop, region: { chrom: 'chrV', start: 9500, end: 10600 } };
      expect(scanIsCurrent(wideScan, useBrowserStore.getState(), 'ds')).toBe(false);
      expect(snpRefetchRegion(useBrowserStore.getState(), 'ds', { chrom: 'chrV', start: 9500, end: 10600 }, 10200))
        .toEqual({ chrom: 'chrV', start: 9900, end: 10250 });

      // refreshSvSplit REPLACES assignments (does not merge old wide-view reads) after zooming under */nq>=200!
      const cohortKey = svSplitCohort('ds', 'ds').key;
      const oldDef = {
        datasetId: 'ds', chrom: 'chrV', t: 'I' as const, ref: 10000, len: 400, end: 10000, margin: 100,
        label: '+400 bp', counts: [14, 14, 0] as [number, number, number],
        viewStart: 9500, viewEnd: 10600, includeDuplicates: false, includeQcFail: false, cohortKey,
      };
      useBrowserStore.setState({
        svSplits: { ds: oldDef },
        clusterAssignments: { ds: { car_hi_0: 0, car_lnq_0: 0 } },
      });
      vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(new Response(JSON.stringify({
        assignments: { car_hi_0: 0 }, counts: [1, 0, 0],
      }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
      await refreshSvSplit({ stateKey: 'ds', datasetId: 'ds', chrom: 'chrV', viewStart: 9900, viewEnd: 10250 }, oldDef);
      // car_lnq_0 MUST be gone (replaced, not merged)!
      expect(useBrowserStore.getState().clusterAssignments.ds).toEqual({ car_hi_0: 0 });
    } finally {
      useBrowserStore.setState({
        chrom: prev.chrom, start: prev.start, end: prev.end, spanningOnly: prev.spanningOnly,
        panels: prev.panels, datasets: prev.datasets, svSplits: prev.svSplits, clusterAssignments: prev.clusterAssignments,
      });
    }
  });

  it('Differences, Compare, FiberHMM overlay, and insert_seq stamp cohort, strand, view, and activity tracking', async () => {
    const prev = useBrowserStore.getState();
    useBrowserStore.setState({
      chrom: 'chrV', start: 9900, end: 10250, spanningOnly: false,
      showDuplicateReads: true, showQcFailReads: false,
      panels: [{ id: 'p1', contentType: 'dataset', datasetId: 'ds', stateKey: 'ds', strand: 'GA' } as never],
      datasets: [{ id: 'ds', label: 'DS', data_type: 'bam' } as never],
    });
    useConfirmedQualityFilters.setState({ key: '[{"layer":"*","quality_name":"nq","min_value":200}]', revision: 3 });

    // FiberHMM overlayQuery carries Keep-only read_ids
    const ovUrl = overlayQuery('ds', 'chrV', 9900, 10250, { ...DEFAULT_LAYER_SETTINGS, sv: true }, 50, {
      readIds: ['r2', 'r1'], hiddenReads: ['r3'],
    });
    expect(ovUrl).toContain('read_ids=%5B%22r1%22%2C%22r2%22%5D');
    expect(ovUrl).toContain('hidden_reads=%5B%22r3%22%5D');

    const calls: Array<{ url: string; body: any }> = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
      calls.push({ url, body: init?.body ? JSON.parse(String(init.body)) : null });
      if (url.includes('/api/sv/insert_seq')) {
        return new Response(JSON.stringify({ seq: 'ACGT' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ ok: true, complete: true, blocks: [], targets: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    try {
      const target = { target_id: 't1', revision: 1, target_type: 'geometry' as const, chrom: 'chrV', ref_start: 10000, ref_end: 10000, alt_bp: 400 };
      const q = { dataset_id: 'ds', chrom: 'chrV', start: 9000, end: 11000, target };
      await inspectDifference(q, { include_duplicates: false, include_putative: true, include_conflicting: false, include_ambiguous: false }, undefined, 'p1');
      await getAlternateBlocks(q, undefined, ['nuc'], false, undefined, true, 'p1');
      expect(calls[0].body.view).toEqual([9900, 10250]);
      expect(calls[0].body.strand).toBe('GA');
      expect(calls[1].body.view).toEqual([9900, 10250]);
      expect(calls[1].body.strand).toBe('GA');

      await fetchVariantQuant({
        ref: { kind: 'sv', chrom: 'chrV', dataset_id: 'ds', sv: { t: 'I', ref: 10000, len: 400 } },
        datasets: [{ dataset_id: 'ds' }],
        comparison: 'carriers-datasets',
        options: {},
        measures: ['layer:tf'],
        policy: { includeDuplicates: false, includeQcFail: false, includePutative: true, includeConflicting: false, includeAmbiguous: false },
        views: { ds: [9900, 10250] },
      });
      expect(calls[2].url).toContain('/api/variants/quantify');
      expect(calls[2].body.views).toEqual({ ds: [9900, 10250] });
      expect(calls[2].body.strands).toEqual({ ds: 'GA' });

      // fetchInsertedSequence stamps source_path, record_sha256, view, duplicate/qcfail & invalidates on change
      const seq1 = await fetchInsertedSequence({
        datasetId: 'ds', chrom: 'chrV', readId: 'shared', event: { ref: 10000, q: 10, len: 4 },
        sourcePath: '/tmp/bam2.bam', recordSha256: 'deadbeef', view: [9900, 10250],
      });
      expect(seq1).toBe('ACGT');
      expect(calls[3].url).toContain('source_path=%2Ftmp%2Fbam2.bam');
      expect(calls[3].url).toContain('record_sha256=deadbeef');
      expect(calls[3].url).toContain('view_start=9900');
      expect(calls[3].url).toContain('include_duplicates=true');
    } finally {
      useBrowserStore.setState({
        chrom: prev.chrom, start: prev.start, end: prev.end, spanningOnly: prev.spanningOnly,
        showDuplicateReads: prev.showDuplicateReads, showQcFailReads: prev.showQcFailReads,
        panels: prev.panels, datasets: prev.datasets,
      });
    }
  });
});
