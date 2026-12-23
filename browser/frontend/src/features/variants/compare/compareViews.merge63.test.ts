/** Merge audit 63 Codex 321 r2 #7 (browser half): with Spanning reads only, Compare's body (and so its key) carries
 *  each compared dataset's displayed view; Spanning off, none (a pan changes no comparison). */
import { afterEach, expect, it } from 'vitest';
import { useBrowserStore } from '../../../stores/browserStore';
import { compareViews, variantQuantBody } from './compareModel';

const initial = useBrowserStore.getState();
afterEach(() => useBrowserStore.setState(initial, true));

const POLICY = { includePutative: true, includeConflicting: false, includeAmbiguous: false, includeDuplicates: false, includeQcFail: false };

it('views follow Spanning reads only and the displayed view, into the body', () => {
  useBrowserStore.setState({ spanningOnly: false, chrom: 'chrSV', start: 1000, end: 21000 } as never);
  expect(compareViews(useBrowserStore.getState(), ['ds1'], 'chrSV')).toBeNull();
  useBrowserStore.setState({ spanningOnly: true } as never);
  const views = compareViews(useBrowserStore.getState(), ['ds1'], 'chrSV')!;
  expect(views).toEqual({ ds1: [1000, 21000] });
  expect(compareViews(useBrowserStore.getState(), ['ds1'], 'chrOther')).toEqual({});
  const ref = { kind: 'sv' as const, chrom: 'chrSV', dataset_id: 'ds1', id: 'I:14000:400', sv: { t: 'I' as const, ref: 14000, len: 400 } };
  const body = variantQuantBody({ ref, datasets: [{ dataset_id: 'ds1' }], comparison: 'carriers', options: {}, measures: [], policy: POLICY, views });
  expect(body.views).toEqual({ ds1: [1000, 21000] });
  useBrowserStore.setState({ start: 0, end: 40000 } as never);
  expect(compareViews(useBrowserStore.getState(), ['ds1'], 'chrSV')).toEqual({ ds1: [0, 40000] });
});
