/**
 * The Feature hub shell (3.2, HUB_32 P3): one component for every form of the hub, drawing the registered tabs
 * (tabRegistry.ts).
 *
 * - Hub workspace flag off: the docked hub exactly as in 3.1.1 (Hits · Combinations · Associate · Overlay, the scan
 *   header above every tab).
 * - Flag on, full window (H): left navigation (Overview; FIND; SETS; COMPARE; APPLY; Scan… / Open scan… at the foot),
 *   the tab's body, and the selection tray on the right (mock 01).
 * - Flag on, docked beside the reads: a compact tab strip (Find tabs · Sets · Compare, with Compare's tabs in a
 *   sub-strip) and a "Compare in Hub" card (mock 07).
 *
 * Every tab body is wrapped in `data-panel-content-type="hub-<id>"` / `data-testid="hub-tab-<id>"` and gets
 * `{ host, width, height, isFullView }`. On a meta-locus contig (flag on) a tab that refuses it shows its reason.
 */
import { Suspense, useEffect, useRef, useState, type ReactNode } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { useHubWorkspaceEnabled } from '../plots/hubWorkspaceFlag';
import { toggleFeatureHub } from '../plots/workspace';
import { AnalysisButton, AnalysisPanelHeader } from '../../components/controls/shared/AnalysisControls';
import { AnalysisPanelShell } from '../../components/controls/shared/AnalysisPanelShell';
import { AnalysisSubTabBar } from '../../components/controls/shared/AnalysisSubTabBar';
import { JobStatus } from '../../components/controls/shared/JobStatus';
import { pickFolder } from '../../api/files';
import { useFeaturesInView } from '../../components/controls/FeatureSelectionChip';
import { classColumns } from '../classSelect/model';
import { closeScanId, openScanPath, useHubData } from './hubData';
import { useHubJob } from './hubJob';
import { ScanDialog } from './ScanDialog';
import { dismissFindMigrationNotices, useFindNotices } from './hubMigration';
import { HubShellContext, useHubShell, useHubShellState } from './hubShellContext';
import { HubOverview } from './HubOverview';
import { HubTray } from './HubTray';
import { registerCoreHubTabs } from './coreTabs';
import { CORE_TAB_BODIES } from './coreTabBodies';
import {
  classicHubTabs, getHubTab, hubTabIcon, hubTabRefusal, resolveHubTab, storedHubTab, useHubTabs, HUB_SECTION_LABELS,
  type HubSection, type HubTabDef,
} from './tabRegistry';

// The shell's own bodies for the core tabs (it is loaded lazily itself; register.ts registered lazy ones at start-up).
registerCoreHubTabs(CORE_TAB_BODIES);

const DETAIL = 'Every feature set in one list, with a column per dataset: scans (opened or run here), Find classes, NFRs, SVs, peaks and Differences. Pick hits and use them as anchors, cluster regions or a read filter.';

export function HubShell({ isFullView = false, inWorkspace = false }: { isFullView?: boolean; inWorkspace?: boolean }) {
  const flag = useHubWorkspaceEnabled();
  const tabs = useHubTabs();
  const stored = useBrowserStore(s => s.featureHub.ui.tab);
  const setHub = useBrowserStore(s => s.setFeatureHub);
  const mode: 'classic' | 'full' | 'docked' = !flag ? 'classic' : inWorkspace ? 'full' : 'docked';
  const active = resolveHubTab(stored, { flag, registered: tabs, docked: mode === 'docked' });
  const [dialog, setDialog] = useState(false);
  // As 3.1.1's setTab: through the list settings (offset back to 0); the flag-off default stays unset.
  const setTab = (id: string) => setHub(h => ({ ui: { ...h.ui, offset: 0, tab: storedHubTab(id, flag) } }));
  const shell = useHubShellState(setTab, () => setDialog(true), flag);
  return (
    <HubShellContext.Provider value={shell}>
      {mode === 'full'
        ? <FullHub tabs={tabs} active={active} setTab={setTab} />
        : <DockedHub tabs={tabs} active={active} setTab={setTab} classic={mode === 'classic'} isFullView={isFullView} />}
      {dialog && <ScanDialog onClose={() => setDialog(false)} />}
    </HubShellContext.Provider>
  );
}

// ------------------------------------------------------------------------------------------------ shared pieces

/** One tab's body: its size measured, its refusal on a meta-locus, the wrapper P4's hosted panels rely on. */
function TabHost({ def, host, isFullView, className }: { def: HubTabDef; host: 'hub' | 'docked'; isFullView: boolean; className?: string }) {
  const { onMeta } = useHubShell();
  const ref = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState<{ w: number | null; h: number | null }>({ w: null, h: null });
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const ro = new ResizeObserver(([e]) => setSize(s => {
      const w = Math.round(e.contentRect.width), h = Math.round(e.contentRect.height);
      return s.w === w && s.h === h ? s : { w, h };
    }));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  const why = hubTabRefusal(def, onMeta);
  const Body = def.component;
  const fill = def.bodyLayout === 'fill';
  // Docked narrower than the panel was usable at: offer the full window (the body stays mounted, keeping its state).
  const tooNarrow = host === 'docked' && def.minUsableWidth != null && size.w != null && size.w > 0 && size.w < def.minUsableWidth;
  const body = <Suspense fallback={<div className="p-2 text-[12px] text-gray-500">Loading {def.label}…</div>}>
    <Body host={host} width={size.w} height={size.h} isFullView={isFullView} />
  </Suspense>;
  return (
    <div ref={ref} className={className} data-panel-content-type={`hub-${def.id}`} data-testid={`hub-tab-${def.id}`} data-hub-host={host}>
      {why
        ? <div role="status" className="rounded-fb border border-amber-300 bg-amber-50 px-3 py-2 text-amber-900 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-200" data-testid="hub-tab-refusal">{why}</div>
        : <>
          {tooNarrow && <div data-testid="hub-tab-too-narrow" className="flex flex-col items-center justify-center gap-2 p-3 text-center text-[11px] text-gray-500 dark:text-gray-400">
            <span className="font-medium text-gray-700 dark:text-gray-200">{def.label}</span>
            <span>Too narrow to use here.</span>
            <button type="button" className="rounded px-2 py-1 text-white hover:opacity-90" style={{ backgroundColor: def.colour }} onClick={() => toggleFeatureHub()}>Open in Hub ⤢</button>
          </div>}
          {def.panelType
            // The hosted panel's own type, so selectors written for the panel (tour, tutorial anchors) still resolve.
            ? <div data-panel-content-type={def.panelType} data-hub-find={def.id} hidden={tooNarrow}
              className={tooNarrow ? 'hidden' : fill ? 'flex h-full min-h-0 flex-col' : undefined}>{body}</div>
            : !tooNarrow && body}
        </>}
    </div>
  );
}

function useScanActions() {
  const { setBusy, setNotice } = useHubShell();
  const [pathText, setPathText] = useState('');
  const openPath = async (path: string) => {
    if (!path.trim()) return;
    setBusy(true); setNotice('');
    try {
      const info = await openScanPath(path.trim());
      setNotice(`Opened ${info.label}: ${info.sets.length} feature set${info.sets.length === 1 ? '' : 's'}.`);
      setPathText('');
    } catch (e) {
      setNotice(String((e as Error).message ?? e).replace(/^API error \d+: /, ''));
    } finally { setBusy(false); }
  };
  const browse = async () => {
    try {
      const r = await pickFolder('Choose a fiberhmm-scan output directory');
      if (r.path) await openPath(r.path);
    } catch (e) { setNotice(String((e as Error).message ?? e)); }
  };
  return { pathText, setPathText, openPath, browse };
}

function ScanPathInput({ scan }: { scan: ReturnType<typeof useScanActions> }) {
  const { busy } = useHubShell();
  return <div className="flex gap-1">
    <input className="input-tool min-w-0 flex-1 text-[11px]" placeholder="…or type a scan directory and press Enter" value={scan.pathText}
      onChange={e => scan.setPathText(e.target.value)} onKeyDown={e => { if (e.key === 'Enter') void scan.openPath(scan.pathText); }} data-testid="hub-scan-path" />
    <AnalysisButton disabled={busy || !scan.pathText.trim()} onClick={() => { void scan.openPath(scan.pathText); }} data-testid="hub-scan-path-open">Open</AnalysisButton>
  </div>;
}

/** The scan job, the notice line and the providers' errors. */
/** Migration notices (the hidden hub tile shown again), until dismissed. */
function FindNotices({ className }: { className?: string }) {
  const notices = useFindNotices(s => s.notices);
  if (!notices.length) return null;
  return <div className={className}>{notices.map(n => <p key={n} role="status" className="text-ink-secondary" data-testid="hub-find-notice">{n}{' '}
    <button type="button" className="text-[11px] underline" onClick={dismissFindMigrationNotices}>Dismiss</button></p>)}</div>;
}

function HubStatus() {
  const { notice } = useHubShell();
  const dataError = useHubData(s => s.error);
  const providerErrors = useHubData(s => s.providerErrors);
  const job = useHubJob(s => s.job);
  const liveJob = job && ['queued', 'running', 'cancelling'].includes(job.status);
  return <>
    {job && <JobStatus testId="hub-job" title="Scan" state={job.status === 'complete' ? 'complete' : job.status === 'error' ? 'error' : job.status === 'cancelled' ? 'cancelled' : job.status === 'cancelling' ? 'cancelling' : job.status === 'queued' ? 'queued' : 'running'}
      stage={job.stage ?? null} message={liveJob ? job.message : undefined} runKey={job.job_id} startedAt={job.created_at} finishedAt={job.finished_at ?? null}
      stageProgress={job.progress?.total ? { completed: job.progress.completed ?? 0, total: job.progress.total, noun: 'units' } : null}
      onCancel={liveJob ? () => { void useHubJob.getState().cancel(); } : undefined}
      result={job.status === 'complete' ? `${job.where}: ${job.computed_units} unit-module${job.computed_units === 1 ? '' : 's'} computed, the rest reused` : job.error ?? undefined} />}
    {(notice || dataError) && <p role="status" className="text-ink-secondary" data-testid="hub-notice">{notice || dataError}</p>}
    {providerErrors.map(e => <p key={e} role="status" className="text-ink-secondary">{e}</p>)}
    <FindNotices />
  </>;
}

/** The open scans (binding, stale, missing). */
function HubScans() {
  const { scans, openScanDialog } = useHubShell();
  const datasets = useBrowserStore(s => s.datasets);
  const setHub = useBrowserStore(s => s.setFeatureHub);
  const missing = useHubData(s => s.missing);
  return <section data-testid="hub-scans" className="space-y-1">
    {scans.map(s => {
      const bound = s.datasets.filter(d => d.status === 'bound').length;
      const status = s.datasets.some(d => d.status === 'stale') ? 'stale' : bound === s.datasets.length ? 'bound' : bound ? 'partly bound' : 'scan of other files';
      return <div key={s.scanId} className="flex flex-wrap items-center gap-x-2 gap-y-0.5 rounded-fb border border-line px-2 py-1 dark:border-white/10" data-testid="hub-scan-row">
        <strong className="min-w-0 truncate" title={s.path}>{s.label}</strong>
        <span className="text-ink-muted">{s.source === 'cache' ? 'browser scan' : `fiberhmm-scan ${s.fiberhmm ?? ''}`} · {Object.keys(s.modules).join(' ')} · {s.units.mode === 'grid' ? `${(s.units.unit_bp ?? 0) / 1000}/${(s.units.stride_bp ?? 0) / 1000} kb grid` : 'BED units'}</span>
        <span className={`rounded-full px-1.5 text-[10px] ${status === 'bound' ? 'bg-emerald-50 text-emerald-800 dark:bg-emerald-900/30 dark:text-emerald-200' : status === 'stale' ? 'bg-amber-100 text-amber-800 dark:bg-amber-900/40 dark:text-amber-200' : 'bg-gray-100 text-gray-600 dark:bg-white/10 dark:text-gray-300'}`}
          title={s.datasets.map(d => `${d.scanDataset}: ${d.status}${d.dataset ? ` → ${datasets.find(x => x.id === d.dataset)?.label ?? d.dataset}` : ''}${d.note ? ` (${d.note})` : ''}`).join('\n') + (s.referenceNote ? `\n${s.referenceNote}` : '')}
          data-testid="hub-scan-binding">● {status}</span>
        {s.annotated.length > 0 && <span className="text-[11px] text-ink-muted" title={s.annotated.map(a => a.path).join('\n')}>annotated BAMs: {s.annotated.length}</span>}
        {status === 'stale' && <button type="button" className="text-[11px] text-amber-700 underline dark:text-amber-300" data-testid="hub-scan-rescan"
          title="The loaded BAM changed since this scan: scan the view's units again" onClick={openScanDialog}>Re-scan…</button>}
        <button type="button" className="ml-auto text-[11px] text-ink-muted hover:underline" onClick={() => { void closeScanId(s.scanId); }}>Close</button>
      </div>;
    })}
    {Object.entries(missing).map(([path, why]) => (
      <div key={path} className="rounded-fb border border-amber-300 bg-amber-50 px-2 py-1 text-amber-900 dark:border-amber-700 dark:bg-amber-950/40 dark:text-amber-200" data-testid="hub-scan-missing">
        Scan not found: {path.split(/[\\/]/).pop()} — {why}. Locate it (Open scan…) or re-scan.
        <button type="button" className="ml-2 underline" onClick={openScanDialog}>Re-scan…</button>
        <button type="button" className="ml-2 underline" onClick={() => {
          setHub(h => ({ scans: h.scans.filter(x => x.path !== path) }));
          useHubData.setState(st => { const m = { ...st.missing }; delete m[path]; return { missing: m }; });
        }}>Forget</button>
      </div>
    ))}
  </section>;
}

// ------------------------------------------------------------------------------------------------ docked

const COMPARE_SECTIONS: HubSection[] = ['compare', 'apply'];

function DockedHub({ tabs, active, setTab, classic, isFullView }: {
  tabs: HubTabDef[]; active: string; setTab: (id: string) => void; classic: boolean; isFullView: boolean;
}) {
  const { busy, openScanDialog } = useHubShell();
  const job = useHubJob(s => s.job);
  const liveJob = job && ['queued', 'running', 'cancelling'].includes(job.status);
  const scan = useScanActions();
  const dots = useBrowserStore(s => s.featureHub.find?.dots);
  const setHub = useBrowserStore(s => s.setFeatureHub);
  const def = getHubTab(active) ?? tabs.find(t => t.id === active);
  // The tab bar: 3.1.1's tabs (flag off), or the compact strip (Find tabs · Sets · Compare) with Compare's sub-strip.
  const compareTabs = tabs.filter(t => COMPARE_SECTIONS.includes(t.section));
  let bar: Array<{ key: string; label: string; icon?: ReactNode }>;
  let activeKey: string;
  let onTabChange: (key: string) => void;
  if (classic) {
    const list = classicHubTabs(tabs);
    bar = list.map(t => ({ key: t.classic!.key, label: t.classic!.label }));
    activeKey = def?.classic?.key ?? 'hits';
    onTabChange = key => setTab(list.find(t => t.classic!.key === key)?.id ?? 'sets');
  } else {
    // Each Find tab keeps its panel's colour landmark (mock 07).
    bar = [...tabs.filter(t => t.section === 'find' || t.section === 'sets').map(t => ({ key: t.id,
      label: (t.section === 'sets' ? 'Sets' : t.label) + (dots?.includes(t.id) && t.id !== active ? ' •' : ''),
      ...(t.section === 'find' ? { icon: <span aria-hidden="true" className="inline-block h-3 w-3 rounded-[3px]" style={{ background: t.colour }} data-testid={`hub-strip-colour-${t.id}`} /> } : {}) })),
    ...(compareTabs.length ? [{ key: 'compare', label: 'Compare' }] : [])];
    activeKey = def && COMPARE_SECTIONS.includes(def.section) ? 'compare' : active;
    onTabChange = key => setTab(key === 'compare' ? (compareTabs[0]?.id ?? 'sets') : key);
  }
  // Opening a tab a migration marked takes its dot off.
  useEffect(() => {
    if (!classic && dots?.includes(active)) setHub(h => ({ find: { ...h.find, dots: (h.find?.dots ?? []).filter(d => d !== active) } }));
  }, [active, classic, dots, setHub]);
  const findTab = !classic && def?.section === 'find';
  if (findTab && def) {
    // A Find tab: the hosted panel body under the strip (no scan header: that is the Sets tab's), at the tab's height.
    return <AnalysisPanelShell tabs={bar} activeTab={activeKey} onTabChange={onTabChange} theme="indigo" layout="custom" tabsFirst bodyMode="fill"
      isFullView={isFullView} className="flex h-full min-h-0 flex-col" tabBarClassName="px-2" bodyClassName="flex min-h-0 flex-col">
      <div data-testid="hub-panel" data-hub-mode="docked" className={`flex min-h-0 flex-1 flex-col ${def.bodyLayout === 'fill' ? '' : 'overflow-y-auto'}`}>
        <FindNotices className="shrink-0 px-3 pt-1 text-[12px]" />
        <TabHost def={def} host="docked" isFullView={isFullView} className={def.bodyLayout === 'fill' ? 'min-h-0 flex-1' : undefined} />
        <div className="shrink-0 px-3 pb-2 pt-1"><DockedCompareCard compareTabs={compareTabs} setTab={setTab} /></div>
      </div>
    </AnalysisPanelShell>;
  }
  return <AnalysisPanelShell tabs={bar} activeTab={activeKey} onTabChange={onTabChange} theme="indigo" layout="standard" bodyMode={classic ? 'none' : 'fill'}
    isFullView={isFullView} className={classic ? undefined : 'flex h-full min-h-0 flex-col'} bodyClassName="min-w-0 break-words" tabBarClassName={classic ? undefined : 'px-2'}>
    <div data-testid="hub-panel" data-hub-mode={classic ? 'classic' : 'docked'} className="space-y-2">
      {/* The scan header (describe, Open scan…, Scan…, the path box, the open scans) belongs to Sets; Compare shows
          only its own tab under the strip (mock 07). The 3.1 tabs (classic) keep it on every tab. */}
      {(classic || activeKey === 'sets') && <>
        <AnalysisPanelHeader theme="indigo" detail={DETAIL}
          actions={<>
            <AnalysisButton theme="indigo" variant="soft" data-testid="hub-open-scan" disabled={busy} onClick={() => { void scan.browse(); }}>Open scan…</AnalysisButton>
            <AnalysisButton theme="indigo" variant="primary" data-testid="hub-scan" disabled={Boolean(liveJob)} onClick={openScanDialog}>Scan…</AnalysisButton>
          </>} />
        <ScanPathInput scan={scan} />
      </>}
      <HubStatus />
      {(classic || activeKey === 'sets') && <HubScans />}
      {!classic && activeKey === 'compare' && compareTabs.length > 1 && <div data-testid="hub-strip-compare">
        <AnalysisSubTabBar tabs={compareTabs.map(t => ({ key: t.id, label: t.label }))} activeTab={active} onTabChange={setTab} label="Compare" theme="indigo" />
      </div>}
      {def && <TabHost def={def} host="docked" isFullView={isFullView} className="space-y-2" />}
      {!classic && <DockedCompareCard compareTabs={compareTabs} setTab={setTab} />}
    </div>
  </AnalysisPanelShell>;
}

/** Mock 07: the selection and its Compare entries, and the way to the full window. */
function DockedCompareCard({ compareTabs, setTab }: { compareTabs: HubTabDef[]; setTab: (id: string) => void }) {
  const features = useFeaturesInView();
  const columns = classColumns(features);
  return <div className="rounded-fb border border-indigo-200 bg-indigo-50/60 px-3 py-2 dark:border-indigo-800 dark:bg-indigo-950/30" data-testid="hub-docked-compare-card">
    <div className="flex flex-wrap items-center gap-x-2">
      <span className="font-semibold">Selection</span>
      <span className="text-ink-secondary">{columns.length ? `${columns.map(c => c.short).join(' · ')} · ${2 ** columns.length} combinations` : 'right-click a class to select it'}</span>
      <button type="button" className="ml-auto rounded border border-indigo-300 bg-white px-2 py-0.5 text-[11px] font-medium text-indigo-800 hover:bg-indigo-50 dark:border-indigo-800 dark:bg-transparent dark:text-indigo-200"
        data-testid="hub-docked-open-full" onClick={() => toggleFeatureHub()} title="Compare in the full-window hub (H)">Compare in Hub ⤢</button>
    </div>
    <div className="mt-1 flex flex-wrap items-center gap-x-3 text-[12px]">
      {compareTabs.map(t => <button key={t.id} type="button" className="text-indigo-700 hover:underline dark:text-indigo-300" onClick={() => setTab(t.id)}>{t.label}</button>)}
      <span className="ml-auto text-ink-muted">or press H</span>
    </div>
  </div>;
}

// ------------------------------------------------------------------------------------------------ full window

function NavItem({ id, label, icon, colour, current, disabledWhy, count, onClick }: {
  id: string; label: string; icon?: ReactNode; colour?: string; current: boolean; disabledWhy?: string | null; count?: ReactNode; onClick: () => void;
}) {
  return <button type="button" data-testid={`hub-nav-${id}`} aria-current={current ? 'page' : undefined} data-disabled={disabledWhy ? 'true' : undefined}
    title={disabledWhy ?? undefined} onClick={onClick}
    className={`flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[13px] ${current ? 'bg-indigo-50 font-semibold text-indigo-900 shadow-[inset_3px_0_0_#4f46e5] dark:bg-indigo-950/50 dark:text-indigo-100' : 'text-ink hover:bg-gray-50 dark:text-gray-100 dark:hover:bg-white/5'} ${disabledWhy ? 'opacity-55' : ''}`}>
    {colour ? <span className="inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-white" style={{ background: colour }}>{icon}</span>
      : <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center text-ink-secondary">{icon}</span>}
    <span className="min-w-0 flex-1 truncate">{label}</span>
    {disabledWhy ? <span className="text-[10px] font-normal text-ink-muted">not here</span> : count != null && <span className="text-[11px] font-normal tabular-nums text-ink-muted">{count}</span>}
  </button>;
}

const NAV_SECTIONS: HubSection[] = ['find', 'sets', 'compare', 'apply'];

function FullHub({ tabs, active, setTab }: { tabs: HubTabDef[]; active: string; setTab: (id: string) => void }) {
  const { busy, openScanDialog, onMeta, sets, setNotice } = useHubShell();
  const datasets = useBrowserStore(s => s.datasets);
  const runs = useBrowserStore(s => s.featureHub.assocRuns.length);
  const scope = useBrowserStore(s => s.featureHub.ui.scope?.kind ?? 'view');
  const job = useHubJob(s => s.job);
  const liveJob = job && ['queued', 'running', 'cancelling'].includes(job.status);
  const scan = useScanActions();
  const def = active === 'overview' ? undefined : tabs.find(t => t.id === active);
  const fill = def?.bodyLayout === 'fill' && !hubTabRefusal(def, onMeta);
  const setsWithHits = sets.filter(s => s.source.kind === 'inline' && s.source.hits.length > 0).length;
  const count = (t: HubTabDef): ReactNode => (t.id === 'sets' ? (sets.length ? setsWithHits : null) : t.id === 'assoc' && runs ? `${runs} run${runs === 1 ? '' : 's'}` : null);
  return (
    <div data-testid="hub-panel" data-hub-mode="full" className="flex h-full min-h-0 text-[12px]">
      <nav data-testid="hub-nav" aria-label="Feature hub" className="flex w-[206px] shrink-0 flex-col border-r border-line bg-white px-2 py-3 dark:border-white/10 dark:bg-white/5">
        <NavItem id="overview" label="Overview" current={active === 'overview'} onClick={() => setTab('overview')}
          icon={<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true"><path d="M3 11l9-7 9 7v9a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z" /></svg>} />
        {NAV_SECTIONS.map(section => {
          const items = tabs.filter(t => t.section === section);
          if (!items.length) return null;
          return <div key={section} className="mt-3" data-testid={`hub-nav-section-${section}`}>
            <div className="px-2 pb-1 text-[10px] font-semibold uppercase tracking-[0.08em] text-ink-muted">{HUB_SECTION_LABELS[section]}</div>
            {items.map(t => <NavItem key={t.id} id={t.id} label={t.label} icon={hubTabIcon(t)} colour={section === 'find' ? t.colour : undefined}
              current={active === t.id} disabledWhy={hubTabRefusal(t, onMeta)} count={count(t)} onClick={() => setTab(t.id)} />)}
          </div>;
        })}
        <div className="mt-auto space-y-1 border-t border-line pt-2 dark:border-white/10">
          <button type="button" data-testid="hub-scan" disabled={Boolean(liveJob) || onMeta} onClick={openScanDialog}
            title={onMeta ? 'Scans run at real genome coordinates: open a site or go back to the real locus' : 'Scan the view or the genome with fiberhmm-scan'}
            className="w-full rounded-md border border-line bg-white px-2 py-1 text-[12px] font-medium hover:bg-indigo-50 disabled:opacity-50 dark:border-white/15 dark:bg-transparent dark:hover:bg-indigo-950/40">Scan…</button>
          <button type="button" data-testid="hub-open-scan" disabled={busy} onClick={() => { void scan.browse(); }}
            className="w-full rounded-md px-2 py-1 text-[12px] text-ink-secondary hover:bg-gray-50 dark:hover:bg-white/5">Open scan…</button>
          <div className="px-2 text-center text-[11px] text-ink-muted" data-testid="hub-nav-scope">Analyses: <strong className="text-ink">{scope === 'view' ? 'this view' : scope}</strong> · {datasets.length} dataset{datasets.length === 1 ? '' : 's'}</div>
        </div>
      </nav>
      <main className={`min-w-0 flex-1 px-4 py-3 ${fill ? 'flex flex-col overflow-hidden' : 'overflow-y-auto'}`} data-testid="hub-body">
        <div className={`mx-auto w-full max-w-[1180px] ${fill ? 'flex min-h-0 flex-1 flex-col gap-2' : 'space-y-2'}`}>
          <HubStatus />
          {active === 'overview' || !def
            ? <HubOverview tabs={tabs} />
            : <>
              <div className="flex flex-wrap items-baseline gap-x-2">
                <h2 className="text-[18px] font-semibold">{def.label}</h2>
                {def.description && <span className="text-[13px] text-ink-secondary">{def.description}</span>}
              </div>
              {def.id === 'sets' && !onMeta && <><ScanPathInput scan={scan} /><HubScans /></>}
              <TabHost def={def} host="hub" isFullView className={def.panelType
                ? `rounded-xl border border-line bg-white dark:border-white/10 dark:bg-white/5 ${fill ? 'min-h-0 flex-1 overflow-hidden' : ''}`
                : 'space-y-2 rounded-xl border border-line bg-white p-3 dark:border-white/10 dark:bg-white/5'} />
            </>}
        </div>
      </main>
      <HubTray tabs={tabs} onMeta={onMeta} setTab={setTab} onNotice={setNotice} />
    </div>
  );
}
