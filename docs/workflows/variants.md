# Workflow: the Variants panel

[← Docs index](../index.md) · [← README](../../README.md)

Since FiberBrowser 3.2.1, everything about the variants in view is in one
docked panel: **Variants** (the pink tile in the rail's **Variants** group).
It follows the browser's core idea, **pool → find → compare**, with four tabs:

| Tab | The question it answers |
|---|---|
| **Find** | What varies here, and how does it differ between the datasets? |
| **Inspect** | What is this one variant: its carriers, its reads, its graph paths, its sequence, its evidence? |
| **Genotype** | How do the reads split by genotype at the selected variants? |
| **Compare** | Do the carriers differ from the non-carriers? |

The reads stay clean: the SV row (**Differences**) and the SNP channel stay as
data tracks on the reads, nothing floats over them, and every analysis action
opens Variants docked at the right tab.

![The rail: the Variants group holds one tile](../images/variants/rail.png)

The examples on this page use two synthetic datasets, **Sample A** and
**Sample B**, with a 1.5 kb deletion, a 400 bp insertion and two SNPs, and an
aligned plus lifted pair of one sample (**Sample A · aligned** and **Sample A ·
lifted**) with a graph package for the graph views.

## Coming from 3.2.0

- **One tile.** The **Insertion lens** and **Graph view** tiles are gone. The
  lens is **Inspect › Reads**, Identify is **Inspect › Sequence**, and the
  standalone graph view opens from **Inspect › Graph** or ⌘K **Graph view**.
  ⌘K **Insertion lens** opens Variants at Inspect › Reads.
- **SNPs and SVs are Find.** One table replaces the SNPs tab, the SVs tab and
  the lens's Insertions in view. **Combinations** is now **Genotype**.
- **No floating inspectors.** The Difference inspector and the graph inspector
  are docked in **Inspect › Evidence** and **Inspect › Graph**; the graph
  Quantify card is docked in **Compare**.
- **Sessions open in the new layout** (see [Sessions](#sessions)).
- **The 3.2.0 layout, for one release:** `?variants_classic=1` (see
  [The classic layout](#the-classic-layout)).

### Where each control went

| 3.2.0 | 3.2.1 |
|---|---|
| Variants › SNPs: Scan, Auto, Filters (MAF, depth, strands, base Q, MapQ, data), Show failing | Find: **Scan SNPs**, **Auto**, **Filters ▸** |
| Variants › SNPs table and its Split / Group buttons | Find's SNP rows (tick to select); **Group in this panel** and **Split into panels…** on Genotype |
| Variants › Combinations (source, partial, min fraction, H1/H2, split, group) | **Genotype** |
| Variants › SVs: evidence boxes | Find › **Evidence ▸** (shared by the whole panel) |
| Variants › SVs rows: Group, Split, SV combo, Require calls at all | Find's row **⋯** menu; Genotype |
| Variants › SVs: Open in lens, Inspect difference | A click on the row: Inspect › Reads (an insertion) or Evidence |
| Variants › SVs: SNP alleles | Inspect › Evidence (and the row menu's **SNP alleles**) |
| Insertion lens: summary, anchor, flank, evidence boxes, footprint groups, exports, Group by this insertion, Open carriers with the insert expanded | Inspect › **Reads** |
| Insertion lens › Identify | Inspect › **Sequence** |
| Insertion lens › Insertions in view | Find › **Insertions** |
| The floating Difference inspector | Inspect › **Evidence**; Saved differences from Find › **Saved (n)** |
| The floating graph inspector | Inspect › **Graph** |
| The floating graph Quantify card | **Compare** |
| Read menu **Open insertion lens**, SV row **Open this insertion in the lens** | Kept: they open Inspect › Reads |
| SV row and feature chip **Group** / **Split** | Kept: they run Genotype's action |
| Graph insertion menu **Inspect**, **Quantify this insertion…**, **Carriers** | Kept: Inspect › Graph, Compare, Genotype's action |
| Graph mode on dataset panels (Linear ⇄ Graph, pop-outs, members) | Unchanged |

## Find

**Find** pools every dataset in view: aligned BAMs, lifted datasets,
FiberHMM variant and SV layers (bigBed) and panels with their own reference
(pooled per reference). Each row is one variant, with a column per dataset.

![Find: two datasets pooled, an insertion, a deletion and a SNP; two rows ticked](../images/variants/find-pooled.png)

- **Kind chips**: All, SNPs, Indels, SVs, Insertions, Differences and Graph
  bubbles, with their counts. A chip shows only when its source exists.
- **Seen as**: where the variant was found: **SV** (the SV row), **SNP** (the
  SNP scan), **LIFT** (a live-lift difference) or **GRAPH** (a graph bubble).
  The same insertion seen in several places is one row (see
  [One variant, one row](#one-variant-one-row)).
- **Dataset columns**: the carrier share (SVs, differences, graph bubbles) or
  the minor-allele fraction (SNPs), with *n*. A cell that was not computed
  says why, for example *— (lifted: not scanned)*: SNP scans read aligned
  reads, so a lifted dataset has none.
- **Δ · q**: with two or more datasets, each dataset against the first: the
  difference in share and its q-value (the hub's Differential engine). They
  follow **Evidence ▸**, as the cells do.
- **Scan SNPs** scans every aligned dataset in view; **Auto** scans again when
  the view moves.
- **Filters ▸**: MAF ≥ (0.1), Depth ≥ (20), both strands (on), Base Q ≥ (20),
  MapQ ≥ (0), Data (Auto, Basecalls, DAF-safe) and **Show calls failing a
  filter**. The fold's summary shows the current values.
- **Evidence ▸**: who counts as a carrier, for the whole panel (see
  [The evidence policy](#the-evidence-policy)).
- **Saved (n)**: the session's saved difference splits.
- **Refresh** reads the view again.

![Filters ▸ and Evidence ▸ open](../images/variants/find-filters-evidence.png)

Ticking a row selects it: the selection is the browser's one selection, shared
with the hub, the selection bar and Python. A click on a row inspects it.

The row's **⋯** menu has **Go to**, **Copy**, **Group in this panel**,
**Split into panels…**, **Genotype ›**, **Compare ›** and, on an SV,
**Inspect reads**, **Inspect difference** and **SNP alleles**.

![A row's menu](../images/variants/find-row-menu.png)

The footer names the selection and offers **Genotype ›**, **Compare ›** and
**Show in Hub** (**H**).

On an aligned and a lifted dataset of one sample, the same insertion is seen as
an SV in the aligned reads, a difference in the lifted reads and a graph bubble
in the graph package, and it is one row:

![Find on an aligned and a lifted dataset of one sample: the insertion is seen as SV, LIFT and GRAPH](../images/variants/find-aligned-lifted.png)

## Inspect

**Inspect** shows one variant, the **focus**: a click on a Find row, a
⌘-click on the SV row or a difference, the graph's **Inspect**, or a hit's link
in the hub. The focus is separate from the selection, and both are saved with
the session.

The **variant card** gives the kind, size and locus, the zygosity when the
graph or the reads say it, the seen-as badges and the carriers in each dataset
(confirmed, reference and not covering). Its buttons are **Go to**, **Expand
in place**, **Show source span** (a lifted or graph variant) and **Copy
sequence**.

Below it, the views:

### Reads

The insertion lens (lime): the carriers drawn in the insertion's own
coordinates, left flank, insert, right flank, with the reference reads, the
consensus and every lens control and export (anchor, flank, footprint
groups, **Identify insertion**, Consensus FASTA, All inserts FASTA, Save PNG,
Profiles TSV). **Open carriers with the insert expanded** (Preview) opens the
alt-allele panel. A lifted difference's reads come from its molecule calls.

![Inspect › Reads: the variant card and the insertion lens](../images/variants/inspect-reads.png)

### Graph

With a graph package that covers the locus (stone): the graph inspector, the
paths through the bubble with each path's carriage (carried, absent, other
allele, unresolved) and its reads, the canonical lift difference, **Show
<dataset> as graph** (that panel's view mode), **Pop out hap…**, **Identify
this allele** and **Open graph view below the reads**.

![Inspect › Graph: the paths through the insertion and their carriers](../images/variants/inspect-graph.png)

**Reads + Graph** shows the lens and the paths together:

![Inspect › Reads + Graph](../images/variants/inspect-reads-graph.png)

Without a package or the graph helper, Graph says so and offers **Register a
graph package…** (a typed path; no file dialog). With **Show preview
features** off, the Graph view is hidden and a line says why.

![Inspect › Graph with no graph package for this locus](../images/variants/inspect-graph-empty.png)

### Sequence

Identify (see [Identify](../identify.md)): the lens's consensus, the observed
read (Evidence) or a graph allele (**Identify this allele** in Graph),
searched on this computer, with RepeatMasker naming and **Search Dfam
online…** after a confirmation.

![Inspect › Sequence: Identify](../images/variants/inspect-sequence.png)

### Evidence

The Difference inspector, docked: the difference, the observed bases, the
molecule calls (**Load molecule calls**, **Open detailed workspace**,
**Highlight carriers**, **Split by carrier**), the assembly comparison on a
lifted dataset, and for an SV the **SNP alleles** that travel with it
(**Select the linked SNPs**). See [Differences](differences.md#the-inspector).

![Inspect › Evidence: the Difference inspector docked in Variants](../images/variants/inspect-evidence.png)

### A SNP

A SNP's Inspect gives its allele counts per dataset, by strand and direction,
its DAF status, the SVs linked to it (**Find linked SVs**) and **Reads at the
site by allele**.

![Inspect on a SNP](../images/variants/inspect-snp.png)

## Genotype

**Genotype** groups the reads by their genotype at the selected variants,
with one engine for every kind: SNPs, SVs, lift differences and graph
bubbles, mixed. The chips at the top are the input (**+ add from Find**).

![Genotype: an insertion and a SNP, the groups and their reads per dataset](../images/variants/genotype.png)

- **Source**: **Selected variants** (default), **Informative SNPs**, **HP
  tag** or **Haplotype (lift / graph path)**.
- **Require calls at all selected** (on; off lets a read with a missing call
  into a group with **?**), **Min fraction** (0.02) and **Label H1 / H2**.
- **The table**: the genotype groups (`+` carrier, `−` reference, `?` no call),
  with the reads and the share in each dataset, then **Other** and **Not
  informative**.
- **Actions**: **Group in this panel**, **Split into panels…** (the ticked
  groups; the top 4 are ticked, it asks above 8 panels and opens at most 16),
  **Select reads**, **Keep only** and **Clear**.

![Split into panels…: one read panel per ticked genotype group](../images/variants/genotype-split.png)

Every old Group / Split button runs this action: the SV row's menu, the
toolbar's feature chip, the graph's Carriers submenu, the Difference
inspector's **Split by carrier** and the lens's **Group by this insertion**.
Genotype names the action that ran last.

The hub reads the same per-read genotypes, so **Hub › Combinations**,
**Associate** and **Quantify by selection** count the same reads as Genotype
when the same variants are selected:

![Hub › Combinations of the selected insertion and SNP](../images/variants/hub-combinations.png)

## Compare

**Compare** sets a variant's carriers against its non-carriers, in each
dataset, on one docked card. Open it from a Find row (**Compare ›**), the
footer or the graph's **Quantify this insertion…**.

![Compare: an insertion's carriers and non-carriers in two datasets](../images/variants/compare-native.png)

- **A native SV or a lift difference**: an insertion's interior is measured
  on the carriers' own inserted bases (the lens's alt-allele axis) and the
  non-carriers at the junction ± 150 bp; the flanks (500 bp) and the junction
  are the other parts. A deletion has no inserted sequence: its junction and
  flanks only.
- **A graph insertion**: the graph Quantify card, docked, with all its
  options.
- **Comparison**: carriers × dataset, or genotype group × dataset (from
  Genotype).
- **Measures**: opening ≥ 150 bp, accessibility, nucleosomes, TF, m6A, size
  band; bars, lines or a table with Wilson intervals, the tests, a TSV, and
  the profile along the insertion (scaled interior or true bp).
- **Take it further**: **Open in Hub › Quantify** (the selection as the
  comparison), **Differential** (two datasets, the selection as features) and
  **Associate with a class**.

![The profile along the insertion and the hand-offs to the hub](../images/variants/compare-handoffs.png)

![Compare on a graph insertion: the graph Quantify card, docked](../images/variants/compare-graph.png)

## One variant, one row

One insertion can be seen as an SV cluster in the aligned reads, a difference
in the lifted reads and a graph bubble. Variants gives each variant a key on
the target genome (chromosome, kind, boundary or span, length bucket; a SNV
also its alleles) and matches the three: reciprocal 50% overlap for spans,
boundaries within a short distance for points, and an SV to a graph allele by
boundary and allele length. The same rules run on the server for Find and for
Python. Variants that don't match stay separate rows, and the row says *not
matched*.

Small insertions with different inserted bases are different variants: `+T`
and `+G` at one position are two rows, and selection and Genotype compare the
reads by base. A small insertion's SNP id carries its bases
(`9000:ins:ref/+1:T`); 3.2.0 ids without them still load. A graph package
gives its small insertions their bases, and a lift difference of a haplotype
the package binds takes them when its assembly span is the graph path's (for
example a homozygous `+TTT` seen as the MAT and PAT differences and the graph
bubble is one row). An insertion whose bases are still unknown stays a separate
row in each dataset and haplotype (`unknown_insertion` = `separate`), and its
label names the haplotype (`INS +3 bp · MAT`); a known one shows its bases
(`INS +3 bp (+TTT)`).

## The evidence policy

One policy decides who counts as a carrier in Find, Inspect › Reads, Genotype
and Compare (and in the hub's per-read states of the selected variants):

| Reads | Default |
|---|---|
| Putative carriers (clipped at the variant) | counted |
| Conflicting carriers (the clip aligns elsewhere) | not counted |
| Ambiguous carriers (the clip fits more than one variant) | not counted |
| Duplicates | not counted |
| QC-fail reads | not counted |

Change the first three in Find › **Evidence ▸**; duplicates and QC-fail reads
follow the read track's settings, as everywhere in the browser. Genotype and
the variant card show the policy.
Each source keeps its own rule: SV evidence levels (see
[Structural variants](structural-variants.md#evidence-levels)), live-lift
molecule calls and graph path carriage.

**Hub counts in 3.2.1.** With the policy in the hub's per-read states, a
native SV's states follow the SV split (putative carriers count), and a lifted
variant gives one state per record key. So Hub › Combinations can count other
numbers than 3.2.0 did for the same SV. Python and sessions without a policy
keep 3.2.0's numbers.

## Graph is a view mode

Graph mode stays a view mode of dataset panels: **Linear ⇄ Graph**, pop-outs,
members, fold and join are unchanged (see [Graph mode](graph-mode.md)).
Variants › Inspect › Graph is where one variant's graph is inspected; **Show
<dataset> as graph** switches that panel's mode. The standalone graph view
panel has no tile; it opens from Inspect › Graph or ⌘K **Graph view**.

## Sessions

Sessions from 3.0, 3.1.x and 3.2.0 open in the new layout:

- A Variants panel and an Insertion lens panel become one Variants panel, at
  the tab of the panel that was focused (a lens → Inspect › Reads, Identify →
  Inspect › Sequence, SNPs or SVs → Find, Combinations → Genotype). Tabs that
  hold the other panel's state show a dot.
- A saved graph Quantify card opens Compare; a saved graph or difference
  inspector opens Inspect › Graph or Evidence.
- A 3.2.1 session still opens in 3.2.0: it also saves a lens panel when
  Inspect holds an insertion.

![A 3.2.0 session with Variants and the Insertion lens open: one panel, with dots on the merged tabs](../images/variants/session-migrated.png)

## The classic layout

`?variants_classic=1` in the address gives the 3.2.0 layout for one release:
the Variants panel with its SNPs, Combinations and SVs tabs, the Insertion lens
panel and tile, the Graph view tile, and the floating inspectors and Quantify
card. Sessions are not migrated under it. The choice is kept on this computer
until `?variants_classic=0`. It is independent of `?hub_workspace=0`. This
switch goes away in the next minor release.

![The classic (3.2.0) layout](../images/variants/classic.png)

## Python

Every Variants analysis has a `BrowserClient` method that sends the browser's
own request, so the numbers match the panel. The full reference, with the
defaults, is in [Jupyter API › Variants](../jupyter-api.md#variants-321).

```python
client.set_variants_tab("find", find_kind="svs")
rows = client.find_variants(kinds="all")                  # Find's pooled table
snps = client.scan_snps("sample_a", "chr3:1,000,000-1,050,000")
ins = {"chrom": "chr3", "pos": 1_020_310, "len": 310, "t": "I", "dataset": "sample_a"}
card = client.inspect_variant(ins)                         # the card: its Find row and carriers
client.select_variants([ins])                              # the one selection
client.select_variants(snps[snps.maf > 0.3], mode="add")
groups = client.genotype_groups()                          # Genotype's table
client.split_by_genotype(top=2)
table = client.quantify_variant(ins, part="interior")      # Compare
```

| Method | What it does |
|---|---|
| `set_variants_tab(tab, view=None, find_kind=None, focus=None, policy=None)`, `get_variants_state()` | Show a place in the panel; read its state |
| `find_variants(...)` | Find's pooled table |
| `scan_snps(...)` | The SNP scan |
| `inspect_variant(ref, ...)`, `carrier_status(ref)` | Inspect's card; any variant's carriers |
| `insertion_lens(ref, ...)`, `identify_insertion(ref, ...)` | Inspect › Reads and Sequence (a graph allele: its `graph-bubble` ref with `seq=` the allele's bases) |
| `variant_linkage(ref)` | The SNP alleles that travel with an SV |
| `open_alt_allele(ref)` | The insert-expanded panel's dataset (Preview) |
| `select_variants(refs)` | Tick variants in the one selection |
| `genotype_groups(...)`, `group_by_genotype(...)`, `split_by_genotype(...)` | Genotype |
| `quantify_variant(ref, ...)` | Compare |
| `lens_figure()` | Refused: the lens is drawn by the browser (Save PNG) |

`open_panel("insertion-lens")` (or `"lens"`, `"identify"`) opens Variants at
Inspect and returns a note; `open_panel("graph-view")` still opens the graph
view.
