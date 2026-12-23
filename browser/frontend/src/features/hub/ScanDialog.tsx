/**
 * The scan dialog (DESIGN §6.3): datasets, where (the view's units, a BED file, a gene list), modules, settings and
 * depth caps, what open scans already computed, and the fiberhmm-scan command that computes the same rows. A live
 * scan runs the same engine (fiberhmm.scan.run_units) into the browser's scan cache.
 */
import { useEffect, useMemo, useState } from 'react';
import { useBrowserStore } from '../../stores/browserStore';
import { readPolicyKeyOf } from '../../utils/readPolicyKey';
import { pickFile } from '../../api/files';
import { planScan, scanAvailable, submitScan, type ScanPlanSummary, type ScanRequest } from './api';
import { useHubJob } from './hubJob';
import { useConfirmedQualityFilters } from '../../hooks/useQualityFilterSync';
import { useReadActionsStore } from '../../stores/readActionsStore';
import { panelDisplayScope, unionScope, type DisplayScopeState } from '../../utils/panelDisplayScope';
import type { BrowserState } from '../../stores/browserStore';

/** The chosen datasets whose panels leave reads out that fiberhmm-scan cannot: a read hidden with Hide read in any of
 * its panels (the hub's rule), or panels that between them show only some reads (Keep only, a focused cluster, a
 * notebook filter; split panels that together show every read do not count). A scan reads every read of a dataset's
 * BAM, so it is refused for them (3.1.4 merge Codex #6; never a scan of reads the panels do not show, nor a reuse of
 * one). */
export function scanConstrainedDatasets(s: BrowserState, hidden: Record<string, ReadonlySet<string> | undefined>,
  datasetIds: string[]): string[] {
  const keysByDataset: Record<string, string[]> = {};
  for (const p of s.panels ?? []) {
    if (p.contentType !== 'dataset' || !p.datasetId || !datasetIds.includes(p.datasetId)) continue;
    (keysByDataset[p.datasetId] ??= []).push(p.stateKey ?? p.datasetId);
  }
  const out = new Set<string>();
  for (const [ds, keys] of Object.entries(keysByDataset)) {
    if (keys.some(k => hidden[k]?.size)) { out.add(ds); continue; }
    const shown = unionScope(keys.map(k => panelDisplayScope(s as unknown as DisplayScopeState, {}, k, { datasetId: ds })));
    if (shown.read_ids) out.add(ds);
  }
  return datasetIds.filter(d => out.has(d));
}

const input = 'w-full rounded border border-line px-2 py-1 text-[12px] dark:border-white/15 dark:bg-white/5';
const MODULE_LABELS: Record<string, string> = { fp: 'Footprint classes (fp)', nfr: 'NFRs (nfr)', peaks: 'Accessibility peaks (peaks)', nuc: 'Nucleosome arrays (nuc)' };
const DEFAULT_MODULES = ['fp', 'nfr'];

export function ScanDialog({ onClose }: { onClose: () => void }) {
  const datasets = useBrowserStore(s => s.datasets);
  const panels = useBrowserStore(s => s.panels);
  const chrom = useBrowserStore(s => s.chrom);
  // The reads panels' duplicate policy is part of the read policy (shown duplicates are scanned too).
  const showDuplicates = useBrowserStore(s => Boolean(s.showDuplicateReads));
  // ... and so is the toolbar's Show QC-fail reads (FiberHMM's marked chimeras are scanned too).
  const showQcFail = useBrowserStore(s => Boolean(s.showQcFailReads));
  // The whole read policy (audit 63 B-M7): the plan, its command line and coverage follow any filter change.
  const policyKey = useBrowserStore(readPolicyKeyOf);
  const start = useBrowserStore(s => s.start);
  const end = useBrowserStore(s => s.end);
  const scannable = useMemo(() => datasets.filter(d => d.data_type === 'bam' || d.data_type === 'bam_livelift'), [datasets]);
  const shown = useMemo(() => new Set(panels.filter(p => p.contentType === 'dataset' && !p.collapsed && p.datasetId).map(p => p.datasetId!)), [panels]);
  const [chosen, setChosen] = useState<string[]>(() => scannable.filter(d => shown.has(d.id)).map(d => d.id));
  const [scope, setScope] = useState<ScanRequest['scope']>('view');
  const [bed, setBed] = useState('');
  const [genes, setGenes] = useState('');
  const [modules, setModules] = useState<string[]>(DEFAULT_MODULES);
  const [available, setAvailable] = useState<{ available: boolean; reason?: string; liveLiftScans?: boolean; modules: Array<{ name: string; experimental: boolean }> } | null>(null);
  const [paramsText, setParamsText] = useState('');
  const [editJson, setEditJson] = useState(false);
  const [capDiscovery, setCapDiscovery] = useState('');
  const [capQuant, setCapQuant] = useState('');
  const [workers, setWorkers] = useState(4);
  const [plan, setPlan] = useState<ScanPlanSummary | null>(null);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const lifted = datasets.filter(d => d.data_type === 'bam_livelift');

  useEffect(() => {
    let live = true;
    scanAvailable().then(a => {
      if (!live) return;
      setAvailable(a);
      setModules(m => m.filter(x => a.modules.some(y => y.name === x)));
    }).catch(e => live && setAvailable({ available: false, reason: String(e.message ?? e), modules: [] }));
    return () => { live = false; };
  }, []);

  const hiddenReads = useReadActionsStore(s => s.excludedReadIds);
  const constrained = useBrowserStore(s => scanConstrainedDatasets(s, hiddenReads, chosen).join(','));
  const request = useMemo((): ScanRequest | string => {
    if (!chosen.length) return 'Choose at least one dataset.';
    if (constrained) {
      const labels = constrained.split(',').map(id => datasets.find(d => d.id === id)?.label ?? id);
      return `Scans read every read of a dataset; ${labels.join(', ')} ${labels.length === 1 ? 'has' : 'have'} reads left out `
        + '(Hide read, Keep only, a focused cluster or a notebook filter). Show them all, or leave the dataset out, to scan.';
    }
    if (!modules.length) return 'Choose at least one module.';
    let parameters: Record<string, unknown> | undefined;
    if (paramsText.trim()) {
      try { parameters = JSON.parse(paramsText); } catch { return 'Settings: not valid JSON.'; }
    }
    const caps: ScanRequest['caps'] = {};
    if (capDiscovery.trim()) caps.max_discovery_molecules = Number(capDiscovery);
    if (capQuant.trim()) caps.max_quantification_molecules = Number(capQuant);
    const base = { datasets: chosen, modules, workers, ...(parameters ? { parameters } : {}), ...(Object.keys(caps).length ? { caps } : {}),
      ...(showDuplicates ? { include_duplicates: true } : {}), ...(showQcFail ? { include_qcfail: true } : {}) };
    if (scope === 'view') return { ...base, scope, chrom, start, end };
    if (scope === 'bed') return bed.trim() ? { ...base, scope, bed: bed.trim() } : 'Give a BED file.';
    const names = genes.split(/[\s,;]+/).map(g => g.trim()).filter(Boolean);
    return names.length ? { ...base, scope: 'genes', genes: names } : 'Give gene names.';
  }, [chosen, constrained, datasets, modules, paramsText, capDiscovery, capQuant, workers, scope, chrom, start, end, bed, genes, showDuplicates, showQcFail]);

  // The layer-quality filters live on the server: a plan waits until the server has confirmed the ones shown
  // (useQualityFilterSync), and each plan is for one request, policy and confirmed quality revision. A plan for
  // another identity is stale: not copied or submitted (Codex r1 M9).
  const confirmed = useConfirmedQualityFilters();
  const wantedQuality = useBrowserStore(s => JSON.stringify((s.activeColormap?.qualityFilters ?? [])
    .filter(f => f.enabled && f.minValue > 0)
    .map(f => ({ layer: f.layer, quality_name: f.qualityName, min_value: f.minValue }))));
  // Not ready while any settings write is unanswered, after a failed one, or before the server confirmed the shown
  // filters at all (Codex r2 M7: A → B → A and an unconfirmed first write let a stale plan act).
  const qualityPending = confirmed.pending > 0 || confirmed.failed !== null || confirmed.key !== wantedQuality;   // nothing confirmed yet is not "no filters" (Codex r3 M8)
  const identity = `${JSON.stringify(request)}|${policyKey}|${confirmed.revision}`;
  const [planIdentity, setPlanIdentity] = useState('');
  const planCurrent = !!plan && planIdentity === identity && !qualityPending;
  useEffect(() => {
    if (typeof request === 'string' || !available?.available) { setPlan(null); setError(typeof request === 'string' ? request : ''); return; }
    if (qualityPending) return;
    let live = true;
    const asked = identity;
    const t = setTimeout(() => {
      planScan(request).then(p => { if (live) { setPlan(p); setPlanIdentity(asked); setError(''); } })
        .catch(e => { if (live) { setPlan(null); setError(String(e.message ?? e).replace(/^API error \d+: /, '')); } });
    }, 250);
    return () => { live = false; clearTimeout(t); };
  }, [request, available?.available, identity, qualityPending]);

  const toCompute = plan ? Math.max(0, ...Object.values(plan.coverage).map(c => c.toCompute)) : 0;
  const unitsTotal = plan ? Math.max(...Object.values(plan.coverage).map(c => c.total)) : 0;
  const submit = async () => {
    if (typeof request === 'string' || !planCurrent) return;
    setBusy(true);
    try {
      const job = await submitScan(request);
      useHubJob.getState().track(job);
      onClose();
    } catch (e) {
      setError(String((e as Error).message ?? e).replace(/^API error \d+: /, ''));
    } finally {
      setBusy(false);
    }
  };
  const copy = () => {
    if (!plan || !planCurrent) return;
    void navigator.clipboard?.writeText(plan.cli.text).then(() => { setCopied(true); setTimeout(() => setCopied(false), 1500); }).catch(() => undefined);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-4" onKeyDown={e => { if (e.key === 'Escape') onClose(); }}>
      <div role="dialog" aria-modal="true" aria-labelledby="hub-scan-title" data-testid="hub-scan-dialog"
        className="flex max-h-[calc(100vh-2rem)] w-full max-w-xl flex-col overflow-y-auto rounded-apple-lg border border-line/60 bg-white p-5 text-[12px] shadow-modal dark:border-white/10 dark:bg-dark-surface">
        <h2 id="hub-scan-title" className="mb-1 text-[15px] font-semibold">Scan</h2>
        <p className="mb-3 text-ink-secondary">
          Finds footprint classes, NFRs and peaks with fiberhmm-scan's engine, on whole units of the genome grid, and
          adds them to the feature hub. The command below computes the same rows from the command line.
        </p>
        {available && !available.available && <p className="mb-2 font-medium text-amber-700 dark:text-amber-300" data-testid="hub-scan-unavailable">{available.reason}</p>}
        <fieldset className="mb-2">
          <legend className="mb-1 font-medium">Datasets</legend>
          {scannable.length ? scannable.map(d => (
            <label key={d.id} className="mr-3 inline-flex items-center gap-1">
              <input type="checkbox" checked={chosen.includes(d.id)} data-testid={`hub-scan-dataset-${d.id}`}
                onChange={e => setChosen(c => e.target.checked ? [...c, d.id] : c.filter(x => x !== d.id))} /> {d.label}
            </label>
          )) : <span className="text-ink-secondary">Open a FiberHMM-called BAM first.</span>}
          {lifted.length > 0 && <p className="mt-1 text-[11px] text-ink-muted">{available?.liveLiftScans ? 'Live-lift datasets are pooled in this genome’s frame using complete lifted records.' : 'Target-frame live-lift scans await the scan-table parity gate; scan a fiberhmm-lift BAM meanwhile.'}</p>}
        </fieldset>
        <fieldset className="mb-2">
          <legend className="mb-1 font-medium">Where</legend>
          <label className="mr-3 inline-flex items-center gap-1"><input type="radio" name="hub-scan-where" checked={scope === 'view'} onChange={() => setScope('view')} data-testid="hub-scan-where-view" />
            The view's units and one more each side{plan && scope === 'view' ? ` (${plan.units} units of 50 kb)` : ''}</label>
          <label className="mr-3 inline-flex items-center gap-1"><input type="radio" name="hub-scan-where" checked={scope === 'bed'} onChange={() => setScope('bed')} data-testid="hub-scan-where-bed" /> BED file</label>
          <label className="inline-flex items-center gap-1"><input type="radio" name="hub-scan-where" checked={scope === 'genes'} onChange={() => setScope('genes')} data-testid="hub-scan-where-genes" /> Genes (TSS ± 5 kb)</label>
          {scope === 'bed' && <div className="mt-1 flex gap-1">
            <input className={input} value={bed} placeholder="units.bed" onChange={e => setBed(e.target.value)} data-testid="hub-scan-bed" />
            <button type="button" className="fb-btn" onClick={() => { void pickFile('footprint_rules').then(r => { if (r.path) setBed(r.path); }).catch(() => undefined); }}>Browse…</button>
          </div>}
          {scope === 'genes' && <textarea className={`${input} mt-1`} rows={2} value={genes} placeholder="Gene names, one per line or comma-separated" onChange={e => setGenes(e.target.value)} data-testid="hub-scan-genes" />}
        </fieldset>
        <fieldset className="mb-2">
          <legend className="mb-1 font-medium">Modules</legend>
          {(available?.modules ?? []).map(m => (
            <label key={m.name} className="mr-3 inline-flex items-center gap-1">
              <input type="checkbox" checked={modules.includes(m.name)} data-testid={`hub-scan-module-${m.name}`}
                onChange={e => setModules(c => e.target.checked ? [...c, m.name] : c.filter(x => x !== m.name))} />
              {MODULE_LABELS[m.name] ?? m.name}{m.experimental ? <span className="ml-1 rounded bg-amber-100 px-1 text-[10px] text-amber-800 dark:bg-amber-900/40 dark:text-amber-200">experimental</span> : null}
            </label>
          ))}
        </fieldset>
        <details className="mb-2" open={editJson} onToggle={e => setEditJson((e.target as HTMLDetailsElement).open)}>
          <summary className="cursor-pointer font-medium">Settings {plan ? <span className="font-normal text-ink-muted">· {Object.entries(plan.settingsHashes).map(([m, h]) => `${m} ${h.slice(0, 8)}`).join(' · ')}</span> : null}</summary>
          <div className="mt-1 grid grid-cols-3 gap-2">
            <label title="Molecules used to discover classes and NFRs (0 or empty: every molecule)">Discovery cap
              <input type="number" min={0} className={input} value={capDiscovery} onChange={e => setCapDiscovery(e.target.value)} data-testid="hub-scan-cap-discovery" /></label>
            <label title="Molecules used to quantify them (0 or empty: every molecule)">Quantification cap
              <input type="number" min={0} className={input} value={capQuant} onChange={e => setCapQuant(e.target.value)} data-testid="hub-scan-cap-quant" /></label>
            <label title="Units computed at the same time. Never changes a row.">Workers
              <input type="number" min={1} max={32} className={input} value={workers} onChange={e => setWorkers(Math.max(1, Number(e.target.value) || 1))} data-testid="hub-scan-workers" /></label>
          </div>
          <label className="mt-1 block">Module settings (JSON, as fiberhmm-scan --parameters; empty: defaults)
            <textarea className={`${input} font-mono`} rows={3} value={paramsText} placeholder='{"nfr": {"nfr": {"bootstrap": 200}}}' onChange={e => setParamsText(e.target.value)} data-testid="hub-scan-params" /></label>
        </details>
        {plan && planCurrent && <div className="mb-2 space-y-1" data-testid="hub-scan-plan">
          <div className="font-medium">{plan.where}</div>
          {Object.entries(plan.coverage).map(([m, c]) => (
            <div key={m} className="text-ink-secondary" data-testid={`hub-scan-coverage-${m}`}>
              {m}: already computed {c.precomputed + c.cached} of {c.total}{c.precomputed ? ` (${c.precomputed} by an opened scan)` : ''}{c.cached ? ` (${c.cached} by earlier scans here)` : ''} · {c.toCompute} to compute
              {c.reuse && <div className="text-[11px] text-ink-muted" data-testid={`hub-scan-reuse-${m}`}>{c.reuse}</div>}
              {(c.notReused ?? []).map((r, i) => <div key={i} className="text-[11px] text-ink-muted" data-testid={`hub-scan-not-reused-${m}`}>{r}</div>)}
            </div>
          ))}
          {plan.note && <div className="text-amber-700 dark:text-amber-300">{plan.note}</div>}
          <div className="mt-1 font-medium">Command line equivalent</div>
          <div className="flex items-start gap-1">
            <code className="block min-w-0 flex-1 break-all rounded bg-gray-50 px-2 py-1 font-mono text-[11px] dark:bg-white/5" data-testid="hub-scan-cli">{plan.cli.text}</code>
            <button type="button" className="fb-btn" onClick={copy} disabled={!planCurrent} data-testid="hub-scan-cli-copy">{copied ? 'Copied' : 'Copy'}</button>
          </div>
          {plan.cli.datasets && <div className="text-[11px] text-ink-muted">scan_datasets.json: <code className="break-all font-mono">{JSON.stringify(plan.cli.datasets)}</code></div>}
          {plan.cli.parameters && <div className="text-[11px] text-ink-muted">scan_parameters.json: <code className="break-all font-mono">{JSON.stringify(plan.cli.parameters)}</code></div>}
          {plan.cli.notes.map((n, i) => <div key={i} className="text-[11px] text-ink-muted">{n}</div>)}
        </div>}
        {error && <p role="alert" className="mb-2 text-red-700 dark:text-red-300" data-testid="hub-scan-error">{error}</p>}
        {confirmed.failed && <p role="status" className="mb-2 text-amber-700 dark:text-amber-300" data-testid="hub-scan-quality-unconfirmed">
          The server has not confirmed the quality filters ({confirmed.failed}): change them again to retry before scanning.</p>}
        <div className="mt-2 flex justify-end gap-2">
          <button type="button" className="fb-btn" onClick={onClose}>Cancel</button>
          <button type="button" className="fb-btn fb-btn-primary" disabled={busy || !planCurrent || typeof request === 'string'} onClick={() => { void submit(); }} data-testid="hub-scan-submit">
            {busy ? 'Starting…' : !plan || !planCurrent ? 'Scan' : toCompute ? `Scan ${toCompute} unit${toCompute === 1 ? '' : 's'}` : `Use ${unitsTotal} computed unit${unitsTotal === 1 ? '' : 's'}`}
          </button>
        </div>
      </div>
    </div>
  );
}
