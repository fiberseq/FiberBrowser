/**
 * The reference stored coordinates were made on (capture regions; audit 63 e9). No store import: the store's slices
 * use it (utils/referenceContract sends it to the server).
 */

export const referenceKey = (assembly: string | null, fasta: string | null) =>
  JSON.stringify([assembly ?? null, assembly ? null : (fasta ?? null)]);

/** The server's sequence token and content digest for the reference the page shows (utils/referenceContract notes them). */
let noted: { key: string; token: string | null } | null = null;
let notedDigest: { key: string; digest: string | null } | null = null;
export function noteSequence(key: string, token: string | null): void { noted = { key, token }; }
export function noteSequenceDigest(key: string, digest: string | null): void { notedDigest = { key, digest }; }
/** The noted token when it is for this reference, else null. */
export function sequenceFor(assembly: string | null, fasta: string | null): string | null {
  return noted && noted.key === referenceKey(assembly, fasta) ? noted.token : null;
}
/** The noted durable FASTA content+index SHA-256 digest when it is for this reference, else null (R15-H07). */
export function sequenceDigestFor(assembly: string | null, fasta: string | null): string | null {
  return notedDigest && notedDigest.key === referenceKey(assembly, fasta) ? notedDigest.digest : null;
}

/** Coordinates made under `ref`: each one without a reference of its own takes it (with the server's sequence token
 * for it when the page has one: the FASTA itself, not only its assembly name). */
export function stampReference<T extends { reference?: { assembly: string | null; fasta: string | null; sequence?: string | null } }>(
  items: T[], ref: { assembly?: string | null; fasta?: string | null; sequence?: string | null } | null | undefined,
): T[] {
  if (!ref || (!ref.assembly && !ref.fasta)) return items;
  const stamp = { assembly: ref.assembly ?? null, fasta: ref.assembly ? null : (ref.fasta ?? null),
    ...(ref.sequence ? { sequence: ref.sequence } : {}) };
  return items.map((item) => (item && !item.reference ? { ...item, reference: stamp } : item));
}

