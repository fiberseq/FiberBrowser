/**
 * Find classes' DddA CpG mask, advanced Input options taken from FiberHMM's own consensus schema (its choices and
 * defaults): ddda_m5c_correction (every FiberHMM; unticked = the mask off, as fiberhmm-call --no-use-m5c),
 * ddda_cpg_mask_policy and use_m5c (auto/on/off), both FiberHMM 3.3. FiberBrowser shows them only when a DddA
 * dataset is selected, in plain words; a FiberHMM without one has no control and nothing is sent.
 */
import type { ParameterControl } from '../../../api/consensusWorkflow';
import { CPG_MASK_HELP } from '../daf-run/CpgMaskControl';
import type { CpgMaskPolicy } from '../../../api/pipeline';

export const DDDA_CPG_MASK = 'ddda_cpg_mask_policy';
export const DDDA_CPG_ON_OFF = 'use_m5c';
export const DDDA_CPG_SCORING = 'ddda_m5c_correction';
const DDDA_ONLY = [DDDA_CPG_MASK, DDDA_CPG_ON_OFF, DDDA_CPG_SCORING];

/** Is a schema control shown for these selected datasets' chemistries? (only the DddA CpG mask controls depend on them) */
export function chemistryControlVisible(group: string, name: string, chemistries: readonly string[]): boolean {
  return !(group === 'input' && DDDA_ONLY.includes(name)) || chemistries.includes('ddda');
}

/** The control as the panel shows it: the DddA CpG mask controls with plain labels and one sentence per choice. */
export function plainControlSpec(group: string, spec: ParameterControl): ParameterControl {
  if (group !== 'input') return spec;
  if (spec.name === DDDA_CPG_MASK) {
    const sentences = (spec.choices ?? []).map(c => CPG_MASK_HELP[String(c) as CpgMaskPolicy]).filter(Boolean);
    return { ...spec, label: 'Which CpGs to mask (DddA)', help: sentences.join(' ') || spec.help };
  }
  if (spec.name === DDDA_CPG_ON_OFF) {
    return { ...spec, label: 'CpG mask (DddA)',
      help: `DddA cannot mark methylated CpGs, so they would look like footprints; the mask ignores them. Automatic: on, unless the BAMs were called with the mask off. ${CPG_MASK_HELP.off}` };
  }
  return spec;
}

/** FiberHMM's refusal of DddA BAMs (or merged caller histories, or datasets of one run) recorded with different CpG
 *  masks (consensus_workflow.py CPG_MIXED_MARKERS): the panel offers to set the mask explicitly. */
export const CPG_MIXED_PATTERN = /called with and without the DddA CpG mask|record a different DddA CpG mask/;
export function cpgMaskMixed(message: string | null | undefined): boolean {
  return !!message && CPG_MIXED_PATTERN.test(message);
}

/** The explicit setting that answers the refusal: input.use_m5c on/off (FiberHMM 3.3), else mCG scoring off. */
export function explicitCpgMask(on: boolean, inputNames: readonly string[]): [string, boolean | string] | null {
  if (inputNames.includes(DDDA_CPG_ON_OFF)) return [DDDA_CPG_ON_OFF, on ? 'on' : 'off'];
  if (!on && inputNames.includes(DDDA_CPG_SCORING)) return [DDDA_CPG_SCORING, false];
  return null;
}
