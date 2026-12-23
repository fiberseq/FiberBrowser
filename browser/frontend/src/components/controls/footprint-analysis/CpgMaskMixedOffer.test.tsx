import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';
import { CpgMaskMixedOffer } from './CpgMaskMixedOffer';
import { cpgMaskMixed, explicitCpgMask } from './dddaCpgMask';

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;

// FiberHMM 3.3.0's own words (fiberhmm.inference.consensus.bam.resolve_ddda_cpg_policy, FiberBrowser's run check).
const FH_MIXED = 'fly: its BAMs (or the caller histories merged into one BAM) were called with and without the DddA CpG '
  + 'mask (fiberhmm-call --no-use-m5c); set --use-m5c or --no-use-m5c (input.use_m5c) explicitly, or load them as separate datasets';
const RUN_MIXED = 'mouse: its BAMs record a different DddA CpG mask (unmethylated-only) than another dataset of this run (off); '
  + 'one run uses one mask. Set --use-m5c or --no-use-m5c (input.use_m5c) explicitly.';

describe('Find classes: a mixed DddA CpG mask history', () => {
  it("recognises FiberHMM's refusal and nothing else", () => {
    expect(cpgMaskMixed(FH_MIXED)).toBe(true);
    expect(cpgMaskMixed(RUN_MIXED)).toBe(true);
    expect(cpgMaskMixed('Select one or more distinct datasets')).toBe(false);
    expect(cpgMaskMixed(undefined)).toBe(false);
  });

  it('sets the mask explicitly: use_m5c on FiberHMM 3.3, mCG scoring off otherwise', () => {
    expect(explicitCpgMask(true, ['use_m5c', 'ddda_m5c_correction'])).toEqual(['use_m5c', 'on']);
    expect(explicitCpgMask(false, ['use_m5c', 'ddda_m5c_correction'])).toEqual(['use_m5c', 'off']);
    expect(explicitCpgMask(false, ['ddda_m5c_correction'])).toEqual(['ddda_m5c_correction', false]);
    expect(explicitCpgMask(true, ['ddda_m5c_correction'])).toBeNull();
  });

  it('offers on and off, and each sets the control and runs again', async () => {
    const box = document.createElement('div'); document.body.appendChild(box);
    const root = createRoot(box);
    const onChoose = vi.fn();
    await act(async () => root.render(<CpgMaskMixedOffer inputNames={['use_m5c', 'ddda_m5c_correction']} busy={false} onChoose={onChoose} />));
    expect(box.textContent).toContain('called with different DddA CpG masks');
    expect(box.textContent).not.toMatch(/error|problem|fail/i);
    await act(async () => (box.querySelector('[data-testid="cpg-mask-mixed-off"]') as HTMLButtonElement).click());
    expect(onChoose).toHaveBeenLastCalledWith('use_m5c', 'off');
    await act(async () => (box.querySelector('[data-testid="cpg-mask-mixed-on"]') as HTMLButtonElement).click());
    expect(onChoose).toHaveBeenLastCalledWith('use_m5c', 'on');
    await act(async () => root.render(<CpgMaskMixedOffer inputNames={[]} busy={false} onChoose={onChoose} />));
    expect(box.querySelector('[data-testid="cpg-mask-mixed-offer"]')).toBeNull();
    act(() => root.unmount()); box.remove();
  });
});
