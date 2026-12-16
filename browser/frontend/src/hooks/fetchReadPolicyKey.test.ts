/** Codex r4 H5: a read fetch is stamped with the policy the server answered it under; while the shown quality rules
 *  are not the confirmed ones, or the server's settings changed after sending, the stamp is unknown; a pool published
 *  without a stamp stays unknown. */
import { afterEach, expect, it } from 'vitest';
import { fetchReadPolicy, resolveFetchPolicy, useConfirmedQualityFilters } from './useQualityFilterSync';
import { useBrowserStore } from '../stores/browserStore';
import { getProfileReadPool, setProfileReadPool, clearProfileReadPool } from '../utils/profileReadPool';
import { readPolicyKeyOf } from '../utils/readPolicyKey';

const original = useBrowserStore.getState().activeColormap;
afterEach(() => {
  useBrowserStore.setState({ activeColormap: original });
  useConfirmedQualityFilters.setState({ key: null, revision: 0, pending: 0, failed: null });
  clearProfileReadPool('t');
});
const rule = (minValue: number) => ({ layer: 'nuc', qualityName: 'nq', minValue, enabled: true });
const backend = (minValue: number) => JSON.stringify([{ layer: 'nuc', quality_name: 'nq', min_value: minValue }]);

it('no rules: known at once; rules: known once confirmed and unchanged since sending', () => {
  useBrowserStore.setState({ activeColormap: { ...original, qualityFilters: [] } });
  expect(resolveFetchPolicy(fetchReadPolicy())).toBe(readPolicyKeyOf(useBrowserStore.getState()));
  useBrowserStore.setState({ activeColormap: { ...original, qualityFilters: [rule(50)] as never } });
  const sent = fetchReadPolicy();
  expect(resolveFetchPolicy(sent)).toBeUndefined();                     // nothing confirmed
  useConfirmedQualityFilters.setState({ key: backend(50), pending: 0 });  // confirmed, server unchanged
  expect(resolveFetchPolicy(sent)).toBe(sent.key);
});

it('a threshold edit whose write is slow or failed leaves the earlier fetch unknown under the new view', () => {
  useBrowserStore.setState({ activeColormap: { ...original, qualityFilters: [rule(50)] as never } });
  useConfirmedQualityFilters.setState({ key: backend(50) });
  const sent = fetchReadPolicy();
  useBrowserStore.setState({ activeColormap: { ...original, qualityFilters: [rule(190)] as never } });
  useConfirmedQualityFilters.setState({ pending: 1 });
  expect(resolveFetchPolicy(sent)).toBeUndefined();
  useConfirmedQualityFilters.setState({ pending: 0, failed: 'HTTP 500' });
  expect(resolveFetchPolicy(sent)).toBeUndefined();
  useConfirmedQualityFilters.setState({ failed: null, key: backend(190), revision: 1 });
  expect(resolveFetchPolicy(sent)).toBeUndefined();                     // the server changed after sending
});

it('a pool published without a stamp is not given the current policy', () => {
  setProfileReadPool('t', { reads: [], chrom: 'c', start: 0, end: 10, resolution: 500 });
  expect(getProfileReadPool('t')?.policy).toBeUndefined();
});
