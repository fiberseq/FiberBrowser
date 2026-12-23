/**
 * The insertion lens (with Identify and the reference copies): its panel, its items on the reads' and the SV row's
 * menus, and the SV row's "Insertion lens panel" item. Supported (not a Preview feature).
 *
 * 3.2.1: the lens is Variants › Inspect › Reads (Identify is Inspect › Sequence, Insertions in view is Find ›
 * Insertions). The `insertion-lens` panel type is retired (no tile; ⌘K "Insertion lens", links, scripts and copilot open
 * Variants there) but stays registered: the classic layout (`?variants_classic=1`) shows it as in 3.2.0, and a session
 * that holds one still opens it.
 */
import { lazy } from 'react';
import { registerAnalysisPanel, registerPanelMigration, registerRetiredPanel } from '../../plugins/registry';
import { variantsClassic } from '../variants/variantsClassicFlag';
import { split30VariantsLens } from '../variants/variantsMigration';
import { extendTrackMenu, openPanelItem } from '../../components/tracks/trackRegistry';
import { item, registerReadMenuContribution } from '../../components/tracks/read-track/readMenuModel';
import { registerMenuIcon } from '../../components/tracks/read-track/ReadContextMenu';
import { registerFullReadAnalysis } from '../../components/tracks/read-track/ReadSampleNotice';
import { InsertionLens } from '../icons';
import { INSERTION_LENS_PANEL, isSeek, openInsertionLens, openVariantsLens } from './insertionLensTarget';
import { datasetIdentity, rememberPanelFields } from '../panelMemory';
import { targetForCluster } from './insertionLensModel';
import type { SvLike } from '../variants/svFeatures';

const LazyInsertionLens = lazy(() => import('./InsertionLensPanel').then(m => ({ default: m.InsertionLensStandalone })));

const isInsertion = (c: { t: string } | null | undefined): c is SvLike => c?.t === 'I';

export function registerInsertionLens(): void {
  registerAnalysisPanel({
    contentType: INSERTION_LENS_PANEL,
    label: 'Insertion lens',
    shortLabel: 'Lens',
    // Lime (lime-700): apart from the Analyze group's purples, pinks, greens and blues on the rail; white on it is
    // over 4.5:1.
    headerColor: '#4d7c0f',
    component: LazyInsertionLens,
    icon: InsertionLens,
    description: 'The chromatin inside a large insertion: its carrier reads in insertion coordinates, consensus and profiles; Identify gives candidate TE families and genome copies of the insert',
    group: 'variants',
    stripOrder: 2,
    settingsTargets: ['Read Display'],
    sessionKeys: ['panels[].insertionLens', 'panels[].insertionIdentify'],
    apiEndpoints: ['/api/insertions/clusters', '/api/insertions/lens', '/api/insertions/identify', '/api/insertions/te_library'],
  });
  // Retired (3.2.1): every opener of the lens panel (⌘K "Insertion lens", openAnalysisPanel, links, scripts, copilot)
  // opens Variants › Inspect › Reads, on the insertion it holds (its focus). The classic layout keeps the panel.
  registerRetiredPanel(INSERTION_LENS_PANEL, () => openVariantsLens(null), { when: () => !variantsClassic(), closes: 'variants' });
  // 3.0 development builds kept the lens as the Variants panel's last tab: such a panel's lens and Identify results
  // go to a lens panel of their own, its SNP state stays with Variants (variantsMigration.split30VariantsLens; 3.2.1
  // runs it first in the session migration, which then merges the lens panels into Variants).
  registerPanelMigration(panel => split30VariantsLens(panel as Parameters<typeof split30VariantsLens>[0]));
  // Closing the lens (or the splits around it) keeps its insertion and Identify result for its next open (VAR-7).
  rememberPanelFields(INSERTION_LENS_PANEL, ['insertionLens', 'insertionIdentify'], p => Boolean(p.insertionLens && !isSeek(p.insertionLens)),
    (kept, state) => datasetIdentity((kept.insertionLens as { datasetId?: string } | undefined)?.datasetId, state));
  registerMenuIcon('insertion', InsertionLens);
  // The insertion lens reads every alignment of the view (the sampled-reads notice says so).
  registerFullReadAnalysis('the insertion lens', 30);
  // The panel itself (its last insertion, Insertions in view, Identify), named apart from "Open this insertion in the
  // lens" just above it on an insertion (round 2, VAR-11: "Open insertion lens" / "Insertion lens (Identify)").
  // (3.2.1: the Variants item, "Variants panel", covers it; the classic layout keeps both items.)
  extendTrackMenu('sv', () => (variantsClassic() ? [openPanelItem(INSERTION_LENS_PANEL, 'Insertion lens panel',
    'Open the Insertion lens panel: its last insertion, Insertions in view, and Identify')] : []));

  // The insertion lens from the reads (the insertion nearest the click) and from an insertion of the SV row.
  registerReadMenuContribution({
    id: 'insertion-lens',
    readItems: ctx => (ctx.bamReads ? [item('ext:insertion-lens', 'Open insertion lens', 'ext:insertion', {
      title: 'The chromatin inside the insertion nearest the click (50 bp or more, within 300 bp): its carrier reads in insertion coordinates',
    })] : []),
    svClusterItems: sv => (sv.insertion && sv.bamReads ? [item('ext:insertion-lens', 'Open this insertion in the lens', 'ext:insertion', {
      title: 'The chromatin inside this insertion: its carrier reads (clipped ones included) in insertion coordinates',
    })] : []),
    svHint: cluster => (cluster.t === 'I' ? 'insertion lens' : null),
    run: (_action, ctx) => {
      // On an insertion of the SV summary: that cluster, so the lens has the reads "Split by this SV" groups.
      // Elsewhere: the one nearest the click.
      const sv = ctx.svClusters.find(isInsertion);
      if (sv) openInsertionLens(targetForCluster(sv, ctx.datasetId, ctx.chrom), ctx.panelId);
      else if (ctx.genomePos != null) openInsertionLens({ datasetId: ctx.datasetId, chrom: ctx.chrom, pos: Math.round(ctx.genomePos), seek: true }, ctx.panelId);
    },
  });
}
