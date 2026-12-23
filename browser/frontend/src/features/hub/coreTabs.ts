/**
 * The core hub tabs, registered through the same call a Find tab or a plugin pack uses (tabRegistry.ts):
 * All feature sets (3.1.1's Hits), Combinations (class selection), Associate and Overlay. Ids stay the 3.1.1 ones
 * ('combos', 'assoc', 'overlay'; 'hits' is 'sets'), so sessions, tours and deep links keep working.
 *
 * features/hub/register.ts registers them with lazy bodies (the registry is complete from start-up: the Python twin's
 * get_hub_state lists it); the shell re-registers them with its own bodies when it loads.
 */
import { createElement, lazy, type ComponentType } from 'react';
import { GridIcon, Layers, Link, ListIcon } from '../../components/ui/Icons';
import { getHubTab, registerHubTab as register, type HubTabDef, type HubTabProps } from './tabRegistry';

type Bodies = Record<'sets' | 'combos' | 'assoc' | 'overlay', ComponentType<HubTabProps>>;

const lazyBody = (key: keyof Bodies) => lazy(() => import('./coreTabBodies').then(m => ({ default: m.CORE_TAB_BODIES[key] })));
const LAZY: Bodies = { sets: lazyBody('sets'), combos: lazyBody('combos'), assoc: lazyBody('assoc'), overlay: lazyBody('overlay') };

/** Shown on the meta contig instead of the tab (the pooled sites have no single genome position). */
export const META_REFUSALS = {
  sets: 'Not on a meta-locus: the hub\'s scan tables and feature sets read real genome coordinates, which the pooled sites don\'t have. Open a site (or go back to the real locus) to list feature sets.',
  assoc: 'Not on a meta-locus: association runs read hub sets and provider states at real genome coordinates. Open a site (or go back to the real locus) to run one.',
  overlay: 'Not on a meta-locus: the overlay measures its loci at real genome coordinates. Open a site (or go back to the real locus) to overlay patches.',
} as const;

const icon = (C: ComponentType<{ size?: number }>) => createElement(C, { size: 14 });

export function registerCoreHubTabs(bodies: Bodies = LAZY): void {
  // The lazy bodies never replace the shell's own (whichever registers first).
  const registerHubTab = (def: HubTabDef) => { if (bodies !== LAZY || !getHubTab(def.id)) register(def); };
  registerHubTab({ id: 'sets', section: 'sets', label: 'All feature sets', colour: '#4f46e5', icon: icon(ListIcon), order: 10,
    component: bodies.sets, metaLocus: { refuse: META_REFUSALS.sets }, classic: { label: 'Hits', key: 'hits', order: 0 },
    description: 'Every feature set in one list, with a column per dataset: scans, Find classes, NFRs, SVs, peaks and Differences.' });
  registerHubTab({ id: 'combos', section: 'compare', label: 'Combinations', colour: '#4f46e5', icon: icon(GridIcon), order: 10,
    component: bodies.combos, metaLocus: 'ok', classic: { label: 'Combinations', key: 'combos', order: 1 },
    description: 'Each combination of the selected classes per dataset: reads, shares and pairwise association.' });
  registerHubTab({ id: 'assoc', section: 'compare', label: 'Associate', colour: '#4f46e5', icon: icon(Link), order: 20,
    component: bodies.assoc, metaLocus: { refuse: META_REFUSALS.assoc }, classic: { label: 'Associate', key: 'assoc', order: 2 },
    description: 'Association runs between feature sets (co-occurrence, conditioning), kept with the session.' });
  registerHubTab({ id: 'overlay', section: 'apply', label: 'Overlay', colour: '#4f46e5', icon: icon(Layers), order: 10,
    component: bodies.overlay, metaLocus: { refuse: META_REFUSALS.overlay }, classic: { label: 'Overlay', key: 'overlay', order: 3 },
    description: 'The selected hits\' patches overlaid: aligned density with denominators, facets and a pile.' });
}
