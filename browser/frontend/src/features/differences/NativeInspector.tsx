import { useBrowserStore } from '../../stores/browserStore';
import { useEffect, useMemo, useState, type RefObject } from 'react';
import { InspectorFrame, useInspectorPlacement } from './inspectorPlacement';
import type { Dataset, PanelConfig } from '../../types';
import { fetchJson } from '../../api/sharedFetch';
import { useDifferenceSelection, expandDifference, type DifferenceSelection } from '../liveLift/inspectionStore';
import { expandableAltBlock } from './capabilities';
import { frozenTarget } from './selection';
import { differenceCohortParams, getAlternateBlocks, type AlternateBlock, type WorkspaceQuery } from './api';
import { MoleculeCalls } from './MoleculeCalls';
import { INSPECTOR_BUTTON } from './inspectorText';
import { AssemblyComparisonPanel } from './AssemblyComparisonPanel';
import { useAutoLoadBound } from './autoLoad';
import { IdentifyTab, identifyLens } from '../insertion/IdentifyTab';
import type { LensResponse } from '../insertion/insertionLensModel';
import { useQualityFiltersCanDropReads, useWorkspaceSettingsKey } from '../variants/workspaceSettingsKey';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';
import { useReadCohortRevision } from '../variants/genotypeActions';
import { differenceSpanView } from '../liveLift/api';

export function NativeInspector({ selection, panel, dataset, anchor }: {
  selection: DifferenceSelection; panel: PanelConfig; dataset: Dataset; anchor: RefObject<HTMLDivElement | null>;
}) {
  const d = selection.difference;
  const target = useMemo(() => frozenTarget(selection), [selection]);
  const [blocks, setBlocks] = useState<AlternateBlock[] | null>(null);
  const [sequence, setSequence] = useState<string | null>(null);
  const [identify, setIdentify] = useState(false);
  const dark = useBrowserStore(s => s.darkMode);
  const docked = useInspectorPlacement() === 'docked';
  // Observed bases and chromatin load on open within the auto-load bound; beyond it, "Load" says why it waits.
  const bound = useAutoLoadBound(panel);
  const [load, setLoad] = useState(selection.action === 'identify' || bound.auto ? 1 : 0);
  useEffect(() => { if (bound.auto) setLoad(n => n || 1); }, [bound.auto]);
  const [error, setError] = useState('');
  const workspaceKey = useWorkspaceSettingsKey();
  const policyKey = useBrowserStore(readPolicyKeyOf);
  const cohortRev = useReadCohortRevision();
  const qDrops = useQualityFiltersCanDropReads();
  const showQcFail = useBrowserStore(s => Boolean(s.showQcFailReads));
  const spanKey = useBrowserStore(s => JSON.stringify(differenceSpanView(dataset.id, selection.chrom, s, panel.id)));
  const scopeKey = JSON.stringify([policyKey, workspaceKey, cohortRev, qDrops, spanKey, showQcFail]);
  const q = useMemo<WorkspaceQuery>(() => ({ dataset_id: dataset.id, chrom: selection.chrom,
    start: Math.max(0, d.t_start-1000), end: d.t_end+1000, target }), [dataset.id, selection.chrom, d, target]);
  const [sequenceRequest, setSequenceRequest] = useState<AlternateBlock | null>(null);
  // Clear loaded read sequence and Identify whenever cohort, read policy, viewport, or confirmed workspace settings change.
  useEffect(() => {
    setSequenceRequest(null);
    setSequence(null);
    setIdentify(false);
  }, [q, selection.evidencePolicy, scopeKey]);
  useEffect(() => {
    if (!load) return;
    const controller = new AbortController(); setBlocks(null); setError('');
    void getAlternateBlocks(q, undefined, ['nuc', 'tf', 'msp', 'm6a'], selection.evidencePolicy?.include_duplicates ?? false, controller.signal, true, panel.id)
      .then(r => { if (!controller.signal.aborted) r.complete ? setBlocks(r.blocks ?? []) : setError(`${r.status}: ${r.reason}`); })
      .catch(e => { if (!controller.signal.aborted) setError(String(e.message ?? e)); });
    return () => controller.abort();
  }, [q, load, selection.evidencePolicy, scopeKey, panel.id]);
  // Require membership in the refreshed observations for any selected read sequence.
  useEffect(() => {
    if (blocks && sequenceRequest && !blocks.some(b => b.record_id === sequenceRequest.record_id)) {
      setSequenceRequest(null);
      setSequence(null);
      setIdentify(false);
    }
  }, [blocks, sequenceRequest]);
  useEffect(() => {
    // Floating only: docked in Variants › Inspect, Escape is the page's (it never clears the inspected difference).
    if (docked) return;
    const key = (e: KeyboardEvent) => { if (e.key === 'Escape') useDifferenceSelection.getState().select(null); };
    document.addEventListener('keydown', key); return () => document.removeEventListener('keydown', key);
  }, [docked]);
  useEffect(() => {
    if(selection.action === 'identify' && blocks?.length && !sequenceRequest) setSequenceRequest(blocks.find(b => b.coverage==='full' && b.observation_role==='alternate' && b.read_bases_length>0) ?? null);
  },[blocks,selection.action,sequenceRequest]);
  useEffect(() => {
    if (!sequenceRequest) return;
    const controller = new AbortController();
    const cohort = differenceCohortParams(dataset.id, selection.chrom, panel.id);
    void fetchJson<{ sequence: string; complete: boolean }>('/api/differences/sequence', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: controller.signal,
      body: JSON.stringify({ ...q, row_ids: [sequenceRequest.row_id], record_id: sequenceRequest.record_id, limit: 50_000,
        include_duplicates: selection.evidencePolicy?.include_duplicates ?? false,
        include_qcfail: showQcFail, ...cohort }),
    }).then(r => { if (!controller.signal.aborted && r.complete) { setSequence(r.sequence); if(selection.action === 'identify') setIdentify(true); } })
      .catch(e => { if (!controller.signal.aborted) setError(String(e.message ?? e)); });
    return () => controller.abort();
  }, [q, sequenceRequest, selection.evidencePolicy, scopeKey, showQcFail, dataset.id, selection.chrom, panel.id]);
  const lens = useMemo<LensResponse | null>(() => sequence === null || sequenceRequest?.observation_role!=='alternate' ? null : ({ success: true, chrom: selection.chrom, flank: 0,
    site: { pos: d.t_start, tolerance: 0, len_min: d.alt_bp, len_max: d.alt_bp }, cluster: { ref: d.t_start, len: d.alt_bp, len_lo: d.alt_bp, len_hi: d.alt_bp, carriers: 1, reference: 0 },
    carriers: [], reference: [], excluded: { other_insert: 0, not_informative: 0 }, truncated: { carriers: 0, reference: 0 },
    consensus: { seq: sequence, length: sequence.length, n_reads: 1, seconds: 0, method_label: 'one observed read' },
  }), [sequence, sequenceRequest, selection.chrom, d]);
  const identifyKey = `${dataset.id}|${d.id}|${target.revision}|${sequenceRequest?.record_id ?? ''}`;
  useEffect(() => { if (identify && lens) identifyLens(lens, dataset.id, { key: identifyKey }); }, [identify, lens, dataset.id, identifyKey]);
  const rect = anchor.current?.getBoundingClientRect();
  return <InspectorFrame docked={docked} testId="difference-inspector" label="Inspect difference"
    floatingClassName="fixed z-[100] p-3 border rounded shadow-xl bg-white dark:bg-slate-900 text-xs overflow-auto"
    floatingStyle={{ left: Math.max(8, rect?.left ?? 8), top: 60, width: Math.min(760, window.innerWidth-16), maxHeight: '85vh' }}>
    <button className="float-right" aria-label="Close difference inspection" title={docked ? 'Clear the inspected difference' : undefined}
      onClick={() => useDifferenceSelection.getState().select(null)}>×</button>
    <strong>{d.kind} · {d.ref_bp.toLocaleString()}→{d.alt_bp.toLocaleString()} bp · from the reads</strong>
    <p>{selection.chrom}:{d.t_start.toLocaleString()}–{d.t_end.toLocaleString()} · read sequence loads on request</p>
    <AssemblyComparisonPanel selection={selection} dataset={dataset} />
    <p>Reference [{d.t_start}, {d.t_end}) · alternate {d.alt_bp} bp · net {d.alt_bp-d.ref_bp} bp</p>
    <p>Boundary aligned · unaligned interior · observed bases retain their own offsets.</p>
    <div className="my-1 flex flex-wrap items-center gap-1.5">
      {expandableAltBlock(d) && <button className={INSPECTOR_BUTTON} onClick={() => expandDifference(selection)}>{d.kind === 'insertion' ? 'Expand insertion' : 'Expand alternate'}</button>}
      {load ? <button className={INSPECTOR_BUTTON} onClick={() => setLoad(n => n+1)}>Reload observed bases and chromatin</button>
        : <><span data-testid="difference-load-reason">{bound.reason}</span><button className={INSPECTOR_BUTTON} onClick={() => setLoad(1)}>Load observed bases and chromatin</button></>}
    </div>
    {selection.alternateHit && <p>Alternate-local {selection.alternateHit.layer ?? 'footprint'} [{selection.alternateHit.start}, {selection.alternateHit.end}) · read {selection.alternateHit.readId}</p>}
    <MoleculeCalls selection={selection} native />
    {error && <p role="status">{error}</p>}
    {blocks && <table className="w-full text-left"><thead><tr><th>Read / record</th><th>Observed bases</th><th>Coverage / chromatin</th><th>Sequence</th></tr></thead>
      <tbody>{blocks.map(b => <tr key={b.record_id}><td>{b.row_id} · {b.record_id.slice(0, 8)}</td><td className="font-mono break-all">{b.read_bases}{b.read_bases_length > 60 && '…'} ({b.read_bases_length} bp)</td>
        <td>{b.coverage} · {b.observation_role ?? 'unresolved observation'} · {b.intervals?.length ?? 0} calls · {b.methyl_m6a?.length ?? 0} m6A</td>
        <td><button className={INSPECTOR_BUTTON} disabled={b.coverage !== 'full'} onClick={() => { setSequence(null); setSequenceRequest(b); }}>Load full observed sequence</button></td></tr>)}</tbody></table>}
    {sequence !== null && <><p className="font-mono break-all">{sequence.slice(0, 60)}{sequence.length > 60 && '…'} · {sequence.length} bp · one observed {sequenceRequest?.observation_role ?? 'unresolved'} read</p>
      <button className={INSPECTOR_BUTTON} disabled={!lens || !sequence.length || !expandableAltBlock(d)} onClick={() => setIdentify(true)}>Identify observed alternate</button></>}
    {identify && lens && <IdentifyTab response={lens} datasetId={dataset.id} identifyKey={identifyKey} reversed={false} visible dark={dark} />}
  </InspectorFrame>;
}
