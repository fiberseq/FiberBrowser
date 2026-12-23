/**
 * Inspect › Graph (3.2.1, V4; stone landmark; mocks 03 and 06). When a registered graph package covers the focused
 * variant: the graph inspector's body docked (alleles, sequence, reads, canonical live-lift difference) while a graph
 * selection is inspected; the paths through the bubble (a tube snippet) with a carriage table per path (carried /
 * absent / other allele / unresolved; `/api/graph/carriers`, the graph rule); "Show <dataset> as graph" (that panel's
 * view mode); Pop out <hap>; Identify this allele; Open graph view below the reads. Without a package or helper: the
 * plain empty state with Register a graph package… (a typed path; never a file dialog). An SV or difference focus never
 * selects the graph (that would clear the inspected difference): its graph feature comes from the pooled Find row.
 */
import { useWorkspaceSettingsKey } from '../workspaceSettingsKey';
import { signalFilterUrl } from '../../../utils/signalFilters';
import { readPolicyUrl } from '../../../utils/readPolicyParams';
import { useEffect, useMemo, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../../stores/browserStore';
import { getDatasetDisplayLabel } from '../../../utils/datasetLabels';
import { AnalysisButton } from '../../../components/controls/shared';
import { HowItWorks } from '../../../components/ui/HowItWorks';
import { DockedGraphInspector } from '../../differences/DifferenceInspector';
import { fetchCarriers, graphCohort, GraphCarrierError, type CarriersResponse, type GraphFeatureRef } from '../../graphPanel/carriers/api';
import { useReadCohortRevision } from '../genotypeActions';
import { featureRefFromSelection } from '../../graphPanel/carriers/actions';
import { getGraphSequence } from '../../graphPanel/api';
import { useGraphStatusStore } from '../../graphPanel/statusStore';
import { laneLabel } from '../../graphPanel/layout';
import { isHost, poppable, popOut, setPanelViewMode } from '../../graphPanel/hostMode';
import { showSourceSpan } from '../../graphPanel/navigation';
import type { GraphSelection } from '../../graphPanel/inspection';
import type { GraphRegistration, GraphRevisions } from '../../graphPanel/types';
import { liveLiftHaplotypeColor } from '../../liveLift/palette';
import { graphSelectionRef } from '../variantsMigration';
import { showVariantsPlace, variantsPanelState, type VariantRef } from '../variantsState';
import { focusIdentity, identifyAllele } from './alleleIdentify';
import { useInspectGraph } from './inspectGraphStore';
import { describeFocus, pathRows, sameAsText, sizeText, type PathRow } from './inspectModel';
import { hostSourcesAllowed, type InspectData } from './useInspectData';

const STONE = '#57534e';

/** Whether a graph-bubble focus is this graph selection: its registration and layout locus (the revisions may have
 * changed since: the inspector then says so, frozen, rather than disappearing). */
export function selectionIsFocus(sel: GraphSelection | null, focus: VariantRef): boolean {
  if (!sel || (focus.kind as string) !== 'graph-bubble') return false;
  return graphSelectionRef(sel)?.id === focus.id
    || (focus.source.startsWith(`browser:graph:${sel.registrationId}:`) && focus.id.endsWith(`:${sel.locusKey}`));
}

/** The graph insertion a focus is: the inspected graph selection, the Find row's graph alias, or a hub bubble's set. */
export function graphFeatureOf(focus: VariantRef, data: Pick<InspectData, 'row'>, sel: GraphSelection | null): GraphFeatureRef | null {
  if (sel && selectionIsFocus(sel, focus)) return featureRefFromSelection(sel);
  const alias = data.row?.aliases.find(a => a.source === 'graph' && a.registration_id && a.id);
  if (alias && data.row) {
    return { registrationId: String(alias.registration_id), revisions: alias.revisions as GraphRevisions, target: String(alias.target ?? ''),
      contig: data.row.chrom, position: data.row.start, id: String(alias.id), bp: data.row.length };
  }
  // A hub bubble (no selection on this page): its set names the registration, revisions and target binding.
  const m = (focus.kind as string) === 'graph-bubble' ? /^browser:graph:([^:]+):(\{.*\}):([^:]+)$/.exec(focus.source) : null;
  if (m && focus.start != null && focus.start === focus.end) {
    try {
      return { registrationId: m[1], revisions: JSON.parse(m[2]) as GraphRevisions, target: m[3], contig: focus.chrom ?? '', position: focus.start };
    } catch { return null; }
  }
  return null;
}

function Tube({ rows, reg, dark, bp }: { rows: PathRow[]; reg: GraphRegistration | null; dark: boolean; bp: number }) {
  const W = 260, H = 20 * rows.length + 26;
  return (
    <svg width={W} height={H} viewBox={`0 0 ${W} ${H}`} data-testid="variants-graph-tube" role="img" aria-label="Paths through this bubble">
      {rows.map((r, i) => {
        const label = laneLabel(reg?.bindings.find(b => b.key === r.path), r.path);
        const colour = liveLiftHaplotypeColor(label, dark);
        const y = 12 + i * 20;
        return (
          <g key={r.path}>
            <text x={0} y={y + 4} fontSize={10} fill={colour} fontWeight={600}>{label.slice(0, 10)}</text>
            {r.status === 'carried' ? (
              <path d={`M64 ${y} H130 C134 ${y + 22}, 186 ${y + 22}, 190 ${y} H${W}`} stroke={colour} strokeWidth={4} fill="none" />
            ) : (
              <line x1={64} x2={W} y1={y} y2={y} stroke={colour} strokeWidth={4} strokeDasharray={r.status === 'unresolved' ? '4 3' : undefined} />
            )}
            {r.status === 'carried' && <text x={160} y={y + 20} fontSize={9} textAnchor="middle" fill={colour}>+{bp.toLocaleString('en-US')} bp</text>}
          </g>
        );
      })}
    </svg>
  );
}

function RegisterPackage() {
  const [open, setOpen] = useState(false);
  const [path, setPath] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const register = useGraphStatusStore(s => s.register);
  const submit = async () => {
    if (!path.trim()) return;
    setBusy(true); setMessage(null);
    const error = await register(path.trim());
    setBusy(false);
    setMessage(error ? `Not registered: ${error}` : 'Registered. The Graph view reads it now.');
  };
  return (
    <div className="flex flex-col items-center gap-1.5">
      <div className="flex flex-wrap items-center justify-center gap-2">
        <AnalysisButton onClick={() => setOpen(v => !v)} aria-expanded={open} data-testid="variants-graph-register">Register a graph package…</AnalysisButton>
        <HowItWorks summary="What is a graph package?" testId="variants-graph-what">
          A folder made by <code>fiberbrowser-graph prepare</code>: a pangenome graph with the maps from each haplotype to this
          genome. Registered, it lets a dataset panel be drawn as a graph (Linear ⇄ Graph) and Inspect show the paths
          through a variant. The graph helper reads it on this computer.
        </HowItWorks>
      </div>
      {open && (
        <form className="flex flex-wrap items-center gap-1.5" onSubmit={e => { e.preventDefault(); void submit(); }} data-testid="variants-graph-register-form">
          <input type="text" value={path} onChange={e => setPath(e.target.value)} placeholder="Package folder (a path on this computer)"
            className="w-72 rounded border border-slate-300 px-1.5 py-0.5 text-[12px] dark:border-slate-600 dark:bg-slate-900" data-testid="variants-graph-register-path" />
          <AnalysisButton type="submit" disabled={busy || !path.trim()} data-testid="variants-graph-register-submit">{busy ? 'Registering…' : 'Register'}</AnalysisButton>
        </form>
      )}
      {message && <div className="text-[11px] text-ink-muted" role="status" data-testid="variants-graph-register-message">{message}</div>}
    </div>
  );
}

/** The plain empty state (mock 06): no package covers the locus, or no helper, or the host's packages are not here. */
function GraphEmpty({ title, detail, register }: { title: string; detail: React.ReactNode; register: boolean }) {
  return (
    <div data-testid="variants-inspect-graph" data-empty="true">
      <div className="flex flex-col items-center gap-2 rounded border border-slate-200 px-3 py-4 text-center dark:border-slate-700" data-testid="variants-inspect-graph-empty" role="note">
        <div className="text-[13px] font-semibold text-ink" data-testid="variants-inspect-graph-empty-title">{title}</div>
        <div className="max-w-xl text-[11px] text-ink-secondary">{detail}</div>
        {register && <RegisterPackage />}
        <OpenGraphViewButton />
      </div>
    </div>
  );
}

function OpenGraphViewButton() {
  return (
    <AnalysisButton className="self-start" data-testid="variants-inspect-open-graph-view"
      title="The standalone graph view (no BAM needed), below the reads"
      onClick={() => useBrowserStore.getState().openAnalysisPanel('graph-view' as never)}>Open graph view below the reads</AnalysisButton>
  );
}

export function InspectGraphView({ focus, data }: { focus: VariantRef; data: InspectData }) {
  const allowed = hostSourcesAllowed();
  const status = useGraphStatusStore(s => s.status);
  const statusError = useGraphStatusStore(s => s.error);
  const load = useGraphStatusStore(s => s.load);
  useEffect(() => { if (allowed) void load(); }, [allowed, load]);
  const sel = useBrowserStore(s => (s as { graphSelection?: GraphSelection | null }).graphSelection ?? null);
  const inspecting = useBrowserStore(s => Boolean((s as { graphInspect?: boolean }).graphInspect));
  const ownSelection = sel && inspecting && selectionIsFocus(sel, focus) ? sel : null;
  const ref = useMemo(() => (allowed ? graphFeatureOf(focus, data, sel) : null), [allowed, focus, data, sel]);
  // The read filters and read policy the carriers request carries (3.1.3): a change asks again.
  const filtersKey = useBrowserStore(() => signalFilterUrl(readPolicyUrl('/api/graph/carriers')));
  // (and the displayed cohort the request carries: a panel subset or a hidden read asks again, G5 #8)
  const cohortRev = useReadCohortRevision();
  const cohortKey = useMemo(() => JSON.stringify(ref ? graphCohort(ref.contig) : null), [ref, cohortRev]); // eslint-disable-line react-hooks/exhaustive-deps
  // (and the workspace read settings as the server confirmed them: another window can change them, 3.1.5)
  const workspaceKey = useWorkspaceSettingsKey();
  const refKey = ref ? JSON.stringify([ref.registrationId, ref.revisions, ref.target, ref.position, ref.id ?? '', filtersKey, cohortKey, workspaceKey]) : '';
  const [result, setResult] = useState<{ key: string; res?: CarriersResponse; error?: string } | null>(null);
  useEffect(() => {
    if (!ref) { setResult(null); return; }
    const controller = new AbortController();
    setResult({ key: refKey });
    // (the browser's Spanning reads only, as Inspect's carrier counts read them through the graph façade: one rule for
    // both Inspect graph counts; Codex audit 63 G9 #3)
    fetchCarriers(ref, useBrowserStore.getState().spanningOnly ? { spanning: true } : {}, undefined, controller.signal)
      .then(res => { if (!controller.signal.aborted) setResult({ key: refKey, res }); })
      .catch(e => { if (!controller.signal.aborted) setResult({ key: refKey, error: e instanceof GraphCarrierError ? e.message : String(e?.message ?? e) }); });
    return () => controller.abort();
  }, [refKey]); // eslint-disable-line react-hooks/exhaustive-deps
  const reg = status?.registrations.find(r => r.id === ref?.registrationId) ?? null;
  const dark = useBrowserStore(s => Boolean(s.darkMode));
  const { panels, datasets } = useBrowserStore(useShallow(s => ({ panels: s.panels, datasets: s.datasets })));
  const res = result?.key === refKey ? result.res : undefined;
  const rows = useMemo(() => (res ? pathRows(res.feature, res.reads) : []), [res]);
  const carried = rows.find(r => r.status === 'carried' && r.interior && r.interior.length >= 2) ?? null;
  const labelOf = (path: string) => laneLabel(reg?.bindings.find(b => b.key === path), path);
  const [notice, setNotice] = useState<string | null>(null);
  const putGraph = useInspectGraph(s => s.put);

  const loadSequence = useMemo(() => (carried && reg ? async () => {
    const r = await getGraphSequence(reg.id, reg.revisions, carried.path, { start: carried.interior![0], end: carried.interior![1] });
    return r.pieces.map(p => p.sequence).join('');
  } : undefined), [carried, reg]);
  const showSource = useMemo(() => (carried && reg ? () => {
    const host = panels.find(p => isHost(p));
    showSourceSpan(sel?.panelId ?? host?.id ?? '', { path: carried.path, span: { start: carried.interior![0], end: carried.interior![1] } }, null, reg.id);
  } : undefined), [carried, reg, panels, sel?.panelId]);
  useEffect(() => {
    putGraph(focus.id, loadSequence || showSource ? { loadSequence, showSource } : null);
    return () => putGraph(focus.id, null);
  }, [focus.id, loadSequence, showSource, putGraph]);

  if (!allowed) {
    return <GraphEmpty title="Graph packages are not available here" register={false}
      detail="Graph packages are read on the computer that runs FiberBrowser; this server does not offer them. Reads, Sequence and Evidence work without them." />;
  }
  if (ownSelection && !ref) {
    // A graph locus or a non-insertion difference inspected: its inspector body (carriage per path is for insertions).
    return (
      <div className="flex flex-col gap-2" data-testid="variants-inspect-graph" data-feature="">
        <DockedGraphInspector />
        <div className="text-[11px] text-ink-muted" data-testid="variants-graph-insertions-only">
          Paths with a carriage table are shown for graph insertions in this release; this selection's alleles and paths are above.
        </div>
        <OpenGraphViewButton />
      </div>
    );
  }
  const graphStatus = data.find?.graph;
  const noPackage = (status && (!status.registrations.length || !status.helper.available))
    || (graphStatus && graphStatus.status === 'no_graph');
  if (!ref && (noPackage || statusError)) {
    const helperMissing = status && !status.helper.available;
    return <GraphEmpty register={!helperMissing} title={helperMissing ? 'The graph helper is not available' : 'No graph package covers this locus'}
      detail={<>The Graph view needs a package made by <code>fiberbrowser-graph prepare</code> and the graph helper
        {helperMissing && status?.helper.hint ? ` (${status.helper.hint})` : ''}. Reads, Sequence and Evidence work without it.</>} />;
  }
  if (!ref) {
    const f = describeFocus(focus);
    return <GraphEmpty register={false} title={data.loading || !status ? 'Looking for this variant in the graph…' : 'No graph insertion matches this variant'}
      detail={data.loading || !status ? 'Reading the registered packages.'
        : f.kind === 'ins' ? 'A registered package covers this genome, but none of its insertions here matches this one by boundary and allele length.'
          : 'Inspect › Graph resolves graph insertions in this release; other bubbles show in the graph itself (a dataset panel\'s Linear ⇄ Graph, or a graph-selection\'s Inspect).'} />;
  }

  // Datasets this package binds (evaluated by the carriers rule), with a read panel each: their view mode toggles.
  const bound = res ? [...new Set(res.observations.map(o => o.dataset))] : [];
  const boundPanels = bound.flatMap(id => {
    const p = panels.find(x => x.contentType === 'dataset' && x.datasetId === id && !x.readSubset && !x.graphMemberOf);
    return p ? [{ panel: p, label: getDatasetDisplayLabel(datasets.find(d => d.id === id) ?? { id, label: id } as never) }] : [];
  });
  const host = panels.find(p => isHost(p)) ?? null;
  const popTargets = host && carried ? (() => {
    const { folded, missing } = poppable(panels, host);
    const want = labelOf(carried.path).toUpperCase();
    const ids = folded.filter(p => (p.liftHap ?? '').toUpperCase() === want).map(p => p.id);
    const haps = missing.filter(m => m.hap.toUpperCase() === want || m.binding === carried.path);
    return ids.length || haps.length ? { ids, haps } : null;
  })() : null;
  const same = sameAsText(data.row, id => getDatasetDisplayLabel(datasets.find(d => d.id === id) ?? { id, label: id } as never), 'graph');
  const identify = async () => {
    if (!loadSequence || !carried || !reg) return;
    setNotice(null);
    const asked = focusIdentity(focus);
    try {
      const seq = await loadSequence();
      // (An answer for a focus no longer inspected is dropped: Codex audit 63 D-16.)
      if (focusIdentity(variantsPanelState()?.focus) !== asked) return;
      if (!seq) { setNotice('No bases on this path here.'); return; }
      const dataset = bound[0] ?? focus.datasetId ?? datasets[0]?.id ?? '';
      identifyAllele(seq, ref.contig, ref.position, `${labelOf(carried.path)} · ${seq.length.toLocaleString('en-US')} bp graph allele`, dataset, `${reg.id}|${carried.path}`, asked);
      showVariantsPlace({ tab: 'inspect', view: 'sequence' });
    } catch (e) { setNotice(`Could not load the allele's bases: ${String((e as Error)?.message ?? e)}`); }
  };

  return (
    <div className="flex flex-col gap-2" data-testid="variants-inspect-graph" data-feature={res?.feature.id ?? ref.id ?? ''}>
      {ownSelection && <DockedGraphInspector />}
      <section className="flex flex-col gap-1.5 rounded border border-slate-200 p-2 dark:border-slate-700" style={{ borderLeft: `3px solid ${STONE}` }}
        data-testid="variants-graph-paths-card">
        <div className="flex items-center gap-2">
          <span className="font-semibold text-ink">Graph · paths through this bubble</span>
          <span className="flex-1" />
          <span className="rounded bg-amber-100 px-1.5 text-[10px] font-bold text-amber-800 dark:bg-amber-900/40 dark:text-amber-200">PREVIEW</span>
        </div>
        {result?.key === refKey && result.error && <div className="text-[11px] text-ink-muted" role="status" data-testid="variants-graph-error">Paths not read: {result.error}</div>}
        {!res && !result?.error && <div className="text-[11px] text-ink-muted" role="status">Reading the paths and their reads…</div>}
        {res && (
          <div className="flex flex-wrap items-start gap-3">
            <Tube rows={rows} reg={reg} dark={dark} bp={res.feature.bp} />
            <table className="text-left text-[11px] tabular-nums" data-testid="variants-graph-paths" data-zygosity={res.feature.zygosity}>
              <thead className="text-ink-muted"><tr><th className="pr-3 font-medium">Path</th><th className="pr-3 font-medium">Allele</th><th className="pr-3 font-medium">Status</th><th className="font-medium">Reads</th></tr></thead>
              <tbody>
                {rows.map(r => (
                  <tr key={r.path} data-testid="variants-graph-path" data-path={r.path} data-status={r.status} className="border-t border-slate-100 dark:border-slate-800">
                    <td className="pr-3 font-semibold" style={{ color: liveLiftHaplotypeColor(labelOf(r.path), dark) }}>{labelOf(r.path)}</td>
                    <td className="pr-3">{r.bp.toLocaleString('en-US')} bp</td>
                    <td className={`pr-3 ${r.status === 'carried' ? 'font-semibold' : ''}`} title={r.reason}>{r.status}</td>
                    <td>{r.reads ? r.reads.toLocaleString('en-US') : '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {res && <div className="text-[11px] text-ink-muted" data-testid="variants-graph-summary">
          {sizeText('ins', res.feature.bp)} · {res.feature.zygosity} in the package · {res.counts.carrier.toLocaleString()} carrier reads, {res.counts['non-carrier'].toLocaleString()} non-carriers, {res.counts['not covering'].toLocaleString()} not covering
          {res.notes.length ? ` · ${res.notes.join(' ')}` : ''}
        </div>}
        {same && <div className="text-[11px] text-ink-secondary" data-testid="variants-graph-same-as">{same}</div>}
        <div className="flex flex-wrap items-center gap-1.5">
          {boundPanels.map(({ panel, label }) => (
            <label key={panel.id} className="flex items-center gap-1 text-[11px]" data-testid="variants-graph-show-as-graph" data-dataset={panel.datasetId}>
              <input type="checkbox" checked={panel.viewMode === 'graph'}
                onChange={e => { const why = setPanelViewMode(panel.id, e.target.checked ? 'graph' : 'linear'); setNotice(why); }} />
              Show {label} as graph
            </label>
          ))}
          {popTargets && carried && (
            <AnalysisButton data-testid="variants-graph-pop-out" title="A peer panel of this haplotype's reads (the graph host's pop-out)"
              onClick={() => { popOut(host!.id, popTargets.ids, popTargets.haps); }}>Pop out {labelOf(carried.path)}</AnalysisButton>
          )}
          <AnalysisButton onClick={() => void identify()} disabled={!loadSequence} data-testid="variants-graph-identify-allele"
            title={loadSequence ? 'Identify the carried allele\'s bases (Inspect › Sequence)' : 'No carried path with inserted bases here'}>Identify this allele</AnalysisButton>
          <OpenGraphViewButton />
        </div>
        {notice && <div className="text-[11px] text-ink-muted" role="status" data-testid="variants-graph-notice">{notice}</div>}
      </section>
    </div>
  );
}
