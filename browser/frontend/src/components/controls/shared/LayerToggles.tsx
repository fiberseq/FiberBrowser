import { useEffect, useState } from 'react';
import { isDiagnosticLayer, layerListed } from '../../../utils/diagnosticLayers';
import { useShallow } from 'zustand/react/shallow';
import { isBamBacked } from '../../../utils/datasetKinds';
import { useBrowserStore } from '../../../stores/browserStore';
import { useConsensusViewStore } from '../../../stores/consensusViewStore';
import { fireLayerTitle, getCanonicalLayerEntries, getLayerColor, getLayerColorOverride, getLayerLabel, getLayerTitle, getNucDisplayLabel, getNucDisplayTitle, isDerivedLayerName } from '../../../utils/layerColors';
import { isStrandRescueLayer } from '../../../utils/strandRescue';
import { NUC_GROUP_LAYERS, isNucScalarGroup } from '../../../utils/nucLayers';
import { ChevronDown } from '../../ui/Icons';
import { InsertionMarksControl } from '../../../features/differences/InsertionMarksControl';
import { layerColorSource, resetLayerColor, setLayerColorOverride, useLayerColorVersion } from '../../../features/layerColours/state';

/** The nucleosome scan layers, shown as one "Nucleosomes" group. */
const NUC_GROUP_CONFIG: Record<string, { label: string; title: string }> = {
  nucsz: {
    label: 'Footprint size classes',
    title: 'Colour nucleosome calls by size class through colormap rules (Colormap: Add nucleosome size classes). Hover a call for its class, z and posterior.',
  },
  nucseg: {
    label: 'Nucleosome array segments',
    title: 'A lane at the bottom of each read: regular (green), disordered (orange), undetermined (light grey), low information (dotted). Amber bars mark undersized footprint runs; triangles mark missing nucleosomes.',
  },
  nucpatch: {
    label: 'Regularity patches',
    title: 'Regular patches on each read (regularity above the patch thresholds), coloured by the shared geometry they belong to; red: in no geometry. Set the thresholds and geometry settings in the Nucleosomes panel (Regularity → Patches and shared geometries).',
  },
  nucreg: {
    label: 'Regularity',
    title: 'A colour lane over each read: pale at the random-packing level of the dataset, deep blue at its most regular 5%. Set the window and signal in the Nucleosomes panel (Regularity).',
  },
};

// MSP is an internal compatibility key for older BAM/BigBed outputs. The
// user-facing control is always FIRE; aq filtering lives in Quality Filters.
// The legacy 'mod' key is kept as a back-compat alias for 'm6a' so old
// datasets that declare `available_layers.mod=true` still light up the m6A
// toggle — getCanonicalLayerEntries collapses them to a single 'm6a' entry.
const MOD_TYPE_CONFIG = {
  fire: { label: 'Accessibility', color: 'text-orange-700', title: 'Show FIRE accessibility intervals. Uses aq-filtered FIRE when aq is present; falls back to raw accessibility when aq is unavailable.' },
  m6a: { label: 'm6A', color: 'text-purple-800', title: 'Show m6A methylation marks (purple) — from BAM MM/ML or _m6a.bb' },
  mod: { label: 'm6A', color: 'text-purple-800', title: 'Legacy "mod" layer (alias for m6A). Rename your pipeline output to _m6a.bb going forward.' },
  m5c: { label: '5mC', color: 'text-red-700', title: 'Show 5mC methylation marks (red) — from _m5c.bb' },
  deam: { label: 'Deamination', color: 'text-teal-700', title: 'Show DAF deamination events (teal) — from _deam.bb' },
  footprint: { label: 'FP', color: 'text-green-700', title: 'Show footprint regions (green)' },
} as const;

function datasetHasLayer(dataset: any, type: string): boolean {
  if (type === 'fire') {
    return !!(dataset.available_layers?.fire || dataset.available_layers?.msp || dataset.layer_type === 'fire' || dataset.layer_type === 'msp');
  }
  if (dataset.available_layers) return !!dataset.available_layers[type];
  if (isBamBacked(dataset)) return type === 'footprint' || type === 'mod';
  return dataset.layer_type === type;
}

interface LayerTogglesProps {
  /** compact=true renders the toolbar variant (no label header, tighter spacing). */
  compact?: boolean;
  /** wrap=false keeps toolbar chips on one scrollable line. */
  wrap?: boolean;
}

/** Horizontal strip of "Data Layer" toggles. Mirrors the chips that used to
 *  live in the View sidebar — canonical known layers, plus any custom layers
 *  auto-detected from dataset `available_layers`. Shared so the toolbar and
 *  any future surface render the same logic. */
export function LayerToggles({ compact = false, wrap = true }: LayerTogglesProps) {
  // Re-render when the user's layer colours change (Labels → Layer colours).
  useLayerColorVersion();
  // Right-click a layer's swatch or name: "Change colour…" (the same colour Labels → Layer colours sets).
  const [colourMenu, setColourMenu] = useState<{ layerKey: string; label: string; x: number; y: number } | null>(null);
  const { enabledModTypes, toggleModType, datasets, modificationOverlays } = useBrowserStore(useShallow(s => ({
    enabledModTypes: s.enabledModTypes,
    toggleModType: s.toggleModType,
    datasets: s.datasets,
    modificationOverlays: s.modificationOverlays,
  })));
  const latticeEnabled = useConsensusViewStore(s => s.latticeEnabled);
  const curationRevision = useConsensusViewStore(s => s.curation?.revision ?? 0);
  const showDiagnostic = useBrowserStore(s => s.showDiagnosticLayers);
  const setShowDiagnostic = useBrowserStore(s => s.setShowDiagnosticLayers);
  const hasNativeLattice = datasets.some(d => !!(d.available_layers?.tf_cr || d.derived_layers?.tf_cr || d.derived_layers?.tf_rc));

  const getOverlayForType = (type: string) => modificationOverlays.find(o => o.type === type);

  const knownModTypes = (Object.keys(MOD_TYPE_CONFIG) as Array<keyof typeof MOD_TYPE_CONFIG>).filter(type => {
    const hasFromDataset = datasets.some(d => datasetHasLayer(d, type));
    return hasFromDataset || getOverlayForType(type);
  });

  const customLayerSet = new Set<string>();
  for (const d of datasets) {
    if (!d.available_layers) continue;
    for (const [name, present] of Object.entries(d.available_layers)) {
      // deam_opportunity is retained only for explicit static diagnostics;
      // suppress it even when restored dataset metadata came from a version
      // that advertised the experimental live toggle.
      if (
        present
        && name !== 'msp'
        && name !== 'fire'
        && name !== 'deam_opportunity'
        // Per-molecule scalar groups (nucmol, nfrmol) are values, not layers.
        && !isNucScalarGroup(name)
        && !(name in MOD_TYPE_CONFIG)
      ) {
        customLayerSet.add(name);
      }
    }
  }
  let availableModTypes: string[] = [...knownModTypes, ...customLayerSet];
  // Diagnostic layers (and the edited-class layer before any edit) are listed only with "Show diagnostic layers"
  // on, or while switched on; their data, figures and sessions are untouched.
  const enabledMap = enabledModTypes as Record<string, boolean>;
  const hiddenDiagnostic = availableModTypes.filter(t => !layerListed(t, { showDiagnostic, enabled: !!enabledMap[t], curationRevision }));
  const hasDiagnostic = availableModTypes.some(t => isDiagnosticLayer(t) || t === 'tf_cr_manual');
  availableModTypes = availableModTypes.filter(t => !hiddenDiagnostic.includes(t));

  // Use the shared semantic order (baseline structure, family assignment,
  // modification evidence, then molecular refinement) instead of whichever order MA types happened
  // to be discovered in the BAM sample.
  const canonicalOrder = getCanonicalLayerEntries(datasets).map(entry => entry.key);
  availableModTypes = [
    ...canonicalOrder.filter(type => availableModTypes.includes(type)),
    ...availableModTypes.filter(type => !canonicalOrder.includes(type)),
  ];

  // Dedup: 'nuc' (v3 layer) + 'footprint' (legacy) render as one toggle; writes flow to both.
  const hasNuc = availableModTypes.includes('nuc');
  const hasFp = availableModTypes.includes('footprint');
  const nucIsAlias = hasNuc && hasFp;
  if (nucIsAlias) {
    availableModTypes = availableModTypes.filter(t => t !== 'footprint');
  }

  // Nucleosome size classes and array segments render as one group.
  const nucGroupTypes = NUC_GROUP_LAYERS.filter(type => availableModTypes.includes(type));
  availableModTypes = availableModTypes.filter(type => !(NUC_GROUP_LAYERS as readonly string[]).includes(type));

  if (availableModTypes.length === 0 && nucGroupTypes.length === 0 && !hasNativeLattice && !hasDiagnostic) return null;

  const textSize = compact ? 'text-[12px]' : 'text-[13px]';
  const gap = compact ? 'gap-2' : 'gap-3';
  const strandRescueTypes = availableModTypes.filter(type => (
    isStrandRescueLayer(type) && type !== 'tf_sr'
  ));
  const strandRescueTypeSet = new Set<string>(strandRescueTypes);
  const tfInferenceTypes = availableModTypes.filter(type => (
    type === 'tf_sr' || type === 'tf_consensus' || type === 'tf_cross_consensus'
  ));
  const tfInferenceTypeSet = new Set<string>(tfInferenceTypes);
  // Recaller runs: their class calls (tf_rc) are the class layer; the native-labelled one (tf_cr) would duplicate it.
  const recallerClasses = availableModTypes.includes('tf_rc');
  const derivedTypes = availableModTypes.filter(t => !(recallerClasses && t === 'tf_cr') && !strandRescueTypeSet.has(t) && !tfInferenceTypeSet.has(t) && (
    isDerivedLayerName(datasets, t) || ['tf_native_replay','tf_sr_lattice','tf_cr','tf_rc','tf_cr_manual','tf_recall','tf_cr_recalled','tf_xcr','nuc_cr_split','cr_split_gap','tf_bam_original'].includes(t)
  ));
  const standardTypes = availableModTypes.filter(t =>
    !(recallerClasses && t === 'tf_cr') && !derivedTypes.includes(t) && !strandRescueTypeSet.has(t) && !tfInferenceTypeSet.has(t)
  );

  const renderToggle = (modType: string) => {
    const knownConfig = (MOD_TYPE_CONFIG as Record<string, { label: string; color: string; title: string }>)[modType];
    const isNucLayerEntry = modType === 'nuc' || (nucIsAlias && modType === 'nuc');
    const derivedMeta = datasets.find(d => d.derived_layers?.[modType])?.derived_layers?.[modType];
    const nucGroupConfig = NUC_GROUP_CONFIG[modType];
    // The accessibility toggle is named for the loaded files: FIRE, Accessibility, or both.
    const label = isNucLayerEntry
      ? getNucDisplayLabel(datasets)
      : modType === 'fire' ? getLayerLabel('fire', datasets)
      : nucGroupConfig?.label
        ?? (modType === 'tf_cr' ? 'Footprint classes' : modType === 'tf_rc' ? 'Footprint classes' : derivedMeta?.label ?? knownConfig?.label ?? getLayerLabel(modType));
    const title = isNucLayerEntry
      ? getNucDisplayTitle(datasets)
      : modType === 'fire' ? fireLayerTitle(datasets)
      : nucGroupConfig ? nucGroupConfig.title : (derivedMeta
        ? `Derived layer: ${derivedMeta.label ?? modType}${derivedMeta.source_layer ? ` (from ${getLayerLabel(derivedMeta.source_layer, datasets)})` : ''}`
        : (knownConfig?.title ?? getLayerTitle(modType)));
    // The user's layer colour (Labels → Layer colours) wins over a derived layer's own and the built-in colour.
    const userColor = getLayerColorOverride(modType);
    const swatchColor = userColor ?? derivedMeta?.color ?? getLayerColor(modType);
    const colorStyle = knownConfig && !userColor ? undefined : { color: swatchColor };
    const colorClass = userColor ? '' : (knownConfig?.color ?? '');
    const isAliasForFp = nucIsAlias && modType === 'nuc';
    const checked = modType === 'fire'
      ? !!(enabledModTypes.fire || enabledModTypes.msp)
      : (enabledModTypes[modType] ?? false);
    return (
      <label
        key={modType}
        className={`flex items-center gap-1 ${textSize} cursor-pointer`}
        title={title}
        data-copilot-anchor={`layer-toggle-${modType}`}
        onContextMenu={e => { e.preventDefault(); setColourMenu({ layerKey: modType, label, x: e.clientX, y: e.clientY }); }}
      >
        <input
          type="checkbox"
          checked={checked}
          aria-label={`${label} layer`}
          data-testid={`layer-checkbox-${modType}`}
          onChange={e => {
            const store = useBrowserStore.getState();
            if (store._historyStack.length === 0) {
              store.pushSnapshot('Before layer toggle', { kind: 'layout' });
            }
            toggleModType(modType as any, e.target.checked);
            if (e.target.checked && modType === 'tf_cr') {
              toggleModType('tf_cr_manual' as any, false);
            }
            if (e.target.checked && modType === 'tf_cr_manual') {
              toggleModType('tf_cr' as any, false);
            }
            if (modType === 'fire') {
              toggleModType('msp' as any, e.target.checked);
            }
            if (isAliasForFp) {
              toggleModType('footprint' as any, e.target.checked);
            }
            store.pushSnapshot(`Toggle ${label} layer`, {
              kind: 'layout',
              coalesceKey: `layer-toggle:${modType}`,
              coalesceMs: 800,
            });
          }}
          className="rounded border-gray-300 dark:border-white/20"
        />
        {/* The swatch is the color the layer is drawn in, so these toggles
            double as the read-track legend. */}
        <span
          aria-hidden="true"
          className="inline-block h-2.5 w-2.5 flex-shrink-0 rounded-sm"
          style={{ backgroundColor: swatchColor }}
        />
        <span className={colorClass} style={colorStyle}>{label}</span>
      </label>
    );
  };

  return (
    <div
      className={`flex items-center ${gap} ${wrap ? 'flex-wrap' : 'flex-nowrap whitespace-nowrap'}`}
      data-testid="layer-toggle-group"
    >
      {colourMenu && <LayerColourMenu {...colourMenu} onClose={() => setColourMenu(null)} />}
      {standardTypes.map(renderToggle)}
      {derivedTypes.filter(t => t === 'tf_rc' || t === 'tf_cr').map(renderToggle)}
      {nucGroupTypes.length > 0 && (
        <span
          className="inline-flex items-center gap-2 rounded-md border border-green-300 bg-green-50/80 px-2 py-0.5 dark:border-green-800/70 dark:bg-green-950/25"
          data-testid="nucleosome-layer-group"
          title="Nucleosome scan outputs: size classes recolour the calls, array segments add a lane under each read."
        >
          <span className="text-[11px] font-semibold text-green-800 dark:text-green-300">
            Nucleosomes
          </span>
          {nucGroupTypes.map(renderToggle)}
          {nucGroupTypes.includes('nucreg') && enabledModTypes.nucreg && (
            <label className="inline-flex items-center gap-1 text-[11px] text-green-800 dark:text-green-300"
              title="Show the regularity lane over the whole read row instead of over the footprints">
              <input type="checkbox" data-testid="nucreg-full-toggle" checked={!!(enabledModTypes as Record<string, boolean>).nucreg_full}
                onChange={e => toggleModType('nucreg_full' as never, e.target.checked)} />
              full row
            </label>
          )}
        </span>
      )}
      <InsertionMarksControl compact={compact} />
      {(tfInferenceTypes.length > 0 || strandRescueTypes.length > 0 || derivedTypes.some(t => t !== 'tf_cr' && t !== 'tf_rc') || hasNativeLattice || hasDiagnostic) && <details className="relative" data-testid="advanced-layers">
        <summary className={`${textSize} flex cursor-pointer list-none items-center gap-0.5 text-slate-500 dark:text-slate-400 [&::-webkit-details-marker]:hidden`}>
          Advanced layers
          <ChevronDown size={11} aria-hidden="true" />
        </summary>
        <div className="absolute left-0 top-full z-[95] mt-1 flex min-w-[280px] max-w-[calc(100vw-1rem)] flex-col gap-2 rounded-fb-lg border border-line bg-white p-3 shadow-dropdown dark:border-white/10 dark:bg-dark-surface dark:shadow-dropdown-dark">
      {tfInferenceTypes.length > 0 && (
        <span
          className="inline-flex items-center gap-2 rounded-md border border-violet-300 bg-violet-50/80 px-2 py-0.5 dark:border-violet-700 dark:bg-violet-950/25"
          data-testid="tf-inference-layer-group"
          title="Added TF inference layers. Baseline TF calls remain independently toggleable."
        >
          <span className="text-[11px] font-semibold text-violet-700 dark:text-violet-300">
            TF inference · added
          </span>
          {tfInferenceTypes.map(renderToggle)}
        </span>
      )}
      {strandRescueTypes.length > 0 && (
        <span
          className="inline-flex items-center gap-2 rounded-md border border-violet-200 bg-violet-50/80 px-2 py-0.5 dark:border-violet-800/70 dark:bg-violet-950/25"
          data-testid="strand-rescue-layer-group"
          title="Per-molecule refinement. Baseline calls and consensus-state assignments remain independently toggleable."
        >
          <span className="text-[11px] font-semibold text-violet-700 dark:text-violet-300">
            Molecular refinement
          </span>
          {strandRescueTypes.map(renderToggle)}
          {!compact && (
            <span className="text-[11px] text-slate-500 dark:text-slate-400">
              rescue · edge · configuration
            </span>
          )}
        </span>
      )}
      {derivedTypes.length > 0 && standardTypes.length > 0 && (
        <span className="text-[11px] text-ink-secondary">
          Derived
        </span>
      )}
      {derivedTypes.filter(t => t !== 'tf_cr' && t !== 'tf_rc').map(renderToggle)}
      {hasNativeLattice && (
        <label
          className={`flex items-center gap-1 ${textSize} cursor-pointer`}
          title="Show the sites on each read that the enzyme could have marked (the readable sites the footprint-class model scores). Independent of the Deam and m6A layers."
        >
          <input
            type="checkbox"
            checked={latticeEnabled}
            aria-label="Readable sites layer"
            data-testid="layer-checkbox-native-lattice"
            onChange={e => useConsensusViewStore.getState().configure({latticeEnabled:e.target.checked})}
            className="rounded border-gray-300 dark:border-white/20"
          />
          <span className="text-cyan-700 dark:text-cyan-300">Readable sites (per read)</span>
        </label>
      )}
      {hasDiagnostic && (
        <label className={`flex items-center gap-1 ${textSize} cursor-pointer border-t border-line pt-2 text-ink-secondary dark:border-white/10`}
          title="Also list intermediate layers kept for checking an analysis (for example the BAM's TF calls next to the re-called ones). Nothing is deleted; figures and sessions that use them keep working.">
          <input type="checkbox" checked={showDiagnostic} data-testid="layer-show-diagnostic" aria-label="Show diagnostic layers"
            onChange={e => setShowDiagnostic(e.target.checked)} className="rounded border-gray-300 dark:border-white/20" />
          <span>Show diagnostic layers{!showDiagnostic && hiddenDiagnostic.length ? ` (${hiddenDiagnostic.length} hidden)` : ''}</span>
        </label>
      )}
        </div>
      </details>}
    </div>
  );
}

/** "Change colour…" for one layer (right-click on its toggle): a picker and Reset, the same colour as Labels → Layer colours. */
function LayerColourMenu({ layerKey: layer, label, x, y, onClose }: { layerKey: string; label: string; x: number; y: number; onClose: () => void }) {
  const source = useBrowserStore(s => layerColorSource(s, layer));
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);
  return (
    <>
      <div className="fixed inset-0 z-[199]" onMouseDown={onClose} onContextMenu={e => { e.preventDefault(); onClose(); }} />
      <div
        role="dialog"
        aria-label={`${label} colour`}
        data-testid="layer-colour-menu"
        className="fixed z-[200] flex items-center gap-2 rounded-fb border border-line bg-white px-2 py-1.5 text-xs shadow-dropdown dark:border-white/10 dark:bg-dark-surface"
        style={{ left: Math.min(x, window.innerWidth - 240), top: Math.min(y + 4, window.innerHeight - 48) }}
      >
        <span className="text-gray-600 dark:text-gray-300">Change colour…</span>
        <input
          type="color"
          aria-label={`${label} colour`}
          data-testid="layer-colour-menu-input"
          value={getLayerColor(layer)}
          className="h-5 w-7 cursor-pointer rounded border border-gray-300 bg-transparent p-0 dark:border-white/20"
          onChange={e => setLayerColorOverride(layer, e.target.value)}
        />
        <button
          type="button"
          className="rounded px-1.5 py-0.5 text-gray-600 hover:bg-gray-100 disabled:opacity-40 dark:text-gray-300 dark:hover:bg-white/10"
          disabled={source !== 'session'}
          data-testid="layer-colour-menu-reset"
          onClick={() => resetLayerColor(layer)}
        >
          Reset
        </button>
      </div>
    </>
  );
}
