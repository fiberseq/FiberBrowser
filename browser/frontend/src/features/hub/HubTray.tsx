/**
 * The selection tray of the full-window hub (mock 01, right): the full-window form of the class selection bar
 * (components/controls/FeatureSelectionChip). The same selection (`selectedFeatures`), the same model (classColumns,
 * the "+N not here" rule) and the same actions (features/classSelect/actions: runAndReport, removeClasses), laid out
 * as chips, one line per class, the actions on the reads, Compare shortcuts and the saved sets.
 */
import { useMemo, useState } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { featureHasStates, featureKey, featureKindDef } from '../../stores/featureStore';
import { X } from '../../components/ui/Icons';
import { requestSplitForFeatures } from '../../utils/splitPanels';
import { ReadContextMenu } from '../../components/tracks/read-track/ReadContextMenu';
import { useFeaturesInView, barMenu, OptionsBox } from '../../components/controls/FeatureSelectionChip';
import { classColumns, kCapMessage, CLASS_SELECT_DEFAULTS } from '../classSelect/model';
import { removeClasses, runAndReport, sendClassesToHub } from '../classSelect/actions';
import { setWorkspace } from '../plots/workspace';
import { goToHits } from './actions';
import { hubSelection, setHubSelection } from './hubSelectionStore';
import { hubTabIcon, hubTabRefusal, type HubTabDef } from './tabRegistry';

const SECTION_HEAD = 'mt-3 text-[10px] font-semibold uppercase tracking-[0.08em] text-ink-muted';
const TRAY_BTN = 'rounded-md border border-line bg-white px-2 py-1 text-[11px] font-medium text-ink hover:bg-indigo-50 disabled:cursor-not-allowed disabled:opacity-50 dark:border-white/15 dark:bg-white/5 dark:text-gray-100 dark:hover:bg-indigo-950/40';

export function HubTray({ tabs, onMeta, setTab, onNotice }: {
  tabs: HubTabDef[]; onMeta: boolean; setTab: (id: string) => void; onNotice: (s: string) => void;
}) {
  const features = useFeaturesInView();
  const all = useBrowserStore(s => s.selectedFeatures);
  const params = useBrowserStore(s => s.classSelectParams ?? CLASS_SELECT_DEFAULTS);
  const hubSelected = useBrowserStore(s => hubSelection(s));
  const peaks = useBrowserStore(s => s.selectedPeaks.size);
  const anchors = useBrowserStore(s => s.featureHub.anchors.length);
  const runs = useBrowserStore(s => s.featureHub.assocRuns.length);
  const geometries = useBrowserStore(s => ((s as unknown as { savedNucGeometries?: unknown[] }).savedNucGeometries ?? []).length);
  const [menu, setMenu] = useState<{ x: number; y: number } | null>(null);
  const [options, setOptions] = useState<{ x: number; y: number } | null>(null);
  const columns = useMemo(() => classColumns(features), [features]);
  // Selected but not used here: not available in this view, or hub hits without per-read states (HUB_32 P2).
  const [elsewhere, stateless] = useMemo(() => {
    const here = new Set(features.map(featureKey));
    const out = all.filter(r => !here.has(featureKey(r)));
    return [classColumns(out.filter(featureHasStates)), classColumns(out.filter(r => !featureHasStates(r)))];
  }, [all, features]);
  const cap = kCapMessage(columns.length, params.maxK);
  const none = !columns.length;
  const compare = tabs.filter(t => t.section === 'compare' || t.section === 'apply');
  // The bar's ⋯ menu, with its hub entries staying in this window (the docked panel is hidden behind it).
  const onAction = (action: string) => {
    if (action === 'bar:options') { setOptions(menu); return; }
    if (action === 'cs:quantify') { setTab('combos'); return; }
    if (action === 'cs:hub') { onNotice(sendClassesToHub(false)); return; }
    runAndReport(action);
  };
  return (
    <aside data-testid="hub-tray" aria-label="Selection"
      className="flex w-[270px] shrink-0 flex-col overflow-y-auto border-l border-line bg-white px-3 py-3 text-[12px] dark:border-white/10 dark:bg-white/5">
      <div className="flex items-baseline gap-2">
        <span className="text-[14px] font-semibold">Selection</span>
        <span className="text-ink-muted" data-testid="hub-tray-count">{columns.length} class{columns.length === 1 ? '' : 'es'}</span>
        {(columns.length > 0 || elsewhere.length > 0 || stateless.length > 0) && <button type="button" data-testid="hub-tray-clear" className="ml-auto text-[12px] text-indigo-700 hover:underline dark:text-indigo-300"
          onClick={() => runAndReport('cs:clear')}>Clear</button>}
      </div>
      <div className="mt-2 flex flex-wrap gap-1" data-testid="hub-tray-chips">
        {columns.map(c => (
          <span key={c.key} data-testid="hub-tray-chip" data-class={c.short}
            className="inline-flex items-center gap-1 rounded-md border border-line px-1.5 py-0.5 font-medium dark:border-white/15">
            <span className="inline-block h-2.5 w-2.5 rounded-sm" style={{ background: c.colour ?? '#64748b' }} />
            {c.short}
            <button type="button" aria-label={`Remove ${c.short} from the selection`} data-testid="hub-tray-chip-remove"
              className="rounded p-0.5 text-gray-400 hover:bg-gray-200 hover:text-gray-900 dark:hover:bg-white/15 dark:hover:text-white"
              onClick={() => removeClasses(c.refs)}><X size={9} aria-hidden="true" /></button>
          </span>
        ))}
        {elsewhere.length > 0 && <span data-testid="hub-tray-elsewhere" className="rounded-md border border-line px-1.5 py-0.5 text-ink-muted dark:border-white/15"
          title={`Not available in this view: ${elsewhere.map(c => `${c.short} (${c.refs.find(r => r.notHere)?.notHere ?? 'another chromosome'})`).join(', ')}. They stay selected and are used again where they are available.`}>
          +{elsewhere.length} not here</span>}
        {stateless.length > 0 && <span data-testid="hub-tray-not-combinable" className="rounded-md border border-dashed border-line px-1.5 py-0.5 text-ink-muted dark:border-white/15"
          title={`Selected, not combinable: ${stateless.map(c => c.short).join(', ')} ${stateless.length === 1 ? 'has' : 'have'} no per-read states. They stay selected (Go to, anchors, outlines) but Filter, Cluster, Sort and Combinations leave them out.`}>
          +{stateless.length} not combinable</span>}
        {peaks > 0 && <span data-testid="hub-tray-peaks" className="rounded-md border border-line px-1.5 py-0.5 text-ink-muted dark:border-white/15"
          title="Selected peaks (the peak selection, kept as it is): Cluster uses them when no class is selected; the hub's Use as acts on them.">
          +{peaks} peak{peaks === 1 ? '' : 's'}</span>}
      </div>
      {none && !elsewhere.length && !stateless.length && <p className="mt-2 text-ink-secondary" data-testid="hub-tray-empty">
        No classes selected. Right-click a class in the tracks above the reads, in a class list or on the Overview's map to select it; shift- or ⌘-click toggles it.</p>}
      {columns.length > 0 && <ul className="mt-2 space-y-0.5" data-testid="hub-tray-classes">
        {columns.map(c => <li key={c.key} className="grid grid-cols-[auto_4rem_1fr] items-baseline gap-x-1.5">
          <span className="inline-block h-2 w-2 rounded-sm" style={{ background: c.colour ?? '#64748b' }} />
          <span className="truncate font-semibold">{c.short}</span>
          <span className="truncate text-ink-secondary" title={c.label}>{featureKindDef(c.kind)?.layerLabel ?? c.kind} · {c.label}{c.refs.length > 1 ? ` · ${c.refs.length} datasets` : ''}</span>
        </li>)}
      </ul>}

      <div className={SECTION_HEAD}>On the reads</div>
      <div className="mt-1 grid grid-cols-2 gap-1">
        <button type="button" className={TRAY_BTN} data-testid="hub-tray-filter" disabled={none}
          title={`Keep the reads with ${params.defaultFilter} of the selected classes (⋯ has the others; Options sets which)`}
          onClick={() => runAndReport(`cs:filter-${params.defaultFilter}`)}>Filter: {params.defaultFilter}</button>
        <button type="button" className={TRAY_BTN} data-testid="hub-tray-cluster" disabled={none || Boolean(cap)}
          title={cap ?? `One read group per present/absent combination (up to ${2 ** Math.max(1, columns.length)})`}
          onClick={() => runAndReport('cs:cluster')}>Cluster · {none ? 0 : 2 ** columns.length} groups</button>
        <button type="button" className={TRAY_BTN} data-testid="hub-tray-sort" disabled={none} onClick={() => runAndReport('cs:sort')}>Sort</button>
        <button type="button" className={TRAY_BTN} data-testid="hub-tray-split" disabled={none}
          title="One read panel per group of these features (variant, pattern)"
          onClick={() => { const error = requestSplitForFeatures(features); if (error) useBrowserStore.getState().setError(error); }}>Split into panels</button>
        <button type="button" className={TRAY_BTN} data-testid="hub-tray-more" disabled={none} aria-haspopup="menu"
          onClick={e => { const r = (e.currentTarget as HTMLElement).getBoundingClientRect(); setMenu({ x: r.left, y: r.bottom + 4 }); }}>More… </button>
        <button type="button" className={TRAY_BTN} data-testid="hub-tray-show-reads" title="Back to the reads, the selection kept (H)"
          onClick={() => setWorkspace('browser')}>Show reads <kbd className="ml-1 rounded border border-line px-1 text-[10px] dark:border-white/20">H</kbd></button>
      </div>

      {compare.length > 0 && <>
        <div className={SECTION_HEAD}>Compare</div>
        <div className="mt-1 grid grid-cols-2 gap-1">
          {compare.map(t => {
            const why = hubTabRefusal(t, onMeta);
            return <button key={t.id} type="button" className={TRAY_BTN} data-testid={`hub-tray-compare-${t.id}`} disabled={Boolean(why)}
              title={why ?? t.description} onClick={() => setTab(t.id)}>
              <span className="inline-flex items-center gap-1">{hubTabIcon(t)}{t.label}</span></button>;
          })}
        </div>
        <button type="button" className={`${TRAY_BTN} mt-1 w-full`} data-testid="hub-tray-plot" disabled
          title="Plots takes the selected peaks (Where = Selected features) today; plotting selected classes comes with the Plots work">Plot these in Plots</button>
      </>}

      {hubSelected.length > 0 && <div className="mt-3 rounded-md border border-indigo-200 bg-indigo-50/60 px-2 py-1.5 dark:border-indigo-800 dark:bg-indigo-950/30" data-testid="hub-tray-hits">
        <span className="font-medium">{hubSelected.length} hit{hubSelected.length === 1 ? '' : 's'}</span> selected in All feature sets
        <div className="mt-1 flex gap-2 text-[11px]">
          <button type="button" className="text-indigo-700 hover:underline dark:text-indigo-300" onClick={() => onNotice(goToHits(hubSelected) ?? '')}>Go to</button>
          <button type="button" className="text-indigo-700 hover:underline dark:text-indigo-300" onClick={() => setTab('sets')}>Open</button>
          <button type="button" className="ml-auto text-ink-muted hover:underline" onClick={() => setHubSelection([])}>Clear</button>
        </div>
      </div>}

      <div className={SECTION_HEAD}>Saved</div>
      <dl className="mt-1 grid grid-cols-[1fr_auto] gap-y-0.5" data-testid="hub-tray-saved">
        <dt>Anchor sets</dt><dd className="tabular-nums">{anchors}</dd>
        <dt>Association runs</dt><dd className="tabular-nums">{runs}</dd>
        <dt>Saved geometries</dt><dd className="tabular-nums">{geometries}</dd>
      </dl>
      <button type="button" className="mt-2 self-start text-[11px] text-ink-muted underline underline-offset-2" data-testid="hub-tray-options"
        onClick={e => { const r = (e.currentTarget as HTMLElement).getBoundingClientRect(); setOptions({ x: r.left, y: r.bottom + 4 }); }}>Selection options…</button>
      <p className="mt-3 text-[11px] text-ink-muted">The selection is shared with the browser: the class tracks, the toolbar's Cluster, Sort and Filter, and the selection bar.</p>
      {menu && <ReadContextMenu<string> x={menu.x} y={menu.y} entries={barMenu(params, columns.length)} title={columns.map(c => c.short).join(' · ')}
        label="Class selection actions" testId="hub-tray-menu" onClose={() => setMenu(null)} onAction={onAction} />}
      {options && <OptionsBox x={options.x} y={options.y} onClose={() => setOptions(null)} />}
    </aside>
  );
}
