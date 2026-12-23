/**
 * One reference contract with the server (services/reference_contract.py, audit 63 e8).
 *
 * A request that reads reference bases for the page's coordinates (a capture FASTA, the sequence track) or saves the
 * page's session names the reference the page shows (`X-FiberBrowser-Reference`: its assembly, its FASTA path when it
 * has no assembly, and the server's sequence token when the page has read it). The server refuses another reference
 * than its active one (409 `reference_mismatch`, naming its own); the page then takes the server's reference, here,
 * and the request fails with the reason. No caller checks the reference on its own: a genome load that failed after
 * the server committed its sequence is caught by the first request that depends on it.
 */
import { useBrowserStore } from '../stores/browserStore';
import { useReferenceNoticeStore } from '../stores/referenceNoticeStore';
import { showLoadedReference } from './referenceNavigation';
import { noteSequence, noteSequenceDigest, referenceKey, sequenceFor } from './regionReference';
export { stampReference } from './regionReference';

export const REFERENCE_HEADER = 'X-FiberBrowser-Reference';

export interface ServerReference {
  assembly: string | null;
  fasta: string | null;
  sequence: string | null;
  sequence_digest?: string | null;
}

const shownKey = referenceKey;
const pageKey = () => {
  const s = useBrowserStore.getState();
  return shownKey(s.currentGenome ?? null, s.fastaPath ?? null);
};

/** The server said what it has (status, an adoption): its sequence token & durable digest, when that is the reference the page shows. */
export function noteServerReference(ref: ServerReference | null | undefined, sequenceDigest?: string | null): void {
  if (!ref) return;
  const key = shownKey(ref.assembly, ref.fasta);
  if (key === pageKey()) {
    noteSequence(key, ref.sequence ?? null);
    const digest = sequenceDigest !== undefined ? sequenceDigest : (ref.sequence_digest ?? null);
    if (digest !== undefined) noteSequenceDigest(key, digest);
  }
}

/** The reference the page shows (assembly; its FASTA path when it has no assembly). */
export function pageReference(): { assembly: string | null; fasta: string | null } {
  const s = useBrowserStore.getState();
  const assembly = s.currentGenome ?? null;
  return { assembly, fasta: assembly ? null : (s.fastaPath ?? null) };
}

/** Snapshot of the page's current reference claim including its confirmed sequence token. */
export function currentReferenceClaim(): ServerReference {
  const named = pageReference();
  const token = sequenceFor(named.assembly, named.fasta);
  return {
    assembly: named.assembly ?? null,
    fasta: named.assembly ? null : (named.fasta ?? null),
    sequence: token ?? null,
  };
}

/** The header naming a reference: the page's, or `claim` (the reference stored coordinates were made on). The
 * server's sequence token goes with it only when it is the page's reference. Percent-encoded JSON (a header carries
 * Latin-1 only; a FASTA path may not be). */
export function referenceHeaders(claim?: { assembly: string | null; fasta: string | null; sequence?: string | null } | null): Record<string, string> {
  const named = claim ?? pageReference();
  // A claim carries its own token (the one noted when its coordinates were made), never the page's now (audit 63 e9:
  // another FASTA under the same assembly name).
  const token = claim ? (claim.sequence ?? null) : sequenceFor(named.assembly, named.fasta);
  return {
    [REFERENCE_HEADER]: encodeURIComponent(JSON.stringify({
      assembly: named.assembly ?? null,
      fasta: named.assembly ? null : (named.fasta ?? null),
      sequence: token,
    })),
  };
}

/** The server's reference when `error` is its reference refusal, else null. */
export function referenceMismatchOf(error: unknown): { reference: ServerReference; message: string } | null {
  const e = error as { status?: number; detail?: unknown } | null;
  if (!e || e.status !== 409) return null;
  let detail = e.detail as unknown;
  if (typeof detail === 'string') {
    try { detail = JSON.parse(detail); } catch { return null; }
  }
  const d = detail as { code?: string; message?: string; reference?: ServerReference } | null;
  if (!d || d.code !== 'reference_mismatch' || !d.reference) return null;
  return { reference: d.reference, message: d.message || 'Refused: the server has another reference loaded.' };
}

/** The page takes the server's reference (its assembly or FASTA) and says so. */
export async function adoptServerReference(ref: ServerReference): Promise<void> {
  const store = useBrowserStore.getState();
  store.setHasFasta(Boolean(ref.fasta));
  store.setFastaPath(ref.assembly ? null : ref.fasta);
  store.setCurrentGenome(ref.assembly);
  noteServerReference(ref);
  useReferenceNoticeStore.getState().setNotice(
    `The server has ${ref.assembly ?? ref.fasta ?? 'no reference'} loaded: the page now shows it.`);
  await showLoadedReference();
}

/** Run a reference-dependent request; a refusal makes the page take the server's reference and fails with why. */
export async function underReference<T>(request: () => Promise<T>): Promise<T> {
  try {
    return await request();
  } catch (error) {
    const refused = referenceMismatchOf(error);
    if (!refused) throw error;
    await adoptServerReference(refused.reference);
    throw Object.assign(new Error(refused.message), { status: 409, referenceMismatch: true });
  }
}
