# Local Copilot

[← Docs index](index.md) · [← README](../README.md)

The Copilot is an optional assistant that runs locally on your own computer.
It supports two modes:

- **Guide me** (default): ask how to do something ("how do I cluster reads at
  the TSS?", "why are no reads visible?"). It opens the right panels, tabs, and
  sidebar sections, navigates if needed, and spotlights each control with a
  short explanation, step by step — you click the controls yourself.
- **Run actions**: ask Copilot to plan browser actions directly ("go to eve and
  scan peaks", "cluster selected peaks with k-means k=4", "hide nucleosomes and
  show full-length reads"). Copilot shows the validated action plan for you to
  review, then executes it when you click **Run** (with Undo support).

Press **`⌘J` / `Ctrl+J`** anywhere in the browser to pop up the floating
**Ask Copilot** bubble (in **Guide me** mode it launches the spotlight
walkthrough automatically as soon as the plan arrives), or open the full
**Tutorial › Copilot** panel.

It uses a small language model fine-tuned on FiberBrowser (4-bit quantized by
default for fast local responses). No API key is needed and no data leaves the
machine. The rest of FiberBrowser works the same with or without it.

> **Want deeper biological interpretation of your reads?** Click **Connect AI
> (MCP)** right in the Copilot panel (or press `⌘K` → *Connect Antigravity
> (agy) / Codex / Claude (MCP)*) for 1-click copy-paste setup with Google
> Antigravity (`agy`), OpenAI Codex, Claude, or Cursor. The built-in
> **[MCP Server](mcp.md)** (`fiberbrowser mcp`) gives frontier models live locus
> stats, rendered view images, and browser actions using your existing assistant
> subscription (no extra API credits).

## Where it is

- **Quick bubble (`⌘J` / `Ctrl+J`)**: opens a compact floating Ask Copilot dialog
  over the browser from anywhere (also available via `⌘K` → *Ask Copilot*).
- **Full panel**: open **Tutorial** from the **⋮** menu (or **Help › Tutorial**
  in the app, or `⌘K`) and choose the **Copilot** tab.

Both are hidden on `--public` servers and in guided-tour tabs. The **Guided
tour** button in the Copilot tab starts the scripted tour, which needs no model
(see the [user guide](guide.md#starting-the-tour)).

## Requirements

| Backend | Runs on | Notes |
|---------|---------|-------|
| **MLX** (recommended) | Apple Silicon Mac (M1 or later), macOS 13.5 or later, native arm64 Python | Uses the FiberBrowser-trained model. One-click download and start from the panel. |
| **Ollama** | Wherever Ollama runs | Uses a general base model you pull yourself, so it makes more mistakes. |

On Linux, Windows, Intel Macs, or with an Intel Python running under Rosetta,
the panel and `--copilot-doctor` say why MLX is unavailable, and nothing is
downloaded or started.

## Set up (Apple Silicon)

```bash
bash scripts/install.sh          # or double-click "Install FiberBrowser.command"
./"Launch Browser.command"       # or: .venv/bin/python browser.py
```

`scripts/install.sh` picks a native arm64 Python 3.10+, creates `./.venv`,
installs everything including the Copilot runtime, and runs the setup check.

Then press **`⌘J` / `Ctrl+J`** (or open **Tutorial → Copilot**). If Copilot is
not running yet, an inline quick-start banner handles setup in one click:

- **Install MLX runtime** if `mlx-lm` is not yet installed in your Python
  environment.
- **Start Copilot** immediately if a quantized (`q4`) model is already cached.
- **Download & start** to fetch the recommended 4-bit (`q4`) model (~4x smaller
  and ~3.5x faster than fp16) with live progress and start `mlx_lm.server` as a
  managed child process that stops cleanly with the browser.

Models are cached in `~/.fiberhmm/copilot_models/`. Set
`FIBERBROWSER_COPILOT_HOME` to keep them elsewhere, for example on a larger
disk.

### Command-line control

| Flag | Effect |
|------|--------|
| `--copilot auto` | Default. Use a running `mlx_lm.server` on port 8080, else start one from a downloaded model, else use a running Ollama, else stay off until set up in the panel. |
| `--copilot mlx` | Force MLX; downloads the model if needed. |
| `--copilot ollama` | Force Ollama. |
| `--copilot off` | Disable the Copilot. |
| `--no-copilot` | Leave the Copilot out entirely: the page hides it, its routes refuse, and nothing is downloaded or started. Same as `FIBERBROWSER_COPILOT=off`. FiberBrowser.app (the app window) runs this way; the Copilot is available in the pip install, in a web browser. |
| `--copilot-model ID` | Use a specific model instead of the automatic choice. |
| `--copilot-port N` | Port for the managed model server (default 8080; the next free port if taken). |

### Ollama

```bash
ollama pull qwen2.5
ollama serve                          # in another terminal
python browser.py --copilot ollama
```

The setup card in the panel detects a missing `ollama serve` or an empty model
list and says how to fix it.

## Check setup

```bash
python browser.py --copilot-doctor            # add --offline to skip the network check
```

The panel's **Check setup** button runs the same checks (also available as
`GET /api/nl/doctor`). It checks the Python version, core packages, Apple
Silicon vs Intel vs Rosetta, the macOS version, `mlx-lm`, the recommended model,
free disk, the download server, the model-server port and Ollama, and prints the
fix for each problem.

| Problem | Fix |
|---------|-----|
| Python is running under Rosetta (Intel) | Install an arm64 Python (for example Miniforge arm64), then `bash scripts/install.sh`. |
| Python too old (macOS's `/usr/bin/python3` is 3.9) | Install Python 3.10+ (`brew install python@3.12` or python.org), then `bash scripts/install.sh`. |
| mlx-lm isn't usable | `python -m pip install 'mlx-lm>=0.19' huggingface_hub` with the Python that runs the browser. |
| Can't reach the model download server | Check the network; set `HTTPS_PROXY`, or `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE` for a corporate CA. |
| Low disk space | A smaller tier is chosen automatically, or set `FIBERBROWSER_COPILOT_HOME`. |
| Port 8080 used by another program | The model server moves to the next free port, or pass `--copilot-port`. |

## Use it

1. Press **`⌘J` / `Ctrl+J`** for the floating quick-ask bubble, or open
   **Tutorial → Copilot** for the full panel with history and model controls.
2. Pick **Guide me** (interactive step-by-step spotlights) or **Run actions**
   (executable plan with review + Undo).
3. Type a request and press **Enter** (bubble) or **Cmd/Ctrl+Enter** (full
   panel).
   - In **Guide me** mode from the **`⌘J`** bubble, the walkthrough starts
     automatically as soon as the plan finishes and spotlights each control on
     screen.
   - In **Run actions** mode, review the planned steps and click **Run** to
     execute them (press **`⌘Z` / `Ctrl+Z`** to undo).

The browser also sends the Copilot a short description of what it is showing
(view, loaded datasets, selected gene, cluster settings, and problems such as a
filter that matched no reads), so questions like "why are no reads visible?"
get an answer about your current state.

## Sharing usage (optional)

Off by default. In the Copilot tab, tick **Share anonymized usage with the
FiberBrowser team** to keep an anonymized log of how you use the browser in a
local file. Gene, motif and dataset names are hashed, coordinates are bucketed,
typed labels are redacted and file paths removed. **Share full details** keeps
them in cleartext instead.

Nothing is sent automatically. **Save now** writes the log immediately;
**Reveal in Finder** and **Copy path** locate the file so you can send it;
**Clear file** empties it. If a maintainer has configured an upload receiver,
**Send to maintainer** uploads the file.

### Collecting usage logs (maintainers)

To collect testers' logs in one place, run the small receiver in
`scripts/copilot_collect_endpoint.py` on a machine you control:

```bash
pip install 'fastapi[standard]' uvicorn
python scripts/copilot_collect_endpoint.py --generate-token alice   # one per tester; prints the settings to send
python scripts/copilot_collect_endpoint.py --serve                  # port 8090
```

Put it behind HTTPS (for example a Cloudflare Tunnel, or Caddy with a domain).
Each tester then starts FiberBrowser with

```bash
export FIBERBROWSER_USAGE_UPLOAD_URL="https://your-collector/upload"
export FIBERBROWSER_USAGE_UPLOAD_TOKEN="tk_<their token>"
```

and gets **Send to maintainer** in the Copilot tab. Uploads land in
`~/.fiberhmm/copilot_collector/<tester>/` on the receiver.
`--revoke <tester>` and `--rotate <tester>` manage tokens; the token list,
`~/.fiberhmm/copilot_collector/tokens.json`, is the only secret.

## From Python

`browser_client.py` exposes the planner: `plan_natural_language_command(text, ...)`,
`stream_natural_language_command(text, ...)`, `setup_copilot(model_id=None)`,
`probe_copilot_backends()` and `set_copilot_backend(backend)`. See the
[Jupyter / Python API](jupyter-api.md#copilot).

## Training your own model

The training corpus consists of `data/copilot_dataset/records.py` (teach-mode
walkthroughs) and `data/copilot_dataset/records_act.py` (action-mode plans), all
validated through the same safety checks the runtime uses. Add records there,
rebuild the dual-mode dataset, and retrain (MLX, Apple Silicon):

```bash
python scripts/build_copilot_dataset.py --dual-mode           # build + validate teach & act records
python scripts/prepare_copilot_dataset.py --act-repeat 3      # stratified train/valid split
SIZE=light bash scripts/train_copilot_lora.sh                 # LoRA fine-tune; SIZE=tiny|light|balanced|heavy|max
bash scripts/serve_copilot_model.sh                           # fuse and serve
```

`scripts/eval_copilot_suite.py` evaluates **Guide me** walkthroughs,
`scripts/eval_copilot_act.py` evaluates **Run actions** plans, and
`scripts/release_copilot.py` / `scripts/upload_copilot_models.py` quantize and
publish tiers to the Hugging Face Hub. The tiers the panel offers are listed
in `data/copilot_dataset/models.json`.
