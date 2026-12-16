/**
 * Drift guard (Codex round 1): a panel's cluster order means nothing without the fit its numbers come from. Every key
 * list in the app that names 'clusterOrder' (state moved with a panel, saved in sessions, history, autosave, graph
 * runs, plugin session keys) also names 'clusterLabelSpace', or the shared cluster order loses a panel's fit there.
 */
import { readFileSync, readdirSync, statSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const SRC = path.resolve(__dirname, '../..');
const files = (dir: string): string[] => readdirSync(dir).flatMap(f => {
  const p = path.join(dir, f);
  if (statSync(p).isDirectory()) return f === '__tests__' || f === '__fixtures__' || f === 'node_modules' ? [] : files(p);
  return /\.(ts|tsx)$/.test(f) && !/\.test\.tsx?$/.test(f) ? [p] : [];
});

/** Array literals of string keys containing 'clusterOrder' (type unions like Pick<…, 'a' | 'b'> are not lists). */
function keyLists(text: string, key = 'clusterOrder'): string[] {
  const out: string[] = [];
  let at = text.indexOf(`'${key}'`);
  while (at >= 0) {
    const open = text.lastIndexOf('[', at);
    const close = text.indexOf(']', at);
    const body = open >= 0 && close > at ? text.slice(open + 1, close) : '';
    // Only plain lists: quoted names, commas, whitespace and line comments.
    const plain = body.replace(/\/\/[^\n]*/g, '').replace(/'[A-Za-z]+'/g, '').replace(/[\s,]/g, '') === '';
    if (plain && at - open < 2000) out.push(body);
    at = text.indexOf(`'${key}'`, at + 1);
  }
  return out;
}

describe('cluster label spaces travel with cluster orders', () => {
  it('every key list naming clusterOrder names clusterLabelSpace', () => {
    const missing: string[] = [];
    let lists = 0;
    for (const file of files(SRC)) {
      for (const list of keyLists(readFileSync(file, 'utf8'))) {
        lists += 1;
        if (!list.includes("'clusterLabelSpace'")) missing.push(`${path.relative(SRC, file)}: [${list.trim().slice(0, 80)}…]`);
      }
    }
    expect(lists).toBeGreaterThanOrEqual(6);
    expect(missing).toEqual([]);
  });

  it('Codex round 2 #4: every key list naming clusterCentroids names the model\'s fit and features', () => {
    const missing: string[] = [];
    let lists = 0;
    for (const file of files(SRC)) {
      for (const list of keyLists(readFileSync(file, 'utf8'), 'clusterCentroids')) {
        lists += 1;
        if (!list.includes("'clusterModelLabelSpace'") || !list.includes("'clusterModelSignature'")) {
          missing.push(`${path.relative(SRC, file)}: [${list.trim().slice(0, 80)}…]`);
        }
      }
    }
    expect(lists).toBeGreaterThanOrEqual(3);
    expect(missing).toEqual([]);
  });
});
