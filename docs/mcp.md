# Connecting Frontier AI Assistants (MCP Server)

[← Docs index](index.md) · [← Local Copilot](copilot.md)

FiberBrowser ships a built-in, zero-dependency **Model Context Protocol (MCP)**
stdio server (`fiberbrowser mcp` / `fiberbrowser-mcp`). It connects **Google
Antigravity (`agy`)**, **OpenAI Codex**, **Claude Code / Desktop**,
**Cursor**, or any other MCP client straight to your running FiberBrowser
session—using your existing assistant subscription with **no extra API keys or
per-token credit billing**.

While the [Local Copilot](copilot.md) runs a fast 4B model completely offline
for instant UI walkthroughs and quick browser actions (`⌘J`), connecting a
frontier model over MCP gives it **eyes and hands** on your live locus: it can
inspect read/peak/cluster/footprint statistics, **view a rendered PNG of your
reads**, comment on single-molecule chromatin biology (nucleosome phasing,
paused Pol II vs PIC footprints, TF co-occupancy), suggest next analyses, and
drive the browser directly.

## Local Copilot vs. Frontier AI (MCP)

| | Local Copilot (`Guide me` / `Run actions`) | Frontier AI via MCP (`Connect AI (MCP)`) |
|---|---|---|
| **Cost / billing** | Free, runs 100% offline on your machine | Uses your existing Claude, Codex, Antigravity (`agy`), or Cursor plan — **no extra API key or credits** |
| **Best for** | Instant UI walkthroughs (`⌘J`), quick navigation, peak selection, clustering, display toggles | Deep biological interpretation of reads/footprints, visual inspection (`capture_view_image`), multi-step analyses, suggesting next experiments |
| **Setup** | 1-click local model download (Apple Silicon MLX or Ollama) | 1-line CLI command or JSON snippet — click **Connect AI (MCP)** in the Copilot panel (or press `⌘K` → *Connect Claude / Codex / Antigravity (MCP)*) |

## Quick setup

The easiest way — **and guaranteed to avoid `command not found` PATH errors when
FiberBrowser lives in a conda env, venv, or source checkout** — is to open
**Copilot panel → Connect AI (MCP)** inside FiberBrowser (or press `⌘K` →
*Connect Claude / Codex / Antigravity*). Every snippet there is automatically
pre-filled with the exact absolute executable path of your running FiberBrowser.

You can also print the resolved absolute-path configs from any terminal:

```bash
fiberbrowser mcp --print-config        # or: /path/to/python fiberbrowser/mcp_server.py --print-config
```

First, start FiberBrowser as usual (`fiberbrowser` or `python browser.py`).
The MCP server automatically discovers your running FiberBrowser URL and local
access token from `~/.fiberhmm/browser_runtime.json` (or pass
`--url http://127.0.0.1:PORT` / `FIBERBROWSER_URL`).

### Google Antigravity (`agy`)

```bash
agy mcp add fiberbrowser -- /path/to/fiberbrowser mcp
```

Or add to `~/.gemini/config/mcp_config.json`:

```json
{
  "mcpServers": {
    "fiberbrowser": {
      "command": "/path/to/fiberbrowser",
      "args": ["mcp"]
    }
  }
}
```

### OpenAI Codex CLI

```bash
codex mcp add fiberbrowser -- /path/to/fiberbrowser mcp
```

Or paste into `~/.codex/config.toml`:

```toml
[mcp_servers.fiberbrowser]
command = "/path/to/fiberbrowser"
args = ["mcp"]
```

### Claude Code

```bash
claude mcp add fiberbrowser -- /path/to/fiberbrowser mcp
```

### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "fiberbrowser": {
      "command": "/path/to/fiberbrowser",
      "args": ["mcp"]
    }
  }
}
```

*(Copy the exact pre-filled absolute-path command for your machine from **Copilot › Connect AI (MCP)** inside FiberBrowser.)*

### Cursor (`.cursor/mcp.json`)

```json
{
  "mcpServers": {
    "fiberbrowser": {
      "command": "fiberbrowser",
      "args": ["mcp"]
    }
  }
}
```

> **Multiple FiberBrowser windows?** Pass `--url http://127.0.0.1:PORT` (or set `FIBERBROWSER_URL`) to pin a specific port; otherwise `fiberbrowser mcp` automatically attaches to your newest running FiberBrowser.

## Available MCP tools

| Tool | What it does |
|------|--------------|
| `browser_status` | Datasets, genome/GTF/FASTA, current viewport, and performance mode. |
| `get_locus_summary` | Single-call biological digest: genes/TSSs in view, 1-based peaks, read/accessibility quantification, and active clusters. |
| `capture_view_image` | Renders the live locus (reads, footprints, metaprofile, peaks, clusters) as an inline PNG image for multimodal inspection. |
| `search_genes` | Search loaded GTF annotations by symbol or prefix. |
| `navigate_to_gene` / `navigate_to_region` | Move the live browser to any gene or genomic coordinates. |
| `scan_peaks` | Run peak scanning and return the 1-based visible peak list. |
| `cluster_reads` | Select peaks (`peak_index`, `peak_indices`, `which`, or `gene_tss`) and run clustering (`method`, `k`, `seed`). |
| `get_clusters` | Inspect active cluster counts, labels, and profiles. |
| `pop_out_clusters` | Pop out chosen clusters as a standalone dataset (`freeze` or `follow`). |
| `quantify_region` | Quantify accessibility and footprint rates across datasets/clusters. |
| `set_read_display` | Toggle layers, set `min_footprints` / `spanning_only` / quality filter, focus or hide clusters, or clear filters. |
| `checkpoints` | List, create, compare, or restore workspace checkpoints. |
| `performance_mode` | Inspect/switch performance presets (`auto`/`low`/`standard`/`high`/`custom`) or release caches. |
| `run_browser_actions` | Execute any validated FiberBrowser action list (region labels, JASPAR motifs, strand split, subclustering, primers, etc.). |

## Example prompts in your AI assistant

- *"Look at my current FiberBrowser view (`get_locus_summary` + `capture_view_image`). What chromatin states do you see around this promoter, and what clustering/filtering would you suggest next?"*
- *"Cluster the reads on the 2nd peak with k-means k=5, show me the rendered clusters, and tell me which cluster looks like paused Pol II vs nucleosome-occluded."*
- *"Save a checkpoint named `before_subcluster`, pop out cluster 0, and quantify accessibility across the pop-out vs the full locus."*

## Step-by-step walkthrough (2 minutes)

1. **Start FiberBrowser** as usual and open any dataset (for example the built-in `NAPA` demo):
   ```bash
   fiberbrowser
   ```
2. **Copy your pre-filled setup command** inside FiberBrowser:
   - Open **Tutorial › Copilot › Connect AI (MCP)** (or press **`⌘K` / `Ctrl+K`** → *Connect Antigravity (agy) / Codex / Claude (MCP)*).
   - Select **Antigravity (`agy`)** or **Codex CLI** (or Claude / Cursor) and click **Copy**.
   - Every snippet automatically uses the **exact absolute executable path** of your running FiberBrowser, so conda envs, `.venv`, and source checkouts work without `PATH` errors.
3. **Register once in your terminal**:
   - **Antigravity (`agy`)**: paste the copied `agy mcp add fiberbrowser -- ...` command (verify with `agy mcp list`).
   - **Codex CLI**: paste the copied `codex mcp add fiberbrowser -- ...` command (or paste the `[mcp_servers.fiberbrowser]` block into `~/.codex/config.toml`).
4. **Open a fresh `agy` or `codex` session** (so it loads the newly registered MCP tools) and ask a question about what's on screen:
   > *"Inspect my current FiberBrowser view and interpret the nucleosome phasing and TF footprints around this promoter."*
   - Your assistant calls `get_locus_summary` (viewport coordinates, genes/TSSs, nucleosome + TF-layer footprint counts, top TF footprint hotspot coordinates & occupancies, active peaks & clusters) and `capture_view_image` (a live rendered PNG of the reads, metaprofile, and gene track).
   - From there, you can ask it to **act directly on the live browser** (`scan_peaks`, `cluster_reads`, `pop_out_clusters`, `set_read_display`, `checkpoints`) and inspect the updated render after each step.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `command not found` / MCP fails to start in Codex, `agy`, or Claude Desktop | GUI/CLI MCP hosts use a minimal system `PATH` that omits conda/venv. Copy the snippet from **Copilot › Connect AI (MCP)** inside FiberBrowser (or run `fiberbrowser mcp --print-config`) so the config uses the **absolute executable path**. |
| Tools don't appear after `agy mcp add` or `codex mcp add` | Start a **new** conversation/session so the client refreshes its MCP tool list. Run `agy mcp list` to verify `fiberbrowser` is `enabled`. |
| Multiple FiberBrowser windows open on different ports | By default `fiberbrowser mcp` attaches to your newest running local server in `~/.fiberhmm/browser_runtime.json`. Toggle **Pin this port** in **Connect AI (MCP)** (or pass `--url http://127.0.0.1:PORT`) to lock onto one specific window. |
| Browser isn't running yet | Start FiberBrowser first; `fiberbrowser mcp` talks to your running local server over `127.0.0.1`. |
