/**
 * The Cluster button's handler (Browser.tsx handleCluster), registered so
 * Copilot and the guided tour cluster exactly as the button does: per panel,
 * with panels at other loci and one-strand panels handled.
 */
let clusterRefiningActive = false;

export function setClusterRefiningActive(active: boolean): void {
  clusterRefiningActive = active;
}

export function isClusterRefiningActive(): boolean {
  return clusterRefiningActive;
}

export interface UiClusterOptions {
  /** Skip the displayed-reads preview pass and run the full clustering pass directly. */
  skipPreview?: boolean;
  /** Ignore preview cluster focus/selection so the full population is clustered instead of subclustering a preview. */
  fullPopulation?: boolean;
}

let runner: ((opts?: UiClusterOptions) => Promise<void>) | null = null;

export function registerClusterRunner(fn: ((opts?: UiClusterOptions) => Promise<void>) | null): void {
  runner = fn;
}

/** Run the Cluster button's clustering on the selected peaks; false when no browser view is mounted. */
export async function runUiCluster(opts?: UiClusterOptions): Promise<boolean> {
  const run = runner;
  if (!run) return false;
  await run(opts);
  return true;
}

/** The Scan button's handler (all enabled peak rules), registered the same way. */
let scanRunner: (() => Promise<void>) | null = null;

export function registerScanRunner(fn: (() => Promise<void>) | null): void {
  scanRunner = fn;
}

/** Scan peaks as the Scan button does and wait for every rule; false when no browser view is mounted. */
export async function runUiScan(): Promise<boolean> {
  const run = scanRunner;
  if (!run) return false;
  await run();
  return true;
}
