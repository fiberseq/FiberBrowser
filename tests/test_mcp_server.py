"""Unit and stdio protocol tests for fiberbrowser.mcp_server."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path

from PIL import Image

from fiberbrowser.mcp_server import FiberBrowserMCPServer, discover_running_server, format_client_config, resolve_mcp_command


class FakeBrowserClient:
    def __init__(self, url: str, token=None):
        self.url = url
        self.token = token
        self.queued: list[tuple[list[dict], str]] = []
        self.perf = {"mode": "standard", "effective": {"working_read_cap": 10000}}

    def _get(self, path: str, params=None):
        if path == "/api/status":
            return {"has_gtf": True, "gene_count": 100, "has_fasta": True}
        if path == "/api/datasets":
            return {"datasets": [{"id": "napa_ddda", "label": "NAPA demo", "consensus_chemistry": "ddda"}]}
        if path == "/api/genes":
            return {"genes": [{"gene_name": "NAPA", "chrom": "chr19", "start": 47487636, "end": 47515063, "strand": "-", "tss": 47515062}]}
        if path == "/api/gene_search":
            return {"found": True, "gene_name": params.get("query", "NAPA"), "chrom": "chr19", "start": 47510062, "end": 47520062, "tss": 47515062}
        return {}

    def _post(self, path: str, body=None):
        return {"ok": True, "path": path, "body": body}

    def get_reads(self, dataset_id=None, as_dataframe=True, **kwargs):
        return [
            {
                "id": "r1",
                "reference_start": 47513000,
                "reference_end": 47519000,
                "intervals": [[47514500, 47514550], [47515000, 47515150]],
                "layers": {"tf": {"intervals": [[930, 956, 26], [430, 445, 15]]}},
            },
            {
                "id": "r2",
                "reference_start": 47513000,
                "reference_end": 47519000,
                "intervals": [[47515020, 47515170]],
                "layers": {"tf": {"intervals": [[932, 958, 26]]}},
            },
        ]

    def get_region(self):
        return {"chrom": "chr19", "start": 47514000, "end": 47518000}

    def get_peaks(self, selected_only=False, as_dataframe=True):
        return [
            {"chrom": "chr19", "start": 47514800, "end": 47515200, "score": 0.85, "selected": False},
            {"chrom": "chr19", "start": 47516100, "end": 47516500, "score": 0.62, "selected": False},
        ]

    def get_clusters(self, dataset_id=None, fit_only=False):
        return {"dataset_id": "napa_ddda", "n_clusters": 2, "n_reads": 2, "cluster_counts": {"0": 1, "1": 1}, "assignments": {"r1": 0, "r2": 1}}

    def get_performance_mode(self):
        return self.perf

    def set_performance_mode(self, mode="auto", *, browser_tier=None, custom=None, persist=True):
        self.perf = {"mode": mode, "custom": custom}
        return self.perf

    def release_caches(self):
        return {"released": True}

    def checkpoints(self):
        return [{"id": "cp1", "name": "baseline"}]

    def checkpoint(self, name="cp"):
        return {"id": "cp2", "name": name}

    def restore_checkpoint(self, cid):
        return {"restored": cid}

    def compare_checkpoints(self, left, right):
        return {"left": left, "right": right}

    def pop_out_clusters(self, dataset_id, cluster_ids, mode="freeze", label=None):
        return {"dataset_id": f"{dataset_id}_pop", "cluster_ids": cluster_ids, "mode": mode}

    def render_view(self, **kwargs):
        return Image.new("RGB", (64, 32), color=(240, 245, 255))

    def queue_browser_actions(self, actions, label="MCP"):
        self.queued.append((list(actions), label))
        return {"queued": len(actions)}


def _server():
    created: list[FakeBrowserClient] = []

    def factory(url, token):
        c = FakeBrowserClient(url, token)
        created.append(c)
        return c

    return FiberBrowserMCPServer(url="http://127.0.0.1:18938", client_factory=factory), created


def test_discover_running_server_reads_live_runtime_entry(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("FIBERBROWSER_URL", raising=False)
    monkeypatch.delenv("FIBERBROWSER_TOKEN", raising=False)
    rt = tmp_path / "browser_runtime.json"
    rt.write_text(json.dumps({
        "servers": {
            "18999": {"pid": 99999999, "token": "dead", "started": 9999},
            "18938": {"pid": os.getpid(), "host": "127.0.0.1", "token": "tok123", "started": 100},
        }
    }), encoding="utf-8")
    url, token = discover_running_server(runtime_file=str(rt))
    assert url == "http://127.0.0.1:18938"
    assert token == "tok123"


def test_mcp_stdio_protocol_initialize_list_and_call():
    srv, clients = _server()
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_locus_summary", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "capture_view_image", "arguments": {"width": 800}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "cluster_reads", "arguments": {"peak_index": 2, "method": "kmeans", "k": 4}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "performance_mode", "arguments": {"action": "set", "mode": "high"}}},
    ]
    stdin = io.StringIO("\n".join(json.dumps(m) for m in messages) + "\n")
    stdout = io.StringIO()
    assert srv.serve_stdio(stdin=stdin, stdout=stdout) == 0

    replies = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert len(replies) == 6  # notification produces no reply
    assert replies[0]["result"]["serverInfo"]["name"] == "fiberbrowser"
    tool_names = {t["name"] for t in replies[1]["result"]["tools"]}
    assert {"browser_status", "get_locus_summary", "capture_view_image", "cluster_reads", "pop_out_clusters", "checkpoints", "performance_mode"} <= tool_names

    summary = json.loads(replies[2]["result"]["content"][0]["text"])
    assert summary["viewport"]["chrom"] == "chr19"
    assert len(summary["peaks"]) == 2
    assert summary["peaks"][1]["ordinal"] == 2
    ds_q = summary["quantification"]["datasets"]["napa_ddda"]
    assert ds_q["n_reads"] == 2
    assert ds_q["tf_footprints_count"] == 3
    assert ds_q["mean_tf_footprints_per_read"] == 1.5
    assert ds_q["nuc_footprints_80_250bp"] == 2
    assert ds_q["top_tf_footprint_sites"][0]["peak_occupancy"] == 1.0
    assert set(ds_q["by_cluster"].keys()) == {"0", "1"}

    img_blocks = replies[3]["result"]["content"]
    assert any(b["type"] == "image" and b["mimeType"] == "image/png" and len(b["data"]) > 20 for b in img_blocks)

    assert clients[0].queued[-1][0] == [
        {"type": "set_cluster_method", "method": "kmeans"},
        {"type": "set_cluster_k", "k": 4},
        {"type": "select_peak_at", "peak_index": 2},
        {"type": "cluster_selected_peaks"},
    ]

    perf_res = json.loads(replies[5]["result"]["content"][0]["text"])
    assert perf_res["mode"] == "high"


def test_search_genes_and_print_config():
    srv, _ = _server()
    res = srv.call_tool("search_genes", {"query": "NAPA"})
    assert not res.get("isError")
    data = json.loads(res["content"][0]["text"])
    assert data["found"] is True
    assert data["gene_name"] == "NAPA"

    resolved = resolve_mcp_command()
    assert Path(resolved["command"]).is_absolute()
    assert isinstance(resolved["args"], list)

    cfg = format_client_config(
        "all",
        url="http://127.0.0.1:18938",
        command="/opt/venv/bin/fiberbrowser",
        base_args=["mcp"],
    )
    assert "claude mcp add fiberbrowser -- /opt/venv/bin/fiberbrowser mcp --url http://127.0.0.1:18938" in cfg
    assert "codex mcp add fiberbrowser -- /opt/venv/bin/fiberbrowser mcp --url http://127.0.0.1:18938" in cfg
    assert "[mcp_servers.fiberbrowser]" in cfg
    assert 'command = "/opt/venv/bin/fiberbrowser"' in cfg
    assert "agy mcp add fiberbrowser -- /opt/venv/bin/fiberbrowser mcp --url http://127.0.0.1:18938" in cfg
    assert "~/.gemini/config/mcp_config.json" in cfg
    assert "claude_desktop_config.json" in cfg
    assert "agy mcp add fiberbrowser -- " in format_client_config("agy")
