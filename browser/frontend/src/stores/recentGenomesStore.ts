/**
 * Pinned and recent genomes, as the server keeps them (api/recentGenomes.ts), and loading one in one step.
 */
import { create } from 'zustand';
import {
  clearRecentGenomes, getRecentGenomes, openRecentGenome, pinRecentGenome, removeRecentGenome, reorderPinnedGenomes,
  type RecentGenome, type RecentGenomesListing,
} from '../api/recentGenomes';
import { useBrowserStore } from './browserStore';
import { useGenomeCheckStore } from './genomeCheckStore';
import { markReferenceChosen, useReferenceNoticeStore } from './referenceNoticeStore';
import { showLoadedReference } from '../utils/referenceNavigation';
import { autoSaveNow } from '../hooks/useAutoSave';
import { pageReference } from '../utils/referenceContract';

interface RecentGenomesStore {
  pinned: RecentGenome[];
  recent: RecentGenome[];
  max: number;
  loaded: boolean;
  /** The key being opened. */
  opening: string | null;
  error: string | null;
  /** The genome opened without its genes (declined, cancelled or failed annotation): said plainly, with Load genes. */
  /** `reference`: the reference the page showed when the notice was made; another one clears it (audit 63 e8). */
  genesNotice: { key: string; genome: string; reason: string; reference?: string } | null;
  /** Load the genes the notice names (the user's click confirms a large download). */
  loadGenes: () => Promise<void>;
  refresh: () => Promise<void>;
  open: (key: string) => Promise<{ success: boolean; error?: string }>;
  remove: (key: string) => Promise<void>;
  clear: () => Promise<void>;
  setPinned: (key: string, pinned: boolean) => Promise<void>;
  reorder: (keys: string[]) => Promise<void>;
}

/** What an entry is called: its genome's name, the assembly its index names, else its file. */
export function recentGenomeLabel(e: Pick<RecentGenome, 'name' | 'genome_id' | 'assembly' | 'fasta_name' | 'key'>): string {
  return e.name || e.genome_id || e.assembly || e.fasta_name || e.key;
}

let openSeq = 0;
const shownReference = () => JSON.stringify(pageReference());
export const useRecentGenomesStore = create<RecentGenomesStore>((set, get) => {
  const apply = (l: RecentGenomesListing) => set({ pinned: l.pinned ?? [], recent: l.recent ?? [], max: l.max ?? 8, loaded: true });
  // A change clears the last error; a refresh keeps it (an open that failed says why until the next action).
  const run = async (action: () => Promise<RecentGenomesListing>, clearError = true) => {
    try { apply(await action()); if (clearError) set({ error: null }); } catch (e) { set({ error: e instanceof Error ? e.message : String(e) }); }
  };
  return {
    pinned: [], recent: [], max: 8, loaded: false, opening: null, error: null, genesNotice: null,
    loadGenes: async () => {
      const notice = get().genesNotice;
      if (!notice) return;
      // Only for the genome the page still shows: never back to one the user has since left.
      if (notice.reference !== undefined && notice.reference !== shownReference()) {
        set({ genesNotice: null });
        return;
      }
      await openNow(notice.key, true);
    },
    refresh: () => run(getRecentGenomes, false),
    remove: key => run(() => removeRecentGenome(key)),
    clear: () => run(clearRecentGenomes),
    setPinned: (key, pinned) => run(() => pinRecentGenome(key, pinned)),
    reorder: keys => run(() => reorderPinnedGenomes(keys)),
    open: key => openNow(key),
  };

  async function openNow(key: string, confirmLarge = false): Promise<{ success: boolean; error?: string }> {
      const mine = ++openSeq;
      set({ opening: key, error: null, genesNotice: null });
      try {
        const res = confirmLarge ? await openRecentGenome(key, { confirmLarge }) : await openRecentGenome(key);
        if (!res.success) {
          const error = res.missing ? 'File not found' : (res.error || res.fasta_error || 'Could not load it');
          // A failure after the server committed the new sequence (its annotation cancelled or failed): the browser
          // takes that genome all the same (audit 63 e5). Any other failure: the reference contract refuses the first
          // request that reads the page's reference (utils/referenceContract, audit 63 e8).
          if (res.fasta_loaded && mine === openSeq) {
            const adopted = await adopt(key, res);
            noticeFor(adopted, { key, genome: genomeName(key, res), reason: res.gtf_error || error });
          }
          set({ error });
          return { success: false, error };
        }
        const adopted = mine === openSeq ? await adopt(key, res) : null;      // a newer open's genome is never overwritten
        // Open without its annotation (declined, or it failed): the switch and the missing genes said plainly.
        if (res.gtf_error && adopted) noticeFor(adopted, { key, genome: genomeName(key, res), reason: res.gtf_error });
        setTimeout(() => { void autoSaveNow(); }, 500);
        return { success: true };
      } catch (e) {
        const error = e instanceof Error ? e.message : String(e);
        set({ error });
        return { success: false, error };
      } finally {
        set({ opening: null });
        void get().refresh();
      }
  }

  function genomeName(key: string, res: Awaited<ReturnType<typeof openRecentGenome>>): string {
    const entry = [...get().pinned, ...get().recent].find(e => e.key === key);
    return res.genome_id || (entry ? recentGenomeLabel(entry) : key);
  }

  /** The notice names the genome this open adopted: none when the page has since left it (audit 63 e9). */
  function noticeFor(adopted: string, notice: { key: string; genome: string; reason: string }): void {
    if (adopted === shownReference()) set({ genesNotice: { ...notice, reference: adopted } });
  }

  /** Returns the reference it adopted (shownReference's form). */
  async function adopt(key: string, res: Awaited<ReturnType<typeof openRecentGenome>>): Promise<string> {
        markReferenceChosen();
        const store = useBrowserStore.getState();
        store.setHasFasta(res.fasta_loaded !== false);
        const entry = [...get().pinned, ...get().recent].find(e => e.key === key);
        // A registry genome by id (never a FASTA path); a local FASTA by its path.
        store.setFastaPath(entry?.kind === 'fasta' ? (res.fasta_path ?? entry.fasta ?? null) : null);
        store.setCurrentGenome(res.genome_id ?? null);
        const adopted = shownReference();
        useReferenceNoticeStore.getState().setNotice(null);
        await showLoadedReference();
        void useGenomeCheckStore.getState().refresh();
        return adopted;
  }
});

// The page leaves the genome a notice is about (another genome loaded any way): the notice goes (audit 63 e8).
useBrowserStore.subscribe((state, prev) => {
  if (state.currentGenome === prev.currentGenome && state.fastaPath === prev.fastaPath) return;
  const notice = useRecentGenomesStore.getState().genesNotice;
  if (notice?.reference !== undefined && notice.reference !== shownReference()) {
    useRecentGenomesStore.setState({ genesNotice: null });
  }
});
