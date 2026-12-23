/**
 * The hub's Compare › Differential and Compare › Quantify tabs (3.2, HUB_32 P5), registered through the same call the
 * core tabs and plugin packs use (tabRegistry.ts). Neither has a `classic` entry: with the hub workspace flag off the
 * docked hub keeps its 3.1.1 tabs. Their state: hubCompare.ts (Differential's spec) and `frontend.windowQuant` (the
 * Quantify card's spec, shared with the metaprofile and cluster Quantify entries).
 */
import { createElement, lazy, type ComponentType } from 'react';
import { BarChart, TrendingUp } from '../../components/ui/Icons';
import { registerHubTab } from './tabRegistry';
import { HUB_DIFF_TAB, HUB_QUANT_TAB, registerHubCompareState } from './hubCompare';

const Differential = lazy(() => import('./compareTabBodies').then(m => ({ default: m.DifferentialHubTab })));
const Quantify = lazy(() => import('./compareTabBodies').then(m => ({ default: m.QuantifyHubTab })));

export const COMPARE_META_REFUSALS = {
  differential: 'Not on a meta-locus: Differential reads each feature\'s per-read states at real genome coordinates. Open a site (or go back to the real locus) to compare.',
} as const;

const icon = (C: ComponentType<{ size?: number }>) => createElement(C, { size: 14 });

let done = false;
export function registerCompareHubTabs(): void {
  if (done) return;
  done = true;
  registerHubCompareState();
  registerHubTab({ id: HUB_DIFF_TAB, section: 'compare', label: 'Differential', colour: '#4f46e5', icon: icon(TrendingUp), order: 30,
    component: Differential, metaLocus: { refuse: COMPARE_META_REFUSALS.differential },
    description: 'Which features differ between two groups of reads: one test per feature, volcano, MA and a table.' });
  registerHubTab({ id: HUB_QUANT_TAB, section: 'compare', label: 'Quantify', colour: '#4f46e5', icon: icon(BarChart), order: 40,
    component: Quantify, metaLocus: 'ok',
    description: 'A measure per group, straight from the reads: by the selected classes, datasets, clusters or pools.' });
}
