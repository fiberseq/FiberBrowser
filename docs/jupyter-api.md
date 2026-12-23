# Jupyter / Python API

[← Docs index](index.md) · [← README](../README.md)

`browser_client.py` is a Python client for a running FiberBrowser. It works in
both directions: a notebook can navigate the live browser, pull reads and
analysis results, push filters, highlights, peaks, rules and settings, and
render figures; the browser keeps its viewport, selected reads, read order,
peaks, clusters, rules and settings synced back so Python can read them. The
methods call the same HTTP API as the UI, so notebook and browser results match.

For longer worked examples see [JUPYTER_INTEGRATION.md](../JUPYTER_INTEGRATION.md).
The HTTP endpoints themselves are covered in the
[Browser API guide](browser_api_guide.md).

## Connect

```python
import sys
sys.path.append("/path/to/FiberBrowser")      # the folder that holds browser_client.py

from browser_client import BrowserClient, connect

client = BrowserClient("http://localhost:8000")   # or: client = connect()
print(client.get_region())
```

`BrowserClient(url)` checks `/api/status` and raises `ConnectionError` if no
server answers.

## Quick example

```python
client.goto_gene("NAPA")
reads = client.get_reads()                     # DataFrame: id, intervals, n_footprints, ...

# Reproducible settings in the live browser
client.set_reproducibility(seed="paper-v1", analysis_cap=20000, display_cap=600, spanning=True)
client.set_visible_layers(tf=True, nuc=True, fire=False)
client.set_display_settings(fill_read_height=True, show_coverage_histogram=True)

# Highlight reads with many footprints
busy = reads[reads["n_footprints"] > 10]["id"].tolist()
client.highlight_reads(busy, color="#ff0000", label="many footprints")

# Export read statistics in the order shown in the browser
dataset_id = client.get_default_dataset_id()
order = client.get_browser_read_order(dataset_id)
client.save_read_stats_tsv("read_stats.tsv", {dataset_id: order})
```

## Headless server

`BrowserClient.headless(...)` starts a server in a subprocess, waits for it, and
returns a connected client. Use it as a context manager so the server stops at
the end. The Copilot is off by default in headless mode.

```python
with BrowserClient.headless(bam="footprints.bam", gtf="genes.gtf", fasta="genome.fa") as client:
    client.goto("chr19", 47_514_000, 47_518_000)
    peaks = client.scan_peaks()
    client.save_figure("region.png")
```

Without `with`, call `client.close()` to stop the server.

With no browser tab open, the settings you push from Python still reach
figures. The server keeps every `set_*` setting that changes a figure: read
filters, layers, metaprofile sources, layer colours, the read filter and
order, seed and caps. A figure drawn from the defaults starts from them, as an
open tab would have applied them. Options you pass to `figure()` still win. A
figure of an open tab's view, or of a session, is drawn exactly as that view
or session is.

```python
with BrowserClient.headless(bam="footprints.bam") as client:
    client.set_read_filters(all_reads=True, show_qc_fail=True)   # Min footprints: all reads, including uncalled
    client.set_layer_colors(nuc="#4b5563", tf="#dc2626")
    client.set_metaprofile_layers(fire=False)
    client.save_view("region.pdf", "chr19:47,514,000-47,518,000")
```

## Figures

| Call | Output |
|------|--------|
| `figure(region=None, *, format='png', scale=2.0, session=None, ...)` | Bytes of a PNG, SVG or PDF of the browser's view (the **Export** button). By default the open tab's current view; pass `region="chr1:1-2000"` for another region with the same setup, or `session=` (path or dict) to render a saved session. |
| `save_view(filepath, region=None, **kwargs)` | `figure()` written to a file; format from the extension. |
| `render_view(region=None, **kwargs)` | `figure()` as a PIL image, for display in Jupyter. |
| `render(chrom=None, start=None, end=None, ...)` | A PIL image drawn on the server from the tab's state (or defaults). |
| `save_figure(filepath, **render_kwargs)` | `render()` written to a file. |

```python
client.save_view("fig1a.pdf")                                   # what the browser shows
client.save_view("fig1b.png", "chr19:47,514,000-47,518,000", scale=4)
client.save_view("fig1c.svg", session="figure1.json")
```

`figure()` uses `engine="headless"` (drawn in Python on the server) by default.
`engine="browser"` drives the real app in headless Chromium and needs Node and
Playwright.

## Scripted figures (headless)

Re-render single-molecule panels from a saved session by script, with no browser, Node or
Playwright. Nothing below changes a figure unless you ask for it: a session renders exactly
as before (a regression test compares every PDF stream with a render made before these
options existed).

### Options of `figure()` (headless engine)

| Option | Effect |
|--------|--------|
| `spanning_only=True/False` | Only reads spanning the region, or all overlapping reads (else the session's setting). |
| `sample_seed="S"` | Which reads a panel draws when it has more reads than it shows (else the session's seed). The same seed draws the same reads. |
| `max_reads=N` or `{"ds1": 200, "Sample B": 150}` | Reads per panel; a dict sets them per dataset (dataset id, panel id or label). |
| `metaprofile_axis={"mode": "relative", "anchor": "centre"}` | The metaprofiles' x-axis for this figure, over the view's own (keys as `set_metaprofile_axis`, plus `ruler`, `ruler_height`): a relative axis band under each metaprofile. The browser engine refuses it (it draws the tab as it is). |
| `hide_tracks=["sv"]` | Leave rows out of every panel: `sv` (the "SV · in loaded reads" strip, also in sessions saved before it was its own row), `sv_marks` (all SV display, strip and per-read marks), `coverage`, `axis`, `gene`, `header`, `fire`, `sequence`, `consensus`, `composite`, `annotation`, `composite-<id>`. |
| `annotations={...}` | BED overlay, opening-width classes, side statistics (below). |
| `page_size="180x120mm"`, `page_fit="contain"` | Physical page size (`mm`, `cm`, `in`, `pt`; `"180mm"` keeps the aspect ratio) and fit: `contain` (uniform scale, top-left), `width` (fill the width, height follows), `height`, `stretch` (fill both; distorts). |
| `min_font_pt=6` | Raise every text label below 6 pt *on the final page* to 6 pt. |
| `raster_dpi=600` | Read rasters at 600 px per inch of the final page (PDF/SVG; default 2 px per CSS px). For PNG, the image resolution (300 dpi with a `page_size` and no `raster_dpi`). |
| `pdf_fonts="truetype"` | Embed TrueType fonts (matplotlib's `pdf.fonttype 42`): text stays text, editable in Illustrator. Arial or Liberation Sans (Helvetica metrics) are preferred, else DejaVu Sans; `FIBERBROWSER_FIGURE_FONT` (and `_BOLD`, `_ITALIC`, `_BOLDITALIC`, `_MONO`) name a `.ttf`. The default `standard` keeps the base-14 Helvetica. Reads are always an embedded raster. |
| `return_manifest=True` | Return `(bytes, manifest)`: per panel, reads drawn and loaded, cluster sizes, annotation statistics; `manifest_read_ids=True` adds the drawn read ids in row order. |

A session can carry the same options in a `headless_figure` block; the call's own
arguments win. The browser ignores the block (and drops it if it saves the session again).

```json
"headless_figure": {"sample_seed": "fig2", "spanning_only": true, "max_reads": {"ds1": 200},
                    "hide_tracks": ["sv"], "page_size": "180x120mm", "min_font_pt": 6,
                    "raster_dpi": 600, "pdf_fonts": "truetype"}
```

```python
with BrowserClient.headless(gtf="genes.gtf", fasta="genome.fa") as client:
    pdf, manifest = client.figure(session="fig.json", load_session=True, format="pdf",
                                  sample_seed="fig2", spanning_only=True, hide_tracks=["sv"],
                                  page_size="180x120mm", min_font_pt=6, raster_dpi=600,
                                  pdf_fonts="truetype", return_manifest=True)
```

### Re-clustering on new data

Cluster assignments in a session are keyed by read name, so they do not survive re-called or
deduplicated data. `recluster_session()` clusters the region again with a fixed method, k
and seed through the browser's joint region clustering with `balance_windows` (one pooled
fit; each panel contributes the same number of reads to a k-means/minibatch fit), then
stores the assignments in a copy of the session:

```python
reply = client.recluster_session("fig.json", method="kmeans", k=6, seed="fig2",
                                 features=[(1_200, 1_500)],   # default: the whole region
                                 out_session="fig.reclustered.json", out_tsv="fig.clusters.tsv")
client.save_view("fig.pdf", session=reply["session"], load_session=True)
```

- The same seed, data and options give the same assignments. Labels are canonical: 0 is the
  cluster with the most reads over all panels (ties: the smallest read id).
- Only reads covering every feature are clustered, and a clustered panel shows only those.
- The session's saved quality and signal filters apply. Its read order, cluster focus, read
  filter, selection and cluster tree for those panels are cleared;
  `session["headless_cluster"]` records the parameters and counts.
- `out_tsv` writes `panel, dataset_id, dataset_label, read_id, cluster` and
  `<name>.counts.tsv` (`panel, dataset_id, dataset_label, cluster, reads, fraction`).

### Annotation overlays

```python
annotations = {
    "bed": "regions.bed",            # or "intervals": [["chr2L", 100, 400, "CRM 1"], ...]
    "draw": "both",                  # "track" (labelled row above the reads), "through" (boxes over the reads), "none"
    "target": "CRM 1",               # interval for classes and stats: BED name, index in view, or [start, end]
    "patch_layer": "msp",            # the read layer that counts as the accessible patch
    "classes": True,                 # or {"thresholds": [175, 300, 500], "names": [...], "colors": [...]}
    "stats": True,                   # or {"per": "panel" | "cluster" | "both", "position": "right", "size": 9}
}
```

- **Accessible patch.** An interval of the read's `patch_layer` layer: by default `msp`, the
  methylation-sensitive patches (the `as`/`al` tags, the `msp` MA layer, or an `_msp` bigBed).
  If no drawn read carries that layer in the view, the figure fails rather than reporting 100%
  "no opening".
- **Opening width and class.** Among the patches overlapping the target (half-open: patch start
  < target end and patch end > target start), the widest counts, and its width is the whole
  patch length, not the overlap (patches are read over the target ± `patch_window` bp, default
  5000, so one running past the view keeps its length). Class *i* holds widths in [threshold *i*−1, threshold *i*).
  The defaults are < 175 bp, 175–300 bp ("potentiated"), 300–500 bp ("merged") and ≥ 500 bp
  ("actuated"); names, thresholds and colours are parameters. The patch is painted over the read
  in its class colour.
- **No opening.** Among reads spanning the target (one aligned block covers the whole target),
  those with no patch overlapping it. The side label shows `n` (spanning reads) and the
  percentage with no opening, per panel and per cluster; drawn reads that do not span the target
  are counted as `not_spanning` and left out of both. A cluster too short for its label keeps
  its numbers in the manifest only.

### `fiberbrowser render`

```
python -m fiberbrowser render SESSION.json --out panel.pdf \
    [--gtf genes.gtf --fasta genome.fa --remap /old/prefix/=/new/prefix/] \
    [--seed S --spanning-only --max-reads 200 | --max-reads ds1=200] \
    [--size 180x120mm --fit contain --hide sv --dpi 600 --min-font 6 --fonts truetype] \
    [--recluster kmeans:6 --cluster-features crm.bed --cluster-tsv clusters.tsv] \
    [--bed crm.bed --target "CRM 1" --classes --stats] [--hash fast]
```

(`fiberbrowser render ...` once installed; from a source snapshot run it from the snapshot's
folder.) The format follows the extension. With no options the file is byte-identical to
`figure(session=..., load_session=True)`. `--remap` rewrites path prefixes (repeatable; the
longest wins), then every file the session opens (and each BAM index) is checked: a missing
file or a cloud placeholder stops the run with a list (exit 2). Placeholders are found from
`stat` data only, so checking never starts a download: a zero-size file, the macOS
`SF_DATALESS` flag (File Provider online-only files, as Dropbox and Google Drive under
`~/Library/CloudStorage` use), a non-empty file with no allocated blocks, the Windows
`OFFLINE`/`RECALL_ON_OPEN`/`RECALL_ON_DATA_ACCESS` attributes, and the same attributes through
`powershell.exe` for `/mnt/<drive>/` paths on WSL. From Python:
`fiberbrowser.scripted.remap_session(session, {old: new})` and
`fiberbrowser.scripted.render_session(session, "panel.pdf", gtf=..., fasta=..., **figure options)`.

Each render writes `<out>.receipt.json`: the FiberBrowser version and git commit (from git,
from the stamp a `git archive` snapshot carries, or `$FIBERBROWSER_GIT`), the session file's
sha256 and the sha256 of the session as rendered, every input file (path, size, mtime, and
sha256, or with `--hash fast` a hash of the size and first and last MiB), the seed, the options,
the re-clustering parameters, and per-panel read counts (`--read-ids` adds the drawn read ids).

Figures draw the read view: axis, peaks, reads, genes, sequence and composite
tracks such as the metaprofile. Charts the browser draws itself are not
figures, with either engine:

- Plots and Gallery cards
- the Quantify card
- the Clusters panel's profiles and legends
- the Feature hub's views (Overview, feature sets, Combinations, Associate, Overlay)
- other analysis panels

Export those from the browser with their own Save buttons. A render request
that names one (`tracks=["plots"]`, `"quantify"`, `"gallery"`, `"panels"`, `"hub"`) gets
an error that says so; `figure(tracks=[...])` passes the list to the headless engine, which refuses them the
same way. You can still script them in the open browser:
`open_plot` and `keep_plot` (Plots), `set_window_quant` (Quantify). The browser
leaves the Quantify window band and its relative-axis strip out of the main
track's exports, and headless figures match that.

## Pooled loci (meta-locus) from Python and the command line

A meta-locus pools a BED file's sites into one virtual locus: each site's reads are
aligned on its anchor (the start, centre or end, strand-aware: the start of a
minus-strand site is its right end), minus-strand sites are flipped, and the axis runs
−flank…+flank. Each read–site pair is one observation, as in the browser: a read that
overlaps two sites' windows is a row in each (its id then ends in `#site<N>`).

Everything below runs headless, with no browser tab, and gives what the browser shows
for the same pool, seed and count:

- **Figures** draw the browser's working set (the same read ids), aligned on the anchor,
  with the metaprofile.
- **Re-clustering** clusters that working set.
- **Quantify** gives the Quantify card's table.
- **The metaprofile export** gives the curves the read track draws.

The open browser's own view of a pool is never changed by a script.

### The pool: a spec, a pool id or a saved session

| Field | Meaning (default) |
|-------|-------------------|
| `bed` | The sites BED (path on the server). |
| `anchor` | `"start"` (TSS), `"centre"` or `"end"`, strand-aware (`"centre"`). |
| `flank_bp` | bp each side of the anchor (10000; at most 50000). |
| `datasets` | Dataset ids to pool (every loaded BAM). |
| `seed`, `count` | The working set: the browser's seed and size (1, 2000). |
| `window` | Figures: draw only `[from, to]` bp from the anchor (the whole window). |
| `extra_entries` | Reads Find more / Keep workspace full added (`[[dataset, read name, site], ...]`). |
| `policy`, `count_unit`, `anchor_mark`, `wait_s` | Pool rule (`per_site`), the receipt's unit word, the axis anchor mark (on), how long to wait for a build (900 s). |

Instead of a spec, pass a pool id (`start_meta_locus_pool`) or a session saved on a
meta-locus view. A session rebuilds or reuses its pool from the saved spec. If its BED
has moved, the call fails and names the remap helper: use
`fiberbrowser.scripted.remap_session` or `--remap OLD=NEW`. The pool id depends on the
files' paths and dates, so a session from another computer gets a new contig, and every
place the session names the old one is renamed.

What a figure leaves out, as the browser does on a meta-locus: reference sequence,
genes, primers, Micro-C, the SV row, capture, and external and annotation tracks. These
need a real genome position. Metaprofiles stay.

### Figures

```python
with BrowserClient.headless(dataset=["data.bam:sample"]) as client:
    spec = {"bed": "sites.bed", "anchor": "start", "flank_bp": 2000, "seed": 1, "count": 2000}
    pdf, manifest = client.figure(meta_locus=spec, format="pdf", page_size="180x120mm",
                                  min_font_pt=6, raster_dpi=600, pdf_fonts="truetype",
                                  hide_tracks=["coverage"], return_manifest=True)
    manifest["meta_locus"]   # BED sha256, anchor, flank, datasets, sites, read-site pairs, seed, count, spec hash
```

- **What each panel draws.** Its dataset's whole share of the working set; `max_reads`
  caps it. The metaprofile is computed from the reads the browser uses for it.
- **Options.** Print sizing, minimum font, DPI, real text, `hide_tracks` and the layer
  colours (a session's own colours too) work as in other figures.
- **The axis.** It shows the pool's label, the anchor word at 0 (TSS, centre or end) and
  a small anchor mark.

### Re-clustering a pool

```python
reply = client.recluster_session(None, meta_locus=spec, method="kmeans", k=4, seed="fig",
                                 features_relative=[(-300, 100)],   # default: the anchor ± anchor_window (500 bp)
                                 out_session="pool.clusters.json", out_tsv="pool.clusters.tsv")
```

- **Determinism.** The same seed, data and options always give the same assignments.
  Labels are canonical: 0 is the largest cluster.
- **The TSV.** Its rows are read–site pairs, with columns `read_site_key`, `read_name`,
  `site`, `site_name`, `site_chrom` and `site_strand` after the usual ones. Per-cluster
  counts go to `<name>.counts.tsv`.
- **The session.** The returned session sits on the pool's contig with its seed, count
  and added reads, in the form the browser saves a meta-locus session, and holds the
  clusters. Figures and Quantify read them.

### Numbers: Quantify a window and the metaprofile

```python
q = client.quantify_window(bounds={"meta_locus": spec, "window": [-200, 50]},
                           measures=["layer:nuc", "layer:tf", "size:band"],
                           comparison="clusters", seed=1, out_tsv="window.tsv")
prof = client.get_meta_locus_profile(spec, seed=1, count=2000, channels=["nuc", "tf"],
                                     out_tsv="profile.tsv")
q2 = client.quantify_window(bounds={"session": "pool.clusters.json", "window": [-200, 50]},
                            measures=["layer:nuc"], value="enrichment", compare="diff")
```

**`quantify_window`** gives the Quantify card's table. It uses the card's own engine,
ported to Python and pinned to the browser's by a golden file both test suites compute
(`tests/test_window_quant_twin.py`, `pythonTwinGolden.test.ts`):

- **Rows.** Measures × groups, with n reads, value, 95% interval, enrichment, comparison
  with a reference group, and the equal-shares test with BH.
- **Intervals.** Wilson for shares of reads; otherwise the seeded Poisson bootstrap over
  read–site pairs, with the same seeds as the browser.
- **Which reads.** The same rules as the card. Layers use curve units, from each panel's
  profile reads. Where the browser draws the server's metaprofile (one dataset,
  unclustered), they use a fresh seeded sample in exact bp.
- **Read filters.** Every read comes from the reads the read track shows: Min footprints
  (`min_footprints=`, default the session's, else 5; `-1` is "All reads, including
  uncalled"), spanning reads only, duplicates, QC-fail and footprint quality. The answer's
  `read_basis` and the TSV header say it in one line, e.g. "4,560 reads (Min footprints 5)".
- **Comparisons.** `clusters` (datasets when nothing is clustered), `datasets`,
  `clusters-datasets` or `pools`.
- **Other settings.** Every QuantSpec field is a keyword: `value`, `baseline`, `form`,
  `compare`, `reference`, `stat`, `ci`, `resamples`, `boot_seed`, `layer_units`,
  `read_source`, `size_from`/`size_to`. The QuantSpec's own `bounds` (`"window"`,
  `"region"` or `"sites"`) goes in `spec={"bounds": "sites"}`, because the `bounds`
  argument names the place.
- **Which panels.** The panels the card reads: the selected panels and their link groups,
  or every dataset panel, at the active view. Panels at another locus or on another
  reference are left out, as in the browser. Collapsed panels are not drawn headlessly, so
  they are left out too, and the answer (`left_out`) and the TSV header name them.
  Live-lifted datasets aren't quantified yet, as in the browser's card and Plots: the
  answer lists them in `lifted_left_out`, and the TSV header says so. A
  session gives its saved selection. It does not save per-panel navigation history, so
  the first visible panel is the active one, as after a reload; the open tab's live view
  carries it. The session's saved quality and signal filters apply.
- **Browser-side measures.** Footprint and NFR families, geometries and the regularity
  score need runs in the browser. Asking for one is an error that says so.

**`get_meta_locus_profile`** gives per-bin values per channel and group: `all`,
`dataset:<id>` and `cluster:<c>`. Each bin has its position in bp from the anchor and the
reads covering it. The values equal the curve the figure draws. Where the browser draws
the server's metaprofile (one dataset, unclustered), the export is that profile, with
`reads_covering` given as `NA`. With a session, `seed` and `count` set another working set
of the session's own pool.

### Command line

```
fiberbrowser render --bed sites.bed --anchor start --flank 2000 --seed 1 --count 2000 \
    --bam data.bam:sample --out pool.pdf [--size 180x120mm --min-font 6 --dpi 600 --fonts truetype] \
    [--recluster kmeans:4 --cluster-window -300,100 --cluster-tsv clusters.tsv --save-session pool.json]
fiberbrowser render pool.json --out pool.pdf          # a session saved on a meta-locus view
fiberbrowser quantify pool.json --out window.tsv --window -200,50 \
    --measures layer:nuc,layer:tf --value enrichment --profile profile.tsv
fiberbrowser quantify --bed sites.bed --anchor start --flank 2000 --bam data.bam --out window.tsv \
    --window -200,50 --comparison datasets
```

- **What turns pooled loci on.** Any of `--anchor`, `--flank`, `--count` or `--sites`.
  Then `--bed` names the sites and `--seed` is the working set's (an integer). BED
  overlays are not available on a meta-locus.
- **Datasets.** Without a session, `--bam PATH[:LABEL]` (repeatable) loads them.
- **Receipts.** Each output gets `<out>.receipt.json`:
  - the BED's sha256, the anchor, flank and datasets;
  - the pool's size (sites, read–site pairs), the seed and count;
  - the pool spec's hash (portable: it does not depend on paths or file dates);
  - every input file's sha256;
  - for `quantify`, the bounds, the read source and the table.

## Panels

`open_panel(panel_type)` and `close_panel(panel_type)` accept a panel id or an
alias. `known_panel_types()` lists the ids. A retired Insertion lens name (`insertion-lens`, `lens`, ...) closes what
it opens: the Variants panel, or the Insertion lens panel in a browser with `?variants_classic=1`:

| Panel on screen | Id | Some aliases |
|-----------------|----|--------------|
| Clusters | `cluster-detail` | `clusters`, `cluster` |
| Rules | `cluster-features` | `rules`, `analysis-rules` |
| Co-accessibility (opens Plots on a co-accessibility plot since 3.1) | `co-accessibility` | `coacc` |
| Footprints (3.2: the hub's Footprint classes tab) | `footprint-analysis` | `footprints`, `footprint-classes` |
| NFRs (analysis features pack; 3.2: the hub's NFR families tab) | `accessibility` | `nfrs`, `nfr`, `nfr-families` |
| Peak Detection | `peak-detection` | `peaks` |
| Transcription (removed in 3.2: opens the hub's State rules tab) | `transcription-state` | `transcription` |
| Labeling | `colormap` | `labeling`, `quality` |
| Read Stats | `read-stats` | `stats`, `reads` |
| Tracks | `track-browser` | `tracks` |
| Annotations | `annotations` | `annotation` |
| Contacts | `contact-map` | `contact`, `dafc`, `microc` |
| Primers | `primer-design` | `primers` |
| Capture Regions | `capture` | |
| Tutorial (no rail tile since 3.2: the Help menu, the ⋮ menu and ⌘K open it) | `history` | |
| Regions | `circular-genome` | `plasmid`, `navigator`, `circular` |
| Layout | `dataset-layout` | `layout` |
| Nucleosomes (3.2: the hub's Nucleosomes tab) | `nucleosomes` | `nuc`, `nucleosome` |
| Find sequence | `sequence-search` | `find-sequence`, `sequence` |
| Variants (3.2.1: Find, Inspect, Genotype, Compare) | `variants` | `snps`, `svs`, `genotype` |
| Insertion lens (3.2.1: Variants › Inspect › Reads; opens Variants there, with a `note`) | `insertion-lens` | `insertion`, `insertions`, `lens`, `identify` |
| Graph view (3.2.1: no rail tile; ⌘K and scripts open it) | `graph-view` | `graph` |
| Feature hub | `feature-hub` | `hub` |
| Quantify window | `quantify-window` | `quantify`, `window-quant` (also `open_quantify()`) |

`open_panel` opens a panel whatever the rail shows: a panel in a folded rail
group opens, and its group unfolds while it is open.

In 3.2, Footprints, NFRs and Nucleosomes are the hub's Find tabs:
`open_panel('footprint-analysis' | 'accessibility' | 'nucleosomes')` (or an alias)
opens the docked Feature hub at that tab, never the full window, and
`get_hub_state()["active"]` names the tab. The Transcription panel was removed in
3.2: `open_panel('transcription-state')` opens Find › State rules (the same as
`set_hub_tab('state-rules')`). A browser that turned the hub workspace off
(`?hub_workspace=0`, kept for 3.2.x only) opens them as panels, as in 3.1.

In 3.2.1 the Insertion lens is Variants › Inspect › Reads (Identify is Inspect ›
Sequence, Insertions in view is Find › Insertions). `normalize_panel_type()` names
the lens's ids and aliases `variants`; `open_panel('insertion-lens')` (or `lens`,
`insertion`, `insertions`, `identify`) opens the Variants panel at Inspect and its
reply carries a `note` saying so. A browser with the classic Variants layout
(`?variants_classic=1`, kept for 3.2.x only; independent of `?hub_workspace=0`)
opens the Insertion lens panel as in 3.2.0. `open_panel('graph-view')` still opens
the standalone graph view, which has no rail tile in 3.2.1.

**Not in the client (per-viewer preferences).** The rail's group folds
(Find, Reads, Variants, Compare, Data, View, Tools; the header of each folds it
to a colour strip), the "keep the open panel's group unfolded" switch and the
rail-or-strip launcher choice belong to the person at that browser. They are
kept in that browser's local storage, not in the session, so a notebook or a
headless figure has nothing to set and `BrowserClient` has no method for them.

Plots and the feature hub's workspace cover the reads instead of opening in the
strip. They are workspaces, not panels: use `set_workspace("plots")`, `"hub"`
or `"browser"`, or `open_plot(...)`. The hub workspace is on in 3.2; a browser
that turned it off (`?hub_workspace=0`, kept for 3.2.x only) stays on the reads.

## Method reference

All methods are on `BrowserClient`. Region arguments (`chrom`, `start`, `end`)
default to the browser's current view when omitted. Most analysis methods take
`dataset_id` / `dataset_ids` (default: the first loaded dataset), `spanning`
(only reads covering the whole region), and `sample_seed` (reproducible
sampling). Long signatures are shortened with `…`; use `help(client.method)` for
the full argument list and docstring.

### Connection and status

| Method | Description |
|--------|-------------|
| `headless(bam=None, gtf=None, fasta=None, fire=None, dataset=None, port=None, timeout=30, quiet=True, …, **kwargs)` *(class method)* | Start a FiberBrowser server as a subprocess and connect to it. |
| `close()` | Close the HTTP session and shut down the headless server subprocess (if any). |
| `get_status()` | Get browser status info. |
| `get_region()` | Get the current viewport region. |
| `get_live_view()` | What the open browser tab shows (region, track-area size, age). |
| `refresh()` | Force browser to refresh the current view. |
| `clear_all()` | Clear all Jupyter-controlled state (highlights, ordering, markers, etc.). |
| `clear_cache()` | Clear all server-side read caches to force fresh data loading. |
| `get_cache_status()` | Get cache directory and per-genome cache status. |

### Navigation

| Method | Description |
|--------|-------------|
| `goto(chrom, start, end)` | Navigate the browser to a specific region. |
| `goto_gene(gene_name, padding=2000)` | Navigate to a gene by name. |
| `autozoom(distance=1000, chrom=None, start=None, end=None, spanning=False, **kwargs)` | Find the optimal window that maximizes spanning reads. |
| `queue_browser_actions(actions, label='Python')` | Queue UI-equivalent actions for the active browser frontend to execute. |
| `drive_browser(*, session=None, seed=None, analysis_cap=None, display_cap=None, spanning=None, peaks=None, …)` | Apply a reproducible browser state bundle from a notebook. |

### Datasets, files and sessions

| Method | Description |
|--------|-------------|
| `get_datasets()` | Get list of loaded datasets. |
| `get_default_dataset_id()` | Return the first loaded dataset ID, or None when no dataset is loaded. |
| `resolve_dataset_id(dataset_id=None)` | Resolve omitted or legacy `primary` aliases to the first loaded dataset. |
| `add_dataset(path=None, paths=None, url=None, label=None)` | Add a new dataset (BAM, BigBed file(s), or remote URL). |
| `add_dataset_url(url, label=None)` | Add a remote BAM/BigBed dataset via the URL convenience endpoint. |
| `remove_dataset(dataset_id)` | Remove a dataset. |
| `refresh_dataset_capabilities(dataset_id=None)` | Re-detect a loaded dataset's available layers and clear stale read caches. |
| `merge_datasets(dataset_ids, merged_label=None)` | Merge multiple datasets into one combined view. |
| `unmerge_datasets(dataset_id)` | Unmerge a previously merged dataset. |
| `diagnose_bam(bam_path=None, dataset_idx=None, chrom=None, limit=10)` | Diagnose BAM file tags and capabilities. |
| `load_folder(path)` | Load a folder dataset via the same endpoint used by the UI. |
| `pick_folder()` | Open the backend folder picker. |
| `pick_file(file_type='gtf')` | Open the backend file picker for a specific file type. |
| `pick_dataset()` | Pick one or more dataset files. |
| `pick_any_file()` | Pick one or more supported data files. |
| `pick_overlay_file(overlay_type=None)` | Pick an overlay file, optionally constrained by overlay type. |
| `pick_annotation_file()` | Pick an annotation BigBed file. |
| `pick_file_primer(file_type)` | Pick primer-design support files (`fasta` or `blast`). |
| `upload_file(file_path)` | Upload a local file to the browser process. |
| `save_session(filepath, chrom=None, start=None, end=None, include_frontend_state=True, include_checkpoints=False)` | Export the current browser session to a JSON file (atomically replaced). Set `include_checkpoints=True` to write a v3.0 envelope bundling all retained checkpoints and deduplicated objects of the current project. |
| `load_session(filepath, path_mapping=None, search_root=None, import_checkpoints=True, safety_checkpoint=True, expected_generation=None, expected_project_id=None)` | Import a browser session from a JSON file. For v3.0 files, `import_checkpoints=True` (default) stages and imports checkpoints into a fresh local project (leaving existing projects untouched); set `import_checkpoints=False` to restore only the active view. `path_mapping`/`search_root` relinks the active session on import; immutable historical checkpoints retain their original paths and are relinked on restore via `check_checkpoint_files` and `restore_checkpoint` with `path_mapping`. By default (`safety_checkpoint=True`), captures a deduplicated automatic safety backup of a populated workspace (including dataset-free gallery/catalog/track work) and carries both the initiating generation and project identity into the import (pass `safety_checkpoint=False` to opt out). |
| `check_session_files(filepath, search_root=None, mapping=None)` | List a session's input files and whether each exists on this computer. |
| `get_session_manifest()` | Return the latest browser-synced reproducibility/session manifest. |
| `save_session_manifest(filepath, text=False)` | Save the latest session manifest as JSON or a simple text report. |
| `format_session_manifest(manifest)` *(static)* | Format a browser session manifest for lab notes or methods sections. |

### Reference genome, genes and sequence

| Method | Description |
|--------|-------------|
| `get_genomes()` | Get list of available online genomes. |
| `load_genome(genome_id, confirm_large=False, progress=None)` | Load an online genome (remote FASTA + cached GTF). A download over the warning size answers `needs_confirmation` until `confirm_large=True`. `progress(status)` hears of the download (see `genome_download_progress`); returning `False` cancels it. |
| `genome_download_progress(genome_id)` | A registry genome's download while it loads: `state`, `run`, `stage` (`downloading`, `decompressing`, `indexing`), `item` (`sequence` or `genes`), `bytes`, `total` (None when the server does not say), `rate` (bytes/s), `url` (scheme, host and path only). |
| `cancel_genome_download(genome_id, run=None)` | Stop the genome's running download. The partial file is removed, the pending load or reset answers `cancelled`, and the loaded reference and annotation stay. `run` (from `genome_download_progress`) stops only that download, never a later one. |
| `get_annotation_status()` | Whether the reference has a gene annotation, and what can load one: `downloadable` (the catalog annotation; load it with `reset_annotation(target["genome_id"])`) or `can_upload_gtf` (a local FASTA: give one with `load_gtf`). The browser's "No genes loaded" prompt decides the same way. |
| `reset_annotation(genome_id, confirm_large=False, progress=None)` | Use the registry genome's own annotation in place of the loaded one ("Reset to dm6 genes"); the FASTA stays. `progress(status)` hears of the download and indexing; returning `False` cancels it and the loaded annotation stays. |
| `attach_panel_genome(dataset_ids, genome_id=None, fasta_path=None, gtf_path=None, contigs=False, span=10000, confirm_large=False, progress=None)` | Give datasets a reference of their own beside the main genome. A registry download over the warning size answers `needs_confirmation` until `confirm_large=True` (its annotation: the sequence is attached without genes meanwhile). `progress(status)` hears of a registry genome's download, as in `load_genome`. |
| `detach_panel_genome(dataset_ids)` | These datasets use the main genome again. |
| `get_recent_genomes(limit=None)` | Pinned genomes (in pin order) and recent ones, each with a `key`. Local work only. |
| `open_recent_genome(key, confirm_large=False, progress=None)` | Load a pinned or recent genome in one step (a registry genome with its annotation, or a local FASTA with its paired annotation). `progress(status)` hears of a registry genome's download, as in `load_genome`. |
| `pin_genome(key, pinned=True)` / `unpin_genome(key)` | Pin or unpin a recent genome. |
| `reorder_pinned_genomes(keys)` | Put the pinned genomes in this order. |
| `remove_recent_genome(key)` / `clear_recent_genomes()` | Forget one recent genome, or every unpinned one. |
| `load_fasta(path)` | Load a reference FASTA file at runtime. |
| `set_fasta(fasta_path)` | Set reference genome FASTA file for sequence extraction. |
| `load_gtf(path)` | Load a GTF or GFF3 annotation file. |
| `remove_gtf()` | Remove loaded GTF annotations. |
| `get_chroms()` | Get list of chromosomes with sizes. |
| `get_genes(chrom=None, start=None, end=None)` | Get gene annotations in a region. |
| `search_gene(query)` | Search for a gene by name. |
| `get_sequence(chrom, start, end)` | Get reference DNA sequence for a region (max 10kb). |
| `load_plasmid(path)` | Load a native plasmid/genome map as a supplemental chromosome. |
| `load_plasmids(paths)` | Load multiple native plasmid/genome maps as supplemental chromosomes. |
| `set_circular_chrom(chrom, circular=True)` | Mark or unmark a loaded chromosome/reference as circular. |

**Not in the client (the desktop app's own installs).** The app update and the FiberHMM updater (Settings › App:
install, its download progress and Cancel, revert) change the installed app and are not client methods. From Python,
install FiberHMM with `pip install -U fiberhmm` (pip shows its own download progress). Genome downloads are in the
client: `load_genome`, `reset_annotation`, `open_recent_genome` and `attach_panel_genome` take `progress=`, and
`genome_download_progress` / `cancel_genome_download` work from any thread. `load_fasta(url)`, a FASTA URL given at
server start-up (`--fasta`, `BrowserClient.headless(fasta=...)`) and `prepare_genomes.py --genome` report nothing to
the download card or to `progress=`: they run before, or outside, a registry genome's tracked load
(`prepare_genomes.py` prints its own progress lines in the terminal).

### Reads

The read track hides duplicate (0x400) and QC-fail (0x200) reads unless their
toggles show them. It also hides reads without footprint calls at every Min
footprints threshold, unless Min footprints is "All reads, including uncalled"
(`-1`). The client's read methods apply the same rules:

- `get_compact_reads`, `get_all_reads`, `get_all_reads_response`,
  `get_read_stats` and `get_coverage` take `include_duplicates`,
  `include_qcfail` and `hide_uncalled`.
- `get_reads` and `cluster` take `hide_uncalled` (the working set always
  hides duplicates and QC-fail reads).
- `set_read_policy` sets a default for all of them. A value passed to one call
  wins over the policy.
- **Analyses follow Min footprints.** Every analysis (clustering, Find classes,
  Plots, footprint sizes, Quantify, the nucleosome panel, variants and the
  scans' read loops) reads only the reads the read track shows: reads with
  fewer footprint calls than Min footprints are left out. The browser sends its
  value with every request; a request without it uses the browser's default,
  5. Pass `min_footprints=` where a method takes it (`-1`: all reads, including
  uncalled). The read methods (`get_reads`, `get_compact_reads`, …) return
  unfiltered reads unless you pass it. FiberHMM scans apply it only with
  FiberHMM 3.3.1 or later; the scan plan says so otherwise.
- **Analyses follow Max gap.** Hide terminal gaps (**Max gap**, 500 bp by
  default; `max_terminal_gap=0` turns it off) leaves out the same reads in every
  analysis, scan, export and Read Stats (*Max gap: N with a terminal gap > M bp
  hidden*). Scans and the nucleosome calibration need FiberHMM 3.3.2 or later
  for it. With an older FiberHMM they are refused while Hide terminal gaps is
  on: update FiberHMM, turn it off, or scan with `allow_unapplied_filters`.
  A peaks scan's own terminal-gap setting follows Max gap too, so a scan with
  Hide terminal gaps off no longer reuses a CLI peaks scan run at its defaults.

```python
client.set_read_policy(include_qcfail=True, hide_uncalled=False)
reads = client.get_compact_reads()             # QC-fail and uncalled reads included
stats = client.get_read_stats([r["id"] for r in reads])   # Read Stats with the same rules
client.set_read_policy(reset=True)             # back to the browser's defaults
```

| Method | Description |
|--------|-------------|
| `get_reads(dataset_id=None, spanning=True, min_footprints=0, as_dataframe=True, sample_seed=None, hide_uncalled=None)` | Get reads from the browser's WORKING SET (same reads used for analysis). `min_footprints=-1` is "All reads, including uncalled". Its `min_footprints` defaults to 0 (every called read), not the browser's 5: pass `min_footprints=5` (or `get_read_filters()["min_footprints"]`) to match the reads shown. |
| `get_jupyter_reads(dataset_id, chrom=None, start=None, end=None, sample_seed=None)` | Frontend-name wrapper for `/api/jupyter/reads`. |
| `get_compact_reads(chrom=None, start=None, end=None, dataset_id=None, spanning=True, …)` | Get compact read data with intervals and per-type modification marks. |
| `get_all_reads(chrom=None, start=None, end=None, dataset_id=None, spanning=True, …)` | Get all compact reads for one dataset. |
| `get_all_reads_response(chrom=None, start=None, end=None, dataset_id=None, spanning=True, …)` | Get the raw compact-all response, including per-dataset count metadata. |
| `get_reads_with_clusters(dataset_id=None, spanning=True)` | Get reads with cluster assignments merged in. |
| `get_working_set_info(chrom=None, start=None, end=None, dataset_id=None, spanning=False, sample_seed=None)` | Get info about the working set for a region. |
| `get_read_info(chrom=None, start=None, end=None, spanning=False)` | Get read count for a region. |
| `get_coverage(chrom=None, start=None, end=None, dataset_id=None, bins=500, include_duplicates=None, include_qcfail=None, hide_uncalled=None, strand=None)` | Get per-bin read coverage for a region (`strand`: a DAF panel's CT or GA reads only). |
| `set_read_policy(include_duplicates=None, include_qcfail=None, hide_uncalled=None, min_fp_quality=None, reset=False, sync_browser=False)` | The read policy this client's read methods send by default (see below). |
| `get_read_policy()` | The client's read policy (empty: the server's defaults). |
| `get_reads_image(chrom=None, start=None, end=None, dataset_id=None, width=2000, height=None, spanning=True)` | Get reads rendered as a PNG image (server-side). |
| `get_custom_reads(dataset_id)` | Get reads previously pushed from Python/Jupyter for a custom dataset. |
| `push_reads(matrix=None, index_df=None, reads_df=None, label='Jupyter')` | Push custom reads to display in browser. |
| `clear_pushed_reads()` | Clear all pushed custom reads. |
| `to_matrix(reads_df, region_width=None)` *(static)* | Convert interval-based reads DataFrame to position matrix. |
| `from_matrix(matrix, index_df=None)` *(static)* | Convert position matrix back to interval-based DataFrame. |
| `reorder_reads(reads_df, new_order)` *(static)* | Reorder reads DataFrame by row indices. |

### Modifications, deamination and layer quality

| Method | Description |
|--------|-------------|
| `get_available_mods(dataset_id=None)` | Report which modification layers the backend has detected. |
| `get_modifications(mod_type='m6a', chrom=None, start=None, end=None, dataset_id=None, spanning=True, …)` | Return per-read modification positions for the current viewport. |
| `get_deam_by_strand(strand, chrom=None, start=None, end=None, dataset_id=None, spanning=True, **kwargs)` | Deamination positions filtered to a single strand flavor. |
| `count_modifications(mod_type='m6a', chrom=None, start=None, end=None, dataset_id=None, spanning=True, …, **kwargs)` | Per-read mark count for the given modification type. |
| `scan_mod_peaks(mod_type='m6a', chrom=None, start=None, end=None, dataset_id=None, spanning=True, **kwargs)` | Peak-call on per-base modification density. |
| `cluster_by_mod(mod_type='m6a', k=5, method='kmeans', chrom=None, start=None, end=None, spanning=False, …, **kwargs)` | Scan peaks on modification density, then cluster reads by them. |
| `get_interval_qualities(layer, quality_name=None, chrom=None, start=None, end=None, dataset_id=None, …)` | Pull per-interval quality arrays for one layer. |
| `filter_reads_by_quality(layer, quality_name, min=None, max=None, mode='any', chrom=None, start=None, …)` | Return read IDs whose layer intervals pass a quality gate. |
| `get_quality_filters()` | Return active backend interval-quality filters. |
| `set_quality_filters(filters)` | Set backend quality filters used by working sets and analyses. |
| `add_quality_filter(layer, quality_name, min_value, replace=False)` | Append one backend quality filter, optionally replacing all existing filters. |
| `clear_quality_filters()` | Disable all backend interval-quality filters. |
| `get_quality_impact(chrom=None, start=None, end=None, filters=None, dataset_ids=None)` | What each quality filter keeps in a region, and which scores the data carries. |
| `set_class_support(min_value, layers=None, chrom=None, start=None, end=None)` | Filter footprint-class calls by class support (q0, 0-255); `None` turns it off. |
| `get_overlays()` | Get list of loaded modification overlays. |
| `add_overlay(path, overlay_type=None)` | Add a modification overlay from a bigBed file. |
| `remove_overlay(overlay_id)` | Remove a modification overlay. |
| `get_overlay_marks(overlay_id, chrom=None, start=None, end=None)` | Get modification marks from an overlay for a region. |

### Metaprofiles and FIRE

| Method | Description |
|--------|-------------|
| `get_meta(chrom=None, start=None, end=None, dataset_id=None, read_ids=None)` | Get meta profile (nucleosome and small-footprint occupancy) for a region. |
| `get_meta_all(chrom=None, start=None, end=None, dataset_ids=None, spanning=False)` | Get metaprofiles for all datasets at once. |
| `get_fire(chrom=None, start=None, end=None)` | Get FIRE peaks and signal for a region. |

### Peaks

| Method | Description |
|--------|-------------|
| `scan_peaks(chrom=None, start=None, end=None, dataset_id=None, dataset_ids=None, spanning=False, …, **kwargs)` | Scan for peaks using multi-threshold detection. |
| `detect_peaks(chrom=None, start=None, end=None, signal_source='accessibility', threshold_strong=0.5, …)` | Auto-detect peaks from signal tracks. |
| `detect_signal_peaks(signal, chrom, start, end, label='', min_distance=100, min_width=80, …)` | Detect peaks from an arbitrary numeric signal array. |
| `make_peaks(regions, mode='accessibility')` *(static)* | Create peak region dicts for clustering from simple coordinate tuples. |
| `get_peaks(selected_only=False, as_dataframe=True)` | Get peak coordinates from browser. |
| `set_peaks(peaks, chrom=None, label=None, lock=True, select=True, replace_existing=True)` | Push a peak set into the live browser and optionally lock it. |
| `get_peak_state()` | Return browser-synced peak rules, locked peaks, and selected peaks. |
| `set_peak_rules(rules, lock=None, clear_peaks=True, rescan=False)` | Push exact peak-rule settings into the live browser. |
| `set_peak_lock(locked=True)` | Set the live browser peak-lock state without changing peak rules. |
| `lock_peaks()` | Lock current browser peaks so autoscan cannot move them. |
| `unlock_peaks()` | Unlock current browser peaks so peak rules can rescan. |
| `load_peak_rules_json(filepath, lock=None, clear_peaks=True, rescan=False)` | Load a Peak Rules JSON export into the live browser. |
| `format_peak_bed(peaks)` *(class method)* | Format peaks as FiberBrowser BED6+ text. |
| `get_peaks_bed(selected_only=False)` | Return current browser peaks as FiberBrowser BED6+ text. |
| `save_peaks_bed(filepath, selected_only=False)` | Write current browser peaks as FiberBrowser BED6+ and return the path. |
| `parse_peak_bed(text)` *(static)* | Parse BED3/BED6 or FiberBrowser BED6+ peak text into peak dicts. |
| `load_peak_bed(filepath, as_dataframe=True)` *(class method)* | Load BED3/BED6 or FiberBrowser BED6+ peaks from disk. |
| `peak_bed_regions(filepath, mode='accessibility')` *(class method)* | Load a BED file as `cluster_all(peak_regions=...)` region dicts. |
| `import_peaks_bed(filepath, chrom=None, label=None, lock=True, select=True, replace_existing=True, …)` | Load a BED3/BED6/FiberBrowser BED6+ peak file into the live browser. |
| `get_peak_sequences(peaks=None, extend=0, strand='+', as_dataframe=True)` | Extract DNA sequences for peaks. |
| `get_selected_peak_sequences(extend=0, strand='+')` | Convenience method: get sequences for selected peaks only. |

### Clustering

| Method | Description |
|--------|-------------|
| `cluster(peak_indices, k=5, chrom=None, start=None, end=None, spanning=False, dataset_id=None, …)` | Cluster reads for a single dataset using k-means. |
| `scan_and_cluster(k=5, method='kmeans', signal_source='accessibility', min_layer=0, max_layer=None, …, **kwargs)` | Convenience: scan peaks + cluster in one call. |
| `cluster_all(peak_regions=None, k=5, method='combinatorial', dataset_ids=None, chrom=None, start=None, …, **kwargs)` | Cluster reads across multiple datasets. |
| `cluster_all_reads(chrom, start, end, peak_regions, k, spanning, dataset_ids, method='kmeans', …)` | Alias matching the frontend `clusterAllReads` helper. |
| `cluster_matched_views(views, mode='joint', k=5, method='kmeans', match_labels=True, …)` | Cluster two comparison views on matched features. In separate mode, `match_labels=True` (default) numbers View 2's states after View 1's nearest state, so numbers, colours and order agree. |
| `cluster_synced_peaks(chrom=None, start=None, end=None, dataset_ids=None, method=None, k=None, …)` | Run `cluster_all` using the browser-synced locked/selected peaks. |
| `cluster_selected_peaks_in_browser(label='Python')` | Ask the live browser to run its normal Cluster button workflow. |
| `cluster_peak_at_gene_tss_in_browser(gene_name, padding=5000, tolerance_bp=500, label='Python')` | Ask the live browser to cluster on the peak overlapping a gene TSS. |
| `cluster_by_feature_rule(rule, chrom=None, start=None, end=None, spanning=False, dataset_ids=None, …, **kwargs)` | Cluster reads using a Rules > Cluster feature rule. |
| `cluster_by_annotations(annotation_types, peak_regions=None, method='combinatorial', k=5, chrom=None, …)` | Cluster reads based on annotation overlap patterns. |
| `cluster_by_footprints(groups=None, chrom=None, start=None, end=None, dataset_ids=None)` | Cluster reads by which footprint definitions they carry, without the browser. |
| `cluster_by_saved_footprints_in_browser(label='Python')` | Ask the live browser to cluster reads by which saved footprints they carry. |
| `activity(include_background=False)` | Return currently running server-side operations from `GET /api/activity` (non-blocking; each dict has `id`, `kind`, `label`, `dataset`, `datasets`, `panel`, `panels`, `started`, `started_ms`, `elapsed_ms`, `phase`, `done`, `total`, `unit`, `waiting_on_lock`, `background`). |
| `get_clusters(dataset_id=None)` | Get cluster assignments (if clustering was performed in browser). |
| `get_cluster_state()` | Return browser-synced cluster assignments, cluster order, and read order. |
| `get_clusters_tsv(dataset_ids=None, include_patterns=True, include_provenance=False, provenance=None)` | Export cluster assignments as the same ordered TSV schema used by the UI. |
| `save_clusters_tsv(filepath, dataset_ids=None, include_patterns=True, include_provenance=False, …)` | Write `get_clusters_tsv()` output to `filepath` and return the path. |
| `get_element_info(dataset_id=None)` | Get element/peak information from combinatorial clustering. |
| `decode_cluster(cluster_id, dataset_id=None)` | Decode a cluster ID to show which elements are accessible. |
| `get_reads_for_element(element_idx, dataset_id=None)` | Get read IDs where a specific element is accessible. |
| `auto_cull_clusters(chrom=None, start=None, end=None, assignments=None, peak_regions=None, …)` | Auto-cull low-abundance and similar clusters. |
| `dissolve_cluster(cluster_id, assignments, peak_regions, dataset_ids=None, chrom=None, start=None, …, **kwargs)` | Dissolve a cluster by reassigning its reads to the nearest remaining clusters. |
| `assign_to_clusters(cluster_patterns, peak_regions, dataset_ids=None, chrom=None, start=None, end=None, …, **kwargs)` | Assign reads to existing cluster patterns (for dynamic clustering). `max_distance=` (0–1) leaves reads farther than that from every cluster Unassigned. |
| `refill_cluster_assignments(fit, dataset_id, chrom=None, start=None, end=None, spanning=None, max_distance=0.5, …, min_footprints=None, max_terminal_gap=None, min_fp_quality=None, …, read_ids=None, exclude_read_ids=None)` | The browser's cluster refill ("Fill from all reads"): every read in view, after the read filters, assigned to a `cluster_all` fit, the fitted reads keeping their labels. `read_ids` (default: the notebook's read filter, :meth:`get_read_filter`) and `exclude_read_ids` (hidden reads) scope the pass as the panel's displayed reads do; the fit's thresholds (a `cluster_all` response carries `subnucleosomal_threshold` and `accessibility_threshold`) and metric cohort go with it. Returns `assignments`, `added`, `counts` (each cluster's reads in the working set) and `working_count`; the workspace's stored clustering is left as it is. |
| `expand_cluster(cluster_ids, chrom=None, start=None, end=None, spanning=False, max_reads=500, …)` | Expand clusters to get reads from all datasets matching the pattern. |
| `get_cluster_vplot(chrom=None, start=None, end=None, spanning=False, size_bin=10, pos_bin=10, size_min=10, …)` | Get V-plot data (footprint size vs. |
| `get_footprint_size_enrichment(chrom=None, start=None, end=None, group_by='all', normalization='row', mode='span', …)` | Footprint size enrichment matrices, no clustering needed: all footprints by default, Gaussian sigma per axis in bp, raw values with reads and footprints per matrix. |
| `get_cluster_projection(peak_regions, dataset_ids=None, chrom=None, start=None, end=None, spanning=False, …)` | Project clustered reads into PCA/UMAP/t-SNE coordinates. |
| `get_projection_table(method='tsne', dataset_ids=None, chrom=None, start=None, end=None, …, path=None)` | The per-read projection table the Projection tab exports (x/y columns named after the method), optionally written to `path`. |
| `sort_by_projection(dataset_ids=None, chrom=None, start=None, end=None, …)` | Read order along the t-SNE map (Sort > By projection). |

### Analysis rules, sorting and filtering

| Method | Description |
|--------|-------------|
| `get_analysis_rules()` | Return browser-synced Rules panel definitions. |
| `set_analysis_rules(cluster_feature_rules=None, analysis_sort_rules=None, analysis_filter_rules=None)` | Replace Rules panel definitions from Python/Jupyter. |
| `set_cluster_feature_rules(rules)` | Replace Cluster tab feature rules in the Rules panel. |
| `set_analysis_sort_rules(rules)` | Replace Sort tab rules in the Rules panel. |
| `set_analysis_filter_rules(rules)` | Replace Filter tab rules in the Rules panel. |
| `save_analysis_rules_json(filepath)` | Save browser-synced cluster/sort/filter analysis rules as JSON. |
| `load_analysis_rules_json(filepath)` | Load a JSON file written by `save_analysis_rules_json` or the UI. |
| `resolve_analysis_rule_windows(rule, chrom=None, start=None, end=None, peaks=None, selected_peaks=None, …)` | Resolve a Rules scope to absolute genomic windows. |
| `resolve_cluster_feature_rule_regions(rule, chrom=None, start=None, end=None, peaks=None, …)` | Resolve a Cluster Analysis Rule to `cluster_all` peak regions. |
| `sort_reads(sort_by='fp_count', chrom=None, start=None, end=None, spanning=False, **kwargs)` | Sort reads/clusters by a metric. |
| `sort_by_analysis_rule(rule, chrom=None, start=None, end=None, spanning=False, dataset_ids=None, …)` | Run the same backend sort used by a Rules > Sort entry. |
| `sort_by_transcription_state(gene_ids, state_kind='elongating', chrom=None, start=None, end=None, …)` | Sort reads by a Pol II state metric using Transcription-panel definitions. |
| `filter_by_analysis_rule(rule=None, chrom=None, start=None, end=None, spanning=False, dataset_ids=None, …)` | Filter reads with the Rules backend endpoint. |
| `pin_analysis_filter_result(result)` | Pin a `filter_by_analysis_rule` response as the browser's active per-dataset read filter (one /api/jupyter/filter POST per dataset). |
| `filter_reads_by_ids(read_ids, dataset_id=None)` | Pin a specific set of read IDs as the browser's display filter. |
| `filter_by_peaks(peak_regions=None, peak_indices=None, filter_mode='either', dataset_id=None, chrom=None, …)` | Filter reads by peak region overlap. |
| `filter_by_annotations(annotation_types, filter_mode='has_any', chrom=None, start=None, end=None, …)` | Filter reads by annotation overlap. |

### Filtering, selection, order and highlights in the live browser

| Method | Description |
|--------|-------------|
| `filter_reads(read_ids, dataset_id=None)` | Filter browser view to show only specified reads. |
| `get_read_filter(dataset_id=None)` | Get the active Jupyter-controlled read filter for a dataset. |
| `clear_filter(dataset_id=None)` | Clear read filter, show all reads. |
| `get_selection(dataset_id=None)` | Get read IDs selected by user/browser or Python selection commands. |
| `set_jupyter_selection(read_ids, dataset_id=None)` | Set the read IDs selected in the live browser from Python/Jupyter. |
| `get_jupyter_state()` | Get full Jupyter integration state (for debugging). |
| `set_read_order(read_ids, dataset_id=None)` | Set custom read ordering. |
| `get_read_order(dataset_id=None)` | Get current custom read ordering. |
| `get_browser_read_order(dataset_id=None)` | Get the latest top-to-bottom read order reported by the browser. |
| `clear_read_order(dataset_id=None)` | Reset to default read ordering. |
| `highlight_reads(read_ids, color='#ff0000', label=None, dataset_id=None)` | Highlight specific reads with a color. |
| `highlight_footprints(footprints, color='#ff0000', label=None, dataset_id=None)` | Highlight specific footprints. |
| `get_highlights()` | Get all current highlights. |
| `remove_highlight(highlight_id)` | Remove a specific highlight by ID. |
| `clear_highlights(group=None)` | Clear read highlights. |
| `color_footprints(footprint_colors, group='default')` | Color specific footprints on specific reads. |
| `get_footprint_colors()` | Get all current Jupyter-controlled footprint color groups. |
| `remove_footprint_colors(color_id)` | Remove a specific footprint color group by ID. |
| `clear_footprint_colors(group=None)` | Clear footprint colorings. |
| `add_markers(positions, group='default')` | Add position markers (vertical lines) to the view. |
| `get_markers()` | Get all current Jupyter-controlled marker groups. |
| `remove_marker(marker_id)` | Remove a specific marker group by ID. |
| `clear_markers(group=None)` | Clear position markers. |

### Transcription state

| Method | Description |
|--------|-------------|
| `get_transcription_state_selection()` | Return selected genes and filter settings synced from the browser. |
| `set_selected_genes(genes)` | Replace the live browser's selected genes used by Pol II analyses. |
| `set_transcription_state_filters(filters)` | Replace the Transcription panel filter settings. |
| `filter_by_transcription_state(gene_ids, filters=None, chrom=None, start=None, end=None, spanning=False, …)` | Filter reads by transcription state criteria relative to gene(s). |
| `get_transcription_state_counts(gene_ids, chrom=None, start=None, end=None, spanning=False, …)` | Fetch the same state-count summary used when the browser panel opens. |
| `get_pol2_com(gene_ids, dataset_ids=None, fp_size_min=35, fp_size_max=65, n_bins=100, chrom=None, …)` | Pol II center-of-mass heatmap data sorted by COM position. |

### Footprints

| Method | Description |
|--------|-------------|
| `analyze_footprints(chrom=None, start=None, end=None, dataset_id=None, read_ids=None, footprints=None, …)` | Run footprint analysis on explicit footprint regions. |
| `format_footprint_cooccurrence_tsv(result, groups, datasets=None)` *(class method)* | Format Footprints co-occupancy output as TSV. |
| `save_footprint_cooccurrence_tsv(filepath, result, groups, datasets=None)` | Write Footprints co-occupancy output to a TSV file. |
| `get_footprint_rules()` | Return browser-synced saved footprint list (Footprints > Saved) rules. |
| `get_footprint_rule_summary()` | Return the session-manifest summary of saved footprint list (Footprints > Saved) rules. |
| `set_footprint_rules(groups)` | Replace the live browser saved footprint list (Footprints > Saved) from Python. |
| `save_footprint_rules(output_dir, groups=None, chrom=None, start=None, end=None, dataset_id=None, …)` | Save saved footprint list (Footprints > Saved) definitions as portable rule JSON. |
| `load_footprint_rules(path, apply=True, append=False)` | Load portable saved footprint list (Footprints > Saved) rules from JSON. |
| `save_derived_layers(output_dir, groups=None, chrom=None, start=None, end=None, dataset_id=None, …)` | Save footprint cart definitions as materialized `.fiberlayers` bundles. |
| `load_derived_layers(path, dataset_id=None, dataset_ids=None)` | Load a saved `.fiberlayers` bundle into matching loaded datasets. |

### Read statistics

| Method | Description |
|--------|-------------|
| `get_read_stats(read_ids_by_dataset, chrom=None, start=None, end=None, spanning=False, as_dataframe=True, …)` | Get per-read alignment and footprint statistics. Read Stats applies the read track's filters, each optional (default: the read policy): `include_duplicates`, `include_qcfail`, `hide_uncalled`, `min_fp_quality`, `min_footprints` (-1: all reads), plus the active quality filters. The summary counts the reads hidden in the region by reason. |
| `get_read_stats_tsv(read_ids_by_dataset, chrom=None, start=None, end=None, spanning=False, …)` | Return selected read stats as TSV in browser/table viewer order. |
| `save_read_stats_tsv(filepath, read_ids_by_dataset, chrom=None, start=None, end=None, spanning=False, …)` | Write `get_read_stats_tsv()` output to `filepath` and return the path. |

### Browser settings, labeling and panels

| Method | Description |
|--------|-------------|
| `set_reproducibility(seed=None, analysis_cap=None, display_cap=None, spanning=None, display_mode=None, …)` | Push global browser reproducibility/display controls from a notebook. |
| `set_cluster_settings(method=None, k=None, small_footprint_threshold_bp=None, …, cluster_order_scope=None, *, cluster_refill=None, cluster_refill_max_distance=None)` | Push browser clustering controls from a notebook. `cluster_order_scope='shared'` (the default) draws clusters in one order in every panel; `'per-panel'` lets each panel keep its own. `cluster_refill` (default on) is the Clusters panel's "Fill from all reads", `cluster_refill_max_distance` its distance cutoff (default 0.5). |
| `set_display_settings(enabled_mod_types=None, enabled_meta_profiles=None, cached_layer_types=None, …)` | Push browser display/layer controls from a notebook. |
| `set_legacy_layer_inference(enabled=True, nuc_min_size=90)` | Configure inferred TF/nuc/FIRE layers for legacy footprint-only files. |
| `set_visible_layers(layers=None, **layer_states)` | Toggle read-level layer visibility from Python/Jupyter. |
| `set_metaprofile_layers(layers=None, follow_active_layers=None, **layer_states)` | Show or hide the default metaprofile's sources; a change switches it from following the active layers to manual. `follow_active_layers=True` makes it follow again. |
| `set_metaprofile_follow(follow=True)` | The default metaprofile follows the Tracks layer toggles (True) or keeps its own sources (False). |
| `get_metaprofile_layers()` | What the default metaprofile shows: `{"layers": {...}, "follow_active_layers": bool}`. |
| `set_layer_cache(layers=None, **layer_states)` | Toggle which optional layers are prefetched into read-window caches. |
| `set_browser_settings(**kwargs)` | Push browser settings using either aliases or raw snapshot keys. |
| `get_browser_settings()` | Return the latest browser-synced reproducibility/peak settings. |
| `apply_browser_settings(settings, apply_peak_rules=True, clear_peaks=True, rescan=False)` | Apply a settings snapshot captured with `get_browser_settings`. |
| `sync_jupyter_browser_settings(settings)` | Store a browser settings snapshot using the same endpoint as the UI. |
| `save_browser_settings_json(filepath)` | Save current browser settings snapshot as JSON and return filepath. |
| `load_browser_settings_json(filepath, **kwargs)` | Load and apply a JSON settings snapshot saved from the browser. |
| `get_analysis_state()` | Return browser-synced peaks, filters, capture regions, and track cart. |
| `get_active_filters()` | Return active Labeling preset and analysis quality filters. |
| `set_labeling_preset(colormap, apply_quality_filters=True)` | Push the active Labeling preset into the live browser. |
| `get_labeling_preset()` | Return a copy of the currently synced Labeling preset. |
| `load_labeling_json(filepath, apply_quality_filters=True)` | Load a Labeling JSON export into the live browser. |
| `save_labeling_json(filepath)` | Save the currently synced browser Labeling preset as JSON. |
| `set_labeling_display(*, read_background=None, no_read_background=None, smoothing_enabled=None, …)` | Update Labeling display controls from Python/Jupyter. |
| `set_layer_opacity(layer, opacity, apply_quality_filters=True)` | Set one Labeling layer opacity from Python/Jupyter. |
| `add_labeling_rule(name, color='#888888', size_min=1, size_max=None, target_layers=None, conditions=None, …)` | Append one labeling rule to the live browser preset. |
| `add_pol2_gene_exclusion_rule(gene_name=None, gene_id=None, name=None, color='#ff69b4', size_min=35, …)` | Append a Pol II-sized footprint rule excluding one gene. |
| `normalize_panel_type(panel_type)` *(class method)* | Return the canonical browser panel id for a user-facing alias. |
| `known_panel_types()` *(class method)* | Return canonical built-in panel ids accepted by the browser strip. |
| `get_panel_state()` | Return active panels, hidden strip panels, and known built-in ids. |
| `open_panel(panel_type)` | Open an analysis panel in the live browser from Python/Jupyter. |
| `close_panel(panel_type)` | Close an analysis panel in the live browser from Python/Jupyter. |
| `set_hidden_panels(panel_types)` | Replace analysis-strip hidden panel settings. |
| `show_strip_panels(panel_types=())` | Unhide selected strip panels, or show all panels when omitted. |
| `hide_strip_panels(panel_types)` | Hide selected panels from the analysis strip without closing them. |

### Read filters, layer colours and the view (3.1)

These set the open browser's controls. With no tab open, figures from the
defaults follow them too (see [Headless server](#headless-server)).

| Method | Description |
|--------|-------------|
| `set_read_filters(min_footprints=None, min_fp_quality=None, show_duplicates=None, show_qc_fail=None, all_reads=None, auto_relax=None)` | The read filters. Min footprints is in the toolbar's Filter group; its default is **5**. `min_footprints=-1` (or `all_reads=True`) is "All reads, including uncalled"; `all_reads=False` goes back to a threshold (`min_footprints`, default 5). `auto_relax` turns Min footprints' auto-relax on or off. |
| `get_read_filters()` | The browser's `min_footprints`, `min_fp_quality`, `show_duplicate_reads`, `show_qc_fail_reads`, plus `default_min_footprints` (5), `min_footprints_is_default`, `min_footprints_auto_relax`, `min_footprints_relaxed` (auto-relax lowered the default), `reads_hidden_by_min_footprints` (the toolbar's count over the panels in view, as of the tab's last settings sync; `get_hidden_reads()` counts now) and `summary` ("Min footprints 5 (default): reads with fewer than 5 footprint calls, and reads without footprint calls, are hidden."). |
| `get_hidden_reads(chrom=None, start=None, end=None, dataset_ids=None, min_footprints=None, include_duplicates=None, include_qcfail=None, spanning=None)` | What Min footprints hides in a region, per dataset and in all: `reads`, `hidden_reads` (`uncalled_hidden` + `few_footprints_hidden`), `default_min_footprints` (5), `is_default`, `summary`. Each filter left out is the open browser's (as its toolbar count uses): `min_footprints`, else 5 (`min_footprints_source` says which); duplicates, QC-fail and Span, else off. Works with no browser tab. |
| `set_show_diagnostic_layers(show=True)` | The layer list's **Show diagnostic layers** switch (off by default): also list intermediate layers kept for checking an analysis, such as `tf_bam_original` and `tf_native_replay`. Display only; figures draw a named layer either way. Also the `show_diagnostic_layers` key of `set_display_settings`. |
| `set_minimized_bar_position(position='below-datasets')` | Where the **minimized-panels bar** sits: `'below-datasets'` (the default: directly below the dataset panels, above the analysis panels) or `'above-datasets'` (between the main controls and the datasets). Per viewer, as Settings › Reads & Display › Minimized panels; `get_browser_settings()['minimized_bar_position']` reads it back. Figures draw no bar. |
| `set_reverse_view(reversed=True)` | Reverse the view. "Flip to gene direction" turns this on for a minus-strand gene, so reads and metaprofiles flip together. |
| `set_layer_colors(colors=None, replace=False, **layer_colors)` | The session's layer colours (Labels → Layer colours), `#rrggbb`; `None` resets a layer; `replace=True` drops the others. Aliases share a colour (msp = fire, mod = m6a, footprint = nuc). |
| `reset_layer_colors(layers=None, include_saved_defaults=False)` | Reset the named layers (default: all) to the saved default or, with `include_saved_defaults`, the built-in colour. |
| `get_layer_colors()` | `{"session", "saved_defaults", "effective"}`: the session's colours win over the saved defaults, which win over the built-in colours. |
| `set_default_layer_colors(colors=None, **layer_colors)` | Save default colours on this computer ("Save as my default colours"; `None` forgets one). Refused on a public server and in a tour tab. |
| `get_default_layer_colors()` | The saved default colours. |
| `save_layer_colors_as_default()` | The colours shown now become the saved defaults. |

```python
client.set_read_filters(all_reads=True, show_qc_fail=True)
client.set_layer_colors(nuc="#4b5563", tf="#dc2626")       # this session
client.set_default_layer_colors(fire="#f59e0b")             # every new session on this computer
client.set_metaprofile_layers(tf=False)                     # the default metaprofile is now manual
client.set_metaprofile_follow(True)                         # ...and follows the layer toggles again
```

Sources of the default metaprofile that follow a layer take that layer's
colour, as in the browser. A source you recoloured keeps its own colour.

Named nucleosome classes (small, hexasome, octasome, chromatosome) were removed
in 3.1. Rules and presets sent from Python lose any `nucNamed` condition, with
a warning, as the browser drops them from saved rules. Coarse classes, z and
posterior remain.

### Quantify a window

Quantify a window measures each layer inside a window of the metaprofiles, per
dataset or cluster, with intervals. The browser computes the numbers; from
Python you set what it measures and read its state back.

| Method | Description |
|--------|-------------|
| `set_window_quant(window=…, spec=None, axis=None, open_in=…)` | Set any of the window, the spec, the axis and where the card shows (fields left out are unchanged). |
| `set_quant_window(chrom=None, start=None, end=None, relative=False)` | The window in genome bp, or with `relative=True` as distances from the axis anchor; no arguments clear it. |
| `set_quant_spec(**spec)` | Measures × bounds × comparison and the statistics. Fields: `measures` (empty: the active layers), `bounds` (`window`, `region`, `sites`, or `hits`: the selected hits, with `hit_union` and `hit_cap`), `comparison` (`clusters`, `datasets`, `clusters-datasets`, `pools`, or `selection` with `selection_group_by`: the hub Quantify tab's groups by the selected classes; empty: the first class, carriers vs non-carriers; `["*"]`: every combination; a browser before 3.2 falls back to `clusters`), `value` (`raw`, `enrichment`), `baseline`, `stat` (`mean`, `area`), `compare` (`off`, `diff`, `log2ratio`), `ci`, `resamples`, `seed`, `min_reads`, `read_cap`, `layer_units` (`curve`, `exact`), `read_source` (`panel`, `fetch`), `size_from`/`size_to`. Snake case or the browser's camelCase. |
| `set_metaprofile_axis(mode='relative', anchor='tss', gene=None, position=None, ruler=None, ruler_height=None)` | The metaprofiles' x-axis: `genome`, or `relative` to a gene's `tss` or `gene-end`, the view `centre`, a `position`, or the meta-locus `site`. `gene=None`: the gene nearest the view centre. On a relative axis, `ruler` (default on) draws a normal x-axis under each metaprofile in its own band of `ruler_height` px (14–48, default 20): the row grows by the band and the plot keeps its height. Figures draw the band too. |
| `open_quantify(where='track')` | Open the Quantify window panel (`track`) or show the card in the cluster profiles (`cluster`); `None` closes it. |
| `get_window_quant()` | `window`, `spec`, `axis`, `openIn` as the browser holds them (saved with the session as `frontend.windowQuant`). |

```python
client.set_metaprofile_axis("relative", anchor="tss")
client.set_quant_window(start=-200, end=200, relative=True)       # TSS ± 200 bp
client.set_quant_spec(measures=["nuc", "tf"], comparison="clusters", value="enrichment")
client.open_quantify("cluster")
```

A plot never flips on its own. Relative distances are signed by the anchor's
strand, upstream negative. To read a minus-strand gene left to right, reverse
the view (`set_reverse_view(True)`); reads and plots then flip together.

### Plots

Plots is a workspace. It covers the reads, builds one plot at a time from a
PlotSpec, and keeps the plots you keep in its Gallery. The browser draws the
plots. From Python you open a plot, keep it, and read the builder and the
Gallery back. Figures don't draw Plots (see [Figures](#figures)); export a plot
with Save in Plots or on its Gallery card.

| Method | Description |
|--------|-------------|
| `open_plot(spec=None, **fields)` | Open Plots with a new plot in the builder. `type="differential"` opens the Feature hub's Compare › Differential instead (Differential features left the Plots builder in 3.2), and the reply carries a `note` saying so. With the hub workspace off, the browser keeps the settings and says how to turn the hub on. `spec` is a PlotSpec as Plots saves it (`get_plot_spec()`, a Gallery card's plot, a session's `plotsWorkspace.current`); `fields` override it: `type`, `source` or `sources` (several layers in one plot), `where`, `group_by`, `compare`, `summary`, `sampling`, `axis`, ... Unknown values fall back to the defaults, as in the browser. |
| `keep_plot(name=None)` | Keep the builder's plot in the Gallery (Keep). The plot must have been drawn. |
| `get_plots_state()` | `workspace`, `builder` (the plot being edited, the BED sets loaded) and `gallery` (each card's id, name, status: working or kept). |
| `get_plot_spec()` | The PlotSpec in the builder; `open_plot(spec)` reopens it. |
| `set_workspace(view='browser')` / `close_plots()` | Which workspace covers the reads: `browser`, `plots` or `hub`. `hub` opens the full-window Feature hub (on in 3.2); only a browser that turned the workspace off (`?hub_workspace=0`, the 3.2.x escape hatch) stays on the reads, with a message. |
| `load_bed_regions(path)` | Read a BED as Plots does for Where = BED region sets (regions, skipped lines, name). |

```python
client.open_plot(type="metaprofile", sources=["nuc", "tf"], group_by="cluster")
# ...after the plot has drawn in the browser:
client.keep_plot("Figure 2b")
spec = client.get_plot_spec()                   # reproducible: open_plot(spec) redraws it
client.close_plots()
```

### Feature hub

The Feature hub lists every feature set (scans, Find classes, NFR runs, SVs, peaks,
Differences) with a column per dataset, and holds Combinations, Associate and
Overlay. Its tabs come from one registry: `get_hub_state()["tabs"]` lists them,
each with what it does on a meta-locus (`"ok"`, or the reason it is disabled
there). Figures don't draw the hub; its numbers are here.

| Method | Description |
|--------|-------------|
| `set_hub_tab(tab)` | Show a hub tab in the open browser: `"overview"`, `"sets"` (All feature sets; 3.1.1's `"hits"` is accepted), `"combos"`, `"assoc"`, `"differential"`, `"quantify"`, `"overlay"`, or a tab a later build or pack registers. Kept with the session. An id the browser doesn't know shows the Overview (hub workspace on) or the hit list (off). |
| `get_hub_state()` | The open browser's hub: `tab` (as stored), `active` (shown), `workspace_flag`, `full_window`, `on_meta_locus`, `tabs` (id, section, label, `meta_locus`), `selected_hits`, `selected_classes`, `selection` (as `get_feature_selection()` returns it) and `sets` (the browser's sets it lists). |
| `get_feature_sets()` | Every set the hub can list: the open scans' sets (`source: "scan"`, from the server) and the browser's own sets in view (`source: "browser"`, as the tab last reported them). Each has `set_id`, `type_id`, `label`, `source`, `scan_id` and `count`. |
| `query_hits(scope="view", filters=None, sort=None, offset=0, limit=100, providers=None)` | One page of hits from `/api/hub/hits/query`, as the All feature sets tab asks for it. `scope`: `"view"`, `"genome"`, `"scan"`, `(chrom, start, end)` or a scope dict (`bed`, `genes`, `regions`, `anchors`). `filters`: `type_filter`, `min_prevalence`, `min_strength`, `max_q`, `score_filters`, `hidden_sets`, `shared_only`, `compare`. `sort`: `"locus"`, `"prevalence"`, `"strength"`, `"q"`, `"label"`, `"delta"` or `{"key", "dir"}`. Scan sets are indexed on the server; pass the browser's own sets as `providers` to include them. Returns `rows`, `total`, `offset`, `limit`, `hasMore`. |
| `run_overlay(loci, observations=None, layer="regular", align="left", flank=1000, bin_bp=None, pile_max=400, seed=None, include_duplicates=False, include_qcfail=False)` | The hub's Overlay (`/api/hub/overlay`): the loci's patches aligned (`anchor`, `left`, `right`, `scaled`) and pooled per observation, with denominators and a pile sample. `loci` are dicts with `chrom`, `start`, `end`, `anchor` (a `query_hits` row's `hit` works); observations default to each open dataset at the current view. |

| `scan_available()` | Whether live scans can run here (FiberHMM with `fiberhmm.scan`) and which modules it has. |
| `plan_scan(datasets=None, modules=None, **request)` | What a live scan would compute, as the Scan dialog plans it: units, what open scans already cover, the read policy and the `fiberhmm-scan` command line. Nothing runs. Defaults: the open BAM datasets and the dialog's modules (`fp`, `nfr`) this FiberHMM has. The browser's read filters ride on the URL as with every analysis; `spanning` is refused (scans read whole regions). |
| `run_scan(datasets=None, modules=None, wait=True, timeout=3600, poll_interval=2, **request)` | Start a live scan (the `fiberhmm-scan` engine) into the browser's scan cache, with the same defaults and read filters as `plan_scan`; with `wait`, poll until it ends (`TimeoutError` after `timeout`). A scan started here is not added to the browser's saved scan list until opened there. |
| `get_scan_jobs()` / `get_scan_job(job_id)` | This session's live scan jobs, or one of them. |
| `cancel_scan(job_id)` | Cancel a live scan; units already written stay in the cache. |
| `list_scans()` / `open_scan(path)` / `close_scan(scan_id)` | The scans open in this session; open a `fiberhmm-scan` output directory (manifest, dataset bindings, hub feature sets); close one. |

```python
client.set_hub_tab("sets")
page = client.query_hits(scope="view", filters={"min_prevalence": 0.2}, sort="prevalence")
loci = [row["hit"] for row in page["rows"][:50]]
overlay = client.run_overlay(loci, layer="nucleosome", align="anchor")
```

### Meta-locus (Preview)

A meta-locus pools a BED file's sites (for example all TSSs ± 10 kb) into one
virtual locus. Minus-strand sites are flipped, and a seeded working set of
reads is drawn from the pool, which you browse, cluster and plot like any
locus. It is a Preview feature in the browser. The pool calls work on any
local or lab server; the live calls drive the open tab.

| Method | Description |
|--------|-------------|
| `start_meta_locus_pool(bed_path=None, regions=None, name=None, dataset_ids=None, anchor='centre', flank_bp=10000, wait=False, timeout=600, …)` | Build (or reuse) the pool in the background; `wait=True` polls until it is ready. |
| `wait_meta_locus_pool(pool_id, timeout=600)` | Poll a pool until ready, failed or cancelled. |
| `probe_meta_locus_pool(bed_path=None, regions=None, anchor='centre', flank_bp=10000)` | Is this pool built already (`cached`)? |
| `list_meta_locus_pools()` / `get_meta_locus_pool(pool_id)` | Pools and their status and progress. |
| `cancel_meta_locus_pool(pool_id)` / `delete_meta_locus_pool(pool_id)` | Stop a build; drop a pool. |
| `get_meta_locus_reads(pool_id, seed=1, count=2000, cursor=None, **filters)` | A seeded working set; More reads (pass the previous `cursor`); Resample (another `seed`). Reads are in window coordinates with their site in `meta`. Filters: `include_duplicates`, `min_footprints`, `min_fp_quality`, terminal-gap options; QC-fail reads are not part of a pool's working set (an unknown filter is an error). |
| `get_meta_locus_view(pool_id)` / `set_meta_locus_view(pool_id, seed=None, count=None, more=None, resample=False, clear_extra=False)` | What the virtual contig shows. |
| `find_more_meta_locus(pool_id, read_ids_by_dataset, k=200)` | Find more like these reads in the pool (Wilson 95% frequency). |
| `refill_meta_locus(pool_id, assignments, target_per_cluster=None)` | Keep the workspace full: top up each cluster from the pool. |
| `open_meta_locus(bed_path, anchor='centre', flank_bp=10000, dataset_ids=None, count=None, seed=None, enable_preview=False)` | Open a BED as a meta-locus in the browser. `enable_preview=True` turns Preview features on if they are off. |
| `meta_locus_more_reads(count=1000)` / `meta_locus_resample(seed=None)` / `meta_locus_find_more(k=200, read_ids_by_dataset=None)` / `meta_locus_clear_extra()` | More reads, Resample, Find more like this, take out the added reads. |
| `meta_locus_back()` / `meta_locus_return()` | Back to the real locus; back to the meta-locus. |
| `get_meta_locus_state()` | The open meta-locus (BED, anchor, flank, seed, count, added reads, pool id), or None. |
| `get_meta_locus_profile(pool=None, seed=None, count=None, channels=None, *, session=None, bins=None, out_tsv=None, out_json=None, load_session=False)` | Headless: the metaprofile per bin, channel and group (all, per dataset, per cluster) of a pool or a session on a meta-locus view; see "Pooled loci (meta-locus) from Python and the command line". |
| `quantify_window(bounds=None, measures=None, comparison=None, seed=None, *, spec=None, out_tsv=None, load_session=False, windows=None, hits=None, min_footprints=None, **spec_fields)` | Headless: the Quantify card's table (Wilson and bootstrap intervals, the same seeds) for a window of a pool (`bounds={"meta_locus": ..., "window": [-200, 50]}`) or a session's view; `hits=[…]` quantifies over those hits instead (see `quantify`). Its reads are the ones the read track shows: `min_footprints` (default the session's, else 5; -1 is "All reads, including uncalled") and the session's other read filters. `read_basis` says it in one line, e.g. "4,560 reads (Min footprints 5)". |

```python
pool = client.start_meta_locus_pool("tss.bed", flank_bp=2000, wait=True)
ws = client.get_meta_locus_reads(pool["pool_id"], seed=1, count=1000)
client.open_meta_locus("tss.bed", flank_bp=2000, count=1000, seed=1, enable_preview=True)
```

### Find sequence

| Method | Description |
|--------|-------------|
| `get_sequence_search_status()` | Whether the loaded genome is searchable, whether BLAST is ready, and the defaults. |
| `find_sequence(sequence, mode=None, max_mismatches=None, evalue=None, max_hits=None, min_length=None, …, wait=True, timeout=600)` | Find a pasted sequence (FASTA, spaces and numbers allowed) in the genome; returns the finished job, its hits in `job["result"]["hits"]` (or the job to poll with `wait=False`). Options left `None` take the defaults. |
| `get_sequence_search_job(job_id)` / `cancel_sequence_search(job_id)` | Poll or cancel a search. |
| `add_sequence_search_track(job_id, label=None)` | A finished search's hits as a temporary annotation track. |

Not on a public server. On a lab server the request carries only the sequence
and numbers, never a path.

### FiberHMM runs

Thin wrappers over the Run wizard's routes. They are local or lab-server only,
with the server's own limits.

| Method | Description |
|--------|-------------|
| `scan_run_inputs(paths, input_kind='reads')` | The samples found in files, folders and zips. |
| `get_pipeline_status()` | What the Run wizard offers here: whether `fiberhmm-pipeline` is installed, the chemistries, references and default options, and `cpg_mask_policies`, the DddA CpG mask values this FiberHMM takes: its `--cpg-mask-policy` choices, plus `off` when its pipeline has `--no-use-m5c` (`None` when they cannot be read). |
| `validate_fiberhmm_run(samples, reference, enzyme='dddb', output_root='', regions=None, cores=0, options=None, min_mapq=None, …, ddda_cpg_mask=None)` | Check a run (no job starts): errors, warnings and each job's command. |
| `run_fiberhmm(samples, reference, …, min_mapq=None, …, nuc_recall_policy=None, ddda_cpg_mask=None)` | Start one job per sample. Every new run passes `--min-mapq` explicitly (default 0). `nuc_recall_policy="topology"` (Hia5 and DddB) keeps fragment structure in nucleosome recall; the default is conservative. `ddda_cpg_mask` (DddA only): the CpG mask, `"unmethylated-only"` (FiberHMM's default), `"methylated-only"` (`--cpg-mask-policy`) or `"off"` (`--no-use-m5c`, for organisms without CpG methylation, such as Drosophila). `None` leaves FiberHMM's default. A pipeline without the option refuses the run, and its errors say why. |
| `get_pipeline_jobs()` / `get_pipeline_job(job_id)` / `get_pipeline_job_log(job_id)` / `cancel_pipeline_job(job_id)` | Follow or stop runs. |
| `recall_library_entry(entry_id, dry_run=True, plan_id=None, cores=None, outdir=None, input=None, keep_old=None, ddda_cpg_mask=None)` | Re-call a library dataset with the current FiberHMM, keeping its run's settings, recorded MAPQ included. `dry_run` returns the plan and its `plan_id`; start exactly that plan with `dry_run=False, plan_id=...`. `ddda_cpg_mask` (DddA datasets): another CpG mask for the re-call, values as `run_fiberhmm`; pass it again when you start the plan. The plan's `settings.cpg_mask` (`header.cpg_mask` for a header re-call) lists the recorded and chosen masks and this FiberHMM's choices. |

### Feature hub live scans

The Scan dialog's routes: the same engine as `fiberhmm-scan`. Each request reads
with the client's read policy (`set_read_policy`, Max gap included). Local or
lab-server only.

| Method | Description |
|--------|-------------|
| `plan_scan(datasets, modules, chrom=None, start=None, end=None, scope='view', parameters=None, **extra)` | 3.1.4's form, still accepted (positional or by name; `region=` as above). `coverage[module]['reuse']` says why an opened scan made without Max gap is reused: no read it kept in these units has a terminal gap above Max gap. `notReused` says why a scan that differs only in Max gap or read policy is not reused. `max_terminal_gap=` sets this call's Max gap. |
| `start_scan(datasets, modules, chrom=None, start=None, end=None, scope='view', parameters=None, **extra)` | Start that scan without waiting (`run_scan(..., wait=False)`). The job's `coverage` carries the same reasons. |
| `get_scan_job(job_id)` | One scan job: its status, progress, coverage and the scans it opened. |

To make a CLI scan that a view at the browser's default read filters reuses,
run `fiberhmm-scan --parameters browser_defaults …`: it scans with the browser's
default read policy (Min footprints 5, uncalled reads hidden, Max gap 500 bp).

### Co-accessibility

| Method | Description |
|--------|-------------|
| `get_coacc_matrix(chrom=None, start=None, end=None, normalization='oe', bin_size=0, min_coverage=20, …)` | Get co-accessibility matrix as numpy array or pandas DataFrame. |
| `get_coacc_matrix_data(chrom, start, end, bin_size=None, dataset_ids=None, normalization=None, …)` | Frontend-name wrapper returning the raw co-accessibility response. |
| `get_coacc_slice(position, chrom=None, start=None, end=None, normalization='oe', bin_size=0, …)` | Get 1D co-accessibility profile from a viewpoint position (virtual 4C). |
| `get_coacc_arcs(chrom=None, start=None, end=None, threshold=1.5, normalization='oe', bin_size=0, …)` | Get top co-accessible pairs as arcs. |
| `get_coacc_metadata(chrom=None, start=None, end=None, bin_size=0, normalization='oe', min_coverage=20, …)` | Get co-accessibility metadata (n_reads, bins, coverage stats). |
| `get_coacc_image(chrom=None, start=None, end=None, normalization='oe', scaling='linear', colormap='fall', …)` | Get co-accessibility matrix as a PIL Image (heatmap). |
| `get_coacc_matrix_png(chrom=None, start=None, end=None, dataset_id=None, dataset_ids=None, …)` | Return the co-accessibility matrix PNG used by the browser panel. |
| `save_coacc_matrix_png(filepath, **kwargs)` | Save the co-accessibility matrix PNG and return `filepath`. |
| `get_coacc_strip(chrom=None, start=None, end=None, width=800, height=120, normalization='oe', …)` | Get co-accessibility triangular strip as PIL Image. |
| `get_coacc_strip_png(chrom=None, start=None, end=None, width=800, height=120, dataset_id=None, …)` | Return the compact triangular co-accessibility strip PNG used by the track. |
| `save_coacc_strip_png(filepath, **kwargs)` | Save the co-accessibility track strip PNG and return `filepath`. |
| `get_coacc_settings()` | Return browser-synced co-accessibility panel/track settings. |
| `set_coacc_settings(track_mode=None, signal_type=None, layer=None, normalization=None, scaling=None, …, **raw_settings)` | Push co-accessibility panel/track settings from Python/Jupyter. |

### Tracks and motifs

| Method | Description |
|--------|-------------|
| `get_tracks()` | Get list of loaded orthogonal tracks (bigWig, bigBed, etc.). |
| `get_tracks_batch(track_indices, chrom=None, start=None, end=None, bins=500, annotation_filters=None)` | Fetch multiple signal/annotation track payloads in one request. |
| `add_track(path, label=None, render_mode=None, track_type=None, ucsc_genome=None, ucsc_track=None, …)` | Add an orthogonal track (bigWig, bigBed, BED, or UCSC API track). |
| `remove_track(track_idx)` | Remove an orthogonal track by index. |
| `reorder_tracks(from_index, to_index)` | Move one orthogonal track from `from_index` to `to_index`. |
| `filter_track(track_idx, filter_names=None)` | Filter track annotations by one or more names; pass None/empty to clear. |
| `get_track_signal(track_idx, chrom=None, start=None, end=None, bins=500)` | Get signal values from an orthogonal track (BigWig, BED, etc.). |
| `get_track_data(track_idx, chrom=None, start=None, end=None, bins=None)` | Frontend-name wrapper returning the full track data response. |
| `get_track_annotations(track_idx, chrom=None, start=None, end=None, filter_names=None)` | Get annotation intervals from a track (BigBed, BED, motif). |
| `export_track(track_idx, chrom, start, end, format='bedgraph', bins=2000, output_path=None)` | Export one track region as bytes; optionally write to `output_path`. |
| `export_tracks_multi(track_indices, labels, chrom, start, end, bins=2000, output_path=None)` | Export multiple tracks as TSV bytes; optionally write to `output_path`. |
| `get_track_cart()` | Return browser-synced track catalog/cart/saved-presets state. |
| `set_track_cart(catalog=None, composite_tracks=None, saved_tracks=None)` | Replace browser track catalog/cart pieces from Python. |
| `get_bigbed_names(url, genome=None, sample_size=None)` | Get unique names from a BigBed-backed motif/annotation source. |
| `add_motif_track(name, sequence, threshold=0.8, render_mode=None)` | Add a motif track by DNA sequence (scans reference for matches). |
| `add_motif_pwm_track(name, counts, label=None, threshold=0.85)` | Add a motif track from a raw A/C/G/T PWM or count dictionary. |
| `add_motif_track_file(file_path, format=None, threshold=0.8)` | Add motif tracks from a file (JASPAR, MEME, PFM, HOMER). |
| `search_jaspar(query, limit=20, genome=None)` | Search JASPAR CORE by TF name or matrix ID (e.g. |
| `add_jaspar_motifs(names_or_ids, threshold=0.85)` | Add JASPAR motifs as scanned tracks, by matrix ID or TF name. |
| `list_motifs(species=None, tax_group=None, tf_family=None, name_contains=None, as_dataframe=True)` | List available JASPAR motifs with optional filtering. |
| `search_motifs(peaks=None, motifs=None, motif_ids=None, threshold=0.8, extend=0, both_strands=True, …)` | Search for TF motifs in peak sequences. |
| `load_custom_motif(name, pwm)` | Load a custom PWM for motif searching. |
| `load_custom_motifs(file_path, format='auto')` | Load motifs from a file. |
| `list_custom_motifs(as_dataframe=True)` | List all registered custom motifs. |
| `clear_custom_motifs(name=None)` | Remove custom motifs. |
| `delete_custom_motif(name)` | Remove a specific custom motif. |

### External track sources and S3

| Method | Description |
|--------|-------------|
| `get_ucsc_curated(genome)` | Get curated UCSC tracks for a genome. |
| `search_ucsc_tracks(genome, query)` | Search UCSC tracks for a genome. |
| `browse_ucsc_tracks(genome)` | Browse UCSC tracks grouped by category for a genome. |
| `get_encode_facets(genome)` | Get ENCODE search facets for a genome. |
| `search_encode(genome, assay=None, target=None, biosample=None, query=None, limit=25)` | Search ENCODE bigWig tracks. |
| `get_chipatlas_status()` | Get ChIP-Atlas metadata loading status. |
| `get_chipatlas_facets(genome)` | Get ChIP-Atlas facets for a genome. |
| `search_chipatlas(genome, antigen_class=None, antigen=None, cell_type_class=None, cell_type=None, limit=25)` | Search ChIP-Atlas tracks. |
| `get_s3_status()` | Get S3 support/configuration status. |
| `configure_s3(profile=None, region=None, endpoint_url=None)` | Configure S3 or S3-compatible storage access for this server. |
| `test_s3_access(url)` | Test access to an S3 URL such as `s3://bucket/key`. |
| `list_s3_bucket(bucket, prefix='', max_keys=100)` | List objects in an S3 bucket/prefix. |
| `get_presigned_url(url, expiration=3600)` | Generate a temporary presigned URL for an S3 object. |

### Dataset catalog

| Method | Description |
|--------|-------------|
| `get_catalog()` | Get the configured dataset catalog, if the server was launched with one. |
| `catalog_load(group_index)` | Load a catalog dataset group into the current browser session. |
| `catalog_unload(group_index)` | Unload a catalog dataset group from the current browser session. |
| `catalog_track_load(track_index)` | Load a catalog orthogonal track into the current browser session. |
| `catalog_track_unload(track_index)` | Unload a catalog orthogonal track from the current browser session. |

### Per-read annotations

| Method | Description |
|--------|-------------|
| `list_annotations()` | List loaded annotation files. |
| `add_annotation(path, label=None, dataset_ids=None)` | Add an annotation file (BED, BigBed, etc.). |
| `activate_annotation(file_id)` | Activate an annotation file for display. |
| `deactivate_annotation(file_id)` | Deactivate an annotation file from display. |
| `delete_annotation(file_id)` | Remove an annotation file. |
| `browse_annotations(directory)` | Browse annotation BigBed files in a local directory. |
| `get_annotations(chrom=None, start=None, end=None, dataset_ids=None, file_ids=None, as_dataframe=True, …)` | Get per-read annotations (e.g., FiberCNN/factorCNN predictions) in a region. |
| `get_annotation_profile(chrom=None, start=None, end=None, file_id=None, dataset_id=None, …)` | Get annotation density profile for a region. |
| `set_annotation_threshold(type_name, threshold)` | Set display threshold for an annotation type. |

### Multi-region compilation

| Method | Description |
|--------|-------------|
| `compile_regions(regions, dataset_id=None, spanning=True, max_reads_per_region=200, anchor='center', …)` | Compile reads from multiple genomic regions into a single normalized view. |
| `render_compiled(regions, width=2000, row_height=3, max_reads=500, show_mods=False, show_fire=False, …)` | Compile reads from multiple regions and render as a single PIL Image. |

### Contact maps (Micro-C / DAF-C)

| Method | Description |
|--------|-------------|
| `load_dafc(cool_file=None, bigbed_file=None)` | Load a .cool/.mcool or DAF-C BigBed file for contact analysis. |
| `get_dafc_status()` | Get DAF-C / Micro-C loading status. |
| `get_dafc_image(chrom=None, start=None, end=None, resolution=None, normalization='none', scaling='log', …)` | Get DAF-C/Micro-C contact matrix as PIL Image. |
| `select_dafc_region(chrom, x_start, x_end, y_start, y_end)` | Query a DAF-C/Micro-C selected contact region for contacts and linked reads. |
| `get_microc_matrix(chrom=None, start=None, end=None, normalization='none', resolution=None)` | Get Micro-C contact matrix data. |
| `get_microc_arcs(chrom=None, start=None, end=None, threshold=0.1, max_arcs=100, min_distance=5000, …)` | Get top Micro-C contact pairs as arcs. |
| `get_microc_virtual4c(viewpoint_start=None, viewpoint_end=None, profile_start=None, profile_end=None, …)` | Get Micro-C virtual 4C profile from a viewpoint position. |
| `get_microc_strip(chrom=None, start=None, end=None, width=800, height=120, normalization='none', …)` | Get Micro-C triangular strip as PIL Image. |
| `get_microc_apa(peaks=None, window=10000, resolution=None, chrom=None, normalization='oe', anchors=None)` | Aggregate Peak Analysis (APA) for Micro-C data. |
| `precompute_microc_expected(chrom=None, resolution=None)` | Precompute a chromosome's expected contacts for global O/E. |
| `get_microc_expected_status()` | Check status of expected value computation. |
| `create_linked_session()` | Create a linked split-view session for DAF-C or Micro-C regions. |
| `get_linked_sessions()` | List active linked split-view sessions. |
| `get_linked_session(session_id)` | Get linked split-view session state. |
| `send_to_linked_session(session_id, regions=None, read_ids=None, contact_mode=None, split_view_mode=None, …)` | Send a DAF-C/Micro-C region pair to a linked split-view session. |
| `get_linked_reads_data(session_id)` | Get raw linked read data for a split-view session. |
| `get_linked_reads_compact(session_id, region, max_reads=500, sort_by='x', hide_terminal_gaps=True, …)` | Get linked reads in compact ReadTrack format for region `'x'` or `'y'`. |
| `get_linked_reads_image(session_id, region, max_width=2000, row_height=3)` | Render linked reads for region `'x'` or `'y'` as a PIL image. |
| `delete_linked_session(session_id)` | Delete a linked split-view session. |

### Primers and capture regions

| Method | Description |
|--------|-------------|
| `get_primer_config()` | Get current primer design configuration (FASTA, BLAST DB). |
| `set_primer_config(fasta_path=None, blast_db_path=None)` | Configure primer design tool. |
| `build_primer_blast_db(force=False, output_dir=None)` | Build/select a local primer BLAST DB from the browser's loaded FASTA. |
| `design_primers(chrom=None, start=None, end=None, min_product=5000, max_product=50000, min_tm=55.0, …, **kwargs)` | Design PCR primers for a genomic region. |
| `design_dafc_primers(chrom, x_start, x_end, y_start, y_end, y_chrom=None, min_product=5000, …, **kwargs)` | Design DAF-C/3C primer pairs for two loci. |
| `design_4c_primers(chrom=None, start=None, end=None, min_spacing=50, max_spacing=500, min_tm=55.0, …, **kwargs)` | Design outward-facing 4C primers inside a viewpoint interval. |
| `get_primers()` | Get currently designed primers. |
| `get_primer_results()` | Get the raw latest primer-design result payload. |
| `get_primer_progress()` | Get progress for the active primer design job. |
| `abort_primer_design()` | Abort the active primer design job. |
| `clear_primers()` | Clear all designed primers. |
| `format_primer_order(primers=None, format='idt')` | Format primers for IDT, Azenta/GENEWIZ, Eurofins, Sigma, generic CSV, or FASTA. |
| `save_primer_order(filepath, primers=None, format='idt')` | Write a vendor primer-order file and return `filepath`. |
| `get_primer_cart()` | Return browser-synced primer cart state from the Primers panel. |
| `set_primer_cart(saved_primers=None, mode=None, cart_track_display=None)` | Replace Primer Design cart state in the live browser. |
| `get_capture_regions()` | Return browser-synced capture cart regions. |
| `set_capture_regions(regions, padding=None)` | Replace the browser capture cart from Python. |

### Copilot

| Method | Description |
|--------|-------------|
| `get_copilot_capabilities()` | Return Copilot-safe API routes, backend status, and model metadata. |
| `plan_natural_language_command(text, context=None, model=None, mode=None, previous_turns=None)` | Plan a browser workflow (`mode="teach"` default, or `mode="act"` for executable actions) without running it. |
| `stream_natural_language_command(text, context=None, model=None, mode=None, previous_turns=None, timeout=120)` | Yield NDJSON Copilot planning events from `/api/nl/stream` (`mode="teach"` or `"act"`). |
| `get_performance_mode()` | Return the active performance preset (`auto`/`low`/`standard`/`high`/`custom`) and effective budgets. |
| `set_performance_mode(mode='auto', browser_tier=None, custom=None, persist=True)` | Switch performance mode or update granular custom performance budgets. |
| `release_caches()` | Release read and profile caches on the running server to free memory immediately. |
| `get_copilot_agent_tools()` | Return the tool schema used by the experimental Copilot agent loop. |
| `copilot_agent_step(messages=None, text=None, context=None, model=None, previous_turns=None)` | Run one backend Copilot agent iteration. |
| `setup_copilot(model_id=None)` | Install/start the configured local Copilot model backend. |
| `probe_copilot_backends()` | Report whether MLX and Ollama Copilot backends are reachable. |
| `set_copilot_backend(backend)` | Switch the active Copilot backend to `'mlx'` or `'ollama'`. |
| `log_copilot_session(session_id=None, started_at=None, snapshots=None, command_history=None, …)` | Persist a browser session log for Copilot evaluation/training. |
| `get_copilot_share_status()` | Return local shared-usage file status. |
| `clear_copilot_shared_usage()` | Clear the local shared-usage file. |
| `reveal_copilot_shared_usage()` | Open the local shared-usage file/folder from the backend process. |
| `get_copilot_share_upload_status()` | Return whether a usage upload receiver is configured. |
| `send_copilot_shared_usage()` | Upload the local shared-usage file to the configured receiver. |

### Rendering and figures

| Method | Description |
|--------|-------------|
| `figure(region=None, *, chrom=None, start=None, end=None, session=None, load_session=False, format='png', …, meta_locus=None, tracks=None)` | Render a figure of the browser's view (Export button equivalent); `meta_locus` draws a pool aligned on its anchor; `tracks` keeps only those rows (headless engine) and refuses the browser's own charts (`"plots"`, `"hub"`, ...) with a message. |
| `render_view(region=None, **kwargs)` | `figure()` as a PIL image (PNG), e.g. |
| `save_view(filepath, region=None, **kwargs)` | Save `figure()` to a file; the format follows the extension (`.png`, `.svg`, `.pdf`). |
| `render(chrom=None, start=None, end=None, dataset_id=None, dataset_ids=None, tracks=None, width=None, …, **kwargs)` | Render the browser's view of a region as a PIL Image, headlessly. |
| `save_figure(filepath, **render_kwargs)` | Render the browser's view headlessly (see `render()`) and save it. |
| `recluster_session(session, *, method='kmeans', k=5, seed=…, features=None, …, meta_locus=None, features_relative=None, anchor_window=None)` | Re-cluster a saved session's panels reproducibly (balanced joint fit) and return the updated session and assignments; `meta_locus` re-clusters a pool's working set (session may be None). |
| `write_cluster_tsv(results, path)` | Write `recluster_session()` assignments and per-cluster counts as TSV. |

### Feature hub: Find, Compare and Quantify (3.2)

The feature hub pools datasets, finds features in them and compares the features
dataset by dataset. Every hub feature has a method here, a Python twin of the
browser's computation, or a refusal that says what to use instead.

- **Find methods** run the hub's Find tabs on the same server endpoints the browser uses.
  A run started from Python shows in the browser's tab, and the reverse.
- **Compare methods** take the feature refs that `get_classes()` returns:
  `{kind, source, id, dataset_id}`, one per dataset for a footprint class.
- **Requests the server refuses** raise `HubRequestError` with the server's
  message (`status`, `detail`, `path`).

The Compare methods take classes explicitly; `get_feature_selection()["classes"]`
gives the browser's selection in that form (see **Selection** below).

**Find › Footprints (footprint classes)**

| Method | Description |
|--------|-------------|
| `find_classes(scope='view', stringency=None, engine='lattice_recaller', *, datasets=None, chrom=…, region=None, parameters=None, wait=True, …, ddda_cpg_mask=None)` | Find footprint classes (`/api/footprint/consensus/jobs`). `scope`: `view`, `peaks` (the selected peaks' span) or `region` (give `chrom`/`start`/`end` or `region="chr:start-end"`). `stringency`: the lattice recaller's discovery stringency (0.5 to 0.95; default 0.90, lower finds finer classes). `engine`: `lattice_recaller` or the deprecated `staged_native_families`, with the panel's preset for it. `ddda_cpg_mask`: the DddA CpG mask: `"off"` sends `input.ddda_m5c_correction=False` (every FiberHMM), and a policy sends `input.ddda_cpg_mask_policy` with `input.use_m5c="on"` (FiberHMM 3.3 or newer; FiberHMM 3.2.2 refuses it with the reason). Matched windows run in the browser and are refused here. Returns the run; one run at a time per session. |
| `get_classes(job_id=None)` | The run's classes (default: the run the browser shows, else the newest finished run), from the class table's Python twin (`services/class_table.py`). Each class has `name` ("Class 025"), `family`, `start`/`end`/`bp`, `datasets`, per-channel prevalence tiers, `pooled` prevalence per dataset with its Wilson lower bound, discrepancy `flags` and `refs`. |
| `export_classes_tsv(path, job_id=None)` | Write the Footprints panel's Export TSV: one row per class and channel, the three prevalence tiers, support, resolution and flags, under `# analysed:` lines. A staged run writes class, id, dataset and span. |
| `get_class_reads(class_id, dataset_id, job_id=None, strand=None, tier=None)` | One class's reads in one dataset, as its Filter keeps them. `tier`: `core`, `core+edge` or `core+edge+loose`. |
| `list_class_runs()` / `cancel_class_run(job_id=None)` | The session's runs (`active_job`, `jobs`), or cancel one. |

**Find › NFRs (NFR families)**

These need the NFR analysis pack, which every release includes. A server without
it raises `NfrPackUnavailable`, a `RuntimeError` that says so; the client detects
the missing pack because `/api/accessibility/schema` answers 404. Other errors,
such as a FiberHMM without the accessibility engine (422) or a public server
(403), pass the server's own message.

| Method | Description |
|--------|-------------|
| `find_nfrs(scope='view', *, datasets=None, chrom=…, nfr_regions=None, parameters=None, wait=True, …)` | Find NFRs, their variants and their co-accessibility with classes (`/api/accessibility/jobs`). `nfr_regions=[[start, end], …]` analyses given NFRs; `parameters`: the workflow's settings (`stringency`, `bootstrap`, `min_fraction`, …). |
| `get_nfrs(job_id=None)` | The run's NFRs (default: the newest finished run), each with its detection and `variants`. |
| `get_nfr_pairs(job_id=None)` | The co-accessibility pairs (`a`, `b`, their kinds, the per-dataset association), as the NFR pair arcs draw them. |
| `list_nfr_runs()` | The session's NFR runs, without their results. |

**Find › Nucleosomes**

| Method | Description |
|--------|-------------|
| `analyse_nucleosomes(analysis=None, *, datasets=None, scope='view', chrom=…, parameters=None, workers=None, wait=True, …)` | Analyse (`/api/nuc/jobs`): calibrate once per dataset, then decode the view's molecules. `analysis` names it (default `"current"`). |
| `list_nuc_analyses()` | `{active, analyses: [{id, label, config, job_id, status}]}`: the analyses this client started, by name, then the open browser's hub Nucleosomes tab analyses (its Analysis picker: `source: "browser"`, `set_id` `browser:nuc-geometry:<id>`, `settings`, and `legacy_panel_id` for one migrated from a 3.1 panel; `config` is the view it analyses, so `get_regularity(analysis=id)` reads it). Without either, the session's current analysis (its newest nucleosome job, whoever started it) is the one entry. |
| `get_regularity(analysis=None, *, parameters=None, cohort='overlapping', per_molecule=False, adopt=False)` | The Regularity view per dataset (`/api/nuc/regularity`): score distribution against the random-packing reference, score along the region, local repeat length, score against m6A density, the m6A autocorrelation and a summary. |
| `get_geometries(analysis=None, *, patch_params=None, regularity=None, reference=None, cohort='overlapping', site=None, site_state='nfr', show='patch', adopt=False)` | Shared patch geometries (`/api/nuc/geometries`): carrier shares per dataset, nested pairs, member stacks, carrier profiles, read assignments and, with `site`, the association with the site's NFR or TF state. |
| `get_patches(analysis=None, *, score=None, fdr=0.05, …)` | The Patches view: per-molecule regularity patches (`nPatches`, `patchStats`, the patch `stack`, and each read's geometry group and carried geometries in `assignments`) from the same computation. `score=[{key, type, chrom, start, end}]` scores those patches instead (`/api/nuc/patches`: fraction, the shift-within-read recurrence test, BH q). |
| `get_spacing(analysis=None)` | The Spacing view (`/api/nuc/summary`): per dataset, nucleosome sizes, spacing (the repeat-length distribution, `spacing.nrl`), segments and window metrics. |

The read requests send `adopt: false` by default, so a script never changes the
lane settings the open browser draws. An Analyse of the same datasets started
meanwhile answers HTTP 409, "Replaced by a newer analysis": ask again when it
ends.

**Compare**

| Method | Description |
|--------|-------------|
| `get_combinations(classes, *, datasets=None, states=None, density=None, max_k=6, not_covered='separate', density_match='regularity', density_bins=5, density_min_per_bin=5)` | The Combinations tab, computed by the Python twin of its engine (`services/class_combinations.py`, `comboStats` and `densityMatchedShare`). The output: per dataset, each present/absent combination's reads and share of the reads callable for every class, each class's prevalence, density-matched shares when a regularity geometry is among the classes, and Cluster's "Not covered" group (`notCoveredGroup`). When matching applies but no densities could be read, `densityNote` says so, as the tab does. It reads the per-read states from `/api/features/states` (16 refs per request) and the m6A densities from `/api/cluster_molecules`, as the tab does; pass `states` or `density` to use your own. More than `max_k` classes raises the tab's message. |
| `get_feature_states(classes)` | Per-read states (`'1'`, `'0'`, `'.'`) of features per dataset and read: the input of Combinations, Cluster, Sort and Filter. |
| `run_association(pairs, mode='M1', *, response=None, group=None, scope=None, datasets=None, options=None, label=None, wait=True, …)` | Associate (FiberHMM's assoc, `/api/hub/assoc/jobs`). A pair is `(a, b)` or `{"a", "b"}` of set refs: `{"kind": "scan", "setId"}` or an inline set `{"kind": "inline", "setId", "typeId", "label", "hits", "coverage"}`. `a` alone for M2. A list of pairs runs one after another, because the server runs one association at a time. |
| `get_association_runs()` / `get_association_run(job_id)` / `cancel_association(job_id)` / `get_association_modes()` | The session's runs with their results, one run, cancel, and the modes M1 to M4 with their questions and units. |
| `run_differential(a, b, features, *, test='fisher', density_match=False, density_bins=5, replicate_aware=False, min_reads=5)` | Differential (`/api/plots/differential`): per feature, a per-read test of A against B, with effect sizes, 95% intervals and BH q. `a`/`b`: a dataset id, a list of them, or `{"label", "datasets", "reads": {ds: [names]}}`. `features`: `get_classes()` rows or refs (a class's refs in several datasets are one feature). |

**Selection**

The browser has one class / hit selection: right-clicking a class in the tracks, a row in the hub, a hit
outline and these calls all change the same list. The selection bar, the hub's selection tray, the toolbar's
Cluster, Sort and Filter, Combinations and Differential (Features = Hub selection) all use it, and it is
saved with the session. Selected peaks are a separate selection, shown in the tray as "+N peaks". A hit
without per-read states stays selected but is "not combinable": Cluster, Sort, Filter and Combinations leave
it out, as they leave out a class that isn't in this view. The read selection is a different thing:
`get_selection()` returns read ids.

| Method | Description |
|--------|-------------|
| `select_classes(refs, *, mode='replace')` | Select classes and hits in the open browser. `refs` can be feature refs (`{kind, source, id, dataset_id}`, for example `get_feature_selection()["refs"]`), `get_classes()` rows, or hub hits (`query_hits()` rows, or dicts with `set_id` and `hit_id`). The browser looks a hub hit up among the sets it lists; `get_feature_selection()["unresolved"]` counts the hits it couldn't find. `mode` is `"replace"`, `"add"` or `"remove"`. Each call is an undo step in the browser. |
| `get_feature_selection()` | The selection: `refs` (a hub hit's ref carries `hub_hit`, so it can go back into `select_classes`), `classes` (the combinable classes in view: `short`, `label`, `kind`, `type_id` and their `refs`, so `get_combinations(sel["classes"])` counts what the Combinations tab does), `hits` (the hub's view of the selection: `set_id`, `hit_id`, `type_id`, `label`, `chrom`, `start`, `end`, `has_states`), and the counts `not_here`, `not_combinable`, `peaks` and `unresolved`. A snapshot from `get_browser_settings()` keeps the selection, and `apply_browser_settings` restores it. |
| `clear_feature_selection()` | Clear the class / hit selection. Selected peaks stay selected. |

```python
classes = client.get_classes()
client.select_classes(classes[:2])                          # FP3 and FP5 in every dataset
rows = client.query_hits(scope="view", filters={"type_filter": "nuc.geometry"})["rows"]
client.select_classes(rows[:1], mode="add")                 # plus a regularity geometry
sel = client.get_feature_selection()
print([c["short"] for c in sel["classes"]], sel["not_combinable"])
combos = client.get_combinations(sel["classes"])            # the tab's Combinations, in Python
client.clear_feature_selection()
```

**Find › State rules** (anchored state labelling; the rules are your own `*.staterules.json` files)

A rule set names states. Each state is a condition on a read's calls relative to an anchor (a TSS, a TES or a site),
strand-aware: which calls (`targetLayers`, `sizeMin`, `sizeMax`, the per-call fields of a Labeling colour rule), the
window `[from, to)` in bp relative to the anchor (negative = upstream on the anchor's strand), the test (`overlap`,
`span`, `centre` or `none`) with `minCalls` / `negate`, an optional `density` (calls per kb by centre in its own window),
an optional `requireSpan` window and an optional `dependsOn` another state listed above it. A read is `1` (in the
state), `0` (evaluable, not in it) or `.` (it does not cover what the state reads). Every field has a default; the
built-in example (`GET /api/state_rules/default`) is illustrative only and not tuned to any data.
TSS = a gene's first base on its strand, TES = its last base on its strand (0-based; the widest span of a gene name's
transcripts). The engine is the Python twin of the browser's (`browser/services/state_rules.py`, pinned by a shared
golden), so these give the tab's numbers.

| Method | Description |
|--------|-------------|
| `label_states(rules=None, anchors='tss', *, datasets=None, region=None, layers=True, joint=None, max_reads=20000, out_tsv=None)` | Label the reads at the anchors: the table (anchor × state × dataset: `k` reads in the state of `n` evaluable, `share`, Wilson 95% `lo` / `hi`), its TSV, and with `layers` the states as read layers `st_<id>` (colours, metaprofiles, filters, Plots, Quantify and figures read them; a re-run replaces them). `rules`: a dict, a rule-set path, or None for the browser's current set. `anchors`: anchor dicts, `'tss'` / `'tes'` / `'tss+tes'` (genes in `region` or the view), gene names, or a BED / TSS-TES table path. `joint=[a, b]` adds the joint states of reads evaluated at both anchors. A BAM whose `@CO MA-TYPES` already declares the state layers (`<id>` or `st_<id>`) is read directly: `mode == "precomputed"`. |
| `get_read_states(rules=None, anchors='tss', *, datasets=None, region=None, max_reads=20000)` | Per read × anchor: `{dataset, read, anchor, states: {id: '1'|'0'|'.'}, calls: {id: [[start, end], ...]}}` (the calls that made each state hold). No layers. |
| `quantify_states(rules=None, anchors='tss', *, datasets=None, region=None, joint=None, out_tsv=None)` | The table (and joint states) without attaching layers. |
| `get_state_rules()` | The open browser's State rules tab: `rules`, `anchor_mode`, `kinds`, `picked_genes`, `bed_path`, `table_path`, `path` and `last_run`. |
| `set_state_rules(rules=None, *, anchors=None, kinds=None, genes=None, bed=None, table=None, path=None, run=False)` | Set the tab: the rule set (dict or path), the anchor mode (`'genes'`, `'picked'`, `'bed'`, `'table'`), TSS and/or TES, picked genes, a BED or table path; `run=True` runs it. |
| `write_state_bam(output, rules=None, anchors='tss', *, dataset=None, region=None)` | A BAM of a dataset's records over the anchors' windows with the state layers appended to MA (`st_<id>.:start-len`, molecular coordinates, copies of the calls that made the state hold), `XS:Z` (states present or `none`) and `@CO MA-TYPES`; it opens as precomputed states. Only the reads the read track shows are written (the read filters: Min footprints, duplicates / QC-fail, signal filters; no secondary alignments); with Min footprint quality set it is refused. Writing over the dataset's own BAM, or adding layers a BAM already has, is refused. Whole BAMs: FiberHMM's `fiberhmm-label-states`. |
| `figure_states(rules=None, anchors='tss', *, states=None, datasets=None, label_region=None, **figure_kwargs)` | Label with layers, switch the `st_<id>` layers on, and draw `figure(**figure_kwargs)` with them on the reads. The tab's table itself is a browser chart (`figure(tracks=['hub'])` is refused); its numbers are `quantify_states`. |
| `clear_state_layers()` | Remove the state layers from every dataset. |

On a meta-locus, state rules are refused with a message: they read each anchor's own genome coordinates. Use the
sites' BED file as anchors on the real locus instead.

```python
rules = "promoter_states.staterules.json"                  # your own rule set
res = client.label_states(rules, "tss+tes", joint=["tss:chr1:1000:+", "tss:chr1:9000:-"])
for row in res["table"]:
    print(row["anchor"], row["state"], row["dataset"], row["k"], row["n"], row["share"])
reads = client.get_read_states(rules, "tss")
client.figure_states(rules, "tss", format="png")
```

**Quantify**

| Method | Description |
|--------|-------------|
| `quantify(spec=None, *, bounds=None, windows=None, hits=None, out_tsv=None, load_session=False, **fields)` | The Quantify table for a QuantSpec (`get_window_quant()["spec"]` or a session's), with `fields` over it. It runs the card's engine's Python twin through `quantify_window` (comparisons `clusters`, `datasets`, `clusters-datasets`, `pools`). With `hits=[…]` (or `bounds="hits"`) it quantifies over those hits; see below. The reply is a dict whose `figure()` raises `NotImplementedError` (the bars are drawn by the browser's card: plot `reply["tsv"]` or export the card). |

**Quantify over selected hits** (`bounds="hits"`). `hits` takes dicts with `chrom`, `start`, `end`
and optionally `id` and `label`, the `refs` of `get_feature_selection()`, or `query_hits()` rows.
Without `hits`, `bounds="hits"` reads the view's own selection.

- Each read-hit pair is one unit, as a meta-locus counts read-site pairs. `hit_union=True` counts
  each read once over the union of the hits it covers.
- `hit_cap` limits the hits, in selection order (default 200).
- When every hit is inside the view, the panels' own reads are used (curve units, as the card).
  When any hit is outside it, every hit reads a fresh seeded sample of its own locus (exact bp).
- One hit gives exactly that window's table.
- The area statistic uses the hits' mean length. The flank and dataset baselines read the region.
- Hits are refused on a meta-locus (quantify its sites), and together with `windows`.

```python
client.set_quant_spec(bounds="hits")          # the open card: over the selection
sel = client.get_feature_selection()["refs"]
q = client.quantify({"measures": ["layer:nuc", "layer:tf"], "comparison": "datasets"}, hits=sel)
print(q["tsv"])
```

**Quantify by selection** (`comparison="selection"`, the hub's Compare › Quantify) groups the reads by the
selected classes. Only reads callable for every selected class are grouped, as Combinations counts them, so a
class's share in a group equals the share you'd work out from the Combinations rows. The groups are per dataset:

- by default, the first selected class: carriers (`G1+`) against non-carriers (`G1−`);
- `selection_group_by=["*"]`: every combination of the selected classes;
- `selection_group_by=["FP3", "G1"]`: those classes' combinations (short names or class keys).

Reads not callable for some class form a "Not covered" group (`not_covered="separate"`, the default), or are left
out (`"exclude"`). More than `max_k` classes (6) raises the tab's message. The measures are the selected classes'
shares of reads (short names or `sel:<class key>`); by default, the classes you didn't group on. `classes` defaults
to the browser's selection (`get_feature_selection()["classes"]`). The states come from `get_feature_states`, or
pass `states=`. The tab's engine and its twin (`services/window_quant_selection.py`) share a golden file. In the
browser, the tab also takes layer measures; here, a layer measure with `comparison="selection"` raises a message
saying so. `quantify_window(comparison="selection")` is refused, because a view's clusters aren't the selection's
groups.

```python
sel = client.get_feature_selection()                      # three classes selected in the browser
q = client.quantify(comparison="selection")               # FP3 and N1 shares, G1 carriers vs non-carriers
every = client.quantify(comparison="selection", selection_group_by=["*"], measures=["FP3"])
print(q["tsv"])
```

`quantify` refuses `comparison="selection"` together with selected hits (`bounds="hits"` or `hits=`) with
`NotImplementedError`: the selection's measures here are per-read class shares, which no bounds change. The
browser's hub Quantify tab computes layers by selection over hits.

```python
run = client.find_classes(stringency=0.85)                  # this view, every dataset
classes = client.get_classes()
client.export_classes_tsv("classes.tsv")
combos = client.get_combinations(classes[:3])
for row in combos["rows"]:
    print(row["label"], {ds: v["fraction"] for ds, v in row["perDataset"].items()})
diff = client.run_differential("wt", "mutant", classes)
client.analyse_nucleosomes()
geo = client.get_geometries()
```

### Graph carriers and Quantify on graph bounds (3.2)

The insertion menu of a graph panel (and the inspector) offers **Quantify this insertion…** and **Carriers**
(select, keep only, split by carrier). The same server endpoints answer Python, so the numbers match:

```python
feats = client.graph_features("chr3:128,630,000-128,680,000", min_bp=300)
het = next(f for f in feats if f["zygosity"] == "heterozygous")
status = client.carrier_status(het, as_dataframe=True)          # carrier / non-carrier / not covering per read
q = client.quantify_window(bounds={"graph": {"feature": het["id"], "part": "interior"}},
                           measures=["graph:opening", "layer:fire", "layer:nuc"])   # carriers × dataset
q["result"]["cells"], q["profile"]["series"]                    # the card's table and the profile along the insertion
client.select_carriers(het)                                     # in the open browser
client.set_graph_quant(axis="bp", feature=het["id"], open=True)
```

- Carriers are reads on a path that carries the insertion and cover its bound; non-carriers are reads on a path
  with no inserted sequence there (measured at the junction ± `junction` bp, named in every label). Native reads
  on the target are carriers by CIGAR or clip evidence (`min_allele_fraction` of the allele within
  `native_window` bp) and non-carriers when aligned across the boundary with no such event.
- Eligibility follows the toolbar's "spanning reads" checkbox (`spanning`): checked, a read spans the bound plus
  `margin` bp each side; unchecked, any overlap.
- A dataset with no non-carriers shows its carriers alone, with a note; no other reads stand in for them.
- The statistic is the mean (carriers and non-carriers are measured on bounds of different lengths); `stat="sum"`
  or `"max"` is refused. Requests carry the client's read policy (uncalled reads, duplicate / QC-fail toggles).
- Graph panels are drawn by the browser: `graph_figure()` and graph figure tracks are refused with a message.

| Method | What it does |
|---|---|
| `graph_features(region=None, min_bp=0, target=None, registration=None)` | insertions in a window (≤ 50 kb) with id, bp, zygosity and each path's carriage |
| `carrier_status(feature, datasets=None, as_dataframe=False, min_footprints=None, **options)` | every read's status, path and evidence, over the reads the read filters keep (`min_footprints`: default 5; -1 all reads) |
| `quantify_window(bounds={"graph": {"feature", "part", ...}}, measures=None, comparison=None)` | the card's table (`comparison`: carriers-datasets, carriers, haplotype-datasets, datasets), TSV, notes and `profile` |
| `select_carriers(feature, which="carriers", mode="replace")` | select carriers / non-carriers / not covering in every panel of each dataset |
| `filter_carriers(feature, which="carriers")` | keep only them (its own read filter) |
| `clear_carrier_filter()` | clear that filter only |
| `split_by_carrier(feature, groups=("carriers", "non-carriers"))` | peer split panels per dataset |
| `set_graph_quant(axis=None, part=None, comparison=None, measures=None, feature=None, open=None, **options)` | the card's saved settings (`axis`: "scaled" or "bp"), open or close it |
| `get_graph_quant()` | the card's settings and open insertion |
| `graph_figure()` | refused: graph panels are drawn by the browser |

Options and defaults: `part` interior · `flank` 500 · `junction` 150 · `margin` 50 · `spanning` the checkbox ·
`opening_bp` 150 · `min_allele_fraction` 0.5 · `native_window` 50 · `native_non_carriers` True ·
`native_partial_bp` 10 (a shorter insertion or clip near the boundary: not judged) · `axis` scaled ·
`interior_bins` 20 · `flank_bins` 10 · `size_from`/`size_to` 0/90.

## Cluster pop-outs as datasets

Turn one or more clusters into first-class native BAM datasets backed by private indexed BAM subsets so every
cross-dataset analysis (joint `cluster_all`, Quantify, Plots, metaprofiles, `find_classes`, Hub scans, exports,
and figures) treats each popped-out cluster as its own dataset without leaking parent-only reads.

| Method | Description |
|--------|-------------|
| `pop_out_clusters(cluster_ids=None, *, source_dataset=None, source_panel=None, sources=None, combine="union", mode="follow", membership="current", minimize_source=True, fit=None, chrom=None, start=None, end=None, read_ids=None, exclude_read_ids=None, labels=None, colors=None)` | Create pop-out dataset(s) from one or more clusters. Linked panels pop out of each linked dataset separately (never pooled). Returns pool descriptors including `dataset_id`, `count`, `fit_count`, `refill_count`, and SHA-256 `membership_digest` matching the browser UI. |
| `get_dataset_panels()` | Return dataset panels (`panel_id`, `dataset_id`, `state_key`, `collapsed`, `link_group`, `pop_out_of`, `locus`, `read_pool`). |
| `get_read_pool(dataset_id, *, include_members=False)` | Inspect a pop-out dataset's provenance, counts, `membership_digest`, mode (`follow` / `freeze`), and optional canonical member read IDs. |
| `refresh_read_pool(dataset_id, *, chrom=None, start=None, end=None, read_ids=None, exclude_read_ids=None, reconnect=False)` | Explicitly refresh a `follow`-mode pop-out over a widened/panned view overlapping the fitted region (retaining starting reads and taking in refilled reads; outside the fitted region keeps frozen molecules). |
| `freeze_read_pool(dataset_id)` | Freeze a `follow`-mode pop-out to its exact current molecules. |
| `popout_tree(*, include_members=False)` | Return the pop-out lineage tree (`nodes`, `node_order`, `folders`, `window_names`, `total_cache_bytes`, `can_undo`, `can_redo`), including open, minimized, and closed pop-outs. |
| `save_tree(path=None, *, branch_node_id=None, include_twins=True)` | Export the whole pop-out tree or a single branch as portable JSON (`fiberbrowser.popout_tree/1`) containing authoritative read-ID lists and clustering provenance (no BAMs). Writes to `path` if provided. |
| `load_tree(source, *, path_mapping=None, merge=True, check_only=False, open_active=False, open_nodes=None, sync_ui=True)` | Load a saved pop-out tree file or dict, verify source BAMs against saved read-ID lists (reporting `missing_reads_by_node`, `total_missing_reads`, and `warnings` if any source BAM changed), and lazily build private BAM caches only when nodes are opened. |

Both `pop_out_clusters` and `refresh_read_pool` also accept optional read-policy overrides (`min_footprints`, `max_terminal_gap`, `min_fp_quality`, `spanning`, `include_duplicates`, `include_qcfail`, `hide_uncalled`), defaulting to the server's request read policy when omitted.

### Checkpoints

Named, immutable whole-experiment snapshots capturing datasets, references, pop-out read pools, complete cluster fits (including `cluster_element_info`) and completed refill results, workspace read settings, and displayed read scopes, restored transactionally via preflight and isolated staging. Pass `workspace="ws-..."` to `BrowserClient(...)` to target an independent server workspace.

| Method | Description |
|--------|-------------|
| `checkpoint(name=None, *, description=None, kind="manual", reason=None, chrom=None, start=None, end=None, frontend_state=None, panel_read_scopes=None, deduplicate=False, protect_checkpoint_id=None, expected_generation=None, expected_project_id=None, require_displayed_scope=False, wait_for_browser=True, timeout=30.0, window_id=None, idempotency_key=None)` | Capture an immutable checkpoint of the current workspace experiment (raises `CheckpointError` on running jobs or non-exact features). |
| `checkpoints()` | List saved checkpoint metadata records for this workspace's project. |
| `get_checkpoint(checkpoint_id, *, expected_project_id=None)` | Inspect a checkpoint's metadata, file dependencies, read settings, and panel read-scope summaries. |
| `check_checkpoint_files(checkpoint_id, *, search_root=None, mapping=None, expected_project_id=None)` | Verify a checkpoint's local and remote file dependencies and strong fingerprints, with optional relinking search. |
| `get_checkpoint_read_scope(checkpoint_id, panel_id=None, *, expected_project_id=None)` | Return the captured displayed-read scope(s) and ordered displayed read IDs for a checkpoint. |
| `prepare_checkpoint_restore(checkpoint_id, *, path_mapping=None, expected_generation=None, expected_project_id=None, protection_token=None)` | Run Phase A preflight and Phase B isolated candidate staging without altering the active workspace. |
| `restore_checkpoint(checkpoint_id, *, path_mapping=None, search_root=None, expected_generation=None, expected_project_id=None, prepare_id=None, idempotency_key=None, safety_checkpoint=True, wait=True, timeout=60.0)` | Transactionally restore a checkpoint (preflight, isolated staging, atomic commit) and wait for browser hydration/verification when connected. By default (`safety_checkpoint=True`), captures an automatic backup protecting `checkpoint_id` from eviction first and binds the restore to its generation and project (pass `safety_checkpoint=False` to opt out). |
| `delete_checkpoint(checkpoint_id, *, expected_project_id=None)` | Delete a checkpoint record and reclaim only unreferenced deduplicated storage objects (project-scoped against concurrent project switches). |
| `rename_checkpoint(checkpoint_id, name, *, description=None, expected_project_id=None)` | Rename a checkpoint (and optionally update its description) without modifying immutable stored objects. |
| `pin_checkpoint(checkpoint_id, pinned=True, *, expected_project_id=None)` | Pin or unpin a checkpoint (pinned automatic checkpoints are protected from retention cleanup and eviction). |
| `branch_checkpoint(checkpoint_id, name=None, *, description=None, path_mapping=None, expected_generation=None, expected_project_id=None, idempotency_key=None, safety_checkpoint=True, wait=True, timeout=60.0)` | Create a named child checkpoint initialized from `checkpoint_id`, sharing its immutable objects, and activate it transactionally. By default (`safety_checkpoint=True`), captures an automatic backup protecting `checkpoint_id` from eviction first and binds the branch to its generation and project (pass `safety_checkpoint=False` to opt out). |
| `compare_checkpoints(left_id, right_id, *, expected_project_id=None)` | Compare two checkpoints and return a lightweight structured diff table across datasets, reference, view, clustering, refill, pop-outs, filters, and plots. |
| `checkpoint_settings()` | Return the current project's configurable checkpoint retention and storage limits. |
| `set_checkpoint_settings(*, max_manual_checkpoints=None, max_auto_checkpoints=None, auto_retention_days=None, max_project_bytes=None, expected_project_id=None)` | Update per-project checkpoint limits (manual cap, automatic cap, retention days, and project byte quota). |
| `checkpoint_recovery()` | Inspect available durable crash-recovery snapshots and persisted projects on disk. |
| `restore_recovery(*, project_id=None, expected_project_id=None, path_mapping=None, expected_generation=None, expected_digest=None, expected_updated_at=None, require_empty_workspace=False, auto_checkpoint=True, wait=True, timeout=60.0)` | Transactionally restore the durable working-state recovery snapshot for the current or specified project (optionally verified against `expected_project_id`/`expected_digest`/`expected_updated_at`). By default (`auto_checkpoint=True`) saves an automatic backup before replacing existing workspace work unless `require_empty_workspace=True`. |
| `clear_recovery(*, project_id=None, expected_digest=None, expected_updated_at=None)` | Clear the durable recovery snapshot (optionally conditioned on exact digest/timestamp) while leaving all saved checkpoints intact. |
| `checkpoint_projects()` | List persisted checkpoint projects stored on disk. |
| `open_checkpoint_project(project_id)` | Attach the current workspace to a persisted checkpoint project on disk. |
| `workspace_revision()` | Return the workspace's monotonic `workspace_generation`, `read_settings_revision`, `checkpoint_revision`, and `active_checkpoint_id`. |

Example v3.0 session round-trip and relocating files across active sessions vs historical checkpoints:

```python
client.save_session("analysis_with_checkpoints.json", include_checkpoints=True)
# Import both the active view and all checkpoints into a fresh local project:
client.load_session("analysis_with_checkpoints.json", import_checkpoints=True)
# Or restore only the active view without importing checkpoints:
client.load_session("analysis_with_checkpoints.json", import_checkpoints=False)

# Relocating a v3.0 session to another machine/folder:
# `load_session(..., path_mapping=...)` relinks the active session immediately,
# while immutable historical checkpoints keep their original saved paths and
# digests. When restoring an imported historical checkpoint later, resolve its
# files with `check_checkpoint_files()` and pass the mapping to `restore_checkpoint()`:
checked = client.check_checkpoint_files(cp_id, search_root="/new/data/dir")
client.restore_checkpoint(cp_id, path_mapping=checked["mapping"])
```

### Variants (3.2.1)

The Variants panel's analyses (Find › SNPs, Inspect › Reads / Sequence / Evidence, the one selection) from Python.
Each method sends the request the browser sends to the same endpoint, so the numbers match the panel:

```python
snps = client.scan_snps("sample_a", "chr3:1,000,000-1,050,000")       # the SNP tab's scan, one row per call
snps.attrs["scan"]["median_depth"], snps[["pos", "alleles", "maf", "daf_safe"]]
ins = {"chrom": "chr3", "pos": 1_020_310, "dataset": "sample_a"}       # the insertion cluster nearest pos
lens = client.insertion_lens(ins, flank=2000)                          # carriers + reference reads, insert-local
lens["cluster"], len(lens["carriers"]), lens["consensus"]["method_label"]
ident = client.identify_insertion(ins)                                 # local search (RepeatMasker naming on)
ident["result"]["verdict"]
link = client.variant_linkage({**ins, "len": 310, "t": "I"}, as_dataframe=True)
client.select_variants(snps[snps.maf > 0.3])                           # tick them in the browser's selection
```

- **Refs.** Every method takes the contract's variant refs: a FeatureRef of kind `sv` (`id` `"I:<ref>:<len>"` or
  `"D:<ref>:<len>"`), `var-snp`, `var-diff` or `graph-bubble` (e.g. from `get_feature_selection()`), a hub hit
  (`set_id`, `hit_id`; `query_hits()` rows), a `scan_snps()` row, or a simple dict: `{"chrom", "pos", "len", "t",
  "dataset"}` (`t` "I" or "D"; without `len` the lens takes the cluster nearest `pos`), and a lifted difference as
  `{"dataset", "chrom", "ref_start", "ref_end", "alt_bp", "id"}` (or with its frozen `target`).
- **Defaults** are the panel's. SNP scan: `min_maf` 0.1, `min_depth` 20, `both_strands` True, `min_bq` 20,
  `min_mapq` 0, `mode` "auto"; `passing_only` True (the tab hides calls failing a filter); `kind` "all". Lens:
  `flank` 1000 and `anchor` "consensus" on a BAM; a lifted difference opens as the detailed workspace does
  (`flank` 0, `anchor` "left"), from `/api/differences/inspect` molecule calls then `/api/differences/lens`.
  Evidence: putative included, conflicting and ambiguous left out. Duplicate / QC-fail reads follow the client's
  read policy (`set_read_policy`).
- **The lens's layout.** Coordinates are insertion-local whatever the anchor; `anchor` and `reverse` are how the
  browser draws them and are returned in `view` (with the anchor it would use: consensus falls back to stretch
  without a consensus). Carriers outside the evidence boxes are left out of `carriers`, as the panel leaves them
  undrawn (`hidden_by_policy` counts them). Footprint pattern groups are computed by the browser (refused).
- **A graph allele.** Inspect › Graph › Identify this allele sends the allele's bases with its target position.
  `identify_insertion(bubble_ref, seq=bases)` sends the same request (the length is the bases'); a `graph-bubble`
  ref without `seq` is refused, since the lens consensus of a dataset's reads is not the graph allele.
- **Dfam** sends the sequence to dfam.org: `identify_insertion(..., dfam=True)` is refused unless `confirm=True`,
  before any request. The local search sends nothing; RepeatMasker naming (`rmsk`, on by default as in the tab)
  sends hit coordinates only.
- **Read policy.** `insertion_lens()` and `open_alt_allele()` send the client's read policy (`set_read_policy`):
  duplicates and QC-fail reads, and the uncalled-read rule (`hide_uncalled`) on every request they make, as the
  browser sends it, so they read the reads the browser's lens reads.
- **Alt allele** panels are a Preview feature: `open_alt_allele()` is refused while Preview features are off,
  unless `enable_preview=True`. It builds (or reuses) the dataset on the server and returns it; open it in the
  browser to see it as a panel.
- **The panel and Find.** `set_variants_tab()` / `get_variants_state()` drive and read the docked panel (legacy
  tab names such as "snps", "combos", "lens" are mapped as sessions are). `find_variants()` asks the server-side
  merge the panel renders: SNP rows come from cached scans, so it scans each aligned dataset first (`scan=None`:
  when the kinds include SNPs or indels, as Auto scan); a cell without counts keeps its status (`not_scanned`,
  `lifted_not_scanned`, `no_feature`, `host_only`, ...) in `<dataset>.status`. The policy defaults to the open
  panel's, else putative in, conflicting / ambiguous out. Each dataset's cell is the one the panel's table shows,
  chosen the same way (a SNP row reads its SNP call first, a lifted dataset its differences): `<dataset>.source`
  says which source, `<dataset>.stat` what the number is (`carriers`, or `minor_allele` for a SNP call), with
  `<dataset>.carriers` (carrier reads), `<dataset>.minor` (a SNP call's minor-allele reads), `<dataset>.n` and
  `<dataset>.share` (carrier share or minor-allele fraction).
- **A DAF panel's strand.** When a dataset's selected panel shows one strand (CT or GA), `scan_snps()`,
  `find_variants()`, `genotype_groups()` and `variant_linkage()` read that strand's reads only, as the panel's read
  track and its Variants requests do; `scan_snps(strand="CT")` names it explicitly.
- **One read snapshot per call.** Every Variants method (`scan_snps()`, `find_variants()` and the scans it runs,
  `inspect_variant()`, `carrier_status()`, `genotype_groups()`, `variant_linkage()`, `insertion_lens()`,
  `open_alt_allele()`, `quantify_variant()`) takes one read-filter snapshot and sends it with each of its
  requests, as the browser's Variants requests carry theirs: the open browser's read filters (Min footprints with
  -1 kept for "All reads, including uncalled", footprint quality, duplicates / QC-fail, Spanning reads only and the
  signal filters), under the client's read policy (`set_read_policy()`), under the call's own `read_filters={...}`
  (keys `min_footprints`, `min_fp_quality`, `include_duplicates`, `include_qcfail`, `hide_uncalled`, `spanning`,
  `signal_filters`; `quantify_variant()` also takes `min_footprints=`). So a scan and the Find that reads it never
  disagree about the reads. Min footprints and uncalled reads are one setting: `hide_uncalled=False` is -1, and a
  layer's own `min_footprints` wins over it. A policy naming `include_duplicates` / `include_qcfail` is a layer of the
  same snapshot. None means "not given"; toggles take True / False (or "true" / "false"), and signal filters are
  named `hideBackground`, `excludeUnscored`, `requireDetectable`, `requireStructure` (or their snake_case). Graph
  `carrier_status()` and graph `quantify_window()` bounds take `read_filters` too. `scan_snps()` and
  `genotype_groups()` also read a dataset's selected panel's read subset (Keep only, a split panel) as that panel's
  scan and Genotype do; `find_variants()` stays pooled, as Find's.
- **One reference per pool.** Datasets shown on a panel's own reference pool apart from the main genome's, as Find
  pools them: `inspect_variant()` asks Find for the pool on the variant's reference (`panel_genome` when it is a
  panel's own), and `genotype_groups()` defaults to the browser's Genotype pool on the refs' reference
  (`get_variants_state()["pools"]`, `["dataset_genomes"]`). A variant of another chromosome than the request's region
  is refused.
- **One policy for every entry point.** `find_variants()`, `inspect_variant()`, `carrier_status()` and
  `quantify_variant()` send the policy the browser sends: the given or open panel's policy with duplicates and
  QC-fail reads as the client's read policy shows them (`set_read_policy()`, as the browser's read toggles), unless
  the given policy names them; and the browser's SV conflict settings (`get_variants_state()["conflict_options"]`)
  unless `conflict_options=` is given.
- **Inspect and carriers.** `inspect_variant()` asks Find ±500 bp around the variant (no counts), takes the row that
  is the variant (the record the ref names, then the records it keeps in `aliases`, then its key, then an older key
  that fits exactly one row, then the closest unambiguous match within 10 bp; a small insertion is never matched by
  closeness), and asks the carrier façade once per alias (at most 6; native SVs over the browser's view when it holds
  them, else ±2 kb). Keys do not depend on what else is pooled: a small insertion of unknown bases is scoped to its own
  dataset (`chr3|ins|7000|1|@A`). A SNP scan's insertion call with known bases carries them in its id
  (`7000:ins:ref/+1:T`); a 3.2.0 id without them still works and reads every insertion of its length.
  `carrier_status()` takes any variant ref the same way; a graph insertion id keeps the 3.2 graph reply.
- **Compare.** `quantify_variant(..., comparison="genotype-datasets")` groups reads by Genotype's own request: its
  view (`genotype_region=`, default the browser's), read scope, SNP filters and phasing; a variant away from that view
  is refused with where it is.
- **Genotype.** `genotype_groups()` sends Genotype's request (default: the browser's selection and the panel's
  options: Require calls at all selected, min fraction 0.02, Label H1 / H2); duplicate / QC-fail reads follow the
  policy or the client's read policy, as the panel's follow the read track. `group_by_genotype()` and
  `split_by_genotype()` compute the same reply and the browser applies exactly it; a split opens the top 4 groups
  (or `groups=`), asks for `max_panels=` above 8 as the dialog does, and never opens more than 16 panels. Both
  return what the browser tab did: `status` "applied" (a split's `opened` groups and `panel_ids`: only groups holding
  reads open panels), "queued" (no tab answered in time; look it up later with `genotype_op_status(op_id)`) or
  "no_informative_reads" (no read is informative here under the read filters: nothing is sent, the engine's notes say
  why). A tab's refusal raises; with no tab connected they are refused, as panels are a view of the browser.
- **Quantify by selection** (`quantify(comparison="selection")`) replays the browser's selection with its Variants
  policy in the variant refs' states (`get_feature_selection()["states_policy"]`), so its counts are the hub's.
- **Compare.** `quantify_variant(ref, part=..., comparison=...)` is the docked Compare card's table for a native SV or a
  lift difference: carriers from the carrier façade (an aligned BAM's SV evidence tiers) or the difference's molecule
  calls (a lifted dataset), an insertion's carriers measured on their own inserted bases (the lens's alt-allele axis)
  and non-carriers at the junction ± `junction`, a deletion's on the shared sequence next to its breakpoints.
  `comparison="genotype-datasets"` takes `genotype_refs` (the Genotype engine's refs). It is
  `quantify_window(bounds={"variant": {"ref": ..., "part": ...}})`; graph insertions stay on
  `quantify_window(bounds={"graph": ...})`.
- **Figures.** `scan_snps()` and `variant_linkage(as_dataframe=True)` return DataFrames to plot with pandas or
  matplotlib (`snps.plot.scatter("pos", "maf")`). The lens picture is drawn by the browser: `lens_figure()` is
  refused with a message naming the lens's Save PNG raster export. Find's and Genotype's tables are DataFrames (`find_variants()`,
  `genotype_groups()`): the panel draws no figure of them.

| Method | What it does |
|---|---|
| `scan_snps(dataset=None, region=None, min_maf=0.1, min_depth=20, both_strands=True, min_bq=20, min_mapq=0, mode="auto", passing_only=True, kind="all")` | the SNP tab's scan (`/api/variants/snps`) as a DataFrame; `attrs["scan"]` holds its summary |
| `insertion_lens(ref, flank=None, anchor=None, reverse=False, include_putative=True, include_conflicting=False, include_ambiguous=False, ...)` | one insertion's carriers and reference reads (`/api/insertions/lens`, or `/api/differences/lens` for a lifted difference) |
| `identify_insertion(ref=None, rmsk=True, dfam=False, confirm=False, wait=True, seq=None, timeout=600)` | Identify (`/api/insertions/identify` and its job); Dfam only with `confirm=True`. A graph allele (Inspect › Graph › Identify this allele): a `graph-bubble` ref with the allele's bases as `seq=`; refused without `seq` |
| `variant_linkage(ref, region=None, include_putative=True, ..., as_dataframe=False)` | an SV's carriers vs reference reads at each SNP (`/api/variants/sv_linkage`) |
| `open_alt_allele(ref, include_reference=False, flank=None, enable_preview=False)` | the insertion's alt-allele dataset (`/api/alt_allele/open`); refused with Preview features off |
| `select_variants(refs, mode="replace", wait=None)` | `select_classes` with variant refs (sv, var-snp, var-diff, graph-bubble); waits for the tab to apply it (`status` applied / queued) so Genotype never reads the previous selection |
| `lens_figure()` | refused: the lens is drawn by the browser (its Save PNG) |
| `set_variants_tab(tab, view=None, find_kind=None, focus=None, policy=None)` | show a place of the Variants panel (opening it docked): Find / Inspect (and its view) / Genotype / Compare, the focus, the shared evidence policy |
| `get_variants_state()` | the panel's tab, Find kind, Inspect view, focus, policy, Genotype options, SNP filters, conflict rules |
| `find_variants(region=None, kinds="all", datasets=None, filters=None, policy=None, scan=None, conflict_options=None)` | Find's pooled table (`/api/variants/find`): one row per variant, a cell per dataset (counts, or the status saying why none) |
| `inspect_variant(ref, policy=None, graph=True, conflict_options=None)` | Inspect's card: the Find row the variant is (its aliases) and each alias's carriers (`/api/variants/carriers`) |
| `carrier_status(ref, datasets=None, policy=None, region=None, conflict_options=None, ...)` | any variant ref's carriers through the façade (`/api/variants/carriers`); graph insertions by id as in 3.2 |
| `genotype_groups(refs=None, source=None, partial=None, min_fraction=None, policy=None, datasets=None)` | Genotype's table (`/api/variants/genotype`): genotype groups with reads and shares per dataset |
| `group_by_genotype(refs=None, **options)` | Group in this panel: each dataset's panel grouped by genotype (the engine's reply, applied by the browser) |
| `split_by_genotype(refs=None, groups=None, top=4, max_panels=8, **options)` | Split into panels: one panel per genotype group per dataset (at most 16) |
| `genotype_op_status(op_id)` | What the tab did with a Group / Split (by the `op_id` they return): applied, refused or unknown |
| `quantify_variant(ref, part="interior", comparison="carriers-datasets", measures=None, datasets=None, genotype_refs=None, policy=None, conflict_options=None, seed=None, **options)` | Variants › Compare: a native SV's or lift difference's carriers vs non-carriers (`quantify_window(bounds={'variant': ...})` over `/api/variants/quantify`, the engine's twin); an insertion's interior on the alt-allele axis, a deletion at its junction or flanks; graph deletions / replacements refused ("carriers vs non-carriers on graph bounds: insertions only in this release") |
### Aliases

These names call the method shown, or wrap the same endpoint with the frontend's name.

| Alias | Description |
|-------|-------------|
| `save_cluster_assignments_tsv` | Alias for `save_clusters_tsv`. |
| `set_read_filter` | Explicit alias for `filter_reads` used by notebook workflows. |
| `clear_read_filter` | Explicit alias for `clear_filter`. |
| `plan_copilot_command` | Alias for `plan_natural_language_command`. |
| `stream_copilot_command` | Alias for `stream_natural_language_command`. |
| `remove_footprint_color` | Alias for `remove_footprint_colors`. |
| `get_browser_order` | Alias for `get_browser_read_order`. |
| `sync_browser_settings` | Alias for `sync_jupyter_browser_settings`. |
| `set_colormap` | Backward-compatible alias for `set_labeling_preset`. |
| `load_colormap_json` | Backward-compatible alias for `load_labeling_json`. |
| `save_colormap_json` | Backward-compatible alias for `save_labeling_json`. |
| `reload_peak_rules_json` | Alias for `load_peak_rules_json`. |
| `import_peak_rules_json` | Alias for `load_peak_rules_json`. |
| `mark_circular_chrom` | Convenience wrapper for set_circular_chrom(chrom, True). |
| `mark_linear_chrom` | Convenience wrapper for set_circular_chrom(chrom, False). |
| `cluster_reads` | Alias matching the frontend `clusterReads` helper. |
| `fetch_pol2_com` | Alias matching the frontend `fetchPol2COM` helper. |
| `fetch_cluster_vplot` | Alias matching the frontend `fetchClusterVPlot` helper. |
| `fetch_cluster_v_plot` | Acronym-preserving alias for `fetch_cluster_vplot`. |
| `fetch_cluster_projection` | Alias matching the frontend `fetchClusterProjection` helper. |
| `fetch_read_stats` | Alias matching the frontend `fetchReadStats` helper. |
| `get_annotations_for_region` | Alias matching the frontend API name for per-read annotations. |
| `import_peak_bed` | Alias for `import_peaks_bed`. |
| `reload_peaks_bed` | Alias for `import_peaks_bed`. |
| `reload_footprint_rules` | Alias for `load_footprint_rules`. |
| `import_footprint_rules` | Alias for `load_footprint_rules`. |
| `save_fiberlayer_rules` | Alias for portable rule JSON; prefer over materialized layer bundles. |
| `load_fiberlayer_rules` | Alias for portable saved-footprint rule JSON loading. |
| `reload_fiberlayer_rules` | Alias for portable saved-footprint rule JSON loading. |
| `get_annotation_files` | Alias matching the frontend API name for loaded annotation files. |
| `add_annotation_file` | Alias matching the frontend API name for adding annotation files. |
| `activate_annotation_file` | Alias matching the frontend API name for activating annotations. |
| `get_chromosomes` | Frontend-name wrapper returning the full `/api/chroms` response. |
| `get_big_bed_names` | Acronym-preserving alias for `get_bigbed_names`. |
| `add_motif_sequence_track` | Alias matching the frontend `addMotifSequenceTrack` helper. |
| `add_motif_file_tracks` | Alias matching the frontend `addMotifFileTracks` helper. |
| `update_track_filter` | Alias matching the frontend `updateTrackFilter` helper. |
| `cluster_expand` | Alias matching the frontend `clusterExpand` helper. |
| `deactivate_annotation_file` | Alias matching the frontend API name for deactivating annotations. |
| `remove_annotation_file` | Alias matching the frontend API name for removing annotations. |
| `browse_annotation_files` | Alias matching the frontend API name for browsing annotation files. |
| `list_linked_sessions` | Alias for `get_linked_sessions`. |
| `design4c_primers` | Alias matching the frontend `design4cPrimers` helper. |
| `unmerge_dataset` | Alias matching the frontend API name for unmerging one dataset. |
| `get_chip_atlas_status` | Acronym-preserving alias for `get_chipatlas_status`. |
| `get_chip_atlas_facets` | Acronym-preserving alias for `get_chipatlas_facets`. |
| `search_chip_atlas` | Acronym-preserving alias for `search_chipatlas`. |
| `set_coaccessibility_settings` | Alias for `set_coacc_settings`. |
| `get_coacc_matrix_image` | Alias for `get_coacc_matrix_png`. |
| `get_coacc_strip_image` | Alias for `get_coacc_strip_png`. |
| `save_primers_order` | Alias for `save_primer_order`. |
