/**
 * The combined SV genotype bar: the SVs ticked in Find › SVs (or shift-clicked in the SV row), grouped or split by
 * their combined genotype. 3.2.1: on the Genotype tab (one table of genotype groups); the classic layout keeps it at
 * the top of the SVs tab, as in 3.2.0. Same testids in both places.
 */
import { useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { useBrowserStore } from '../../stores/browserStore';
import { AnalysisButton, CheckboxRow } from '../../components/controls/shared';
import {
  REQUIRE_ALL_SVS_HELP, goToSvView, groupBySelectedSvs, splitBySelectedSvs, svComboView, svFeatureInView, svSelectionPlace, svSelectionTitle,
} from './svFeatures';
import type { EvidencePolicy } from './variantIdentity';

export function SvComboBar({ datasetId, policy, notice: outerNotice, onNotice, where = 'genotype' }: {
  /** The dataset the SVs are read in (the SVs tab's: a split panel's source dataset). */
  datasetId: string;
  policy: Pick<EvidencePolicy, 'includePutative' | 'includeAmbiguous' | 'includeConflicting'>;
  /** The status line's text and its setter, when the host shares them (the classic SVs tab's row notices). */
  notice?: string | null;
  onNotice?: (text: string | null) => void;
  /** Where the SVs are ticked from, for the empty bar's hint. */
  where?: 'genotype' | 'svs-tab';
}) {
  const [ownNotice, setOwnNotice] = useState<string | null>(null);
  const notice = onNotice ? outerNotice ?? null : ownNotice;
  const setNotice = onNotice ?? setOwnNotice;
  const { includePutative, includeAmbiguous, includeConflicting } = policy;
  // SVs selected as features (in Find › SVs or shift-click in the SV row): the combined split.
  const selectedSvs = useBrowserStore(useShallow(s => s.selectedFeatures.filter(f => f.kind === 'sv' && f.datasetId === datasetId)));
  // Selected SVs away from this view (navigated off, round 3: R13/B6): said with where they are, Go there / Clear, and
  // Group / Split disabled (they would read no informative reads here).
  // (The view the genotypes are read in, svGenotypeGrouping's: the main view, or the dataset panel's own.)
  useBrowserStore(s => s.panels);
  const comboView = svComboView(datasetId);
  const offView = selectedSvs.filter(f => !svFeatureInView(f, comboView));
  const place = offView.length ? svSelectionPlace(selectedSvs, comboView.end - comboView.start) : null;
  const canAct = selectedSvs.length > 0 && offView.length === 0;
  // "Require calls at all selected SVs" (on by default) = no partial genotypes.
  const [requireAll, setRequireAll] = useState(true);
  const partial = !requireAll;
  const hint = where === 'svs-tab' ? 'Tick 2–4 SVs below' : 'Tick 2–4 SVs in Find › SVs (or shift-click them in the SV row)';
  return (
    // The combined split's bar: always there (its controls disabled until an SV is ticked), so ticking the first SV
    // never moves the rows under the pointer (audit Top 7 / bug 5). Notices go in its status line, for the same reason.
    <div className="flex flex-col gap-1 rounded border border-violet-200 bg-violet-50/60 px-2 py-1 dark:border-violet-800/50 dark:bg-violet-900/20"
      data-testid="variants-sv-combo" data-selected={selectedSvs.length}>
      <div className="flex flex-wrap items-center gap-1.5">
        {/* The whole selection on a line of its own, wrapped rather than cut ("Selected: INS 9.2k + I…", round 3:
            R14b); the buttons below it, where they always are. */}
        <span className="w-full break-words" data-testid="variants-sv-combo-title"
          title={selectedSvs.length ? `Selected: ${svSelectionTitle(selectedSvs)}` : undefined}>
          {selectedSvs.length
            ? <>Selected: <span className="font-medium">{svSelectionTitle(selectedSvs)}</span></>
            : <span className="text-ink-muted" title="Tick 2–4 SVs to group or split the reads by their combined genotype">{hint}</span>}
        </span>
        <AnalysisButton disabled={!canAct} onClick={() => void groupBySelectedSvs(selectedSvs, partial, { includePutative, includeAmbiguous, includeConflicting }, 'sv-combo').then(e => setNotice(e ?? `Grouped the reads by ${svSelectionTitle(selectedSvs)}.`))}
          title={offView.length ? 'The selected SVs are not in this view: Go there first' : undefined}
          data-testid="variants-sv-combo-group">Group in this panel</AnalysisButton>
        <AnalysisButton variant="soft" theme="rose" disabled={!canAct} onClick={() => void splitBySelectedSvs(selectedSvs, partial, { includePutative, includeAmbiguous, includeConflicting }, 'sv-combo').then(e => { if (e) setNotice(e); })}
          title={offView.length ? 'The selected SVs are not in this view: Go there first' : undefined}
          data-testid="variants-sv-combo-split">Split into panels…</AnalysisButton>
      </div>
      {place && (
        <div className="flex flex-wrap items-center gap-x-1.5 text-[11px] text-amber-800 dark:text-amber-200" role="status" data-testid="variants-sv-offview">
          <span>
            {offView.length === selectedSvs.length ? 'selected' : `${svSelectionTitle(offView)} selected`} at <span className="tabular-nums">{place.label}</span> · not in view
          </span>
          <span className="whitespace-nowrap">
            <span aria-hidden="true">· </span>
            <button type="button" className="underline decoration-dotted hover:text-ink" data-testid="variants-sv-offview-go"
              onClick={() => goToSvView(datasetId, place.view)}>
              Go there
            </button>
            <span aria-hidden="true"> / </span>
            <button type="button" className="underline decoration-dotted hover:text-ink" data-testid="variants-sv-offview-clear"
              onClick={() => { const st = useBrowserStore.getState(); st.setSelectedFeatures(st.selectedFeatures.filter(f => !selectedSvs.includes(f))); setNotice(null); }}>
              Clear
            </button>
          </span>
        </div>
      )}
      <CheckboxRow checked={requireAll} onChange={setRequireAll} title={REQUIRE_ALL_SVS_HELP} testId="variants-sv-require-all" className="text-[11px]"
        label={<span className="font-medium">Require calls at all selected SVs</span>}
        description={requireAll ? 'Reads that miss one of them go to Not informative.' : 'Reads called at some of them are grouped too, with ? at the others.'} />
      <div className="min-h-[16px] break-words text-[11px] text-ink-muted" data-testid="variants-svs-notice" role="status">{notice ?? ''}</div>
    </div>
  );
}
