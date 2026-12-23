/**
 * The Find tabs' bodies (findTabs.ts): the 3.1.1 panels' own bodies given the tab's size, and the Nucleosomes tab's
 * Analysis picker (several analyses, each with its own scope, settings and geometry set id).
 */
import { useEffect, useState } from 'react';
import { FootprintAnalysisPanel } from '../../components/controls/FootprintAnalysisPanel';
import { NucleosomePanel } from '../nucleosomes/NucleosomePanel';
import { useBrowserStore } from '../../stores/browserStore';
import type { NucPanelState } from '../nucleosomes/types';
import type { HubTabProps } from './tabRegistry';
import { activeNucAnalysis, nextHubAnalysisId, type HubNucAnalyses, type NucAnalysis } from './findState';

export function FootprintsHubTab({ isFullView }: HubTabProps) {
  return <FootprintAnalysisPanel isFullView={isFullView} />;
}

// ------------------------------------------------------------------------------------------------ nucleosomes

type SetHub = ReturnType<typeof useBrowserStore.getState>['setFeatureHub'];
const setHub: SetHub = patch => useBrowserStore.getState().setFeatureHub(patch);

function updateNuc(fn: (n: HubNucAnalyses) => HubNucAnalyses): void {
  setHub(h => ({ find: { ...h.find, nucleosomes: fn(h.find?.nucleosomes ?? { active: null, analyses: [] }) } }));
}

/** A new analysis (the picker's "New analysis", which replaces "open another nucleosome panel"); returns its id. */
export function addNucAnalysis(label?: string, config: NucPanelState = {}): string {
  let id = '';
  updateNuc(n => {
    id = nextHubAnalysisId(n.analyses);
    const a: NucAnalysis = { id, label: label?.trim() || `Analysis ${n.analyses.length + 1}`, config };
    return { active: id, analyses: [...n.analyses, a] };
  });
  return id;
}

export function setActiveNucAnalysis(id: string): void {
  updateNuc(n => (n.analyses.some(a => a.id === id) ? { ...n, active: id } : n));
}

export function renameNucAnalysis(id: string, label: string): void {
  const t = label.trim();
  if (!t) return;
  updateNuc(n => ({ ...n, analyses: n.analyses.map(a => (a.id === id ? { ...a, label: t.slice(0, 80) } : a)) }));
}

/** Remove an analysis (its geometries leave the hub and the tracks, as closing its panel did). The last one stays. */
export function removeNucAnalysis(id: string): void {
  updateNuc(n => {
    if (n.analyses.length <= 1) return n;
    const analyses = n.analyses.filter(a => a.id !== id);
    return { active: n.active === id ? analyses[analyses.length - 1].id : n.active, analyses };
  });
}

export function patchNucAnalysis(id: string, patch: Partial<NucPanelState>): void {
  updateNuc(n => ({ ...n, analyses: n.analyses.map(a => (a.id === id ? { ...a, config: { ...a.config, ...patch } } : a)) }));
}

const selectCls = 'rounded border border-emerald-200 bg-white px-1.5 py-0.5 text-[12px] font-medium text-emerald-900 dark:border-emerald-800 dark:bg-transparent dark:text-emerald-100';

function AnalysisPicker({ nuc, active }: { nuc: HubNucAnalyses; active: NucAnalysis }) {
  const [renaming, setRenaming] = useState<string | null>(null);
  return <span className="inline-flex flex-wrap items-center gap-1" data-testid="nuc-analysis-picker">
    <label className="inline-flex items-center gap-1 text-[12px] font-normal text-ink-secondary">Analysis:
      <select className={selectCls} value={active.id} data-testid="nuc-analysis-select" title="Each analysis keeps its own scope, settings and geometries"
        onChange={e => { if (e.target.value === '__new') addNucAnalysis(); else setActiveNucAnalysis(e.target.value); }}>
        {nuc.analyses.map(a => <option key={a.id} value={a.id}>{a.label}</option>)}
        <option value="__new">New analysis…</option>
      </select>
    </label>
    {renaming != null
      ? <input autoFocus className="w-32 rounded border border-line px-1 text-[12px] dark:border-white/15 dark:bg-transparent" value={renaming} data-testid="nuc-analysis-rename-input"
        onChange={e => setRenaming(e.target.value)} onBlur={() => { renameNucAnalysis(active.id, renaming); setRenaming(null); }}
        onKeyDown={e => { if (e.key === 'Enter') { renameNucAnalysis(active.id, renaming); setRenaming(null); } else if (e.key === 'Escape') setRenaming(null); }} />
      : <button type="button" className="text-[11px] font-normal text-ink-muted hover:underline" data-testid="nuc-analysis-rename" onClick={() => setRenaming(active.label)}>Rename</button>}
    {nuc.analyses.length > 1 && <button type="button" className="text-[11px] font-normal text-ink-muted hover:underline" data-testid="nuc-analysis-remove"
      title="Remove this analysis (its geometries leave the hub and the tracks)" onClick={() => removeNucAnalysis(active.id)}>Remove</button>}
    <span className="text-[11px] font-normal text-ink-muted" data-testid="nuc-analysis-count">{nuc.analyses.length} analys{nuc.analyses.length === 1 ? 'is' : 'es'}</span>
  </span>;
}

export function NucleosomesHubTab({ isFullView }: HubTabProps) {
  const nuc = useBrowserStore(s => s.featureHub.find?.nucleosomes);
  const active = activeNucAnalysis(useBrowserStore(s => s.featureHub.find));
  // The tab always has an analysis: the first opens with FiberHMM's defaults, as a new panel did.
  useEffect(() => { if (!nuc?.analyses.length) addNucAnalysis('This view'); }, [nuc?.analyses.length]);
  if (!nuc || !active) return <div className="p-3 text-[12px] text-gray-500">Starting the Nucleosomes analysis…</div>;
  // Every analysis stays mounted (the others hidden), as several open nucleosome panels did: each computes and registers
  // its geometry set (browser:nuc-geometry:<id>) with the hub, so a selection or association run naming any of them
  // resolves without switching to it first.
  return <div className="flex h-full min-h-0 flex-col" data-testid="hub-nuc-analysis" data-analysis-id={active.id}>
    {nuc.analyses.map(a => <div key={a.id} className={a.id === active.id ? 'flex h-full min-h-0 flex-col' : 'hidden'} hidden={a.id !== active.id}
      data-testid="hub-nuc-analysis-body" data-analysis-id={a.id}>
      <NucleosomePanel host="hub" panelId={a.id} isFullView={isFullView}
        hubSettings={a.config} setHubSettings={patch => patchNucAnalysis(a.id, patch)}
        picker={a.id === active.id ? <AnalysisPicker nuc={nuc} active={active} /> : null} />
    </div>)}
  </div>;
}
