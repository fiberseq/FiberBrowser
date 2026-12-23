/**
 * Inspect's data for the focused variant (3.2.1, V4): its pooled Find row (`POST /api/variants/find` around it: the
 * "seen as" aliases and whether a graph package covers it) and each alias's carriers (`POST /api/variants/carriers`,
 * with the shared evidence policy). On a public server, in a tour tab or for a remote viewer, no graph or lift
 * request is made (those sources are the host's).
 */
import { useWorkspaceSettingsKey } from '../workspaceSettingsKey';
import { useEffect, useMemo, useState } from 'react';
import { fetchJson } from '../../../api/sharedFetch';
import { useBrowserStore } from '../../../stores/browserStore';
import { readPolicyUrl } from '../../../utils/readPolicyParams';
import { signalFilterUrl } from '../../../utils/signalFilters';
import { isPublicMode } from '../../../utils/publicMode';
import { isPublicServerPage } from '../../../utils/publicServerFlag';
import { isSandboxPage } from '../../../utils/sandbox';
import { datasetPanelView } from '../../../utils/panelScope';
import type { CarriersResponse, EvidencePolicy, FindResponse, FindRow } from '../variantIdentity';
import { variantsPanelState, type VariantRef } from '../variantsState';
import { poolDatasets } from '../findModel';
import { variantGenome } from '../genotypeActions';
import { getDifferences } from '../../liveLift/api';
import { carrierRequests, describeFocus, INSPECT_DEFAULTS, resolveFindRow, type CarrierRequest } from './inspectModel';
import { cohortReadIds, strandsByDataset, variantScanTarget } from '../scanTarget';
import { hiddenReadsByDataset } from '../../hub/selectionParity';
import { useReadCohortRevision } from '../genotypeActions';

/** Each dataset's displayed reads on ``chrom`` (its panel's subset; [] an empty one) and its hidden reads: what
 *  Inspect's Find and carrier requests read (Codex audit 63 G4 #5). */
export function inspectCohort(datasets: readonly string[], chrom: string): { readIds: Record<string, string[]>; hidden: Record<string, string[]> } {
  const s = useBrowserStore.getState();
  // (any chromosome's Keep only, G7 #5; a selected split panel's reads: as Find, cohortReadIds)
  return { readIds: cohortReadIds(s, datasets), hidden: hiddenReadsByDataset(s) };
}

/** Every dataset the browser holds (a graph alias's reads may be any of them). */
const datasetIdsNow = (): string[] => useBrowserStore.getState().datasets.map(d => d.id);

/** Graph packages and live-lift maps are the host's: never asked for on a public page, in a tour tab or remotely. */
export function hostSourcesAllowed(): boolean {
  return !(isPublicServerPage() || isSandboxPage() || isPublicMode());
}

const post = (url: string, body: unknown, signal: AbortSignal) => fetchJson<unknown>(signalFilterUrl(readPolicyUrl(url)), {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal,
});

export interface InspectData {
  loading: boolean;
  row: FindRow | null;
  /** Find rows that match the focus about as well as each other (none taken: the card says so). */
  ambiguous: FindRow[];
  find: FindResponse | null;
  findError: string | null;
  carriers: Array<{ request: CarrierRequest; response?: CarriersResponse; error?: string }>;
}

const EMPTY: InspectData = { loading: false, row: null, ambiguous: [], find: null, findError: null, carriers: [] };

/** The displayed view a carrier request judges Spanning reads only on: native and lifted carriers read it (each
 *  dataset's view is in useInspectData's datasetsKey; merge audit 63 Codex 321 r2 #5); a graph alias has none. */
export function carrierView(source: string | undefined, view: [number, number] | null): [number, number] | null {
  return source === 'native' || source === 'lifted' ? view : null;
}

/** `graph`: count the graph alias's carriers too (off with previews off: Graph is a Preview view). */
export function useInspectData(focus: VariantRef | undefined, policy: EvidencePolicy, enabled = true, graph = true): InspectData {
  const [data, setData] = useState<InspectData>(EMPTY);
  // (with its shape, pooled hit and aliases: a richer replacement or revised hit of the same id is another request, G3 #15)
  const key = useMemo(() => (focus ? JSON.stringify([focus.kind, focus.id, focus.datasetId, focus.chrom, focus.start, focus.end, focus.variantKey,
    focus.svShape ?? null, focus.pooledHit ?? null, focus.aliases ?? null]) : ''), [focus]);
  // The SV clip-conflict options (View › SVs: Advanced): native carriers and the find around the focus classify by them,
  // as the SV row and the lens do. (`policy` is the effective one: VariantsPanel's useEffectiveEvidencePolicy.)
  const conflictOptions = useBrowserStore(s => s.svConflictOptions);
  // The read filters the requests carry (3.1.3): a change asks again.
  const filtersKey = useBrowserStore(() => signalFilterUrl(readPolicyUrl('/api/variants/carriers')));
  // (and the panel's SNP filters: Inspect's Find lookup names the scan by them, Codex m2 #5)
  const paramsKey = useBrowserStore(s => JSON.stringify(s.panels.find(p => p.contentType === 'variants')?.variants?.params ?? null));
  // (and the workspace read settings as the server confirmed them: another window can change them, 3.1.5)
  const workspaceKey = useWorkspaceSettingsKey();
  const policyKey = JSON.stringify([policy, conflictOptions, filtersKey, paramsKey, workspaceKey]);
  // The effective pool (Find's on the focus's reference) and each dataset's panel view: what the requests read.
  const datasetsKey = useBrowserStore(s => JSON.stringify([s.datasets.map(d => d.id), focus ? variantGenome(focus.datasetId) : null,
    focus ? poolDatasets(s.panels, s.datasets, d => d.id, variantGenome(focus.datasetId)).map(d => d.id) : [],
    strandsByDataset(s, s.datasets.map(d => d.id)),
    s.datasets.map(d => { const v = datasetPanelView(s, d.id); return [v.chrom, Math.floor(v.start), Math.ceil(v.end)]; }),
    // (a lift source replaced under the same dataset id is another dataset, G4 #5)
    s.datasets.map(d => (d as { live_lift?: { key?: string } }).live_lift?.key ?? null)]));
  // (the displayed cohort and Hide read: the requests read them, G4 #5)
  const cohortRev = useReadCohortRevision();
  useEffect(() => {
    if (!focus || !enabled || !focus.chrom || (focus.kind as string) === 'var-snp') { setData(EMPTY); return; }
    const controller = new AbortController();
    const f = describeFocus(focus);
    // A dataset's displayed view when it shows the focus (its panel on this chromosome, over the focus), else null.
    const displayedView = (ds: string): [number, number] | null => {
      const v = datasetPanelView(useBrowserStore.getState(), ds);
      return v.chrom === f.chrom && v.start <= f.start && v.end >= Math.max(f.start + 1, f.end) ? [Math.floor(v.start), Math.ceil(v.end)] : null;
    };
    const allowed = hostSourcesAllowed();
    setData(d => ({ ...EMPTY, loading: true, carriers: d.carriers.length && key === lastKey ? d.carriers : [] }));
    lastKey = key;
    const run = async () => {
      let find: FindResponse | null = null, findError: string | null = null;
      try {
        // The panel's SNP filters with the reads the view shows (Find's own snp_params): the cached scan Find made
        // under Show duplicates / QC-fail is the one looked up (audit 63 Codex m2 #5).
        const snpParams = { ...(variantsPanelState()?.params ?? {}), include_duplicates: Boolean(policy.includeDuplicates),
          include_qcfail: Boolean(policy.includeQcFail) };
        // Find's pool on the focus's reference (its dataset's panel's own genome, else the main one): never another
        // assembly's datasets at these coordinates (Codex audit 63 D-14).
        const bs = useBrowserStore.getState();
        const genome = variantGenome(focus.datasetId);
        const pooled = poolDatasets(bs.panels, bs.datasets, d => d.id, genome).map(d => d.id);
        const cohort = inspectCohort(pooled, f.chrom);
        const strands = strandsByDataset(bs, pooled);
        const url = genome ? `/api/variants/find?panel_genome=${encodeURIComponent(genome)}` : '/api/variants/find';
        find = await post(url, { chrom: f.chrom, start: Math.max(0, f.start - INSPECT_DEFAULTS.findPad),
          end: Math.max(f.start, f.end) + INSPECT_DEFAULTS.findPad + 1, policy, max_counts: 0, snp_params: snpParams,
          // (the padded lookup is a search window: each dataset's displayed view, where it shows the focus, is what
          // Spanning reads only is judged on; none, never judged; Codex audit 63 G5 #14)
          views: Object.fromEntries(pooled.map(id => [id, displayedView(id)])),
          // (an empty pool stays empty: never every loaded dataset, G4 #6)
          datasets: pooled, ...(Object.keys(cohort.readIds).length ? { read_ids: cohort.readIds } : {}),
          // (and each dataset's reads hidden with Hide read and DAF strand: G6 #1; 3.2.1 filter parity)
          ...(Object.keys(cohort.hidden).length ? { hidden_reads: cohort.hidden } : {}),
          ...(Object.keys(strands).length ? { strands } : {}),
          ...(conflictOptions ? { conflict_options: conflictOptions } : {}) }, controller.signal) as FindResponse;
      } catch (e) {
        if (controller.signal.aborted) return;
        findError = String((e as Error)?.message ?? e).replace(/^API error \d+: /, '');
      }
      const { row, ambiguous } = find ? resolveFindRow(find.rows, focus) : { row: null, ambiguous: [] };
      const viewOf = (ds: string | null) => (ds ? displayedView(ds) : null);
      const window = (datasetId: string, ref: number, end: number): [number, number] => {
        const v = datasetPanelView(useBrowserStore.getState(), datasetId);
        if (v.chrom === f.chrom && v.start <= ref && v.end >= end) return [Math.floor(v.start), Math.ceil(v.end)];
        return [Math.max(0, ref - INSPECT_DEFAULTS.nativeWindow), end + INSPECT_DEFAULTS.nativeWindow];
      };
      const requests = carrierRequests(row, focus, { window, graphAllowed: allowed && graph, liftedAllowed: allowed });
      setData({ loading: true, row, ambiguous, find, findError, carriers: requests.map(request => ({ request })) });
      // A lift difference's own boundary (by its id), from the lifted dataset's differences around the row.
      await Promise.all(requests.filter(r => r.source === 'lifted' && r.body.item_id).map(async r => {
        const ds = useBrowserStore.getState().datasets.find(d => d.id === r.datasetId);
        try {
          const res = await getDifferences({ datasetId: String(r.datasetId), liftKey: ds?.live_lift?.key ?? '', chrom: String(r.body.chrom),
            start: Math.max(0, Number(r.body.pos) - INSPECT_DEFAULTS.findPad), end: Number(r.body.end) + INSPECT_DEFAULTS.findPad, minBp: 0 }, controller.signal);
          const item = res.items.find(d => d.id === r.body.item_id || d.aliases?.includes(String(r.body.item_id)));
          if (item) r.body = { ...r.body, pos: item.t_start, end: item.t_end };
        } catch { /* the row's position stands */ }
      }));
      if (controller.signal.aborted) return;
      const results = await Promise.all(requests.map(async request => {
        try {
          // (on the dataset's own reference, as the Find request above, G3 #14)
          const g = variantGenome(request.datasetId == null ? null : String(request.datasetId));
          const ds = request.datasetId == null ? null : String(request.datasetId);
          const own = ds ? inspectCohort([ds], f.chrom) : null;
          // (a graph alias has no one dataset: every dataset's displayed reads as per-dataset maps, G7 #7)
          const every = request.source === 'graph' ? inspectCohort(datasetIdsNow(), f.chrom) : null;
          const scope = ds && own ? { ...(own.readIds[ds] ? { read_ids: own.readIds[ds] } : {}),
            ...(own.hidden[ds]?.length ? { hidden_read_ids: own.hidden[ds] } : {}) }
            : every ? { ...(Object.keys(every.readIds).length ? { read_ids: every.readIds } : {}),
              ...(Object.values(every.hidden).some(v => v.length) ? { hidden_reads: Object.fromEntries(Object.entries(every.hidden).filter(([, v]) => v.length)) } : {}) } : {};
          const shown = carrierView(request.source, viewOf(ds));
          const strand = request.source === 'native' && ds ? strandsByDataset(useBrowserStore.getState(), [ds])[ds] : undefined;
          const response = await post(g ? `/api/variants/carriers?panel_genome=${encodeURIComponent(g)}` : '/api/variants/carriers', { ...request.body, ...scope, ...(shown ? { view: shown } : {}), policy, include_reads: request.source !== 'native',
            ...(strand ? { strand } : {}),
            ...(request.source === 'native' && conflictOptions ? { conflict_options: conflictOptions } : {}) }, controller.signal) as CarriersResponse;
          return { request, response };
        } catch (e) {
          return { request, error: String((e as Error)?.message ?? e).replace(/^API error \d+: /, '') };
        }
      }));
      if (!controller.signal.aborted) setData({ loading: false, row, ambiguous, find, findError, carriers: results });
    };
    void run();
    return () => controller.abort();
    // (key, policyKey and datasetsKey are what the request is made of.)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, policyKey, datasetsKey, cohortRev, enabled, graph]);
  return data;
}

let lastKey = '';
