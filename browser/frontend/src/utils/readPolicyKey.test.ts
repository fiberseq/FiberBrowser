import { describe, expect, it } from 'vitest';
import { readPolicyKeyOf } from './readPolicyKey';

const base = { minFootprints: 5, minFpQuality: 0, spanningOnly: false, showDuplicateReads: false, showQcFailReads: false,
  signalFilters: { hideBackground: false, excludeUnscored: false, requireDetectable: false, requireStructure: false },
  datasets: [{ signal_tags: true }], activeColormap: { qualityFilters: [] as { layer?: string; qualityName?: string; minValue?: number }[] } };

describe('readPolicyKeyOf', () => {
  it('changes when any one filter changes', () => {
    const k = readPolicyKeyOf(base);
    const variants = [
      { ...base, minFootprints: 0 }, { ...base, minFootprints: -1 }, { ...base, minFpQuality: 200 },
      { ...base, spanningOnly: true }, { ...base, showDuplicateReads: true }, { ...base, showQcFailReads: true },
      { ...base, signalFilters: { ...base.signalFilters, hideBackground: true } },
      { ...base, activeColormap: { qualityFilters: [{ layer: 'nuc', qualityName: 'nq', minValue: 50 }] } },
    ];
    const keys = variants.map(readPolicyKeyOf);
    for (const v of keys) expect(v).not.toBe(k);
    expect(new Set(keys).size).toBe(keys.length);
    expect(readPolicyKeyOf({ ...base })).toBe(k);
  });
});

describe('Hide terminal gaps / Max gap is a read filter (audit 63 B-3)', () => {
  it('keys only off its default, and every request carries it there', async () => {
    const { maxTerminalGapOf, DEFAULT_MAX_TERMINAL_GAP } = await import('./readPolicyKey');
    const k = readPolicyKeyOf(base);
    expect(readPolicyKeyOf({ ...base, hideTerminalGaps: true, terminalGapThreshold: DEFAULT_MAX_TERMINAL_GAP })).toBe(k);
    const tight = readPolicyKeyOf({ ...base, hideTerminalGaps: true, terminalGapThreshold: 200 });
    const off = readPolicyKeyOf({ ...base, hideTerminalGaps: false, terminalGapThreshold: 200 });
    expect(new Set([k, tight, off]).size).toBe(3);
    expect(maxTerminalGapOf({ hideTerminalGaps: false, terminalGapThreshold: 200 })).toBe(0);
    expect(maxTerminalGapOf({})).toBe(DEFAULT_MAX_TERMINAL_GAP);

    const { useBrowserStore } = await import('../stores/browserStore');
    const { signalFilterParams } = await import('./signalFilters');
    const { analysisSettingsKey } = await import('../hooks/useAnalysisSettingsKey');
    const before = useBrowserStore.getState();
    try {
      expect(signalFilterParams(new URLSearchParams()).get('max_terminal_gap')).toBeNull();
      useBrowserStore.setState({ hideTerminalGaps: true, terminalGapThreshold: 200 });
      expect(signalFilterParams(new URLSearchParams()).get('max_terminal_gap')).toBe('200');
      useBrowserStore.setState({ hideTerminalGaps: false });
      expect(signalFilterParams(new URLSearchParams()).get('max_terminal_gap')).toBe('0');
    } finally {
      useBrowserStore.setState({ hideTerminalGaps: before.hideTerminalGaps, terminalGapThreshold: before.terminalGapThreshold });
    }
    const a = analysisSettingsKey(0, true, 90, [], 5, {});
    expect(analysisSettingsKey(0, true, 90, [], 5, { maxTerminalGap: DEFAULT_MAX_TERMINAL_GAP })).toBe(a);
    expect(analysisSettingsKey(0, true, 90, [], 5, { maxTerminalGap: 200 })).not.toBe(a);
  });
});
