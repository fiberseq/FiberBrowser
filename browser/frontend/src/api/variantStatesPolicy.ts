/**
 * The shared evidence policy every variant ref's per-read states are read under (3.2.1 Variants V5; api/features.ts
 * stateRefBody puts it in the ref's stateSpec). The Variants feature registers the provider; without one, no policy
 * (3.2.0's rules). A module of its own, so tests that mock api/features keep the registration working.
 */
let provider: () => Record<string, unknown> | null = () => null;

export function setVariantStatesPolicy(fn: () => Record<string, unknown> | null): void { provider = fn; }

export function variantStatesPolicy(): Record<string, unknown> | null { return provider(); }

/** The SV row's conflict rules, carried beside the policy (the SV split and Genotype read them). */
let conflicts: () => unknown = () => null;
export function setVariantStatesConflictOptions(fn: () => unknown): void { conflicts = fn; }
export function variantStatesConflictOptions(): unknown { return conflicts(); }

/** The Variants panel's SNP read filters (min_bq, min_mapq), carried beside the policy: native SNP states read alleles
 *  with them, as Genotype and the SNP scan do (services/variant_states.py snp_params_for). */
let snpParams: () => Record<string, unknown> | null = () => null;
export function setVariantStatesSnpParams(fn: () => Record<string, unknown> | null): void { snpParams = fn; }
export function variantStatesSnpParams(): Record<string, unknown> | null { return snpParams(); }
