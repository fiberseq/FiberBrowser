/**
 * Session migration from the Transcription panel (removed in 3.2 P8) to Find › State rules, where possible.
 *
 * What carries over: the panel's gene (the gene its positions were relative to) becomes a picked-gene anchor at its
 * TSS, and the view's genes otherwise. What does not: the panel's own built-in states and their read filters have no
 * generic equivalent in a rule set; they are counted in `notes` (load your own rule set to label those states).
 */
import { DEFAULT_CONFIG, normalizeConfig, type StateRulesConfig } from './config';

export interface TranscriptionPanelState {
  relativeGene?: { id?: string; name?: string | null } | null;
  relativeTSS?: number | null;
  transcriptionStateFilters?: Record<string, unknown> | null;
  /** Whether the Transcription panel was open in the session. */
  panelOpen?: boolean;
}

export interface MigratedStateRules { config: StateRulesConfig; open: boolean; notes: string[] }

const active = (v: unknown) => v === true || (typeof v === 'number' && Number.isFinite(v));

export function migrateTranscriptionPanel(old: TranscriptionPanelState | null | undefined, current?: Partial<StateRulesConfig>): MigratedStateRules {
  const base = normalizeConfig({ ...DEFAULT_CONFIG, ...(current ?? {}) });
  const notes: string[] = [];
  if (!old) return { config: base, open: false, notes };
  const gene = (old.relativeGene?.name || old.relativeGene?.id || '').trim();
  const config: StateRulesConfig = gene
    ? { ...base, anchorMode: 'picked', kinds: ['tss'], pickedGenes: [...new Set([...base.pickedGenes, gene])] }
    : { ...base };
  if (gene) notes.push(`Anchors: ${gene} TSS (the Transcription panel's gene).`);
  const filters = Object.entries(old.transcriptionStateFilters ?? {}).filter(([k, v]) => !k.endsWith('_max') && active(v)).length;
  if (filters) notes.push(`${filters} Transcription state filter${filters === 1 ? ' was' : 's were'} not carried over: load your rule set and filter on its state layers.`);
  return { config, open: Boolean(old.panelOpen || gene), notes };
}
