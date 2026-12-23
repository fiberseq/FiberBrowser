# Workflow: the Feature hub workspace

[← Docs index](../index.md) · [← README](../../README.md)

The Feature hub is one place to find, select and compare features. It follows
the browser's core idea, **pool → find → compare**:

1. **Pool.** The open datasets are pooled, and each find runs on the pooled reads.
2. **Find.** The hub's Find tabs find footprint classes, NFR families,
   nucleosome geometries and per-read states. Their results, with peaks, SVs and
   scan hits, are listed as feature sets.
3. **Select.** Right-click a class to select it. The browser keeps one selection
   for every kind of feature.
4. **Compare.** Combinations and Associate split the selection by dataset,
   cluster or combination, and Overlay sends results back to the reads.

The hub has two forms. **Docked**, it sits beside the reads. **Full window**,
it is a workspace like Plots, with a navigation column on the left and the
selection tray on the right. Both forms show the same tabs and the same
selection, and switching between them keeps the locus, the selection and the
filters.

This page covers the 3.2 hub. Scans, the hit table, **Use as**, the
association questions and the overlay options are described in
[Feature hub and scans](feature-hub.md).

## Coming from 3.1

- **Footprints, NFRs and Nucleosomes are Find tabs.** They have no rail tiles
  any more. Their contents are unchanged: the same runs, tables, saved classes
  and settings. ⌘K **Footprints**, **NFRs** or **Nucleosomes**, a link, a
  script's `open_panel(...)` and Cmd/Ctrl+click on a footprint open the docked
  hub at the tab.
- **The Transcription panel was removed.** Find › **State rules** labels
  per-read states at the genes' TSSs and TESs from a rule set you control
  (see [State rules](#state-rules)). Cmd/Ctrl+click on a gene opens it.
- **Old sessions open in the hub.** A session saved with Footprints, NFRs,
  Nucleosomes or Transcription open opens the docked hub at that tab, with its
  settings. Each nucleosome panel becomes one analysis of the Nucleosomes tab,
  and its geometry sets keep their ids, so selections and association runs
  still resolve. A Transcription panel's gene becomes a State rules anchor, and
  a line in the hub says what did not carry over. A session saved by 3.2 still
  opens in 3.1 with the active Find tab as its panel.
- **The 3.1 layout, for one release.** Add `?hub_workspace=0` to the address,
  or turn off **Settings › Reads & Display › Read Display › Feature hub
  workspace**, to go back to the 3.1 layout: no Hub workspace, and Footprints,
  NFRs, Nucleosomes and Transcription as rail panels. The choice is kept on
  this computer until you turn it on again (`?hub_workspace=1`). This switch
  goes away in FiberBrowser 3.3.

## The rail: groups and folds

The coloured tiles at the right edge sit in seven groups: **Find**, **Reads**,
**Variants**, **Compare**, **Data**, **View** and **Tools**. Each group has a
small header.

- Click a header to fold the group to a strip of its tiles' colours.
- Click the strip to unfold it again. A tile in a folded group still opens
  from the strip.
- **Compare** holds Contacts and appears only when a contact map is loaded.
- **Compare**, **View** and **Tools** start folded. **Data** starts folded too
  when the window is under 960 px tall.
- A group with an open panel stays unfolded. The setting is **Settings ›
  Reads & Display › Keep the open panel's rail group unfolded**.
- Folds are kept on this computer, not in sessions.

The Feature hub's tile is in the **Find** group, with Clusters and Synchronise regions. Footprints,
NFRs and Nucleosomes are the hub's tabs and have no tiles (the parameter
**Settings › Reads & Display › Read Display › Rail shortcuts to the hub's Find
tabs**, off by default, brings their tiles back as shortcuts to the docked hub's
tabs).

![The rail with its groups: Find, Reads and Variants open, Data, View and Tools folded to colour strips below them](../images/feature-hub/rail-groups.png)

## Tutorial

Tutorial has no rail tile. Open it from the **⋮** menu at the right of the top
bar, from **Help › Tutorial** in the app, or with ⌘K. Its tabs are unchanged:
**Guided tour** and **Copilot**.

![The ⋮ menu with Tutorial](../images/feature-hub/tutorial-menu.png)

## Selecting classes

Right-click a class in a track above the reads, or in a Find tab's class list,
to select it: a footprint class, an NFR variant or a regularity geometry. A
state from State rules is selected with **Select** on its row. The class joins the selection, and a
menu opens with the class actions:

- **Add to the selection**, **Remove from the selection** and **Select only**;
- **Filter reads** with all, any or none of the selected classes;
- **Cluster into combinations**: one read group per present/absent pattern
  (up to 2^k groups for k classes);
- **Sort reads by combination**;
- **Quantify combinations in the feature hub** and **Show in the feature hub**;
- **Clear the selection**.

Shift-click or ⌘-click a class to add or remove it without the menu. A row in
the hub's **All feature sets** tab and a mark on the Overview's map select the
same way.

![Right-click on a footprint class: the class joins the selection and the class menu opens](../images/feature-hub/class-menu.png)

### The selection bar

The selection shows in the toolbar's **Cluster** group as a bar of chips. Each
chip has the class's colour, its short name and **×** to remove it. The bar's
buttons act on the reads:

- **Filter** keeps the reads with all the selected classes (the default; the
  **⋯** menu has the others);
- **Combinations** clusters the reads into one group per combination;
- **Split** puts each group in its own read panel;
- **Quantify** opens Combinations in the hub;
- **⋯** has the other filters, Sort, **Selection options…** and Clear.

A selected class that isn't in this view shows as **+N not here**. It stays
selected and is used again where it is available. Cluster, Sort and Filter
leave it out here, and its reads are never counted as absent.

![The selection bar in the toolbar's Cluster group with two footprint classes selected](../images/feature-hub/selection-bar.png)

**Selection options…** sets how the selection works. Each option has a
default:

| Option | Default | What it does |
|---|---|---|
| Most classes in a combination | 6 (≤ 64 groups) | k classes make up to 2^k combinations. |
| Reads not covered by a class | their own group | Or left out of the groups. They are never counted as absent. |
| Footprint class from one dataset | the family in every dataset | Or that dataset only. |
| Cluster into combinations uses | per-read patterns | Or a panel's own grouping when it has one. |
| Density-matched shares | with a regularity geometry | Or always, or off. Shares are standardised to the pooled m6A/kb distribution. |
| Density bins / Reads per bin, at least | 5 / 5 | The bins for density matching. |
| Pair distance, bp | 0 (the selection's span) | How far apart two classes can be for pairwise association. |
| Filter button keeps reads with | all of them | Or any, or none of them. |

**Defaults** puts every option back.

### One selection

The browser keeps one class and hit selection. The class tracks, the hub's
rows, the Overview's map, the selection bar, the hub's tray and the Python
client all change the same list. The selection is saved with the session.

- **Selected peaks** are a separate selection. The tray shows them as
  **+N peaks**, and **Use as** acts on them as before.
- **A hit without per-read states** (a peak, a scan mark) stays selected but shows as
  **+N not combinable**. Filter, Cluster, Sort and Combinations leave it out.
- **Variants** (SNPs, SVs, lift differences, graph bubbles) ticked in
  Variants › Find join the same selection, with per-read genotype states, so
  Combinations, Associate and Quantify by selection count them; see
  [Variants](variants.md#genotype).
- Sessions from 3.1 open with their hub selection in the one selection.

## Opening the full-window hub

Open the hub in any of these ways:

- press **H**;
- click **Hub** in the workspace toggle at the top of the right edge
  (**Browser · Hub · Plots**);
- click **Compare in Hub ⤢** on the docked hub;
- choose **Open Feature hub** in the command palette.

Press **Esc**, press **H** again or click **Back to browser** to return to the
reads. **Dock beside the reads** opens the docked hub instead.

The indigo band at the top shares the locus with the browser. It has **Back**
and **Fwd**, pan and zoom buttons, and a strip that shows where the reads are.

The navigation column on the left lists the tabs by section: **Overview**;
**Find** (Footprint classes, NFR families, Nucleosomes and State rules, each
with its colour); **Sets**; **Compare**; **Apply**. **Scan…** and **Open scan…** sit at its foot,
with the current scope and the number of datasets.

## Overview

The Overview shows the whole chain at once.

- **Pool → find → select → compare.** One line per step: the datasets pooled,
  the feature sets and hits in view, the selected classes, and what Compare
  will split by.
- **Everything found in this view.** One feature map with a row per set. An
  outlined mark is selected. Click a mark to select it, shift-click to add it.
  **Overlay on the reads** opens Overlay.
- **Feature sets.** The count per set type, with a link to **All feature sets**.
- **Compare the selection.** One card per Compare tab, filled in with the
  selection. Combinations shows its counts. Associate and Overlay show their
  last run, or **not run**.

The Overview never starts a job by itself.

![The full-window hub on the Overview: the pool → find → select → compare line, the feature map, the feature sets, the Compare cards and the selection tray](../images/feature-hub/workspace-overview.png)

## Find

Each Find tab runs on the pooled reads of the open datasets, over the scope in
its header: this view, a saved region, the selected peaks or matched regions.
What it finds becomes feature sets, listed in **All feature sets** and usable
in Compare. A tab keeps its own settings, saved with the session.

### Footprint classes

**Find footprint classes** groups the footprints on the pooled reads into
classes and shows the class table per dataset: each class's span, its
prevalence in each dataset with a Wilson interval, and its flags. The tabs are
**Classes**, **Saved**, **Co-occupancy**, **Compare strands and datasets** and
**Dataset assay types**, as in 3.1's Footprints panel; the run and its options
are described in [Footprint classes](footprint-classes.md). The classes are
drawn on the class track above the reads, where a right-click selects one.

![Find › Footprint classes in the full-window hub: the class table per dataset after Find classes on the demo](../images/feature-hub/find-footprints.png)

### NFR families

**Find NFR variants** runs FiberHMM's `fiberhmm-nfr` on the view: the NFRs,
their variants with the open share per dataset, and **NFR pairs** (which NFRs
open together, as arcs and a matrix). It comes with the analysis features pack;
a build without the pack has no NFR families tab.

![Find › NFR families: NFR cards with their variants and open shares](../images/feature-hub/find-nfrs.png)

### Nucleosomes

The Nucleosomes tab analyses single-fibre nucleosome regularity. Its views are
**Geometries** (the shared geometries and their carriers per dataset),
**Regularity** (the score charts), **Patches**, **Spacing** (repeat length and
the m6A autocorrelation) and **Near a site** (phasing). The **Analysis** picker
in its header holds several analyses, each with its own scope and settings;
**New analysis** adds one. See [Nucleosomes](nucleosome-panel.md).

![Find › Nucleosomes on Geometries: the geometry list and the regularity of each dataset](../images/feature-hub/find-nucleosomes.png)

### State rules

State rules label each read by rules you write, at anchors in view: the TSSs
and TESs of the genes in view, genes you pick, or the sites of a BED file. The
results are per read and anchor, so you can ask how two genes in view are
transcribed, and reads that span both anchors give the joint states.

- **Anchors**: **TSS** and **TES**, and **Genes in view**, **Picked genes** or
  **BED sites**.
- **Rule set**: one row per state. **Edit** sets its source layers, size range,
  window relative to the anchor (strand-aware), the test (overlap, span or
  centre in), the number of calls, an optional density, an optional span the
  read must cover, and an optional dependency on an earlier state. Rule sets
  are JSON files you load and save; the built-in example is illustrative, not
  tuned to any data.
- **Run** labels the reads. **Share of reads in each state** gives, per anchor
  and dataset, the reads in the state among the reads that can be evaluated,
  with a Wilson interval. **Joint states** lists the combinations at two
  anchors. **Select** on a row adds that state at that anchor to the
  selection, for Combinations, Associate and Filter.
- **State layers on the reads** (on by default) puts each state on the reads
  as a layer, `st_<id>`, for colours, metaprofiles, filters, Plots and
  Quantify. **Export TSV** saves the table. Files that already carry state
  layers are read as they are, without relabelling.

The same rules run headless in FiberHMM and from Python (`label_states`,
`quantify_states`).

![Find › State rules after a run: the rule set, the share of reads in each state per anchor and dataset, and the joint states](../images/feature-hub/state-rules.png)

## Sets: All feature sets

**All feature sets** is 3.1's **Hits** tab at full width. It lists every set the
browser knows, with a column per dataset: scans, Find classes, NFRs, nucleosome
geometries, SVs, peaks and Differences. The scope, filters, sort, paging and
**Use as** work as described in [The table](feature-hub.md#the-table) and
[Use as](feature-hub.md#use-as). Click a row to select that hit alone;
shift-click to add it to the selection.

![All feature sets in the full-window hub: the sets, the scope and the hits with a column per dataset](../images/feature-hub/workspace-sets.png)

## Compare

### Combinations

Combinations counts each present/absent combination of the selected classes,
per dataset.

- **Combination** table: the reads and their share among the reads callable for
  every class, with **Filter** on each row to keep those reads.
- Reads not covered by some class are counted on their own line and never as
  absent.
- **Prevalence per class**: the members among the reads with a call for it.
- **Not covered**: reads not callable for some class form their own group
  (**own group**) or are left out (**leave out**) when you cluster into
  combinations or quantify by selection.
- **Associate** card below the table: **Run all pairs** runs FiberHMM's M1
  co-occurrence for every pair of selected classes. The matrix shows each pair's
  odds ratio and q (red above 1, blue below), with the pair table beside it.
  **Full runs** opens the Associate tab.
- When a regularity geometry is selected, shares are matched on m6A density.
- **Cluster reads** clusters the reads into these combinations.

![Combinations for two selected footprint classes: reads and shares per combination, prevalence per class and pairwise association](../images/feature-hub/workspace-combinations.png)

### Associate

Associate runs FiberHMM's association tests between feature sets. The four
example questions, the builder and the result views are described in
[Associations](feature-hub.md#associations). Runs are kept with the session,
and the navigation shows how many there are.

![The Associate tab in the full-window hub: the example questions and the builder](../images/feature-hub/workspace-associate.png)

In the full window the selection's pair matrix sits beside the builder, so a
pair run and its odds ratios are in view while you set up other runs.

### Differential

Differential tests, feature by feature, whether the share of reads that are open,
members or carrying differs between two groups of reads. It used to be a Plots
type; since 3.2 it lives here.

- **Features**: the selection (the default when classes are selected), peaks,
  footprint classes, nucleosome geometries, or every hub set in view.
- **A against B**: two datasets (several per side for replicates), two clusters,
  or two read groups or selected classes. **Swap** exchanges the sides.
- **Test, strata and thresholds**: Fisher's exact or χ², density matching and
  replicate strata (CMH), the minimum reads per side, and the q and Δ
  thresholds the calls use.
- The result is a volcano plot, an MA plot and a table. Click a point or a locus
  to go there. Called features can go to the selection, a read filter or a
  clustering.
- **☆ Keep** puts the result in the Plots Gallery. A kept card opens back here
  with **Open in Hub**.
- **Clusters › Differences** keeps its view of what sets each cluster apart, and
  links here with two picked clusters preset.

Python: `run_differential(a, b, features=...)` computes the same table, and
`open_plot(type="differential")` opens this tab.

![Compare › Differential: features = the selection, A against B by dataset, the volcano, MA plot and table](../images/feature-hub/workspace-differential.png)

### Quantify

Quantify measures something per group straight from the reads. It shows the same
Quantify card as the metaprofile and the cluster profiles, on the same settings,
at full width.

- **Compare by**: **Selection**, datasets, clusters, clusters × datasets, or
  meta-locus pools.
- **Selection** groups the reads by the selected classes, per dataset. By
  default the groups are the first selected class's carriers and non-carriers
  (`G1+` / `G1−`). **groups from** picks another class or **every combination**
  of the selected classes, up to the class limit in the selection options.
  - Only reads callable for every selected class are grouped, as Combinations
    counts them, so a class's share in a group equals the share worked out from
    the Combinations rows.
  - Reads not callable for some class form a "Not covered" group, or are left
    out, as set under Combinations.
  - The default measures are the shares of the classes you did not group on.
    Layers, footprint families, NFRs and nucleosome measures can be added from
    the measure picker.
- **Bounds**: the windows set in the Quantify window panel, the region in
  view, the **selected hits**, or the sites of a meta-locus.
- **Windows** names the windows. **Set windows in the Quantify window panel ›**
  goes back to the reads with that panel open: Select window, **+ Window** and
  the x-axis act on the metaprofiles there.
- **Metaprofile** is the panel's own Metaprofile section: the metaprofile in
  the main view, and the relative axis band under it with its height.
  - With **Selected hits (N)**, each read and hit pair is one unit. **Hits: per
    read** counts each read once over the hits it covers.
  - Up to **Hits, at most** hits are used (200 by default), in selection order.
    Hits outside the view each read their own locus.
  - With a single hit, the result is the same as a window over that hit.
- Click a bar or a table row to show those reads in the panels. The chip undoes
  it.
- **Keep** and **Open in Plots** work as on the card.

Python:

- `set_quant_spec(comparison="selection", selection_group_by=[...])` and
  `set_quant_spec(bounds="hits")` set the open card.
- `quantify(comparison="selection")` and `quantify(spec, hits=[...])` compute
  the table.

![Compare › Quantify by selection: the first class's carriers vs non-carriers per dataset, the other classes' shares with Wilson intervals](../images/feature-hub/workspace-quantify.png)

## Apply: Overlay

Overlay aligns the patches of many loci and pools them per dataset, with
denominators, facets and a pile of molecules. The loci are the selected hits or
a whole set. The options are described in
[Overlaid patches](feature-hub.md#overlaid-patches).

![Overlay of the 21 accessibility peaks in view on the MSP layer: the aligned density with the molecules measured at each position](../images/feature-hub/workspace-overlay.png)

## The selection tray

The tray on the right of the full-window hub is the selection bar at full
size. It shows the same selection.

- **Selection**: the number of classes, **Clear**, and a chip per class with
  **×**. **+N not here**, **+N not combinable** and **+N peaks** follow the
  chips.
- One line per class: its layer, its name and the number of datasets.
- **On the reads**: **Filter**, **Cluster** (with the number of groups),
  **Sort**, **Split into panels**, **More…** and **Show reads (H)**. Each acts
  on the reads in the browser, and **Show reads** takes you there.
- **Compare**: a button per Compare and Apply tab.
- **Hits selected in All feature sets**: **Go to**, **Open** and **Clear**.
- **Saved**: the anchor sets, association runs and saved geometries.
- **Selection options…**, as on the selection bar.

![The selection tray with two footprint classes: chips, a line per class, the read actions, Compare and the saved sets](../images/feature-hub/tray.png)

## Docked beside the reads

Docked, the left navigation becomes a tab strip: **Footprints**, **NFRs**,
**Nucleosomes**, **State rules**, **Sets** and **Compare**.
Compare has a second strip: **Combinations**, **Associate** and **Overlay**.
Below the tab, a **Selection** card lists the selected classes and their
number of combinations, with links to each Compare tab and **Compare in Hub ⤢**
(or press **H**). The selection bar stays in the toolbar.

![The docked Feature hub beside the reads, on Compare › Combinations, with the Selection card and Compare in Hub](../images/feature-hub/workspace-docked.png)

## On a meta-locus

The hub is offered on a meta-locus. **Footprint classes** and **Combinations**
work there, with each read at each site as the unit. **NFR families**,
**Nucleosomes**, **State rules**, **All feature sets**, **Associate** and
**Overlay** read real genome coordinates, so on the pooled sites they are
disabled and say why. Open a site, or go back to the real locus,
to use them. See [Meta-locus](meta-locus.md).

## From Python

Every hub tab has a method on `BrowserClient`:

- [Feature hub](../jupyter-api.md#feature-hub): `set_hub_tab`, `get_hub_state`,
  `get_feature_sets`, `query_hits` and `run_overlay`.
- [Feature hub: Find, Compare and Quantify](../jupyter-api.md#feature-hub-find-compare-and-quantify-32):
  the selection (`select_classes`, `get_feature_selection`,
  `clear_feature_selection`), `get_combinations`, `run_association` and
  `run_differential`.

Figures don't draw the hub; its numbers come from these methods.
