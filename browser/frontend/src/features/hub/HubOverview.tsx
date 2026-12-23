/**
 * The hub's Overview (mock 01): the whole pool → find → select → compare chain on one page, from what is already
 * there: the open datasets, the feature sets and the hits page the shell fetched, the class selection, and the runs
 * kept with the session. It never starts a job by itself: every card opens its tab, where runs start.
 */
import { useMemo, type ReactNode } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { useFeaturesInView } from '../../components/controls/FeatureSelectionChip';
import { classColumns, CLASS_SELECT_DEFAULTS } from '../classSelect/model';
import { kindOfType } from './kinds';
import { displaySpan } from './frames';
import { hitSelectionEntry } from './hubState';
import { clickHubEntry, hubSelection } from './hubSelectionStore';
import { sameSel, useHubShell } from './hubShellContext';
import { hubTabIcon, hubTabRefusal, type HubTabDef } from './tabRegistry';
import type { FeatureHit, FeatureSet } from './types';

/** A set's colour on the map: the Find panels' landmarks (footprints green, NFRs magenta, nucleosomes dark green). */
export function kindColour(typeId: string): string {
  const kind = kindOfType(typeId);
  if (/^(fp|footprint)/.test(kind) || typeId.startsWith('fp.')) return '#10b981';
  if (/^nfr/.test(kind) || typeId.startsWith('nfr.')) return '#c026d3';
  if (/^(nuc|geo)/.test(kind) || typeId.startsWith('nuc.')) return '#15803d';
  if (/^(peak|acc)/.test(kind) || typeId.startsWith('peaks.')) return '#3b82f6';
  if (/^sv/.test(kind)) return '#f59e0b';
  return '#64748b';
}

const MAX_ROWS = 8;
const MAX_MARKS = 240;
const CARD = 'rounded-xl border border-line bg-white p-3 dark:border-white/10 dark:bg-white/5';
const LINK = 'text-indigo-700 hover:underline dark:text-indigo-300';

const ago = (iso: string): string => {
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return '';
  const s = Math.max(0, (Date.now() - t) / 1000);
  return s < 90 ? `${Math.round(s)} s ago` : s < 5400 ? `${Math.round(s / 60)} min ago` : s < 129600 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} d ago`;
};

function Step({ n, label, tone, children }: { n: number; label: string; tone: string; children: ReactNode }) {
  return <div className="flex min-w-0 flex-1 items-center gap-2">
    <span className={`shrink-0 rounded-full px-2 py-0.5 text-[12px] font-semibold ${tone}`}>{n} · {label}</span>
    <span className="min-w-0 text-[11px] leading-tight text-ink-secondary">{children}</span>
  </div>;
}

export function HubOverview({ tabs }: { tabs: HubTabDef[] }) {
  const datasets = useBrowserStore(s => s.datasets);
  const hub = useBrowserStore(s => s.featureHub);
  const selection = useBrowserStore(s => hubSelection(s));
  const params = useBrowserStore(s => s.classSelectParams ?? CLASS_SELECT_DEFAULTS);
  const features = useFeaturesInView();
  const columns = useMemo(() => classColumns(features), [features]);
  const { sets, scans, view, onMeta, setTab, loadingPage } = useHubShell();
  const withHits = useMemo(() => sets.filter(s => s.source.kind === 'inline' && s.source.hits.length > 0), [sets]);
  const finds = tabs.filter(t => t.section === 'find');
  const compares = tabs.filter(t => t.section === 'compare' || t.section === 'apply');
  const totalHits = withHits.reduce((n, s) => n + (s.source.kind === 'inline' ? s.source.hits.length : 0), 0);
  const names = datasets.map(d => d.label || d.id);
  const selText = columns.map(c => c.short).join(' · ');

  const toggle = (set: FeatureSet, hit: FeatureHit, additive: boolean) => clickHubEntry(hitSelectionEntry(set, hit), additive, x => sameSel(x, set, hit));

  const span = Math.max(1, view.end - view.start);
  return (
    <div className="space-y-3" data-testid="hub-overview">
      <div className="flex flex-wrap items-baseline gap-x-3">
        <h2 className="text-[18px] font-semibold">Overview</h2>
        <span className="text-[13px] text-ink-secondary">Find features on the pooled reads, select them, compare them per dataset.</span>
      </div>

      <div className={`${CARD} flex flex-wrap items-center gap-3`} data-testid="hub-overview-strip">
        <Step n={1} label="Pool" tone="bg-gray-100 text-gray-800 dark:bg-white/10 dark:text-gray-100">
          {datasets.length} dataset{datasets.length === 1 ? '' : 's'} open, pooled for every find</Step>
        <span className="text-ink-muted" aria-hidden="true">→</span>
        <Step n={2} label="Find" tone="bg-emerald-50 text-emerald-800 dark:bg-emerald-900/30 dark:text-emerald-200">
          {sets.length ? `${sets.length} feature set${sets.length === 1 ? '' : 's'} · ${totalHits} hit${totalHits === 1 ? '' : 's'} in view` : 'classes, NFRs, geometries, scans'}</Step>
        <span className="text-ink-muted" aria-hidden="true">→</span>
        <Step n={3} label="Select" tone="bg-amber-100 text-amber-900 dark:bg-amber-900/40 dark:text-amber-100">
          {columns.length ? `${selText} selected` : 'right-click any class'}</Step>
        <span className="text-ink-muted" aria-hidden="true">→</span>
        <Step n={4} label="Compare" tone="bg-indigo-50 text-indigo-800 dark:bg-indigo-900/40 dark:text-indigo-200">per dataset, cluster, combination</Step>
      </div>

      <section className={CARD} data-testid="hub-overview-map">
        <div className="flex flex-wrap items-baseline gap-x-2">
          <span className="text-[14px] font-semibold">Everything found in this view</span>
          <span className="text-[11px] text-ink-muted">pooled over {datasets.length === 2 ? 'both datasets' : `${datasets.length} dataset${datasets.length === 1 ? '' : 's'}`} · outline = selected · click to select, shift-click to add</span>
          {withHits.length > 0 && <button type="button" className={`ml-auto text-[12px] ${LINK}`} onClick={() => setTab('overlay')} data-testid="hub-overview-overlay">Overlay on the reads</button>}
        </div>
        {onMeta ? <p className="mt-2 text-ink-secondary" data-testid="hub-overview-map-meta">Feature sets are listed at real genome coordinates; on a meta-locus the map stays empty. Open a site to see what is found there.</p>
          : !withHits.length ? <p className="mt-2 text-ink-secondary" data-testid="hub-overview-map-empty">{loadingPage ? 'Reading the feature sets…'
            : 'Nothing found in this view yet: run Scan…, Find classes, NFRs or a peak scan, or open a scan.'}</p>
          : <div className="mt-2 space-y-1">
            {withHits.slice(0, MAX_ROWS).map(set => {
              const hits = set.source.kind === 'inline' ? set.source.hits.slice(0, MAX_MARKS) : [];
              const colour = kindColour(set.typeId);
              return <div key={set.setId} className="grid grid-cols-[11rem_1fr] items-center gap-2" data-testid="hub-overview-map-row" data-type={set.typeId}>
                <span className="flex min-w-0 items-center gap-1.5 truncate text-[12px]"><span className="inline-block h-3 w-1 rounded-sm" style={{ background: colour }} />{set.type.plural}</span>
                <div className="relative h-4 rounded bg-gray-50 dark:bg-white/5">
                  {hits.map(hit => {
                    const t = displaySpan(hit);
                    if (!t || t.chrom !== view.chrom) return null;
                    const left = Math.max(0, Math.min(100, ((t.start - view.start) / span) * 100));
                    const width = Math.max(0.6, Math.min(100 - left, ((Math.max(t.end, t.start + 1) - t.start) / span) * 100));
                    const sel = selection.some(x => sameSel(x, set, hit));
                    return <button key={hit.hitId} type="button" data-testid="hub-overview-mark" data-selected={sel ? 'true' : 'false'}
                      title={`${set.type.label}${hit.label ? ` ${hit.label}` : ''} · ${t.chrom}:${(t.anchor + 1).toLocaleString()}`}
                      className={`absolute top-0.5 h-3 rounded-sm ${sel ? 'ring-2 ring-gray-900 dark:ring-white' : ''}`}
                      style={{ left: `${left}%`, width: `${width}%`, background: colour, opacity: sel ? 1 : 0.8 }}
                      onClick={e => toggle(set, hit, e.shiftKey || e.metaKey || e.ctrlKey)} />;
                  })}
                </div>
              </div>;
            })}
            {withHits.length > MAX_ROWS && <button type="button" className={`text-[11px] ${LINK}`} onClick={() => setTab('sets')}>+{withHits.length - MAX_ROWS} more sets in All feature sets</button>}
          </div>}
      </section>

      <div className="grid gap-3 md:grid-cols-2">
        {finds.map(t => {
          const why = hubTabRefusal(t, onMeta);
          const Card = t.overviewCard;
          return <section key={t.id} className={CARD} style={{ borderTop: `3px solid ${t.colour}` }} data-testid={`hub-overview-card-${t.id}`}>
            <div className="flex items-center gap-2"><span className="inline-flex h-6 w-6 items-center justify-center rounded-md text-white" style={{ background: t.colour }}>{hubTabIcon(t)}</span>
              <span className="text-[15px] font-semibold">{t.label}</span></div>
            {Card ? <div className="mt-1"><Card host="hub" /></div> : <p className="mt-1 text-ink-secondary">{t.description}</p>}
            <button type="button" className="mt-2 rounded-md border px-2 py-0.5 text-[12px]" style={{ borderColor: t.colour, color: t.colour }} disabled={Boolean(why)} title={why ?? undefined}
              onClick={() => setTab(t.id)}>Open</button>
          </section>;
        })}
        <section className={CARD} style={{ borderTop: '3px solid #64748b' }} data-testid="hub-overview-sets">
          <div className="text-[15px] font-semibold">{finds.length ? 'Other feature sets' : 'Feature sets'}</div>
          {sets.length ? <p className="mt-1 text-ink-secondary">{sets.map(s => `${s.type.plural} ${s.source.kind === 'inline' ? s.source.hits.length : 0}`).join(' · ')}</p>
            : <p className="mt-1 text-ink-secondary">No feature sets yet: open a scan or run one, or run Find classes, NFRs or a peak scan.</p>}
          {scans.length > 0 && <p className="mt-0.5 text-[11px] text-ink-muted">Scan{scans.length === 1 ? '' : 's'}: {scans.map(s => `${s.label} (${Object.keys(s.modules).join(' · ')})`).join(', ')}</p>}
          {!finds.length && <p className="mt-1 text-[11px] text-ink-muted">Footprint classes, NFR families and Nucleosomes run in their panels beside the reads; what they find is listed here.</p>}
          <button type="button" className="mt-2 rounded-md border border-line px-2 py-0.5 text-[12px] dark:border-white/15" onClick={() => setTab('sets')}
            disabled={onMeta} data-testid="hub-overview-open-sets">All feature sets</button>
        </section>
      </div>

      {compares.length > 0 && <section className={CARD} data-testid="hub-overview-compare">
        <div className="flex flex-wrap items-baseline gap-x-2">
          <span className="text-[15px] font-semibold">Compare the selection</span>
          <span className="text-[12px] text-ink-muted">{columns.length ? `${selText} across ${names.join(' and ')}` : 'select classes to compare them per dataset'}</span>
        </div>
        <div className="mt-2 grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
          {compares.map(t => {
            const why = hubTabRefusal(t, onMeta);
            return <div key={t.id} className="rounded-lg border border-line p-2 dark:border-white/10" data-testid={`hub-overview-compare-${t.id}`}>
              <div className="flex items-center gap-1.5 font-semibold">{hubTabIcon(t)}{t.label}</div>
              <div className="mt-0.5 text-[12px] text-ink-secondary">{why ? why.split(':')[0] : <CompareLine id={t.id} k={columns.length} maxK={params.maxK} />}
                {!why && <> · <button type="button" className={LINK} onClick={() => setTab(t.id)} data-testid={`hub-overview-open-${t.id}`}>Open</button></>}</div>
            </div>;
          })}
        </div>
      </section>}
    </div>
  );
}

/** One line per Compare entry, from the selection and the runs kept with the session (nothing is computed here). */
function CompareLine({ id, k, maxK }: { id: string; k: number; maxK: number }) {
  const runs = useBrowserStore(s => s.featureHub.assocRuns);
  const overlay = useBrowserStore(s => s.featureHub.overlay);
  const hits = useBrowserStore(s => hubSelection(s).length);
  if (id === 'combos') return <>{k ? `${k} class${k === 1 ? '' : 'es'} · up to ${2 ** Math.min(k, maxK)} groups` : 'no classes selected'}</>;
  if (id === 'assoc') {
    const last = runs[runs.length - 1];
    return <>{last ? `last run ${ago(last.createdAt)} · ${runs.length} run${runs.length === 1 ? '' : 's'}` : 'not run'}</>;
  }
  if (id === 'overlay') return <>{overlay?.result ? 'last overlay kept with the session' : hits ? `${hits} hit${hits === 1 ? '' : 's'} selected · not run` : 'not run'}</>;
  return <>open to set up</>;
}
