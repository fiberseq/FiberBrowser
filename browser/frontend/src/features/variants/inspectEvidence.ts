/**
 * Inspect › Evidence's subject until V4 docks the Difference inspector there: the SV a Find row's "Inspect difference"
 * named (with the panel its reads are in), so the Evidence view can open today's Difference inspector on it. This
 * page only (the focus, `variants.focus`, is what sessions keep).
 */
import { create } from 'zustand';
import type { SvClusterInView } from './api';

export interface EvidenceSubject {
  cluster: Pick<SvClusterInView, 'id' | 't' | 'ref' | 'len' | 'end' | 'ref_len' | 'alt_len'>;
  datasetId: string;
  chrom: string;
  panelId?: string;
}

interface EvidenceStore { subject: EvidenceSubject | null; set: (subject: EvidenceSubject | null) => void }

export const useEvidenceSubject = create<EvidenceStore>(set => ({ subject: null, set: subject => set({ subject }) }));
