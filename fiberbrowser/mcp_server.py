"""Zero-dependency MCP (Model Context Protocol) stdio server for FiberBrowser.

Connects any MCP-capable frontier AI client (Claude Code, Claude Desktop,
Gemini CLI, Codex, Cursor, etc.) directly to a running FiberBrowser instance
with NO extra API keys or per-token credit billing beyond your existing client.

Usage:
    fiberbrowser mcp                            # auto-discovers running browser
    fiberbrowser mcp --url http://127.0.0.1:8000
    fiberbrowser-mcp --url http://127.0.0.1:8000
    python -m fiberbrowser.mcp_server
"""
from __future__ import annotations

import argparse
import base64
import importlib.util
import io
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "fiberbrowser"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _ensure_client_importable() -> None:
    root = str(_repo_root())
    if root not in sys.path:
        sys.path.insert(0, root)
    browser_dir = str(_repo_root() / "browser")
    if browser_dir not in sys.path:
        sys.path.insert(0, browser_dir)


def _pid_alive(pid: Any) -> bool:
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    try:
        os.kill(pid_int, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def discover_running_server(
    explicit_url: Optional[str] = None,
    runtime_file: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """Resolve (base_url, token) for a running FiberBrowser instance.

    Precedence:
      1. ``explicit_url`` (CLI ``--url``)
      2. ``FIBERBROWSER_URL`` environment variable
      3. Newest live entry in ``~/.fiberhmm/browser_runtime.json`` (or ``FIBERBROWSER_RUNTIME_FILE``)
      4. Default ``http://127.0.0.1:8000``
    """
    raw = (explicit_url or os.environ.get("FIBERBROWSER_URL") or "").strip()
    token_env = (os.environ.get("FIBERBROWSER_TOKEN") or "").strip() or None
    if raw:
        return raw, token_env

    rt_path = Path(os.path.expanduser(
        runtime_file
        or os.environ.get("FIBERBROWSER_RUNTIME_FILE")
        or "~/.fiberhmm/browser_runtime.json"
    ))
    try:
        data = json.loads(rt_path.read_text(encoding="utf-8"))
        servers = data.get("servers") or {}
        live: list[tuple[float, str, Optional[str]]] = []
        for port_str, entry in servers.items():
            if not isinstance(entry, dict):
                continue
            if not _pid_alive(entry.get("pid")):
                continue
            host = str(entry.get("host") or "127.0.0.1")
            if host in ("0.0.0.0", "::", ""):
                host = "127.0.0.1"
            url = str(entry.get("url") or f"http://{host}:{port_str}").split("?", 1)[0].rstrip("/")
            started = float(
                entry.get("started")
                or entry.get("started_at")
                or entry.get("updated_at")
                or 0.0
            )
            live.append((started, url, entry.get("token") or token_env))
        if live:
            live.sort(key=lambda t: t[0], reverse=True)
            _, best_url, best_tok = live[0]
            return best_url, best_tok
    except (OSError, ValueError, TypeError):
        pass

    return "http://127.0.0.1:8000", token_env


def _compact_json(obj: Any, max_chars: int = 24000) -> str:
    text = json.dumps(obj, indent=2, default=str)
    if len(text) > max_chars:
        text = text[: max_chars - 60] + "\n... (truncated)"
    return text


def _text_result(payload: Any) -> dict[str, Any]:
    text = payload if isinstance(payload, str) else _compact_json(payload)
    return {"content": [{"type": "text", "text": text}]}


def _error_result(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": f"Error: {message}"}], "isError": True}


class FiberBrowserMCPServer:
    """JSON-RPC 2.0 MCP server wrapping a live FiberBrowser BrowserClient."""

    def __init__(
        self,
        *,
        url: Optional[str] = None,
        token: Optional[str] = None,
        client_factory: Optional[Callable[[str, Optional[str]], Any]] = None,
    ) -> None:
        self._explicit_url = url
        self._explicit_token = token
        self._client_factory = client_factory
        self._client: Any = None
        self._tools = self._build_tool_specs()

    def _get_client(self):
        if self._client is not None:
            return self._client
        base_url, tok = discover_running_server(self._explicit_url)
        effective_token = self._explicit_token or tok
        if self._client_factory is not None:
            self._client = self._client_factory(base_url, effective_token)
            return self._client
        _ensure_client_importable()
        from browser_client import BrowserClient
        self._client = BrowserClient(base_url, token=effective_token)
        return self._client

    def _build_tool_specs(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "browser_status",
                "description": (
                    "Inspect the running FiberBrowser workspace: loaded datasets, reference genome/GTF/FASTA, "
                    "current viewport coordinates, performance mode, selected peaks, and active clustering."
                ),
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "get_locus_summary",
                "description": (
                    "Get a rich biological digest of the current locus in one call: viewport coordinates, genes/TSSs "
                    "in view, 1-based detected peaks (left-to-right), dataset read counts/accessibility summary, "
                    "and active cluster breakdown. Ideal before commenting on chromatin biology or suggesting next steps."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "include_quantification": {
                            "type": "boolean",
                            "description": "Include per-dataset/per-cluster accessibility and footprint rate quantification (default true).",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "capture_view_image",
                "description": (
                    "Render the current FiberBrowser locus (single-molecule reads, footprints, metaprofile, peaks, "
                    "and cluster colors) as a PNG image so you can visually inspect the chromatin patterns directly."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "region": {
                            "type": "string",
                            "description": "Optional 'chrom:start-end' or gene name; defaults to the live viewport.",
                        },
                        "width": {
                            "type": "integer",
                            "description": "Image width in pixels (default 1200).",
                        },
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "search_genes",
                "description": "Look up a gene symbol in the loaded GTF annotation and return its genomic coordinates and TSS.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Gene symbol (e.g. 'NAPA', 'eve', 'MYC')."},
                        "chrom": {"type": "string", "description": "Optional chromosome filter (e.g. 'chr19')."},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "navigate_to_gene",
                "description": "Navigate the live FiberBrowser viewport to a gene (+/- padding_bp) and pin its TSS.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "gene": {"type": "string", "description": "Exact gene symbol from the loaded GTF."},
                        "padding_bp": {"type": "integer", "description": "Flanking bp on each side (default 5000)."},
                    },
                    "required": ["gene"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "navigate_to_region",
                "description": "Navigate the live FiberBrowser viewport to an explicit genomic interval.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "chrom": {"type": "string"},
                        "start": {"type": "integer"},
                        "end": {"type": "integer"},
                    },
                    "required": ["chrom", "start", "end"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "scan_peaks",
                "description": "Run accessible peak detection in the current viewport and return the detected 1-based peaks.",
                "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            },
            {
                "name": "cluster_reads",
                "description": (
                    "Select peak(s) and cluster reads in the live browser. Choose peaks via peak_index (1-based left-to-right), "
                    "peak_indices (e.g. [1, 2]), which ('strongest'|'all'|'first'|'last'), or gene_tss (gene symbol whose TSS peak "
                    "to cluster); omit all four to cluster currently selected peaks."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "peak_index": {"type": "integer", "description": "1-based left-to-right peak ordinal (-1 = last)."},
                        "peak_indices": {"type": "array", "items": {"type": "integer"}, "description": "List of 1-based peak ordinals."},
                        "which": {"type": "string", "enum": ["strongest", "all", "first", "last"]},
                        "gene_tss": {"type": "string", "description": "Gene symbol whose TSS peak should be clustered."},
                        "method": {"type": "string", "enum": ["kmeans", "minibatch", "agglom", "hdbscan", "combinatorial"]},
                        "k": {"type": "integer", "description": "Number of clusters (2-20, for kmeans/minibatch/agglom)."},
                        "seed": {"type": "string", "description": "Optional reproducible sampling seed."},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "get_clusters",
                "description": "Return the active clustering state (cluster counts, labels, assignments summary) for loaded datasets.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "dataset_id": {"type": "string", "description": "Optional specific dataset ID."},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "pop_out_clusters",
                "description": (
                    "Pop out one or more cluster IDs from a dataset into a standalone restricted dataset so they can be "
                    "browsed, re-clustered, or quantified independently."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "dataset_id": {"type": "string", "description": "Source dataset ID (defaults to first loaded dataset)."},
                        "cluster_ids": {"type": "array", "items": {"type": "integer"}, "description": "Cluster IDs to pop out (e.g. [0, 1])."},
                        "mode": {"type": "string", "enum": ["freeze", "follow"], "description": "Snapshot ('freeze') or live-following ('follow')."},
                        "label": {"type": "string", "description": "Optional display label for the new pop-out dataset."},
                    },
                    "required": ["cluster_ids"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "quantify_region",
                "description": (
                    "Quantify chromatin accessibility, footprint counts/rates, and occupancy across datasets (and per cluster "
                    "if clustered) for the current view or a specified genomic interval."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "chrom": {"type": "string"},
                        "start": {"type": "integer"},
                        "end": {"type": "integer"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "set_read_display",
                "description": (
                    "Adjust read display, layers, or cluster focus in the live browser (e.g. hide nucleosomes, "
                    "set min_footprints, toggle full-length spanning_only, focus/hide a cluster, or clear filters)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "toggle_layer": {
                            "type": "object",
                            "properties": {
                                "layer": {"type": "string"},
                                "enabled": {"type": "boolean"},
                            },
                            "required": ["layer", "enabled"],
                        },
                        "min_footprints": {"description": "Integer >= 0 or 'all'."},
                        "spanning_only": {"type": "boolean"},
                        "quality_filter": {"type": "integer"},
                        "focus_cluster": {"type": "integer"},
                        "hide_cluster": {"type": "integer"},
                        "clear_filter": {"type": "boolean"},
                    },
                    "additionalProperties": False,
                },
            },
            {
                "name": "checkpoints",
                "description": "Manage workspace checkpoints: list saved checkpoints, create a named checkpoint, compare two, or restore one.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["list", "create", "restore", "compare"]},
                        "name": {"type": "string", "description": "Checkpoint name (for action='create')."},
                        "checkpoint_id": {"type": "string", "description": "Checkpoint ID (for action='restore')."},
                        "left_id": {"type": "string", "description": "Left checkpoint ID (for action='compare')."},
                        "right_id": {"type": "string", "description": "Right checkpoint ID (for action='compare')."},
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "performance_mode",
                "description": "Inspect or switch the FiberBrowser performance preset ('auto', 'low', 'standard', 'high', 'custom') or release caches.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["get", "set", "release_caches"]},
                        "mode": {"type": "string", "enum": ["auto", "low", "standard", "high", "custom"]},
                        "custom": {"type": "object", "description": "Optional custom performance budget overrides when mode='custom'."},
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
            {
                "name": "run_browser_actions",
                "description": (
                    "Queue any ordered list of typed FiberBrowser UI actions on the live browser (e.g. add_region_label_rule, "
                    "load_jaspar_motifs, open_panel, split_panel_by_strand, subcluster_clusters, design_primers_for_region)."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "actions": {"type": "array", "items": {"type": "object"}},
                        "label": {"type": "string", "description": "Short label for the undo/history entry."},
                    },
                    "required": ["actions"],
                    "additionalProperties": False,
                },
            },
        ]

    # ------------------------------------------------------------------
    # Tool execution
    # ------------------------------------------------------------------

    def call_tool(self, name: str, arguments: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        try:
            handler = getattr(self, f"_tool_{name}", None)
            if handler is None:
                return _error_result(f"Unknown tool '{name}'.")
            return handler(args)
        except Exception as exc:
            return _error_result(f"{type(exc).__name__}: {exc}")

    def _tool_browser_status(self, _args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        status = c._get("/api/status")
        region = {}
        try:
            region = c.get_region()
        except Exception:
            pass
        datasets = []
        try:
            datasets = c._get("/api/datasets")
        except Exception:
            pass
        perf = {}
        try:
            perf = c.get_performance_mode()
        except Exception:
            pass
        return _text_result({
            "url": getattr(c, "url", None),
            "viewport": region,
            "datasets": datasets,
            "has_gtf": status.get("has_gtf"),
            "gene_count": status.get("gene_count"),
            "has_fasta": status.get("has_fasta"),
            "performance": {
                "mode": perf.get("mode") if isinstance(perf, dict) else None,
                "effective": perf.get("effective") if isinstance(perf, dict) else None,
            },
        })

    @staticmethod
    def _dataset_list(raw_datasets: Any) -> list[dict[str, Any]]:
        if isinstance(raw_datasets, list):
            return [d for d in raw_datasets if isinstance(d, dict)]
        if isinstance(raw_datasets, dict):
            ds = raw_datasets.get("datasets")
            if isinstance(ds, list):
                return [d for d in ds if isinstance(d, dict)]
        return []

    def _summarize_reads_in_window(
        self,
        c: Any,
        chrom: str,
        start: int,
        end: int,
        datasets: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """Compute quantitative single-molecule chromatin summary for [start, end]."""
        window_bp = max(1, int(end) - int(start))
        ds_list = datasets if datasets is not None else self._dataset_list(c._get("/api/datasets"))
        out: dict[str, Any] = {
            "region": {"chrom": chrom, "start": int(start), "end": int(end), "length_bp": window_bp},
            "datasets": {},
        }
        for ds in ds_list[:8]:
            ds_id = str(ds.get("id") or "")
            if not ds_id:
                continue
            try:
                reads = c.get_reads(dataset_id=ds_id, as_dataframe=False)
            except Exception as exc:
                out["datasets"][ds_id] = {"label": ds.get("label") or ds_id, "error": str(exc)}
                continue
            if not isinstance(reads, list):
                continue

            cluster_map: dict[str, Any] = {}
            try:
                cl = c.get_clusters(dataset_id=ds_id)
                if isinstance(cl, dict) and isinstance(cl.get("assignments"), dict):
                    cluster_map = cl["assignments"]
            except Exception:
                pass

            def _init_bucket() -> dict[str, Any]:
                return {
                    "n_reads": 0,
                    "n_spanning": 0,
                    "total_footprints": 0,
                    "tf_footprints_lt80bp": 0,
                    "tf_layer_footprints": 0,
                    "nuc_footprints_80_250bp": 0,
                    "large_footprints_gt250bp": 0,
                    "covered_bp_sum": 0,
                    "footprint_bp_sum": 0,
                }

            overall = _init_bucket()
            per_cluster: dict[str, dict[str, Any]] = {}
            # 10 bp occupancy histogram across the window for TF-layer hotspots
            bin_bp = 10
            n_bins = min(5000, max(1, (window_bp + bin_bp - 1) // bin_bp))
            tf_bin_counts = [0] * n_bins

            for r in reads:
                if not isinstance(r, dict):
                    continue
                r_start = r.get("reference_start")
                r_end = r.get("reference_end")
                ov_start = max(int(start), int(r_start)) if r_start is not None else int(start)
                ov_end = min(int(end), int(r_end)) if r_end is not None else int(end)
                cov_bp = max(0, ov_end - ov_start)
                spanning = (
                    r_start is not None
                    and r_end is not None
                    and int(r_start) <= int(start)
                    and int(r_end) >= int(end)
                )

                fp_total = 0
                fp_tf = 0
                fp_nuc = 0
                fp_large = 0
                fp_bp = 0
                open_bp = 0
                for iv in (r.get("intervals") or []):
                    if isinstance(iv, (list, tuple)) and len(iv) >= 3:
                        # FiberBrowser wire format: [rel_start, rel_end, signed_size]
                        # relative to viewport start; positive = footprint, negative = accessible/MSP.
                        rel_s, rel_e, signed_len = int(iv[0]), int(iv[1]), int(iv[2])
                        abs_s, abs_e = int(start) + rel_s, int(start) + rel_e
                        if abs_e <= start or abs_s >= end:
                            continue
                        clipped = max(0, min(abs_e, int(end)) - max(abs_s, int(start)))
                        if signed_len < 0:
                            open_bp += clipped
                            continue
                        length = abs(signed_len)
                    elif isinstance(iv, (list, tuple)) and len(iv) == 2:
                        iv_s, iv_e = int(iv[0]), int(iv[1])
                        if iv_e <= start or iv_s >= end:
                            continue
                        length = max(0, iv_e - iv_s)
                        clipped = max(0, min(iv_e, int(end)) - max(iv_s, int(start)))
                    elif isinstance(iv, dict) and "start" in iv and "end" in iv:
                        iv_s, iv_e = int(iv["start"]), int(iv["end"])
                        if iv_e <= start or iv_s >= end:
                            continue
                        length = max(0, iv_e - iv_s)
                        clipped = max(0, min(iv_e, int(end)) - max(iv_s, int(start)))
                    else:
                        continue
                    fp_total += 1
                    fp_bp += clipped
                    if length < 80:
                        fp_tf += 1
                    elif length <= 250:
                        fp_nuc += 1
                    else:
                        fp_large += 1

                # Sub-nucleosomal TF footprint layer (layers.tf.intervals = [[rel_s, rel_e, len], ...])
                tf_layer_count = 0
                layers = r.get("layers")
                tf_layer = layers.get("tf") if isinstance(layers, dict) else None
                tf_ivs = (tf_layer.get("intervals") if isinstance(tf_layer, dict) else tf_layer) or []
                seen_bins: set[int] = set()
                for iv in tf_ivs:
                    if isinstance(iv, (list, tuple)) and len(iv) >= 2:
                        rel_s, rel_e = int(iv[0]), int(iv[1])
                        if len(iv) >= 3 and int(iv[2]) < 0:
                            continue
                        # Relative coords if small, genomic coords if already in [start, end]
                        if rel_e <= window_bp + 5000 and rel_s >= -5000:
                            abs_s, abs_e = int(start) + rel_s, int(start) + rel_e
                        else:
                            abs_s, abs_e = rel_s, rel_e
                    else:
                        continue
                    if abs_e <= start or abs_s >= end:
                        continue
                    tf_layer_count += 1
                    b0 = max(0, (max(abs_s, int(start)) - int(start)) // bin_bp)
                    b1 = min(n_bins - 1, max(b0, (min(abs_e, int(end)) - 1 - int(start)) // bin_bp))
                    for bi in range(b0, b1 + 1):
                        seen_bins.add(bi)
                for bi in seen_bins:
                    tf_bin_counts[bi] += 1

                if cov_bp <= 0 and (fp_bp + open_bp) > 0:
                    cov_bp = fp_bp + open_bp

                def _acc(b: dict[str, Any]) -> None:
                    b["n_reads"] += 1
                    if spanning:
                        b["n_spanning"] += 1
                    b["total_footprints"] += fp_total
                    b["tf_footprints_lt80bp"] += fp_tf
                    b["tf_layer_footprints"] += tf_layer_count
                    b["nuc_footprints_80_250bp"] += fp_nuc
                    b["large_footprints_gt250bp"] += fp_large
                    b["covered_bp_sum"] += cov_bp
                    b["footprint_bp_sum"] += fp_bp

                _acc(overall)
                rid = str(r.get("id") or "")
                if rid and rid in cluster_map:
                    cid = str(cluster_map[rid])
                    if cid not in per_cluster:
                        per_cluster[cid] = _init_bucket()
                    _acc(per_cluster[cid])

            def _finalize(b: dict[str, Any]) -> dict[str, Any]:
                n = b["n_reads"]
                cov = max(1, b["covered_bp_sum"])
                fp_frac = round(b["footprint_bp_sum"] / cov, 4) if n > 0 else 0.0
                tf_total = b["tf_layer_footprints"] if b["tf_layer_footprints"] > 0 else b["tf_footprints_lt80bp"]
                return {
                    "n_reads": n,
                    "n_spanning": b["n_spanning"],
                    "mean_footprints_per_read": round(b["total_footprints"] / n, 2) if n > 0 else 0.0,
                    "tf_footprints_count": tf_total,
                    "mean_tf_footprints_per_read": round(tf_total / n, 2) if n > 0 else 0.0,
                    "nuc_footprints_80_250bp": b["nuc_footprints_80_250bp"],
                    "large_footprints_gt250bp": b["large_footprints_gt250bp"],
                    "footprint_occupancy_fraction": fp_frac,
                    "open_chromatin_fraction": round(max(0.0, 1.0 - fp_frac), 4) if n > 0 else 0.0,
                }

            # Merge contiguous 10 bp bins with >= 10% TF-layer occupancy into hotspot sites
            top_tf_sites: list[dict[str, Any]] = []
            if overall["n_reads"] > 0 and overall["tf_layer_footprints"] > 0:
                min_occ = 0.10
                i = 0
                while i < n_bins:
                    occ = tf_bin_counts[i] / overall["n_reads"]
                    if occ >= min_occ:
                        j = i
                        peak_occ = occ
                        while j + 1 < n_bins and (tf_bin_counts[j + 1] / overall["n_reads"]) >= min_occ:
                            j += 1
                            peak_occ = max(peak_occ, tf_bin_counts[j] / overall["n_reads"])
                        s_bp = int(start) + i * bin_bp
                        e_bp = min(int(end), int(start) + (j + 1) * bin_bp)
                        top_tf_sites.append({
                            "chrom": chrom,
                            "start": s_bp,
                            "end": e_bp,
                            "width_bp": e_bp - s_bp,
                            "peak_occupancy": round(peak_occ, 3),
                        })
                        i = j + 1
                    else:
                        i += 1
                top_tf_sites.sort(key=lambda x: x["peak_occupancy"], reverse=True)
                top_tf_sites = top_tf_sites[:12]

            ds_summary: dict[str, Any] = {
                "label": ds.get("label") or ds_id,
                "chemistry": ds.get("consensus_chemistry"),
                **_finalize(overall),
            }
            if top_tf_sites:
                ds_summary["top_tf_footprint_sites"] = top_tf_sites
            if per_cluster:
                ds_summary["by_cluster"] = {
                    cid: _finalize(per_cluster[cid])
                    for cid in sorted(per_cluster, key=lambda x: (int(x) if x.lstrip("-").isdigit() else 9999, x))
                }
            out["datasets"][ds_id] = ds_summary
        return out

    def _tool_get_locus_summary(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        region = c.get_region()
        chrom = region.get("chrom")
        start = region.get("start")
        end = region.get("end")

        summary: dict[str, Any] = {"viewport": region}
        ds_list: list[dict[str, Any]] = []
        try:
            ds_list = self._dataset_list(c._get("/api/datasets"))
            summary["datasets"] = [
                {
                    "id": d.get("id"),
                    "label": d.get("label"),
                    "data_type": d.get("data_type"),
                    "chemistry": d.get("consensus_chemistry"),
                    "available_layers": d.get("available_layers"),
                }
                for d in ds_list
            ]
        except Exception:
            summary["datasets"] = []

        # Genes in current viewport
        if chrom and start is not None and end is not None:
            try:
                genes = c._get("/api/genes", params={"chrom": chrom, "start": int(start), "end": int(end)})
                if isinstance(genes, dict):
                    genes = genes.get("genes") or genes.get("transcripts") or []
                compact_genes = []
                for g in (genes or [])[:15]:
                    if isinstance(g, dict):
                        compact_genes.append({
                            "gene_name": g.get("gene_name") or g.get("name"),
                            "chrom": g.get("chrom"),
                            "start": g.get("start"),
                            "end": g.get("end"),
                            "strand": g.get("strand"),
                            "tss": g.get("tss"),
                        })
                summary["genes_in_view"] = compact_genes
            except Exception:
                pass

        # Peaks (1-based left-to-right)
        try:
            peaks = c.get_peaks(as_dataframe=False)
            if isinstance(peaks, list):
                peaks_sorted = sorted(peaks, key=lambda p: (int(p.get("start", 0)), int(p.get("end", 0))))
                summary["peaks"] = [
                    {
                        "ordinal": i + 1,
                        "chrom": p.get("chrom"),
                        "start": p.get("start"),
                        "end": p.get("end"),
                        "score": p.get("score"),
                        "selected": p.get("selected"),
                    }
                    for i, p in enumerate(peaks_sorted[:20])
                ]
        except Exception:
            summary["peaks"] = []

        # Active clusters (summary counts, omitting giant per-read assignments map)
        try:
            clusters = c.get_clusters()
            if isinstance(clusters, dict):
                summary["clusters"] = {
                    k: v for k, v in clusters.items() if k != "assignments"
                }
        except Exception:
            pass

        # Quantitative read/footprint/accessibility summary
        if args.get("include_quantification", True) and chrom and start is not None and end is not None:
            try:
                summary["quantification"] = self._summarize_reads_in_window(
                    c, str(chrom), int(start), int(end), datasets=ds_list
                )
            except Exception:
                pass

        return _text_result(summary)

    def _tool_capture_view_image(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        kwargs: dict[str, Any] = {}
        if args.get("region"):
            kwargs["region"] = str(args["region"])
        img = c.render_view(**kwargs)
        max_width = int(args.get("width") or 1400)
        if max_width > 0 and getattr(img, "width", 0) > max_width:
            ratio = max_width / float(img.width)
            new_h = max(1, int(round(img.height * ratio)))
            img = img.resize((max_width, new_h))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        region = {}
        try:
            region = c.get_region()
        except Exception:
            pass
        return {
            "content": [
                {"type": "text", "text": f"Rendered current FiberBrowser view ({img.width}x{img.height} px, viewport={region})."},
                {"type": "image", "data": b64, "mimeType": "image/png"},
            ]
        }

    def _tool_search_genes(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        query = str(args["query"]).strip()
        params: dict[str, Any] = {"query": query}
        if args.get("chrom"):
            params["chrom"] = str(args["chrom"]).strip()
        res = c._get("/api/gene_search", params=params)
        return _text_result(res)

    def _tool_navigate_to_gene(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        gene = str(args["gene"]).strip()
        padding = int(args.get("padding_bp") or 5000)
        res = c.queue_browser_actions(
            [{"type": "navigate_gene", "gene": gene, "padding_bp": padding}],
            label=f"MCP: go to {gene}",
        )
        return _text_result(res)

    def _tool_navigate_to_region(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        chrom = str(args["chrom"]).strip()
        start = int(args["start"])
        end = int(args["end"])
        res = c.queue_browser_actions(
            [{"type": "navigate_region", "chrom": chrom, "start": start, "end": end}],
            label=f"MCP: go to {chrom}:{start}-{end}",
        )
        return _text_result(res)

    def _tool_scan_peaks(self, _args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        res = c.queue_browser_actions([{"type": "scan_peaks", "scope": "enabled_rules"}], label="MCP: scan peaks")
        peaks = []
        try:
            peaks = c.get_peaks(as_dataframe=False)
        except Exception:
            pass
        return _text_result({"queued": res, "peaks": peaks[:20] if isinstance(peaks, list) else peaks})

    def _tool_cluster_reads(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        actions: list[dict[str, Any]] = []
        if args.get("seed"):
            actions.append({"type": "set_sample_seed", "seed": str(args["seed"])})
        if args.get("method"):
            actions.append({"type": "set_cluster_method", "method": str(args["method"])})
        if args.get("k") is not None:
            actions.append({"type": "set_cluster_k", "k": int(args["k"])})

        if args.get("gene_tss"):
            actions.append({
                "type": "cluster_peak_at_gene_tss",
                "gene": str(args["gene_tss"]),
                "padding_bp": 5000,
                "tolerance_bp": 1000,
            })
        else:
            if args.get("peak_indices"):
                actions.append({"type": "select_peak_at", "peak_indices": [int(i) for i in args["peak_indices"]]})
            elif args.get("peak_index") is not None:
                actions.append({"type": "select_peak_at", "peak_index": int(args["peak_index"])})
            elif args.get("which"):
                actions.append({"type": "select_peak_at", "which": str(args["which"])})
            actions.append({"type": "cluster_selected_peaks"})

        res = c.queue_browser_actions(actions, label="MCP: cluster reads")
        return _text_result({"actions": actions, "result": res})

    def _tool_get_clusters(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        return _text_result(c.get_clusters(dataset_id=args.get("dataset_id")))

    def _tool_pop_out_clusters(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        dataset_id = args.get("dataset_id")
        if not dataset_id:
            datasets = c._get("/api/datasets")
            if isinstance(datasets, list) and datasets:
                dataset_id = datasets[0].get("id")
            elif isinstance(datasets, dict):
                ds_list = datasets.get("datasets") or []
                if ds_list:
                    dataset_id = ds_list[0].get("id")
        if not dataset_id:
            return _error_result("No loaded dataset found to pop out from.")
        cluster_ids = [int(x) for x in args["cluster_ids"]]
        mode = str(args.get("mode") or "freeze")
        res = c.pop_out_clusters(dataset_id, cluster_ids, mode=mode, label=args.get("label"))
        return _text_result(res)

    def _tool_quantify_region(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        region = c.get_region()
        chrom = str(args.get("chrom") or region.get("chrom") or "")
        start = int(args["start"]) if args.get("start") is not None else int(region.get("start") or 0)
        end = int(args["end"]) if args.get("end") is not None else int(region.get("end") or 0)
        return _text_result(self._summarize_reads_in_window(c, chrom, start, end))

    def _tool_set_read_display(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        actions: list[dict[str, Any]] = []
        if isinstance(args.get("toggle_layer"), dict):
            tl = args["toggle_layer"]
            actions.append({"type": "toggle_layer", "layer": str(tl["layer"]), "enabled": bool(tl["enabled"])})
        if "min_footprints" in args and args["min_footprints"] is not None:
            actions.append({"type": "set_min_footprints", "value": args["min_footprints"]})
        if "spanning_only" in args and args["spanning_only"] is not None:
            actions.append({"type": "set_spanning_only", "enabled": bool(args["spanning_only"])})
        if "quality_filter" in args and args["quality_filter"] is not None:
            actions.append({"type": "set_quality_filter", "value": int(args["quality_filter"])})
        if "focus_cluster" in args and args["focus_cluster"] is not None:
            actions.append({"type": "focus_cluster", "cluster_id": int(args["focus_cluster"])})
        if "hide_cluster" in args and args["hide_cluster"] is not None:
            actions.append({"type": "hide_cluster", "cluster_id": int(args["hide_cluster"])})
        if args.get("clear_filter"):
            actions.append({"type": "clear_filter"})
        if not actions:
            return _error_result("Provide at least one display/filter option to change.")
        res = c.queue_browser_actions(actions, label="MCP: update read display")
        return _text_result({"actions": actions, "result": res})

    def _tool_checkpoints(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        action = str(args["action"])
        if action == "list":
            return _text_result(c.checkpoints())
        if action == "create":
            return _text_result(c.checkpoint(name=args.get("name") or "MCP checkpoint"))
        if action == "restore":
            cid = str(args.get("checkpoint_id") or "").strip()
            if not cid:
                return _error_result("checkpoint_id is required for restore.")
            return _text_result(c.restore_checkpoint(cid))
        if action == "compare":
            left = str(args.get("left_id") or "").strip()
            right = str(args.get("right_id") or "").strip()
            if not left or not right:
                return _error_result("left_id and right_id are required for compare.")
            return _text_result(c.compare_checkpoints(left, right))
        return _error_result(f"Unsupported checkpoint action '{action}'.")

    def _tool_performance_mode(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        action = str(args["action"])
        if action == "get":
            return _text_result(c.get_performance_mode())
        if action == "set":
            mode = str(args.get("mode") or "auto")
            return _text_result(c.set_performance_mode(mode=mode, custom=args.get("custom")))
        if action == "release_caches":
            return _text_result(c.release_caches())
        return _error_result(f"Unsupported performance_mode action '{action}'.")

    def _tool_run_browser_actions(self, args: dict[str, Any]) -> dict[str, Any]:
        c = self._get_client()
        actions = args.get("actions")
        if not isinstance(actions, list) or not actions:
            return _error_result("actions must be a non-empty list of action objects.")
        res = c.queue_browser_actions(actions, label=str(args.get("label") or "MCP"))
        return _text_result(res)

    # ------------------------------------------------------------------
    # JSON-RPC 2.0 dispatch
    # ------------------------------------------------------------------

    def handle_message(self, msg: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Process one JSON-RPC 2.0 request/notification and return a response dict (or None for notifications)."""
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications carry no id and expect no reply.
        if req_id is None:
            return None

        if method == "initialize":
            client_proto = params.get("protocolVersion") or PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": "3.2.0",
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self._tools}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            result = self.call_tool(tool_name, tool_args)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        if method == "resources/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

        if method == "prompts/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_stdio(self, stdin=None, stdout=None) -> int:
        """Read newline-delimited JSON-RPC 2.0 messages on stdin and write replies on stdout."""
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
                out_stream.write(json.dumps(err) + "\n")
                out_stream.flush()
                continue
            if not isinstance(msg, dict):
                continue
            reply = self.handle_message(msg)
            if reply is not None:
                out_stream.write(json.dumps(reply, ensure_ascii=False) + "\n")
                out_stream.flush()
        return 0


def resolve_mcp_command() -> dict[str, Any]:
    """Return an absolute-path MCP launch spec that works without shell PATH.

    GUI and CLI MCP hosts (Codex, Claude Desktop, Antigravity/agy, Cursor)
    often launch subprocesses with a minimal system PATH that omits conda/venv
    directories. Returning the absolute executable next to ``sys.executable``
    (or ``sys.executable`` + this script path for source checkouts) avoids
    ``command not found`` startup failures.
    """
    exe = Path(sys.executable)
    exe_dir = exe.parent
    bin_name = "fiberbrowser.exe" if sys.platform == "win32" else "fiberbrowser"
    sibling = exe_dir / bin_name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return {
            "command": str(sibling),
            "args": ["mcp"],
            "resolution": "binary",
        }

    # Check if installed in site-packages/dist-packages (e.g. pip install without console script on PATH)
    try:
        spec = importlib.util.find_spec("fiberbrowser.mcp_server")
    except Exception:
        spec = None
    if spec is not None and spec.origin and ("site-packages" in spec.origin or "dist-packages" in spec.origin):
        return {
            "command": str(exe),
            "args": ["-m", "fiberbrowser.mcp_server"],
            "resolution": "module",
        }

    # Source checkout fallback: run mcp_server.py directly by absolute path (zero PYTHONPATH needed).
    script_path = Path(__file__).resolve()
    return {
        "command": str(exe),
        "args": [str(script_path)],
        "resolution": "script",
    }


def _shell_join(parts: Sequence[str]) -> str:
    return " ".join(shlex.quote(p) for p in parts)


def format_client_config(
    client: str = "all",
    url: Optional[str] = None,
    *,
    command: Optional[str] = None,
    base_args: Optional[Sequence[str]] = None,
) -> str:
    """Return copy-pasteable MCP setup instructions for frontier AI clients."""
    resolved = resolve_mcp_command() if command is None else {"command": command, "args": list(base_args or [])}
    cmd = str(resolved["command"])
    args = [*list(resolved.get("args") or []), *(["--url", url] if url else [])]
    cli_cmd = _shell_join([cmd, *args])

    json_entry = {
        "mcpServers": {
            "fiberbrowser": {
                "command": cmd,
                "args": args,
            }
        }
    }
    json_block = json.dumps(json_entry, indent=2)

    toml_args = ", ".join(json.dumps(a) for a in args)
    codex_toml = (
        "[mcp_servers.fiberbrowser]\n"
        f"command = {json.dumps(cmd)}\n"
        f"args = [{toml_args}]\n"
    )

    sections = {
        "antigravity": (
            "Google Antigravity (agy CLI & app — uses your existing Google/Gemini plan):\n"
            f"  agy mcp add fiberbrowser -- {cli_cmd}\n"
            "Or in ~/.gemini/config/mcp_config.json:\n"
            f"{json_block}\n"
        ),
        "codex": (
            "OpenAI Codex CLI (uses your existing ChatGPT/Codex plan):\n"
            f"  codex mcp add fiberbrowser -- {cli_cmd}\n"
            "Or in ~/.codex/config.toml:\n"
            f"{codex_toml}"
        ),
        "claude-code": (
            "Claude Code (uses your existing Claude subscription — no API key needed):\n"
            f"  claude mcp add fiberbrowser -- {cli_cmd}\n"
        ),
        "claude-desktop": (
            "Claude Desktop (~/Library/Application Support/Claude/claude_desktop_config.json):\n"
            f"{json_block}\n"
        ),
        "cursor": (
            "Cursor (.cursor/mcp.json):\n"
            f"{json_block}\n"
        ),
    }
    if client == "all":
        header = (
            "FiberBrowser MCP Server Setup (zero extra API keys — connects to your running browser)\n"
            "======================================================================================\n"
        )
        return header + "\n".join(sections.values())
    if client in ("agy", "gemini"):
        return sections["antigravity"]
    return sections[client]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fiberbrowser mcp",
        description="Run the FiberBrowser MCP (Model Context Protocol) stdio server.",
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Running FiberBrowser URL (default: auto-discover from ~/.fiberhmm/browser_runtime.json or FIBERBROWSER_URL).",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Optional access token (usually auto-read from ~/.fiberhmm/browser_runtime.json).",
    )
    parser.add_argument(
        "--print-config",
        nargs="?",
        const="all",
        choices=["all", "claude-code", "claude-desktop", "codex", "antigravity", "agy", "gemini", "cursor"],
        default=None,
        help="Print copy-paste MCP setup commands/JSON for Claude Code, Claude Desktop, Codex, Antigravity (agy), or Cursor and exit.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.print_config:
        print(format_client_config(args.print_config, url=args.url))
        return 0
    server = FiberBrowserMCPServer(url=args.url, token=args.token)
    return server.serve_stdio()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
