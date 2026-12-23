import { createContext, useContext, useRef, type ReactNode, type RefObject } from 'react';
import type { Dataset, PanelConfig } from '../../types';
import { useBrowserStore } from '../../stores/browserStore';
import { useDifferenceSelection } from '../liveLift/inspectionStore';
import { AssemblyInspection } from './AssemblyInspection';
import { NativeInspector } from './NativeInspector';
import { SavedDifferences } from './SavedDifferences';
import { GraphInspectorHost } from '../graphPanel/GraphInspector';
import { InspectorPlacementContext } from './inspectorPlacement';
import { useVariantsClassic } from '../variants/variantsClassicFlag';
import '../graphPanel/selectionStore';

const Hosted=createContext(false);
type Props={panel:PanelConfig;dataset:Dataset;anchor:RefObject<HTMLDivElement|null>};
function InspectorContent(props:Props){
  const selection=useDifferenceSelection(s=>s.selection);
  if(!selection||selection.panelId!==props.panel.id||selection.inspect===false)return null;
  const key=`${selection.datasetId}|${selection.chrom}|${selection.difference.id}|${selection.target?.revision??1}`;
  return props.dataset.data_type==='bam'?<NativeInspector key={key} {...props} selection={selection}/>:<AssemblyInspection key={key} {...props}/>;
}
/** Compatibility mount for independently embedded tracks and component clients. */
export function DifferenceInspector(props:Props){
  const hosted=useContext(Hosted);
  return hosted?null:<InspectorContent {...props}/>;
}

/** The inspected difference's body, resolved to its dataset and panel (a closed panel keeps working). */
function SelectedDifference({docked,anchor}:{docked:boolean;anchor:RefObject<HTMLDivElement|null>}){
  const selection=useDifferenceSelection(s=>s.selection);
  const dataset=useBrowserStore(s=>s.datasets.find(d=>d.id===selection?.datasetId));
  const panel=useBrowserStore(s=>s.panels.find(p=>p.id===selection?.panelId));
  if(!selection||selection.inspect===false)return null;
  if(dataset)return <InspectorContent dataset={dataset} panel={panel??{id:selection.panelId,datasetId:dataset.id} as PanelConfig} anchor={anchor}/>;
  const body=<>
    <p>Source unavailable · cached {selection.difference.kind} {selection.difference.ref_bp}→{selection.difference.alt_bp} bp</p>
    <p>Reopen or relink the saved source to inspect its reads. The frozen target remains selected.</p>
    <button onClick={()=>useDifferenceSelection.getState().select(null)}>{docked?'Clear':'Close'}</button>
  </>;
  return docked
    ?<section role="region" aria-label="Unresolved difference" data-testid="variants-evidence-unresolved" className="rounded border border-slate-200 p-2 text-xs dark:border-slate-700">{body}</section>
    :<div role="dialog" aria-label="Unresolved difference" className="fixed z-[100] top-16 left-4 p-3 bg-white dark:bg-slate-900 border rounded">{body}</div>;
}

/** Variants › Inspect › Evidence (3.2.1): the Difference inspector's body, docked (NativeInspector or AssemblyInspection). */
export function DockedDifferenceInspector(){
  const anchor=useRef<HTMLDivElement|null>(null);
  return <InspectorPlacementContext.Provider value="docked"><div ref={anchor}/><SelectedDifference docked anchor={anchor}/></InspectorPlacementContext.Provider>;
}

/** Variants › Inspect › Graph (3.2.1): the graph inspector's body, docked, while a graph selection is inspected. */
export function DockedGraphInspector(){
  return <InspectorPlacementContext.Provider value="docked"><GraphInspectorHost/></InspectorPlacementContext.Provider>;
}

/**
 * One host survives hidden tracks, closed source panels and table-only actions. 3.2.1: the inspectors are docked in
 * Variants › Inspect (Evidence, Graph), so this root floats them only in the classic layout (`?variants_classic=1`);
 * the Saved differences dialog stays here, opened from Find › Saved (n) (its own button in the classic layout).
 */
export function DifferenceInspectorRoot({children}:{children:ReactNode}){
  const classic=useVariantsClassic();
  // A graph selection (graph difference or graph locus) is dispatched first: it never needs a dataset.
  const graphSelected=useBrowserStore(s=>Boolean(s.graphSelection));
  // The floating inspector's anchor: always mounted after the app, as in 3.2.0 (it places the window on first render).
  const anchor=useRef<HTMLDivElement|null>(null);
  return <Hosted.Provider value={true}>{children}<div ref={anchor}/>
    <SavedDifferences entry={classic}/>
    {classic&&graphSelected&&<GraphInspectorHost/>}
    {classic&&!graphSelected&&<SelectedDifference docked={false} anchor={anchor}/>}
  </Hosted.Provider>;
}
