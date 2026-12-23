import { describe, expect, it } from 'vitest';
import './builtinPanels';
import {
  describePanelProvenance,
  findOpenAnalysisPanel,
  getAnalysisPanel,
  getAnalysisPanelLabel,
  getGroupedAnalysisPanels,
  getPanelSettingsLinks,
  getSettingsTargetLink,
  normalizeAnalysisPanelContentTypes,
} from './registry';

describe('analysis panel registry metadata', () => {
  it('exposes reproducibility metadata for core panels', () => {
    const cluster = getAnalysisPanel('cluster-detail');
    const clusterFeatures = getAnalysisPanel('cluster-features');
    const peaks = getAnalysisPanel('peak-detection');
    const tracks = getAnalysisPanel('track-browser');

    expect(cluster?.sessionKeys).toContain('clusterAssignments');
    expect(clusterFeatures?.sessionKeys).toContain('clusterFeatureRules');
    expect(peaks?.sessionKeys).toContain('peaksLocked');
    expect(tracks?.apiEndpoints).toContain('/api/catalog');
  });

  it('includes provenance details in strip tooltips', () => {
    const description = describePanelProvenance('footprint-analysis');

    expect(description).toContain('Settings:');
    expect(description).toContain('Session:');
    expect(description).toContain('/api/footprint/analyze');
  });

  it('groups panels in the rail\'s groups (layout A) in a fixed order; Tutorial has no tile but stays in the palette list', () => {
    const groups = getGroupedAnalysisPanels();

    expect(groups.map(group => group.group)).toEqual(['find', 'reads', 'compare', 'data', 'view', 'tools']);
    expect(groups.map(group => group.label)).toEqual(['Find', 'Reads', 'Compare', 'Data', 'View', 'Tools']);
    const ids = (g: string) => groups.find(group => group.group === g)!.plugins.map(plugin => plugin.contentType);
    expect(ids('find')).toEqual(['cluster-detail', 'footprint-analysis', 'peak-detection']);
    expect(ids('reads')).toEqual(['read-stats', 'transcription-state']);
    expect(ids('compare')).toEqual(['contact-map']);
    // Co-accessibility moved into Plots (3.1.0): no panel.
    expect(groups.flatMap(group => group.plugins.map(plugin => plugin.contentType))).not.toContain('co-accessibility');
    expect(ids('data').slice(0, 3)).toEqual(['track-browser', 'circular-genome', 'dataset-layout']);
    expect(ids('view')).toEqual(['colormap', 'cluster-features']);
    expect(ids('tools')).toEqual(['primer-design', 'capture']);
    expect(groups.flatMap(group => group.plugins.map(plugin => plugin.contentType))).not.toContain('history');
    const all = getGroupedAnalysisPanels({ launchers: 'all' }).flatMap(group => group.plugins.map(plugin => plugin.contentType));
    expect(all).toContain('history');
  });

  it('sets the 3.2 tile colours (Find sequence, Rules, Labeling) and leaves Read Stats violet', () => {
    expect(getAnalysisPanel('cluster-features')?.headerColor).toBe('#701a75');
    expect(getAnalysisPanel('colormap')?.headerColor).toBe('#9f1239');
    expect(getAnalysisPanel('read-stats')?.headerColor).toBe('#8b5cf6');
  });

  it('routes settings provenance chips to panels or sidebar sections', () => {
    const clusterLinks = getPanelSettingsLinks('cluster-detail');
    const peakLink = clusterLinks.find(link => link.label === 'Peak Detection');
    const reproducibilityLink = getSettingsTargetLink('Analysis & Reproducibility');
    const unknownLink = getSettingsTargetLink('Experimental Controls');

    expect(clusterLinks.map(link => link.label)).toEqual([
      'Clustering',
      'Peak Detection',
      'Labeling & Quality',
    ]);
    expect(peakLink?.panelType).toBe('cluster-features');
    expect(peakLink?.sectionId).toBe('analysis');
    expect(reproducibilityLink).toMatchObject({
      sectionId: 'analysis',
      subsectionId: 'analysis.reproducibility',
    });
    expect(unknownLink).toMatchObject({
      label: 'Experimental Controls',
      sectionId: 'analysis',
      title: 'Open settings related to Experimental Controls',
    });
  });

  it('normalizes panel ids for saved settings and notebook commands', () => {
    expect(normalizeAnalysisPanelContentTypes([
      'history',
      'dataset',
      'not-real',
      'history',
      null,
      'annotations',
    ])).toEqual(['history', 'annotations']);

    expect(getAnalysisPanelLabel('cluster-detail')).toBe('Clusters');
    expect(getAnalysisPanelLabel('cluster-detail', true)).toBe('Clusters');
    expect(getAnalysisPanelLabel('not-real')).toBe('not-real');

    const panel = findOpenAnalysisPanel([
      { id: 'closed', contentType: 'history', collapsed: true },
      { id: 'open', contentType: 'history', collapsed: false },
      { id: 'dataset', contentType: 'dataset', collapsed: false },
    ], 'history');

    expect(panel?.id).toBe('open');
    expect(findOpenAnalysisPanel([], 'not-real')).toBeUndefined();
  });
});
