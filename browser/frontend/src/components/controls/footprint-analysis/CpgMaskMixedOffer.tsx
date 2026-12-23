/** Find classes: FiberHMM refused files recorded with different DddA CpG masks; set the mask and run again. */
import { explicitCpgMask } from './dddaCpgMask';

export function CpgMaskMixedOffer({ inputNames, busy, onChoose }: {
  inputNames: readonly string[];
  busy: boolean;
  onChoose: (name: string, value: boolean | string) => void;
}) {
  const on = explicitCpgMask(true, inputNames);
  const off = explicitCpgMask(false, inputNames);
  if (!on && !off) return null;
  return (
    <div className="space-y-1 text-[11px]" data-testid="cpg-mask-mixed-offer">
      <p className="text-gray-700 dark:text-gray-300">
        These files were called with different DddA CpG masks, so FiberHMM needs the mask set for this run.
      </p>
      <div className="flex flex-wrap gap-1">
        {on && <button type="button" className="fb-btn-secondary" disabled={busy} data-testid="cpg-mask-mixed-on"
          onClick={() => onChoose(on[0], on[1])}>Run with the CpG mask on</button>}
        {off && <button type="button" className="fb-btn-secondary" disabled={busy} data-testid="cpg-mask-mixed-off"
          title="For organisms without CpG methylation, such as Drosophila"
          onClick={() => onChoose(off[0], off[1])}>Run with the CpG mask off</button>}
      </div>
    </div>
  );
}
