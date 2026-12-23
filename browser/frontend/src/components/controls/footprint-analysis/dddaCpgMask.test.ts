import { describe, expect, it } from 'vitest';
import { chemistryControlVisible, plainControlSpec, DDDA_CPG_MASK, DDDA_CPG_ON_OFF, DDDA_CPG_SCORING } from './dddaCpgMask';
import type { ParameterControl } from '../../../api/consensusWorkflow';

const spec = (name: string, choices: string[] | null): ParameterControl => ({
  name, label: 'FiberHMM label', help: 'FiberHMM help', type: 'str', default: choices?.[0] ?? true,
  choices, minimum: null, maximum: null, step: null,
} as unknown as ParameterControl);

describe("Find classes' DddA CpG mask controls (FiberHMM's consensus schema)", () => {
  it('are shown only when a DddA dataset is selected; other controls never depend on chemistry', () => {
    for (const name of [DDDA_CPG_MASK, DDDA_CPG_ON_OFF, DDDA_CPG_SCORING]) {
      expect(chemistryControlVisible('input', name, ['ddda'])).toBe(true);
      expect(chemistryControlVisible('input', name, ['dddb', 'ddda'])).toBe(true);
      expect(chemistryControlVisible('input', name, ['dddb', 'hia5-pacbio'])).toBe(false);
      expect(chemistryControlVisible('input', name, [])).toBe(false);
    }
    expect(chemistryControlVisible('input', 'correct_native', ['dddb'])).toBe(true);
  });

  it("keep FiberHMM's choices and defaults, in plain words", () => {
    const policy = plainControlSpec('input', spec(DDDA_CPG_MASK, ['unmethylated-only', 'methylated-only']));
    expect(policy.label).toBe('Which CpGs to mask (DddA)');
    expect(policy.choices).toEqual(['unmethylated-only', 'methylated-only']);
    expect(policy.default).toBe('unmethylated-only');
    expect(policy.help).toMatch(/^Default: .* Methylated regions only: /);
    const onOff = plainControlSpec('input', spec(DDDA_CPG_ON_OFF, ['auto', 'on', 'off']));
    expect(onOff.label).toBe('CpG mask (DddA)');
    expect(onOff.choices).toEqual(['auto', 'on', 'off']);
    expect(onOff.help).toContain('Off: every CpG counts. For organisms without CpG methylation, such as Drosophila.');
    expect(onOff.help).not.toMatch(/error|problem|fail/i);
    const other = spec('correct_native', null);
    expect(plainControlSpec('input', other)).toBe(other);
  });
});
