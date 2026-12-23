/**
 * Anchors for state rules: TSSs and TESs of genes (the loaded annotation, or a TSS/TES table), BED sites and picked
 * genes. Mirrored by browser/services/state_rules.py (normalize_anchor, anchors_from_genes, parse_anchor_table).
 *
 * Genes are 0-based half-open. TSS = the gene's first base on its strand (start on '+', end - 1 on '-'; the same as
 * utils/coordinates.ts geneTss). TES = the gene's last base on its strand (end - 1 on '+', start on '-'): the gene
 * end as annotated (the longest span the annotation gives for that gene id), not a polyadenylation call.
 */
import { geneTss } from '../../utils/coordinates';
import type { StateAnchor } from './engine';

export type AnchorKind = StateAnchor['kind'];

/** A number from a table cell (NaN for a blank one, as Python's float() refuses it). */
const cellNum = (v: string | undefined): number => (v === undefined || !v.trim() ? NaN : Number(v));

const isObj = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);

export function anchorId(kind: AnchorKind, chrom: string, pos: number, strand: string): string {
  return `${kind}:${chrom}:${pos}:${strand}`;
}

/** An anchor from any JSON (null when it has no chromosome or position). */
export function normalizeAnchor(raw: unknown): StateAnchor | null {
  if (!isObj(raw)) return null;
  const chrom = typeof raw.chrom === 'string' ? raw.chrom.trim() : '';
  const pos = typeof raw.pos === 'number' && Number.isFinite(raw.pos) ? Math.floor(raw.pos) : null;
  if (!chrom || pos === null || pos < 0) return null;
  const kind: AnchorKind = raw.kind === 'tss' || raw.kind === 'tes' ? raw.kind : 'site';
  const strand = raw.strand === '+' || raw.strand === '-' ? raw.strand : '.';
  const id = typeof raw.id === 'string' && raw.id.trim() ? raw.id.trim().slice(0, 120) : anchorId(kind, chrom, pos, strand);
  const label = typeof raw.label === 'string' && raw.label.trim() ? raw.label.trim().slice(0, 80) : id;
  const gene = typeof raw.gene === 'string' && raw.gene.trim() ? raw.gene.trim() : null;
  return { id, kind, chrom, pos, strand, label, gene };
}

export interface GeneLike { id?: string; name?: string | null; chrom: string; start: number; end: number; strand?: string | null }

export const geneTes = (g: { start: number; end: number; strand?: string | null }): number => (g.strand === '-' ? g.start : g.end - 1);

/** TSS and/or TES anchors of genes (one per gene name and kind: the widest span of that name's transcripts). */
export function anchorsFromGenes(genes: GeneLike[], kinds: AnchorKind[] = ['tss']): StateAnchor[] {
  const byName = new Map<string, GeneLike>();
  for (const g of genes) {
    const name = (g.name || g.id || '').trim();
    if (!name || !g.chrom || !(g.end > g.start)) continue;
    const key = `${name}\u0001${g.chrom}\u0001${g.strand === '-' ? '-' : '+'}`;
    const cur = byName.get(key);
    if (!cur) byName.set(key, { ...g, name });
    else byName.set(key, { ...cur, start: Math.min(cur.start, g.start), end: Math.max(cur.end, g.end) });
  }
  const out: StateAnchor[] = [];
  for (const g of byName.values()) {
    const strand = g.strand === '-' ? '-' : '+';
    for (const kind of kinds) {
      if (kind === 'site') continue;
      const pos = kind === 'tss' ? geneTss({ ...g, strand }) : geneTes({ ...g, strand });
      out.push({ id: anchorId(kind, g.chrom, pos, strand), kind, chrom: g.chrom, pos, strand, label: `${g.name} ${kind.toUpperCase()}`, gene: g.name! });
    }
  }
  return out.sort((a, b) => (a.chrom < b.chrom ? -1 : a.chrom > b.chrom ? 1 : 0) || a.pos - b.pos || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
}

/**
 * Anchors from a text table: BED (chrom, start, end, name, score, strand; the site is the interval's centre base, or
 * its strand-aware start with `bedAnchor: 'start'`), or a TSV with a header naming `chrom`, `pos` (or `tss`), `strand`
 * and optionally `name`, `kind` and `tes` (a TES position: a TES anchor is added too).
 */
export function parseAnchorTable(textIn: string, opts: { bedAnchor?: 'centre' | 'start' } = {}): StateAnchor[] {
  const lines = textIn.split(/\r?\n/).map(l => l.trim()).filter(l => l && !l.startsWith('#') && !l.startsWith('track') && !l.startsWith('browser'));
  if (!lines.length) return [];
  const first = lines[0].split('\t').map(c => c.trim().toLowerCase());
  const out: StateAnchor[] = [];
  const add = (a: StateAnchor | null) => { if (a && !out.some(o => o.id === a.id)) out.push(a); };
  if (first.includes('chrom') && (first.includes('pos') || first.includes('tss'))) {
    const col = (n: string) => first.indexOf(n);
    const posCol = col('pos') >= 0 ? col('pos') : col('tss');
    for (const line of lines.slice(1)) {
      const c = line.split('\t');
      const pos = cellNum(c[posCol]);
      const strand = (c[col('strand')] ?? '.').trim();
      const name = col('name') >= 0 ? (c[col('name')] ?? '').trim() : '';
      const kindRaw = col('kind') >= 0 ? (c[col('kind')] ?? '').trim().toLowerCase() : (col('tss') >= 0 ? 'tss' : 'site');
      const chrom = (c[col('chrom')] ?? '').trim();
      const kind = kindRaw === 'tss' || kindRaw === 'tes' ? kindRaw : 'site';
      add(normalizeAnchor({ chrom, pos, strand, kind, label: name ? `${name} ${kind === 'site' ? '' : kind.toUpperCase()}`.trim() : undefined, gene: name || undefined }));
      if (col('tes') >= 0 && c[col('tes')]?.trim()) {
        add(normalizeAnchor({ chrom, pos: cellNum(c[col('tes')]), strand, kind: 'tes', label: name ? `${name} TES` : undefined, gene: name || undefined }));
      }
    }
    return out;
  }
  for (const line of lines) {
    const c = line.split(/\t/);
    if (c.length < 3) continue;
    const start = cellNum(c[1]), end = cellNum(c[2]);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) continue;
    const strand = (c[5] ?? '.').trim();
    const pos = opts.bedAnchor === 'start' ? (strand === '-' ? end - 1 : start) : Math.floor((start + end - 1) / 2);
    const name = (c[3] ?? '').trim();
    add(normalizeAnchor({ chrom: c[0].trim(), pos, strand, kind: 'site', label: name && name !== '.' ? name : undefined }));
  }
  return out;
}
